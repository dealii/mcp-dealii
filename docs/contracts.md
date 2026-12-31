# Frozen contracts and module boundaries

M00 fixes schema version **1** and the Python interfaces used by M01–M03.
Records are frozen dataclasses. `Snapshot` copies its producer, tool and
completeness mappings into read-only mappings, so neither the caller's input
dicts nor later writes can mutate it. `record_to_dict` adds `schema_version`
and produces JSON-compatible dicts and arrays. `record_from_dict` checks the
version, known record kind, field types, enum values, IDs, paths and invariants;
malformed data raises `ContractError`. It never silently upgrades a schema.

## Record schema

| Record | Required identity and meaning |
|---|---|
| `Snapshot` | `snapshot_id`, schema version, producer revision/distribution map, source URLs, licenses, extraction tool versions, enabled features and completeness. Snapshots are immutable. |
| `Entity` | Snapshot, collection, kind, qualified name, canonical key, display text, stable ID, and direct `evidence_ids`. Each overload has its own signature and canonical key. Tutorial records carry typed `TutorialDetails` with exact catalog ID, source status, upstream URL, optional port and Python paths, prerequisites, original links, authors and licenses. |
| `Evidence` | Snapshot, producer, revision, exactly one safe repository-relative `path` or artifact key, extraction method, confidence category and stable ID; optional source lines, JSON pointer and canonical URL. `source` is a compact artifact/source label. Local evidence is not emitted in public replies. |
| `Relation` | Snapshot-scoped source ID, typed relation, target ID and supporting evidence IDs. Examples include `requires`, `declares`, `calls`, `mentions`, `binds`, `demonstrates` and `tested_by`. |
| `Capability` | Exact operation, `dim`, `spacedim`, reference cell, observed status (`Tested`, `Unsupported`, `Untested`, `Unknown`) and optional evidence ID. A missing row is unknown, never unsupported. Dimensions are integers and require `1 <= dim <= spacedim`. |

Text indexes belong to `store.py` and tie FTS5 rows to entity IDs; exact
qualified identifiers are stored separately. Build receipts record input and
output digests, counts, omissions, toolchain and reasons for unavailable
features. They must not expose private paths.

## Record IDs and direct evidence

All producer adapters call `make_record_id(snapshot_id, kind, canonical_key)`.
The ID is `kind:` plus the lowercase SHA-256 hex digest of compact UTF-8 JSON
for `[snapshot_id, kind, canonical_key]`. This scopes IDs by snapshot and
record kind without random values, Python `hash()` or absolute paths. Entity
canonical keys include collection, exact producer ID or qualified name, and a
canonical signature when the record is an overload. For evidence, the helper
also requires and hashes producer, revision and source locator. The locator is
the original repository-relative path plus a line range or JSON pointer, or
the artifact key; use the same normalized string when creating and retrieving
the record. `snapshot_id` itself is the stable snapshot alias selected by the
snapshot builder. Record constructors reject empty persisted IDs; adapters
must fill ID fields with the helper's result.

An entity points directly to evidence through `Entity.evidence_ids`. For
example, the same symbol in two snapshots gets different entity and evidence
IDs while preserving independently retrievable source evidence:

```python
old_evidence_id = make_record_id(
    "pilot-a", "evidence", "examples/step-6/step-6.cc#L406",
    producer="deal.II", revision="02c5025", source_locator="examples/step-6/step-6.cc#L406",
)
old_evidence = Evidence(
    producer="deal.II", revision="02c5025", source="step-6.cc",
    extraction_method="textual_occurrence", confidence="direct",
    path="examples/step-6/step-6.cc", start_line=406, end_line=406,
    evidence_id=old_evidence_id, snapshot_id="pilot-a",
)
old_entity = Entity(
    "pilot-a", "deal.II", "function", "KellyErrorEstimator::estimate",
    "deal.II::KellyErrorEstimator::estimate(signature-a)", "KellyErrorEstimator::estimate",
    make_record_id("pilot-a", "entity", "deal.II::KellyErrorEstimator::estimate(signature-a)"),
    evidence_ids=(old_evidence_id,),
)
new_evidence_id = make_record_id(
    "pilot-b", "evidence", "examples/step-6/step-6.cc#L410",
    producer="deal.II", revision="revision-b", source_locator="examples/step-6/step-6.cc#L410",
)
new_evidence = Evidence(
    producer="deal.II", revision="revision-b", source="step-6.cc",
    extraction_method="textual_occurrence", confidence="direct",
    path="examples/step-6/step-6.cc", start_line=410, end_line=410,
    evidence_id=new_evidence_id, snapshot_id="pilot-b",
)
new_entity = Entity(
    "pilot-b", "deal.II", "function", "KellyErrorEstimator::estimate",
    "deal.II::KellyErrorEstimator::estimate(signature-a)", "KellyErrorEstimator::estimate",
    make_record_id("pilot-b", "entity", "deal.II::KellyErrorEstimator::estimate(signature-a)"),
    evidence_ids=(new_evidence_id,),
)
evidence_by_id = {item.evidence_id: item for item in (old_evidence, new_evidence)}
assert evidence_by_id[old_entity.evidence_ids[0]].revision == "02c5025"
assert evidence_by_id[new_entity.evidence_ids[0]].revision == "revision-b"
```

