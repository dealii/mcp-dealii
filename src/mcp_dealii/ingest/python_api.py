"""Import verified py-dealii runtime and dealii-ufl compiler inventories."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

from ..contracts import (
    Capability,
    ContractError,
    Entity,
    Evidence,
    GeometryColumn,
    IngestContext,
    Record,
    make_record_id,
)

_DISTRIBUTIONS = {"runtime": "py-dealii", "compiler": "dealii-ufl"}
_STATUSES = {"Tested", "Unsupported", "Untested", "Unknown"}


def _fail(message: str) -> ContractError:
    return ContractError(f"invalid Python inventory: {message}")


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise _fail(f"cannot read JSON from {path.name}: {exc}") from exc


def _pointer_part(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _add_evidence(
    records: list[Record], context: IngestContext, artifact: str, pointer: str
) -> str:
    locator = f"{artifact}#{pointer}"
    evidence_id = make_record_id(
        context.snapshot_id,
        "evidence",
        locator,
        producer=context.producer,
        revision=context.revision,
        source_locator=locator,
    )
    records.append(
        Evidence(
            snapshot_id=context.snapshot_id,
            producer=context.producer,
            revision=context.revision,
            source=f"{artifact} {pointer}",
            extraction_method="generated_inventory",
            confidence="direct",
            artifact_key=locator,
            json_pointer=pointer,
            evidence_id=evidence_id,
        )
    )
    return evidence_id


def _load_columns(path: Path, context: IngestContext) -> tuple[GeometryColumn, ...]:
    raw = _read_json(path.parent / "dimension_capabilities.json")
    try:
        columns = tuple(
            GeometryColumn(
                dim=item["pair"][0],
                spacedim=item["pair"][1],
                cell=item["label"].split(") ", 1)[1],
                label=item["label"],
            )
            for item in raw["columns"]
        )
    except (KeyError, IndexError, TypeError) as exc:
        raise _fail("dimension_capabilities.json has malformed columns") from exc
    if not context.geometry_columns:
        raise _fail("context must provide geometry columns from the pinned revision")
    if columns != context.geometry_columns:
        raise _fail("context geometry columns do not match dimension_capabilities.json")
    return columns


def _entity(
    records: list[Record],
    context: IngestContext,
    collection: str,
    name: str,
    kind: str,
    doc: str,
    signatures: list[dict[str, Any]],
    pointer: str,
    artifact: str,
) -> None:
    signature_rows = signatures or [{"text": None, "doc": ""}]
    for index, row in enumerate(signature_rows):
        evidence_pointer = f"{pointer}/signatures/{index}" if signatures else pointer
        if not isinstance(row, dict):
            raise _fail(f"signature must be an object at {evidence_pointer}")
        signature = row.get("text")
        signature_doc = row.get("doc", "")
        if signature is not None and (not isinstance(signature, str) or not signature.strip()):
            raise _fail(f"empty or malformed signature at {evidence_pointer}")
        if not isinstance(signature_doc, str):
            raise _fail(f"malformed signature documentation at {evidence_pointer}")
        evidence_id = _add_evidence(records, context, artifact, evidence_pointer)
        canonical = json.dumps(
            [collection, name, signature if signature is not None else "", index],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        display = "\n".join(text for text in (name, doc, signature_doc) if text)
        entity_id = make_record_id(context.snapshot_id, "entity", canonical)
        records.append(
            Entity(
                snapshot_id=context.snapshot_id,
                collection=collection,
                entity_kind=kind,
                qualified_name=name,
                canonical_key=canonical,
                display_text=display,
                entity_id=entity_id,
                signature=signature,
                evidence_ids=(evidence_id,),
            )
        )


def load_python_inventory(path: str | Path, *, context: IngestContext) -> tuple[Record, ...]:
    """Verify and normalize one runtime/compiler envelope without importing its package."""
    if not isinstance(context, IngestContext):
        raise ContractError("context must be an IngestContext")
    source = Path(path)
    envelope = _read_json(source)
    if not isinstance(envelope, dict) or set(envelope) != {"sha256", "document"}:
        raise _fail("expected an envelope containing sha256 and document")
    document_text = envelope["document"]
    digest = envelope["sha256"]
    if not isinstance(document_text, str) or not isinstance(digest, str):
        raise _fail("envelope digest and document must be strings")
    actual = hashlib.sha256(document_text.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(actual, digest):
        raise _fail("document SHA-256 mismatch")
    try:
        document = json.loads(document_text)
    except json.JSONDecodeError as exc:
        raise _fail(f"malformed document JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise _fail("document must be an object")
    kind = document.get("kind")
    if kind not in _DISTRIBUTIONS:
        raise _fail(f"unknown inventory kind: {kind!r}")
    if document.get("schema") != 1:
        raise _fail(f"unsupported schema: {document.get('schema')!r}")
    if document.get("revision") != context.revision:
        raise _fail("inventory revision does not match ingest context")
    if context.producer != _DISTRIBUTIONS[kind] or document.get("distribution") != _DISTRIBUTIONS[kind]:
        raise _fail("inventory distribution does not match its kind and ingest context")
    modules = document.get("modules")
    if not isinstance(modules, list):
        raise _fail("modules must be an array")

    records: list[Record] = []
    artifact = context.source_path
    collection = f"python:{kind}"

    def visit(items: Any, parent_pointer: str) -> None:
        if not isinstance(items, list):
            raise _fail(f"members/exports must be arrays at {parent_pointer}")
        for index, item in enumerate(items):
            pointer = f"{parent_pointer}/{index}"
            if not isinstance(item, dict):
                raise _fail(f"inventory member must be an object at {pointer}")
            name, item_kind = item.get("name"), item.get("kind")
            doc, signatures, members = item.get("doc", ""), item.get("signatures", []), item.get("members", [])
            if not isinstance(name, str) or not name.strip() or not isinstance(item_kind, str) or not item_kind.strip():
                raise _fail(f"member name and kind are required at {pointer}")
            if not isinstance(doc, str) or not isinstance(signatures, list):
                raise _fail(f"malformed documentation/signatures at {pointer}")
            _entity(records, context, collection, name, item_kind, doc, signatures, pointer, artifact)
            visit(members, pointer + "/members")

    for module_index, module in enumerate(modules):
        if not isinstance(module, dict) or not isinstance(module.get("name"), str):
            raise _fail(f"malformed module at /modules/{module_index}")
        module_pointer = f"/modules/{module_index}"
        module_doc = module.get("doc", "")
        if not isinstance(module_doc, str):
            raise _fail(f"malformed module documentation at {module_pointer}")
        _entity(records, context, collection, module["name"], "module", module_doc, [], module_pointer, artifact)
        visit(module.get("exports"), module_pointer + "/exports")

    if kind == "runtime":
        columns = _load_columns(source, context)
        capability_data = document.get("capabilities")
        if not isinstance(capability_data, dict):
            raise _fail("runtime capabilities must be an object")
        labels = capability_data.get("columns")
        operations = capability_data.get("operations")
        expected_labels = [column.label for column in columns]
        if labels != expected_labels:
            raise _fail("runtime capability columns do not match structured geometry columns")
        if not isinstance(operations, list):
            raise _fail("capability operations must be an array")
        for op_index, operation in enumerate(operations):
            if not isinstance(operation, dict) or not isinstance(operation.get("name"), str):
                raise _fail(f"malformed capability operation at /capabilities/operations/{op_index}")
            statuses = operation.get("status")
            if not isinstance(statuses, list) or len(statuses) != len(columns):
                raise _fail(f"status count does not match geometry columns for {operation['name']}")
            for col_index, (status, column) in enumerate(zip(statuses, columns, strict=True)):
                pointer = f"/capabilities/operations/{op_index}/status/{col_index}"
                if not isinstance(status, str) or status not in _STATUSES:
                    raise _fail(f"unknown or malformed capability status {status!r} at {pointer}")
                evidence_id = _add_evidence(records, context, artifact, pointer)
                canonical = json.dumps(
                    [operation["name"], column.dim, column.spacedim, column.cell],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                records.append(
                    Capability(
                        snapshot_id=context.snapshot_id,
                        operation=operation["name"],
                        dim=column.dim,
                        spacedim=column.spacedim,
                        cell=column.cell,
                        support=status,
                        evidence_id=evidence_id,
                        capability_id=make_record_id(context.snapshot_id, "capability", canonical),
                    )
                )
    return tuple(records)
