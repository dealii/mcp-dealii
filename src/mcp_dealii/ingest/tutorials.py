"""Import the pinned tutorial and Code Gallery catalog as metadata records."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..contracts import (
    ContractError,
    Entity,
    Evidence,
    IngestContext,
    Record,
    Relation,
    TutorialDetails,
    make_record_id,
    record_to_dict,
)


def _strings(value: Any, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ContractError(f"catalog {label} must be an array of non-empty strings")
    return tuple(value)


def _url(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ContractError(f"catalog {label} must be a URL string or null")
    return value


def _entry_key(entry: dict[str, Any]) -> tuple[str, str]:
    return entry["collection"], entry["id"]


def _check_acyclic(graph: dict[tuple[str, str], tuple[tuple[str, str], ...]]) -> None:
    visiting: set[tuple[str, str]] = set()
    visited: set[tuple[str, str]] = set()

    def visit(node: tuple[str, str]) -> None:
        if node in visiting:
            raise ContractError(f"tutorial prerequisite cycle includes {node[0]}:{node[1]}")
        if node in visited:
            return
        visiting.add(node)
        for target in graph[node]:
            visit(target)
        visiting.remove(node)
        visited.add(node)

    for node in graph:
        visit(node)


def load_tutorial_catalog(path: str | Path, *, context: IngestContext) -> tuple[Record, ...]:
    """Load exact tutorial/Gallery IDs, metadata, evidence and prerequisite edges.

    Gallery code is intentionally not read from or copied out of producer
    repositories. The pinned catalog and its attribution/links are the source
    for Gallery records in this adapter.
    """
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError(f"cannot read tutorial catalog: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ContractError("tutorial catalog must be a schema_version 1 object")
    entries = payload.get("entries")
    if not isinstance(entries, list):
        raise ContractError("tutorial catalog entries must be an array")

    normalized: list[dict[str, Any]] = []
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for index, raw in enumerate(entries):
        if not isinstance(raw, dict):
            raise ContractError(f"catalog entry {index} must be an object")
        collection, identifier = raw.get("collection"), raw.get("id")
        if collection not in {"tutorial", "gallery"}:
            raise ContractError(f"catalog entry {index} has unsupported collection")
        if not isinstance(identifier, str) or not identifier.strip():
            raise ContractError(f"catalog entry {index} has invalid ID")
        key = (collection, identifier)
        if key in by_key:
            raise ContractError(f"duplicate catalog ID {collection}:{identifier}")
        for field in ("title", "description", "status"):
            if not isinstance(raw.get(field), str) or not raw[field].strip():
                raise ContractError(f"catalog {collection}:{identifier} has invalid {field}")
        upstream = raw.get("upstream") or {}
        if not isinstance(upstream, dict):
            raise ContractError(f"catalog {collection}:{identifier} upstream must be an object")
        prerequisites = _strings(raw.get("prerequisites", []), "prerequisites")
        normalized_entry = dict(raw)
        normalized_entry["prerequisites"] = prerequisites
        normalized_entry["upstream"] = upstream
        normalized.append(normalized_entry)
        by_key[key] = normalized_entry

    graph: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {}
    for entry in normalized:
        source_key = _entry_key(entry)
        resolved: list[tuple[str, str]] = []
        for prereq in entry["prerequisites"]:
            same_collection = (source_key[0], prereq)
            matches = [same_collection] if same_collection in by_key else [key for key in by_key if key[1] == prereq]
            if len(matches) != 1:
                raise ContractError(
                    f"{source_key[0]}:{source_key[1]} prerequisite {prereq!r} "
                    f"{'is missing' if not matches else 'is ambiguous'}"
                )
            resolved.append(matches[0])
        graph[source_key] = tuple(resolved)
    _check_acyclic(graph)

    entities: dict[tuple[str, str], Entity] = {}
    evidence_by_key: dict[tuple[str, str], Evidence] = {}
    records: list[Record] = []
    for entry in normalized:
        collection, identifier = _entry_key(entry)
        upstream = entry["upstream"]
        pointer = f"/entries/{normalized.index(entry)}"
        locator = f"{context.source_path}#{pointer}"
        evidence_id = make_record_id(
            context.snapshot_id,
            "evidence",
            locator,
            producer=context.producer,
            revision=context.revision,
            source_locator=locator,
        )
        docs = _url(upstream.get("documentation"), "upstream.documentation")
        source_url = _url(upstream.get("source"), "upstream.source")
        program_url = _url(upstream.get("program"), "upstream.program")
        license_url = _url(upstream.get("license"), "upstream.license")
        links = tuple(url for url in (docs, source_url, program_url, license_url) if url is not None)
        authors = _strings(upstream.get("authors", []), "authors")
        licenses = _strings(upstream.get("licenses", []), "licenses")
        python_path = entry.get("python")
        if python_path is not None and not isinstance(python_path, str):
            raise ContractError(f"catalog {collection}:{identifier} python path must be a string or null")
        details = TutorialDetails(
            tutorial_id=identifier,
            status=entry["status"],
            upstream_url=docs or source_url,
            port_path=None,
            prerequisites=entry["prerequisites"],
            python_path=python_path,
            original_links=links,
            authors=authors,
            licenses=licenses,
        )
        entity_key = f"{collection}:{identifier}"
        entity_id = make_record_id(context.snapshot_id, "entity", entity_key)
        entity = Entity(
            snapshot_id=context.snapshot_id,
            collection=collection,
            entity_kind="tutorial" if collection == "tutorial" else "gallery_entry",
            qualified_name=identifier,
            canonical_key=entity_key,
            display_text="\n".join(
                value for value in (entry["title"], entry["description"], entry.get("topic"), entry.get("kind"))
                if isinstance(value, str) and value
            ),
            entity_id=entity_id,
            evidence_ids=(evidence_id,),
            tutorial=details,
        )
        # An absent asset bundle is valid. Only metadata and attribution enter
        # this store; no source, notebook, image, or other Gallery content does.
        source_note = (
            "tutorials.json catalog metadata"
            if collection == "tutorial"
            else "tutorials.json Gallery metadata; third-party content omitted"
        )
        evidence = Evidence(
            producer=context.producer,
            revision=context.revision,
            source=source_note,
            extraction_method="curated_metadata",
            confidence="direct",
            artifact_key="tutorials.json",
            json_pointer=pointer,
            canonical_url=docs or source_url,
            evidence_id=evidence_id,
            snapshot_id=context.snapshot_id,
        )
        entities[(collection, identifier)] = entity
        evidence_by_key[(collection, identifier)] = evidence
        records.extend((entity, evidence))

    for source_key, prerequisites in graph.items():
        for target_key in prerequisites:
            evidence_id = evidence_by_key[source_key].evidence_id
            relation_key = f"{source_key[0]}:{source_key[1]}:requires:{target_key[0]}:{target_key[1]}"
            records.append(Relation(
                snapshot_id=context.snapshot_id,
                from_id=entities[source_key].entity_id,
                relation_type="requires",
                to_id=entities[target_key].entity_id,
                evidence_ids=(evidence_id,),
                relation_id=make_record_id(context.snapshot_id, "relation", relation_key),
            ))

    # Validate all adapter output against the frozen contract before returning.
    for record in records:
        record_to_dict(record)
    return tuple(records)
