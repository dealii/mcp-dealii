import json
import sqlite3
from pathlib import Path

import pytest

from mcp_dealii.contracts import (
    Capability,
    ContractError,
    Entity,
    Evidence,
    Relation,
    Snapshot,
    record_from_dict,
    record_to_dict,
)


@pytest.mark.parametrize(
    "record",
    [
        Snapshot("pilot-980", 1, {"deal.II": "02c5025"}),
        Entity("pilot-980", "py-dealii", "method", "dealii.Foo.f", "Foo.f(u)", "Foo.f(u)", "e-1", "f(u)"),
        Evidence("py-dealii", "abc123", "runtime.json", "artifact_field", "direct", artifact_key="exports.Foo.f", evidence_id="ev-1", snapshot_id="pilot-980"),
        Relation("pilot-980", "step-6", "requires", "step-5", ("ev-1",), "rel-1"),
        Capability("pilot-980", "dealii.Foo.f", 2, 3, "quadrilateral", "Unsupported", "ev-1", "cap-1"),
    ],
)
def test_contract_json_round_trip(record):
    encoded = json.dumps(record_to_dict(record), sort_keys=True)
    assert record_from_dict(json.loads(encoded)) == record


def test_incompatible_schema_is_rejected():
    payload = record_to_dict(Snapshot("pilot-980", 1, {}))
    payload["schema_version"] = 2
    with pytest.raises(ContractError, match="unsupported schema version"):
        record_from_dict(payload)


def test_fts5_create_and_query_probe():
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE VIRTUAL TABLE probe USING fts5(qualified_name, text)")
        connection.execute("INSERT INTO probe VALUES (?, ?)", ("dealii.Foo.f", "Kelly estimator"))
        rows = connection.execute(
            "SELECT qualified_name FROM probe WHERE probe MATCH ?", ('"Kelly"',)
        ).fetchall()
    assert rows == [("dealii.Foo.f",)]


def test_synthetic_fixture_covers_required_cases():
    fixture_path = Path(__file__).parents[1] / "fixtures" / "m00-synthetic.json"
    fixture = json.loads(fixture_path.read_text())
    records = fixture["records"]
    assert fixture["redistributable"] is True
    assert sum(item["type"] == "symbol" for item in records) == 2
    assert sum(item["type"] == "overload" for item in records) == 2
    assert {item["to"] for item in records if item.get("relation") == "requires"} == {"step-5"}
    assert any(item.get("status") == "missing" for item in records)
    assert any(item.get("availability") == "unavailable" for item in records)
    assert any(item["type"] == "project" for item in records)


def test_invalid_capability_dimensions_are_rejected():
    with pytest.raises(ContractError, match="1 <= dim <= spacedim"):
        record_to_dict(Capability("pilot-980", "op", 3, 2, "triangle", "Unknown", capability_id="cap-1"))


def test_capability_dimension_type_error_is_normalized():
    with pytest.raises(ContractError, match="integer dimensions"):
        record_to_dict(Capability("pilot-980", "op", "2", 2, "triangle", "Unknown", capability_id="cap-1"))
