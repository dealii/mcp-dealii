import json
from dataclasses import FrozenInstanceError
from inspect import Parameter, signature
from pathlib import Path
from unittest.mock import patch

import pytest

from mcp_dealii.contracts import (
    Capability,
    ContractError,
    Entity,
    Evidence,
    GeometryColumn,
    IngestContext,
    Relation,
    Snapshot,
    TutorialDetails,
    make_record_id,
    record_from_dict,
    record_to_dict,
)
from mcp_dealii import cli
from mcp_dealii.ingest.occurrences import find_occurrences
from mcp_dealii.ingest.python_api import load_python_inventory
from mcp_dealii.ingest.tutorials import load_tutorial_catalog


def test_unknown_capability_status_is_rejected_from_json_and_dataclass():
    record = Capability("pilot", "op", 2, 2, "triangle", "Typo", capability_id="cap-1")
    with pytest.raises(ContractError):
        record_to_dict(record)
    payload = {
        "kind": "capability", "schema_version": 1, "snapshot_id": "pilot",
        "operation": "op", "dim": 2, "spacedim": 2, "cell": "triangle",
        "support": "Typo", "capability_id": "cap-1",
    }
    with pytest.raises(ContractError):
        record_from_dict(payload)


def test_unknown_record_kind_and_extraction_method_are_rejected():
    with pytest.raises(ContractError, match="unsupported record kind"):
        record_from_dict({"kind": "mystery", "schema_version": 1})
    evidence = Evidence(
        "deal.II", "rev", "source", "made_up", "direct", path="source.cc",
        snapshot_id="pilot", evidence_id="ev-1",
    )
    with pytest.raises(ContractError, match="extraction method"):
        record_to_dict(evidence)
    with pytest.raises(ContractError, match="supported contract record"):
        record_to_dict(object())


@pytest.mark.parametrize("bad_path", ["/tmp/a", "../a", "a/../../b", "C:/a", "a\\b"])
def test_evidence_rejects_unsafe_repository_paths(bad_path):
    evidence = Evidence(
        "deal.II", "rev", "source", "textual_occurrence", "direct",
        path=bad_path, snapshot_id="pilot", evidence_id="ev-1",
    )
    with pytest.raises(ContractError):
        record_to_dict(evidence)


def test_relation_rejects_string_in_place_of_evidence_sequence():
    relation = Relation("pilot", "a", "requires", "b", "ev-1", "rel-1")
    with pytest.raises(ContractError):
        record_to_dict(relation)
    payload = {
        "kind": "relation", "schema_version": 1, "snapshot_id": "pilot",
        "from_id": "a", "relation_type": "requires", "to_id": "b",
        "evidence_ids": "ev-1", "relation_id": "rel-1",
    }
    with pytest.raises(ContractError):
        record_from_dict(payload)


@pytest.mark.parametrize(
    ("record_kind", "blank"),
    [(kind, blank) for kind in ("capability", "entity", "relation") for blank in ("", " ")],
)
def test_blank_optional_or_reference_evidence_ids_are_rejected(record_kind, blank):
    if record_kind == "capability":
        direct = Capability("pilot", "op", 2, 2, "triangle", "Unknown", evidence_id=blank, capability_id="cap-1")
        payload = record_to_dict(Capability("pilot", "op", 2, 2, "triangle", "Unknown", capability_id="cap-1"))
        payload["evidence_id"] = blank
    elif record_kind == "entity":
        direct = Entity("pilot", "c", "method", "Foo.f", "Foo.f()", "Foo.f()", "ent-1", evidence_ids=(blank,))
        payload = record_to_dict(Entity("pilot", "c", "method", "Foo.f", "Foo.f()", "Foo.f()", "ent-1"))
        payload["evidence_ids"] = [blank]
    else:
        direct = Relation("pilot", "a", "requires", "b", (blank,), "rel-1")
        payload = record_to_dict(Relation("pilot", "a", "requires", "b", (), "rel-1"))
        payload["evidence_ids"] = [blank]
    with pytest.raises(ContractError):
        record_to_dict(direct)
    with pytest.raises(ContractError):
        record_from_dict(payload)


