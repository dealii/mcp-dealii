"""SQLite persistence for immutable, schema-v1 snapshots.

Records are stored as canonical JSON payloads and in a small relational index
that enforces snapshot and evidence relationships.  ``rebuild_store`` stages
complete databases beside the destination and atomically activates only a
fully checked, read-only-reopenable file.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Iterable, Protocol

from .contracts import (
    SCHEMA_VERSION,
    Capability,
    ContractError,
    Entity,
    Evidence,
    Record,
    Relation,
    Snapshot,
    record_from_dict,
    record_to_dict,
)


class RecordStore(Protocol):
    """Typed persistence boundary used by ingestion and query modules."""

    def add(self, record: Record) -> None:
        """Add one record, allowing an identical import to be repeated."""

    def get(self, record_id: str) -> Record | None:
        """Return a record by stable ID, or None when absent."""


_SCHEMA = """
CREATE TABLE metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE records (
    record_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('snapshot','entity','evidence','relation','capability')),
    snapshot_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    FOREIGN KEY (snapshot_id) REFERENCES records(record_id) DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX records_snapshot_kind ON records(snapshot_id, kind, record_id);
CREATE TABLE evidence_links (
    owner_id TEXT NOT NULL REFERENCES records(record_id) ON DELETE CASCADE,
    evidence_id TEXT NOT NULL REFERENCES records(record_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    PRIMARY KEY (owner_id, evidence_id)
) WITHOUT ROWID;
CREATE INDEX evidence_links_evidence ON evidence_links(evidence_id);
CREATE TABLE entities (
    record_id TEXT PRIMARY KEY REFERENCES records(record_id) ON DELETE CASCADE,
    snapshot_id TEXT NOT NULL,
    collection TEXT NOT NULL,
    qualified_name TEXT NOT NULL,
    canonical_key TEXT NOT NULL,
    display_text TEXT NOT NULL,
    UNIQUE(snapshot_id, collection, canonical_key)
);
CREATE TABLE capabilities (
    record_id TEXT PRIMARY KEY REFERENCES records(record_id) ON DELETE CASCADE,
    operation TEXT NOT NULL,
    dim INTEGER NOT NULL,
    spacedim INTEGER NOT NULL,
    cell TEXT NOT NULL,
    support TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    UNIQUE(snapshot_id, operation, dim, spacedim, cell)
);
CREATE TABLE relations (
    record_id TEXT PRIMARY KEY REFERENCES records(record_id) ON DELETE CASCADE,
    from_id TEXT NOT NULL REFERENCES records(record_id) DEFERRABLE INITIALLY DEFERRED,
    to_id TEXT NOT NULL REFERENCES records(record_id) DEFERRABLE INITIALLY DEFERRED,
    relation_type TEXT NOT NULL
);
CREATE INDEX relations_from_type ON relations(from_id, relation_type);
CREATE INDEX relations_to_type ON relations(to_id, relation_type);
CREATE VIRTUAL TABLE entity_text USING fts5(record_id UNINDEXED, qualified_name, display_text, canonical_key);
"""


def _canonical_payload(record: Record) -> str:
    return json.dumps(record_to_dict(record), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _init_db(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(_SCHEMA)
    connection.execute("INSERT INTO metadata(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    connection.commit()


def _validate_database(connection: sqlite3.Connection) -> None:
    row = connection.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()
    if row is None or row[0] != str(SCHEMA_VERSION):
        raise ContractError(f"unsupported or missing store schema version: {None if row is None else row[0]!r}")
    snapshots = connection.execute(
        "SELECT record_id FROM records WHERE kind='snapshot' ORDER BY record_id"
    ).fetchall()
    if len(snapshots) != 1:
        raise ContractError("a base database must contain exactly one Snapshot record")
    snapshot_id = snapshots[0][0]
    if connection.execute(
        "SELECT 1 FROM records WHERE snapshot_id != ? LIMIT 1", (snapshot_id,)
    ).fetchone():
        raise ContractError("every record in a base database must belong to its Snapshot record")
    fk_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
    if fk_errors:
        raise ContractError(f"store has dangling references: {fk_errors[0]!r}")
    integrity = connection.execute("PRAGMA integrity_check").fetchone()
    if integrity is None or integrity[0] != "ok":
        raise ContractError(f"SQLite integrity check failed: {None if integrity is None else integrity[0]}")
    # SQLite's deferred FKs ensure existence. This additional check ensures a
    # referenced record is evidence, rather than some other record kind.
    bad_evidence_link = connection.execute(
        "SELECT l.owner_id, l.evidence_id FROM evidence_links AS l "
        "JOIN records AS owner ON owner.record_id=l.owner_id "
        "JOIN records AS evidence ON evidence.record_id=l.evidence_id "
        "WHERE evidence.kind != 'evidence' OR owner.snapshot_id != evidence.snapshot_id LIMIT 1"
    ).fetchone()
    if bad_evidence_link:
        raise ContractError(f"evidence link must reference evidence in the owner's snapshot: {bad_evidence_link!r}")
    bad_relation = connection.execute(
        "SELECT rel.record_id, rel.from_id, rel.to_id FROM relations AS rel "
        "JOIN records AS relation_record ON relation_record.record_id=rel.record_id "
        "JOIN records AS source ON source.record_id=rel.from_id "
        "JOIN records AS target ON target.record_id=rel.to_id "
        "WHERE source.kind != 'entity' OR target.kind != 'entity' "
        "OR source.snapshot_id != relation_record.snapshot_id "
        "OR target.snapshot_id != relation_record.snapshot_id LIMIT 1"
    ).fetchone()
    if bad_relation:
        raise ContractError(f"relations must have entity endpoints in their snapshot: {bad_relation!r}")


class SQLiteRecordStore:
    """A single SQLite-backed store. Read-only instances cannot be modified."""

    def __init__(self, connection: sqlite3.Connection, *, read_only: bool) -> None:
        self._connection = connection
        self._read_only = read_only

    def add(self, record: Record) -> None:
        if self._read_only:
            raise ContractError("store is read-only")
        payload = _canonical_payload(record)
        record_id = getattr(record, "snapshot_id", None) if isinstance(record, Snapshot) else getattr(
            record, {"entity": "entity_id", "evidence": "evidence_id", "relation": "relation_id", "capability": "capability_id"}[record.kind]
        )
        snapshot_id = record.snapshot_id
        bulk_import = self._connection.in_transaction
        self._connection.execute("SAVEPOINT add_record")
        try:
            existing_snapshots = self._connection.execute(
                "SELECT DISTINCT snapshot_id FROM records"
            ).fetchall()
            if any(row[0] != snapshot_id for row in existing_snapshots):
                raise ContractError("a store can contain records from only one snapshot")
            existing = self._connection.execute(
                "SELECT payload FROM records WHERE record_id=?", (record_id,)
            ).fetchone()
            if existing is not None:
                if existing[0] != payload:
                    raise ContractError(f"duplicate record ID with different payload: {record_id}")
                self._connection.execute("RELEASE add_record")
                return
            self._connection.execute(
                "INSERT INTO records(record_id, kind, snapshot_id, payload) VALUES (?, ?, ?, ?)",
                (record_id, record.kind, snapshot_id, payload),
            )
            if isinstance(record, Entity):
                self._connection.execute(
                    "INSERT INTO entities(record_id, snapshot_id, collection, qualified_name, canonical_key, display_text) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (record_id, record.snapshot_id, record.collection, record.qualified_name, record.canonical_key, record.display_text),
                )
                self._connection.execute(
                    "INSERT INTO entity_text(record_id, qualified_name, display_text, canonical_key) VALUES (?, ?, ?, ?)",
                    (record_id, record.qualified_name, record.display_text, record.canonical_key),
                )
                self._add_evidence_links(record_id, record.evidence_ids)
            elif isinstance(record, Relation):
                self._connection.execute(
                    "INSERT INTO relations(record_id, from_id, to_id, relation_type) VALUES (?, ?, ?, ?)",
                    (record_id, record.from_id, record.to_id, record.relation_type),
                )
                self._add_evidence_links(record_id, record.evidence_ids)
            elif isinstance(record, Capability):
                self._connection.execute(
                    "INSERT INTO capabilities(record_id, operation, dim, spacedim, cell, support, snapshot_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (record_id, record.operation, record.dim, record.spacedim, record.cell, record.support, record.snapshot_id),
                )
                if record.evidence_id:
                    self._add_evidence_links(record_id, (record.evidence_id,))
            if not bulk_import:
                self._validate_standalone_links(record_id)
            self._connection.execute("RELEASE add_record")
        except BaseException:
            self._connection.execute("ROLLBACK TO add_record")
            self._connection.execute("RELEASE add_record")
            raise

    def _validate_standalone_links(self, record_id: str) -> None:
        """Check only links added by a standalone write, before it commits."""
        bad_evidence = self._connection.execute(
            "SELECT links.owner_id, links.evidence_id FROM evidence_links AS links "
            "JOIN records AS owner ON owner.record_id=links.owner_id "
            "JOIN records AS evidence ON evidence.record_id=links.evidence_id "
            "WHERE links.owner_id=? AND (evidence.kind != 'evidence' "
            "OR owner.snapshot_id != evidence.snapshot_id) LIMIT 1",
            (record_id,),
        ).fetchone()
        if bad_evidence:
            raise ContractError(
                f"evidence link must reference evidence in the owner's snapshot: {bad_evidence!r}"
            )
        bad_relation = self._connection.execute(
            "SELECT rel.record_id, rel.from_id, rel.to_id FROM relations AS rel "
            "JOIN records AS owner ON owner.record_id=rel.record_id "
            "JOIN records AS source ON source.record_id=rel.from_id "
            "JOIN records AS target ON target.record_id=rel.to_id "
            "WHERE rel.record_id=? AND (source.kind != 'entity' OR target.kind != 'entity' "
            "OR source.snapshot_id != owner.snapshot_id "
            "OR target.snapshot_id != owner.snapshot_id) LIMIT 1",
            (record_id,),
        ).fetchone()
        if bad_relation:
            raise ContractError(
                f"relations must have entity endpoints in their snapshot: {bad_relation!r}"
            )

    def _add_evidence_links(self, owner_id: str, evidence_ids: tuple[str, ...]) -> None:
        self._connection.executemany(
            "INSERT INTO evidence_links(owner_id, evidence_id) VALUES (?, ?)",
            ((owner_id, evidence_id) for evidence_id in evidence_ids),
        )

    def get(self, record_id: str) -> Record | None:
        if not isinstance(record_id, str) or not record_id.strip():
            raise ContractError("record_id must be a non-empty string")
        row = self._connection.execute("SELECT payload FROM records WHERE record_id=?", (record_id,)).fetchone()
        if row is None:
            return None
        return record_from_dict(json.loads(row[0]))

    def validate(self) -> None:
        _validate_database(self._connection)

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> "SQLiteRecordStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def open_store(path: str | os.PathLike[str], *, read_only: bool = False) -> SQLiteRecordStore:
    """Open a schema-v1 database, creating an empty one when writable."""
    db_path = Path(path)
    if read_only:
        if not db_path.is_file():
            raise FileNotFoundError(db_path)
        uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        connection.execute("PRAGMA query_only=ON")
        store = SQLiteRecordStore(connection, read_only=True)
        store.validate()
        return store
    db_path.parent.mkdir(parents=True, exist_ok=True)
    existed = db_path.exists()
    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA foreign_keys=ON")
    if not existed:
        _init_db(connection)
    else:
        _validate_database(connection)
    return SQLiteRecordStore(connection, read_only=False)


def rebuild_store(path: str | os.PathLike[str], records: Iterable[Record]) -> None:
    """Atomically replace ``path`` after building and validating a fresh DB.

    Input records may be in any order because evidence and snapshot FKs are
    deferred until the single import transaction commits.
    """
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".building", dir=destination.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        connection = sqlite3.connect(temporary)
        try:
            _init_db(connection)
            store = SQLiteRecordStore(connection, read_only=False)
            with connection:
                connection.execute("BEGIN")
                snapshot_ids: set[str] = set()
                for record in records:
                    snapshot_ids.add(record.snapshot_id)
                    if len(snapshot_ids) > 1:
                        raise ContractError("a base database must contain exactly one snapshot")
                    store.add(record)
                if not snapshot_ids:
                    raise ContractError("a base database must contain a snapshot")
                store.validate()
            store.close()
        except BaseException:
            connection.close()
            raise
        # Reopen through the public read-only path before making it active.
        with open_store(temporary, read_only=True) as checked:
            checked.validate()
        os.replace(temporary, destination)
    finally:
        if temporary.exists():
            temporary.unlink()
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(temporary) + suffix)
            if sidecar.exists():
                sidecar.unlink()
