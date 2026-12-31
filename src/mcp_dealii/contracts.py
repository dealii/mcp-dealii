"""Frozen schema-v1 records and provenance helpers shared by all adapters."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, fields
from pathlib import PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Any, Literal, Mapping, TypeAlias

SCHEMA_VERSION = 1
RecordKind: TypeAlias = Literal["snapshot", "entity", "evidence", "relation", "capability"]
SupportStatus: TypeAlias = Literal["Tested", "Unsupported", "Untested", "Unknown"]
EvidenceKind: TypeAlias = Literal[
    "textual_occurrence", "documented_declaration", "resolved_reference",
    "artifact_field", "test_result", "curated_metadata", "generated_inventory",
]
SUPPORT_STATUSES = frozenset({"Tested", "Unsupported", "Untested", "Unknown"})
EVIDENCE_KINDS = frozenset({
    "textual_occurrence", "documented_declaration", "resolved_reference",
    "artifact_field", "test_result", "curated_metadata", "generated_inventory",
})
RELATION_TYPES = frozenset({
    "requires", "declares", "calls", "mentions", "binds", "demonstrates", "tested_by",
})
CONFIDENCE_CATEGORIES = frozenset({"direct", "derived", "inferred"})


class ContractError(ValueError):
    """Raised when a record is malformed or uses an incompatible schema."""


def _nonempty_string(value: Any, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{label} must be a non-empty string")


def _optional_string(value: Any, label: str) -> None:
    if value is not None and not isinstance(value, str):
        raise ContractError(f"{label} must be a string or None")


def _string_sequence(value: Any, label: str) -> None:
    if not isinstance(value, tuple) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ContractError(f"{label} must be a tuple of non-empty strings")


def _string_mapping(value: Any, label: str, *, optional: bool = False) -> None:
    if optional and value is None:
        return
    if not isinstance(value, Mapping) or any(
        not isinstance(key, str) or not key or not isinstance(item, str) or not item
        for key, item in value.items()
    ):
        raise ContractError(f"{label} must map non-empty strings to non-empty strings")


def _safe_relative_path(value: Any, label: str) -> None:
    _nonempty_string(value, label)
    if "\\" in value or "\x00" in value:
        raise ContractError(f"{label} must be a safe POSIX repository-relative path")
    path = PurePosixPath(value)
    if path.is_absolute() or PureWindowsPath(value).drive or any(
        part in {"", ".", ".."} for part in value.split("/")
    ):
        raise ContractError(f"{label} must be a safe POSIX repository-relative path")


def _freeze_mapping(value: Mapping[str, str] | None, label: str) -> Mapping[str, str] | None:
    if value is None:
        return None
    _string_mapping(value, label)
    return MappingProxyType(dict(value))


@dataclass(frozen=True, slots=True)
class Snapshot:
    snapshot_id: str
    schema_version: int
    producers: Mapping[str, str]
    source_urls: tuple[str, ...] = ()
    licenses: tuple[str, ...] = ()
    extraction_tools: Mapping[str, str] | None = None
    enabled_features: tuple[str, ...] = ()
    completeness: Mapping[str, str] | None = None
    kind: Literal["snapshot"] = "snapshot"

    def __post_init__(self) -> None:
        object.__setattr__(self, "producers", _freeze_mapping(self.producers, "producers"))
        object.__setattr__(self, "extraction_tools", _freeze_mapping(self.extraction_tools, "extraction_tools"))
        object.__setattr__(self, "completeness", _freeze_mapping(self.completeness, "completeness"))


@dataclass(frozen=True, slots=True)
class TutorialDetails:
    """Exact catalog fields retained independently from display/search text."""

    tutorial_id: str
    status: str
    upstream_url: str | None = None
    port_path: str | None = None
    prerequisites: tuple[str, ...] = ()
    python_path: str | None = None
    original_links: tuple[str, ...] = ()
    authors: tuple[str, ...] = ()
    licenses: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Entity:
    snapshot_id: str
    collection: str
    entity_kind: str
    qualified_name: str
    canonical_key: str
    display_text: str
    entity_id: str
    signature: str | None = None
    evidence_ids: tuple[str, ...] = ()
    tutorial: TutorialDetails | None = None
    kind: Literal["entity"] = "entity"


@dataclass(frozen=True, slots=True)
class Evidence:
    producer: str
    revision: str
    source: str
    extraction_method: EvidenceKind
    confidence: str
    path: str | None = None
    artifact_key: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    json_pointer: str | None = None
    canonical_url: str | None = None
    evidence_id: str = ""
    snapshot_id: str = ""
    kind: Literal["evidence"] = "evidence"


@dataclass(frozen=True, slots=True)
class Relation:
    snapshot_id: str
    from_id: str
    relation_type: str
    to_id: str
    evidence_ids: tuple[str, ...]
    relation_id: str
    kind: Literal["relation"] = "relation"


@dataclass(frozen=True, slots=True)
class Capability:
    snapshot_id: str
    operation: str
    dim: int
    spacedim: int
    cell: str
    support: SupportStatus
    evidence_id: str | None = None
    capability_id: str = ""
    kind: Literal["capability"] = "capability"


@dataclass(frozen=True, slots=True)
class GeometryColumn:
    dim: int
    spacedim: int
    cell: str
    label: str


@dataclass(frozen=True, slots=True)
class IngestContext:
    """Trusted origin metadata supplied by a caller, never inferred from temp paths."""

    snapshot_id: str
    producer: str
    revision: str
    source_path: str
    geometry_columns: tuple[GeometryColumn, ...] = ()

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "geometry_columns", tuple(self.geometry_columns))
        except TypeError as exc:
            raise ContractError("geometry_columns must be a sequence of GeometryColumn records") from exc
        _validate_context(self)


Record: TypeAlias = Snapshot | Entity | Evidence | Relation | Capability
_RECORD_TYPES: dict[str, type[Record]] = {
    "snapshot": Snapshot,
    "entity": Entity,
    "evidence": Evidence,
    "relation": Relation,
    "capability": Capability,
}


def make_record_id(
    snapshot_id: str,
    kind: str,
    canonical_key: str,
    *,
    producer: str | None = None,
    revision: str | None = None,
    source_locator: str | None = None,
) -> str:
    """Return a stable snapshot- and kind-scoped ID; evidence includes provenance."""
    _nonempty_string(snapshot_id, "snapshot_id")
    _nonempty_string(kind, "kind")
    if kind not in _RECORD_TYPES:
        raise ContractError(f"unsupported record kind: {kind!r}")
    _nonempty_string(canonical_key, "canonical_key")
    if kind == "evidence":
        for label, value in (("producer", producer), ("revision", revision), ("source_locator", source_locator)):
            _nonempty_string(value, label)
        _safe_relative_path(source_locator.split("#", 1)[0], "source_locator")
    payload = [snapshot_id, kind, canonical_key]
    if kind == "evidence":
        payload.extend([producer, revision, source_locator])
    digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return f"{kind}:{digest}"


def _validate(record: Any) -> None:
    if type(record) not in set(_RECORD_TYPES.values()):
        raise ContractError("expected a supported contract record")
    _nonempty_string(record.kind, "kind")
    if record.kind != type(record).__name__.lower():
        raise ContractError("record kind does not match record type")
    if isinstance(record, Snapshot):
        _nonempty_string(record.snapshot_id, "snapshot_id")
        if type(record.schema_version) is not int or record.schema_version != SCHEMA_VERSION:
            raise ContractError(f"unsupported schema version: {record.schema_version!r}")
        _string_mapping(record.producers, "producers")
        _string_mapping(record.extraction_tools, "extraction_tools", optional=True)
        _string_mapping(record.completeness, "completeness", optional=True)
        for name in ("source_urls", "licenses", "enabled_features"):
            _string_sequence(getattr(record, name), name)
    elif isinstance(record, Entity):
        for name in ("snapshot_id", "collection", "entity_kind", "qualified_name", "canonical_key", "display_text", "entity_id"):
            _nonempty_string(getattr(record, name), name)
        _optional_string(record.signature, "signature")
        _string_sequence(record.evidence_ids, "evidence_ids")
        if record.tutorial is not None:
            if not isinstance(record.tutorial, TutorialDetails):
                raise ContractError("tutorial must be TutorialDetails or None")
            _nonempty_string(record.tutorial.tutorial_id, "tutorial_id")
            _nonempty_string(record.tutorial.status, "tutorial status")
            _optional_string(record.tutorial.upstream_url, "upstream_url")
            if record.tutorial.port_path is not None:
                _safe_relative_path(record.tutorial.port_path, "port_path")
            if record.tutorial.python_path is not None:
                _safe_relative_path(record.tutorial.python_path, "python_path")
            _string_sequence(record.tutorial.prerequisites, "prerequisites")
            for name in ("original_links", "authors", "licenses"):
                _string_sequence(getattr(record.tutorial, name), name)
    elif isinstance(record, Evidence):
        for name in ("snapshot_id", "producer", "revision", "source", "evidence_id"):
            _nonempty_string(getattr(record, name), name)
        if not isinstance(record.extraction_method, str) or record.extraction_method not in EVIDENCE_KINDS:
            raise ContractError(f"unknown evidence extraction method: {record.extraction_method!r}")
        if not isinstance(record.confidence, str) or record.confidence not in CONFIDENCE_CATEGORIES:
            raise ContractError(f"unknown evidence confidence category: {record.confidence!r}")
        if (record.path is None) == (record.artifact_key is None):
            raise ContractError("evidence must specify exactly one of path or artifact_key")
        if record.path is not None:
            _safe_relative_path(record.path, "evidence path")
        if record.artifact_key is not None:
            _nonempty_string(record.artifact_key, "artifact_key")
        for name in ("json_pointer", "canonical_url"):
            _optional_string(getattr(record, name), name)
        for name in ("start_line", "end_line"):
            value = getattr(record, name)
            if value is not None and (type(value) is not int or value < 1):
                raise ContractError(f"evidence {name} must be a positive integer")
        if record.start_line is not None and record.end_line is not None and record.end_line < record.start_line:
            raise ContractError("evidence end_line must be >= start_line")
    elif isinstance(record, Relation):
        for name in ("snapshot_id", "from_id", "to_id", "relation_id"):
            _nonempty_string(getattr(record, name), name)
        if not isinstance(record.relation_type, str) or record.relation_type not in RELATION_TYPES:
            raise ContractError(f"unknown relation type: {record.relation_type!r}")
        _string_sequence(record.evidence_ids, "evidence_ids")
    elif isinstance(record, Capability):
        for name in ("snapshot_id", "operation", "cell", "capability_id"):
            _nonempty_string(getattr(record, name), name)
        if not isinstance(record.support, str) or record.support not in SUPPORT_STATUSES:
            raise ContractError(f"unknown capability status: {record.support!r}")
        if type(record.dim) is not int or type(record.spacedim) is not int or not 1 <= record.dim <= record.spacedim:
            raise ContractError("capability requires integer dimensions with 1 <= dim <= spacedim")
        _optional_string(record.evidence_id, "evidence_id")
        if record.evidence_id is not None:
            _nonempty_string(record.evidence_id, "evidence_id")


def _to_json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _to_json_value(item) for key, item in value.items()}
    if hasattr(value, "__dataclass_fields__"):
        return {field.name: _to_json_value(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, tuple):
        return [_to_json_value(item) for item in value]
    return value


def record_to_dict(record: Record) -> dict[str, Any]:
    """Validate and serialize a supported record as JSON-compatible values."""
    _validate(record)
    result = _to_json_value(record)
    result["schema_version"] = SCHEMA_VERSION
    return result


def _tuple_field(values: dict[str, Any], key: str) -> None:
    if key not in values:
        return
    value = values[key]
    if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)):
        raise ContractError(f"{key} must be a JSON array of strings")
    values[key] = tuple(value)


def record_from_dict(payload: dict[str, Any]) -> Record:
    """Validate and deserialize a record; incompatible schemas fail closed."""
    if not isinstance(payload, dict):
        raise ContractError("record payload must be an object")
    version = payload.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ContractError(f"unsupported schema version: {version!r}")
    kind = payload.get("kind")
    record_type = _RECORD_TYPES.get(kind) if isinstance(kind, str) else None
    if record_type is None:
        raise ContractError(f"unsupported record kind: {kind!r}")
    allowed = {field.name for field in fields(record_type)}
    values = dict(payload)
    if record_type is not Snapshot:
        values.pop("schema_version", None)
    unknown = set(values) - allowed
    if unknown:
        raise ContractError(f"unknown fields for {kind}: {', '.join(sorted(unknown))}")
    for key in ("source_urls", "licenses", "enabled_features", "evidence_ids"):
        _tuple_field(values, key)
    if kind == "entity" and values.get("tutorial") is not None:
        tutorial = values["tutorial"]
        if not isinstance(tutorial, dict):
            raise ContractError("tutorial must be an object")
        tutorial_values = dict(tutorial)
        for key in ("prerequisites", "original_links", "authors", "licenses"):
            _tuple_field(tutorial_values, key)
        try:
            values["tutorial"] = TutorialDetails(**tutorial_values)
        except (TypeError, ValueError) as exc:
            raise ContractError(f"invalid tutorial details: {exc}") from exc
    try:
        record = record_type(**values)
    except ContractError:
        raise
    except (TypeError, ValueError, AttributeError) as exc:
        raise ContractError(f"invalid {kind} record: {exc}") from exc
    _validate(record)
    return record


def _validate_context(context: IngestContext) -> None:
    if not isinstance(context, IngestContext):
        raise ContractError("context must be an IngestContext")
    for name in ("snapshot_id", "producer", "revision"):
        _nonempty_string(getattr(context, name), name)
    _safe_relative_path(context.source_path, "source_path")
    if not isinstance(context.geometry_columns, tuple) or any(
        not isinstance(column, GeometryColumn) for column in context.geometry_columns
    ):
        raise ContractError("geometry_columns must be a tuple of GeometryColumn records")
    for column in context.geometry_columns:
        if type(column.dim) is not int or type(column.spacedim) is not int or not 1 <= column.dim <= column.spacedim:
            raise ContractError("geometry column requires integer dimensions with 1 <= dim <= spacedim")
        _nonempty_string(column.cell, "geometry cell")
        _nonempty_string(column.label, "geometry label")
