"""Contracts and bootstrap utilities for mcp-dealii."""

from .contracts import (
    Capability,
    ContractError,
    Entity,
    Evidence,
    GeometryColumn,
    IngestContext,
    Relation,
    Snapshot,
    TutorialDetails,
    SCHEMA_VERSION,
    make_record_id,
    record_from_dict,
    record_to_dict,
)

__all__ = [
    "Capability",
    "ContractError",
    "Entity",
    "Evidence",
    "GeometryColumn",
    "IngestContext",
    "Relation",
    "Snapshot",
    "TutorialDetails",
    "SCHEMA_VERSION",
    "make_record_id",
    "record_from_dict",
    "record_to_dict",
]
