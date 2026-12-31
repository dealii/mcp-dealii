"""Bounded, deterministic search over a built SQLite pilot index."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contracts import Entity, Evidence, Record, record_from_dict

_DEFAULT_INDEX = "build/pilot"
_MAX_QUERY_CHARS = 256
_MAX_TOKENS = 16
_MAX_TRAVERSAL = 200
_SYNONYMS = Path(__file__).with_name("synonyms.json")
_TOKEN = re.compile(r"[A-Za-z0-9_]+")


@dataclass(frozen=True, slots=True)
class SearchHit:
    entity: Entity
    evidence: tuple[Evidence, ...]
    score: float
    matched_by: tuple[str, ...] = ("text",)


def _norm(value: str) -> str:
    return " ".join(_TOKEN.findall(value.casefold()))


def _symbol_norm(value: str) -> str:
    value = value.strip().casefold().replace("::", ".").removeprefix("dealii.")
    return re.sub(r"\s+", "", value)


def _synonym_terms(query: str) -> tuple[str, ...]:
    try:
        data = json.loads(_SYNONYMS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"cannot read reviewed synonym data: {exc}") from exc
    terms = data.get(_norm(query), []) if isinstance(data, dict) else []
    if not isinstance(terms, list) or any(not isinstance(term, str) for term in terms):
        raise RuntimeError("reviewed synonym data has an invalid entry")
    return tuple(terms[:8])


def _record(connection: sqlite3.Connection, record_id: str) -> Record | None:
    row = connection.execute("SELECT payload FROM records WHERE record_id=?", (record_id,)).fetchone()
    return record_from_dict(json.loads(row[0])) if row else None


def _fts_query(query: str) -> str | None:
    tokens = _TOKEN.findall(query)
    if not tokens:
        return None
    tokens = tokens[:_MAX_TOKENS]
    return " AND ".join(f'"{token.replace(chr(34), chr(34) * 2)}"' for token in tokens)


def search_api(
    query: str,
    *,
    snapshot: str | None = None,
    limit: int = 10,
    index: str | os.PathLike[str] | None = None,
) -> tuple[SearchHit, ...]:
    """Search an immutable index, explaining each match and its evidence.

    Exact IDs, qualified names, short names and prefixes outrank FTS text.
    Reviewed synonyms and one-hop typed relations provide lower-ranked paths.
    """
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be a non-empty string")
    if len(query) > _MAX_QUERY_CHARS:
        raise ValueError(f"query exceeds {_MAX_QUERY_CHARS} characters")
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("limit must be an integer from 1 to 50")
    query = query.strip()
    db_path = Path(index or os.environ.get("MCP_DEALII_INDEX", _DEFAULT_INDEX))
    if not db_path.is_file():
        raise FileNotFoundError(db_path)
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.execute("PRAGMA query_only=ON")
    try:
        snapshot_row = connection.execute(
            "SELECT record_id FROM records WHERE kind='snapshot'"
        ).fetchone()
        if snapshot_row is None:
            raise ValueError("index contains no snapshot")
        active_snapshot = snapshot_row[0]
        if snapshot is not None and snapshot != active_snapshot:
            raise ValueError(f"snapshot {snapshot!r} is not present in this index")

        candidates: dict[str, tuple[float, set[str]]] = {}

        def add(record_id: str, score: float, source: str) -> None:
            current = candidates.get(record_id)
            if current is None:
                candidates[record_id] = (score, {source})
            else:
                best, labels = current
                labels.add(source)
                candidates[record_id] = (max(best, score), labels)

        # A caller-supplied persisted ID has absolute priority.
        direct = connection.execute(
            "SELECT record_id FROM entities WHERE record_id=? AND snapshot_id=?",
            (query, active_snapshot),
        ).fetchone()
        if direct:
            add(direct[0], 10_000.0, "id")

        query_norm = _norm(query)
        query_symbol = _symbol_norm(query)
        name_rows = connection.execute(
            "SELECT record_id, qualified_name, canonical_key FROM entities WHERE snapshot_id=? "
            "ORDER BY record_id LIMIT 5000",
            (active_snapshot,),
        ).fetchall()
        for record_id, qualified_name, _ in name_rows:
            if _symbol_norm(qualified_name) != query_symbol:
                continue
            # Declarations beat occurrence targets with the same spelling.
            entity = _record(connection, record_id)
            score = 1_100.0 if entity and entity.signature else 1_000.0
            add(record_id, score, "name")

        for record_id, qualified_name, _ in name_rows:
            short = re.split(r"(?:::|\.)", qualified_name)[-1]
            if _norm(short) == query_norm and query_norm:
                entity = _record(connection, record_id)
                score = 900.0 if entity and entity.signature else 850.0
                add(record_id, score, "name")
            elif _symbol_norm(qualified_name).startswith(query_symbol) and query_symbol:
                add(record_id, 700.0, "name")

        # Query parameters are bound; the FTS expression only contains quoted
        # alphanumeric tokens, never caller-controlled operators or column names.
        fts = _fts_query(query)
        if fts:
            try:
                text_rows = connection.execute(
                    "SELECT record_id, bm25(entity_text) FROM entity_text "
                    "WHERE entity_text MATCH ? ORDER BY bm25(entity_text), record_id LIMIT 100",
                    (fts,),
                ).fetchall()
            except sqlite3.Error as exc:
                raise ValueError(f"invalid or over-budget FTS query: {exc}") from exc
            for record_id, rank in text_rows:
                add(record_id, 500.0 + min(100.0, max(0.0, -float(rank))), "text")

        synonym_seeds: set[str] = set()
        for term in _synonym_terms(query):
            term_norm = _norm(term)
            rows = connection.execute(
                "SELECT record_id FROM entities WHERE snapshot_id=? AND "
                "(qualified_name=? OR canonical_key=?) ORDER BY record_id LIMIT 30",
                (active_snapshot, term, term),
            ).fetchall()
            for (record_id,) in rows:
                synonym_seeds.add(record_id)
                add(record_id, 650.0, "synonym")
            term_fts = _fts_query(term)
            if term_fts:
                rows = connection.execute(
                    "SELECT record_id FROM entity_text WHERE entity_text MATCH ? ORDER BY record_id LIMIT 30",
                    (term_fts,),
                ).fetchall()
                for (record_id,) in rows:
                    synonym_seeds.add(record_id)
                    add(record_id, 600.0, "synonym")

        seed_ids = list(candidates)[:limit]
        if synonym_seeds:
            seed_ids.extend(sorted(synonym_seeds))
        seed_ids = list(dict.fromkeys(seed_ids))[:limit + 8]
        relation_ids: dict[str, set[str]] = {}
        traversed = 0
        for seed_id in seed_ids:
            rows = connection.execute(
                "SELECT record_id, from_id, to_id, relation_type FROM relations "
                "WHERE from_id=? OR to_id=? ORDER BY record_id LIMIT ?",
                (seed_id, seed_id, max(0, _MAX_TRAVERSAL - traversed)),
            ).fetchall()
            for relation_id, from_id, to_id, relation_type in rows:
                traversed += 1
                if traversed > _MAX_TRAVERSAL:
                    break
                neighbor_id = to_id if from_id == seed_id else from_id
                add(neighbor_id, 250.0, f"relation:{relation_type}")
                relation_ids.setdefault(neighbor_id, set()).add(relation_id)
                relation_ids.setdefault(seed_id, set()).add(relation_id)
                add(seed_id, candidates[seed_id][0], f"relation:{relation_type}")

        ranked: list[tuple[float, str, Entity, tuple[Evidence, ...], tuple[str, ...]]] = []
        for record_id, (score, labels) in candidates.items():
            entity = _record(connection, record_id)
            if not isinstance(entity, Entity):
                continue
            evidence_ids = set(entity.evidence_ids)
            if entity.kind == "entity":
                for relation_id in relation_ids.get(record_id, ()):
                    relation = _record(connection, relation_id)
                    if relation is not None and hasattr(relation, "evidence_ids"):
                        evidence_ids.update(relation.evidence_ids)
            evidence: list[Evidence] = []
            for evidence_id in sorted(evidence_ids)[:20]:
                item = _record(connection, evidence_id)
                if isinstance(item, Evidence):
                    evidence.append(item)
            ranked.append((score, record_id, entity, tuple(evidence), tuple(sorted(labels))))
        ranked.sort(key=lambda hit: (-hit[0], hit[2].qualified_name.casefold(), hit[1]))
        return tuple(SearchHit(entity, evidence, score, matched_by) for score, _, entity, evidence, matched_by in ranked[:limit])
    finally:
        connection.close()