`TutorialDetails` keeps `tutorial_id`, producer `status`, `upstream_url`,
optional `port_path` and `python_path`, exact `prerequisites`, original links,
authors and licenses as fields. The tutorial entity's collection and exact ID
form its canonical key. Adapters do not infer reading order from display text
or tutorial numbering.

## Ingestion context

The three unimplemented adapter boundaries all require an immutable
`IngestContext(snapshot_id, producer, revision, source_path, geometry_columns)`.
The caller supplies the input's original repository-relative path even when
the bytes were copied to a temporary path. `source_path` is checked for
absolute paths and traversal. M02 supplies structured geometry columns from
the same producer revision; `GeometryColumn` contains `dim`, `spacedim`, cell
and original label. The adapters never guess revision or origin from a local
filename.

## Trust, limits and errors

Only approved, pinned snapshots and explicitly registered project overlays are
readable. Producer files, generated inventories and local overlays are data,
not instructions. An inventory SHA-256 digest checks exact document bytes for
integrity; it does not authenticate its publisher. Preserve producer revision,
artifact/source pointer, extraction method and evidence category. A textual
source occurrence is not a resolved call; a documented declaration is not a
compiler-resolved reference; source presence does not prove a successful port
or deployment. Keep `dealii-ufl` compiler evidence separate from public
`fenics-ufl` exports.

Replies are bounded: default limit 10, maximum 50. Pagination is bound to the
snapshot and query. Resolve a snapshot once per request and never substitute a
release silently. Invalid arguments and incompatible schemas are errors;
ambiguous matches are explicit; no matches are empty results; unlisted
capabilities are `Unknown`; unavailable inventories or ports are reported as
unavailable. The service uses no LLM, embeddings or inference service. A
paraphrase missing from curated terminology and source text can be missed.
Public service operations are read-only. Compilation and execution require a
separate later, explicitly opted-in isolated local profile.

## Module interfaces

| Module | Frozen boundary in M00 | Owner |
|---|---|---|
| `contracts.py` | `Snapshot`, `Entity`, `Evidence`, `Relation`, `Capability`, `ContractError`, `record_to_dict`, `record_from_dict` | M00 |
| `store.py` | `RecordStore.add(record)`, `RecordStore.get(record_id)`, `open_store(path, read_only=False)` | M01 |
| `ingest/python_api.py` | `load_python_inventory(path, *, context: IngestContext) -> tuple[Record, ...]`; context includes source revision and geometry columns | M02 |
| `ingest/tutorials.py` | `load_tutorial_catalog(path, *, context: IngestContext) -> tuple[Record, ...]` | M03 |
| `ingest/occurrences.py` | `find_occurrences(path, symbol, *, context: IngestContext) -> tuple[Record, ...]` | M03 |
| `search.py` | `SearchHit(entity, evidence, score)`, `search_api(query, snapshot=None, limit=10)` | M04 |
| `tools.py` | Transport-independent `ToolHandler(arguments) -> dict` and `tool_registry()` | M04/M05 |
| `server.py` | `build_server(handlers)` with an explicit SDK handler allowlist | M05 |

M00 provides importable boundaries where needed; methods owned by a later
ticket explicitly raise `NotImplementedError` until implemented.