def test_absent_and_nonblank_evidence_links_remain_valid():
    capability = Capability("pilot", "op", 2, 2, "triangle", "Unknown", evidence_id=None, capability_id="cap-1")
    entity = Entity("pilot", "c", "method", "Foo.f", "Foo.f()", "Foo.f()", "ent-1", evidence_ids=("ev-1",))
    relation = Relation("pilot", "a", "requires", "b", ("ev-1",), "rel-1")
    assert record_from_dict(record_to_dict(capability)) == capability
    assert record_from_dict(record_to_dict(entity)) == entity
    assert record_from_dict(record_to_dict(relation)) == relation


def test_record_ids_are_required_and_deterministic():
    with pytest.raises(ContractError):
        record_to_dict(Capability("pilot", "op", 2, 2, "triangle", "Unknown"))
    a = make_record_id("pilot-a", "entity", "dealii.Foo.f()")
    b = make_record_id("pilot-b", "entity", "dealii.Foo.f()")
    assert a and a != b
    assert a == make_record_id("pilot-a", "entity", "dealii.Foo.f()")
    with pytest.raises(ContractError, match="source_locator"):
        make_record_id(
            "pilot-a", "evidence", "/tmp/private.cc", producer="deal.II",
            revision="rev-a", source_locator="/tmp/private.cc",
        )


def test_snapshot_copies_and_freezes_metadata_mappings():
    producers = {"deal.II": "rev-a"}
    tools = {"exporter": "1.0"}
    completeness = {"api": "complete"}
    snapshot = Snapshot("pilot", 1, producers, extraction_tools=tools, completeness=completeness)
    producers["deal.II"] = "mutated"
    tools["exporter"] = "mutated"
    completeness["api"] = "missing"
    assert snapshot.producers["deal.II"] == "rev-a"
    assert snapshot.extraction_tools["exporter"] == "1.0"
    assert snapshot.completeness["api"] == "complete"
    with pytest.raises(TypeError):
        snapshot.producers["deal.II"] = "also-mutated"
    assert record_from_dict(json.loads(json.dumps(record_to_dict(snapshot)))) == snapshot


def test_entity_has_direct_evidence_link_and_structured_tutorial_fields():
    evidence_id = make_record_id(
        "pilot", "evidence", "examples/step6/step6.py#L464",
        producer="py-dealii", revision="rev-a", source_locator="examples/step6/step6.py#L464",
    )
    entity = Entity(
        "pilot", "tutorials", "tutorial", "step-6", "tutorials/step-6", "Step 6",
        make_record_id("pilot", "entity", "tutorials/step-6"),
        evidence_ids=(evidence_id,),
        tutorial=TutorialDetails(
            "step-6", "published", "https://example.test/step-6", "examples/step6/step6.py",
            ("step-5",), "examples/step6/step6.py", ("https://example.test/step-6",),
            ("deal.II authors",), ("LGPL-2.1-or-later",),
        ),
    )
    decoded = record_from_dict(json.loads(json.dumps(record_to_dict(entity))))
    assert decoded.evidence_ids == (evidence_id,)
    assert decoded.tutorial.tutorial_id == "step-6"
    assert decoded.tutorial.prerequisites == ("step-5",)
    assert decoded.tutorial.licenses == ("LGPL-2.1-or-later",)


def test_same_symbol_in_two_snapshots_has_distinct_retrievable_evidence():
    entities = []
    evidence_records = []
    for snapshot_id, revision, line in (("pilot-a", "rev-a", 406), ("pilot-b", "rev-b", 410)):
        locator = f"examples/step-6/step-6.cc#L{line}"
        evidence_id = make_record_id(
            snapshot_id, "evidence", locator,
            producer="deal.II", revision=revision, source_locator=locator,
        )
        entity_key = "deal.II::KellyErrorEstimator::estimate(signature-a)"
        entity = Entity(
            snapshot_id, "deal.II", "function", "KellyErrorEstimator::estimate",
            entity_key, "KellyErrorEstimator::estimate",
            make_record_id(snapshot_id, "entity", entity_key), evidence_ids=(evidence_id,),
        )
        evidence = Evidence(
            "deal.II", revision, "step-6.cc", "textual_occurrence", "direct",
            path="examples/step-6/step-6.cc", start_line=line, end_line=line,
            evidence_id=evidence_id, snapshot_id=snapshot_id,
        )
        entities.append(record_from_dict(json.loads(json.dumps(record_to_dict(entity)))))
        evidence_records.append(record_from_dict(json.loads(json.dumps(record_to_dict(evidence)))))
    evidence_by_id = {item.evidence_id: item for item in evidence_records}
    assert entities[0].entity_id != entities[1].entity_id
    assert entities[0].evidence_ids[0] != entities[1].evidence_ids[0]
    assert evidence_by_id[entities[0].evidence_ids[0]].revision == "rev-a"
    assert evidence_by_id[entities[1].evidence_ids[0]].revision == "rev-b"


def test_ingest_context_carries_origin_and_geometry_without_guessing():
    context = IngestContext(
        snapshot_id="pilot", producer="py-dealii", revision="rev-a",
        source_path="scripts/runtime.json",
        geometry_columns=(GeometryColumn(2, 2, "triangle", "(2,2) triangle"), GeometryColumn(2, 3, "quadrilateral", "(2,3) quadrilateral")),
    )
    assert context.source_path == "scripts/runtime.json"
    assert context.revision == "rev-a"
    assert context.geometry_columns[1].cell == "quadrilateral"
    with pytest.raises(FrozenInstanceError):
        context.revision = "other"


def test_ingest_stubs_require_explicit_context_and_accept_caller_provenance():
    context = IngestContext("pilot", "py-dealii", "rev-a", "examples/step6/step6.py")
    calls = (
        (load_python_inventory, (Path("/tmp/copied/runtime.json"),)),
        (load_tutorial_catalog, (Path("/tmp/copied/tutorials.json"),)),
        (find_occurrences, (Path("/tmp/copied/step6.py"), "KellyErrorEstimator")),
    )
    for adapter, positional in calls:
        adapter_signature = signature(adapter)
        context_parameter = adapter_signature.parameters["context"]
        assert context_parameter.kind is Parameter.KEYWORD_ONLY
        adapter_signature.bind(*positional, context=context)
        with pytest.raises(TypeError):
            adapter_signature.bind(*positional)
    assert context.source_path == "examples/step6/step6.py"


def test_ingest_context_rejects_unsafe_original_path():
    with pytest.raises(ContractError):
        IngestContext("pilot", "py-dealii", "rev-a", "../../elsewhere.py")
    with pytest.raises(ContractError, match="geometry_columns"):
        IngestContext("pilot", "py-dealii", "rev-a", "examples/step6/step6.py", None)


def test_doctor_missing_sdk_is_nonzero_and_probes_fts5_once(capsys):
    with patch.object(cli.importlib.metadata, "version", side_effect=cli.importlib.metadata.PackageNotFoundError), \
         patch.object(cli, "_fts5_available", return_value=True) as fts:
        assert cli.doctor() == 1
    assert "MCP SDK: missing" in capsys.readouterr().out
    fts.assert_called_once_with()


def test_doctor_missing_fts5_is_nonzero_and_probes_once(capsys):
    with patch.object(cli.importlib.metadata, "version", return_value="2.4.1"), \
         patch.object(cli, "_fts5_available", return_value=False) as fts:
        assert cli.doctor() == 1
    assert "SQLite FTS5: unavailable" in capsys.readouterr().out
    fts.assert_called_once_with()


def test_doctor_normal_operation(capsys):
    with patch.object(cli.importlib.metadata, "version", return_value="2.4.1"), \
         patch.object(cli, "_fts5_available", return_value=True) as fts:
        assert cli.doctor() == 0
    assert "MCP SDK: available (2.4.1)" in capsys.readouterr().out
    fts.assert_called_once_with()
