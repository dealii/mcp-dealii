from __future__ import annotations

import json
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from mcp_dealii.build import DEAL_REV, PY_REV
from mcp_dealii.contracts import IngestContext, record_from_dict
from mcp_dealii.ingest.occurrences import find_occurrences
from mcp_dealii.search import search_api
from mcp_dealii.store import open_store, rebuild_store


INPUTS = os.environ.get("MCP_DEALII_INPUTS")
DEALII_REPO = os.environ.get("MCP_DEALII_DEALII_REPO")
pytestmark = pytest.mark.skipif(not INPUTS, reason="MCP_DEALII_INPUTS is not set")


def _cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    process_env = os.environ.copy()
    if env:
        process_env.update(env)
    return subprocess.run(
        [sys.executable, "-m", "mcp_dealii.cli", *args],
        capture_output=True,
        text=True,
        env=process_env,
        check=False,
    )


def _build(index: Path, inputs: str = INPUTS) -> dict[str, object]:
    result = _cli(
        "build", "--profile", "pilot", "--input", inputs,
        "--snapshot", "pilot-980", "--output", str(index),
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_pinned_build_counts_provenance_ranking_and_read_only_reuse(tmp_path):
    index = tmp_path / "pilot.sqlite"
    result = _build(index)
    assert _build(index) == result
    assert result == {
        "capabilities": 1645,
        "entities": 546,
        "evidence": 2189,
        "index": str(index),
        "input_files": 7,
        "profile": "pilot_partial",
        "records": 4562,
        "relations": 181,
        "snapshot": "pilot-980",
    }
    with open_store(index, read_only=True) as store:
        store.validate()
        assert store.get("pilot-980") is not None
        assert store._connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert store._connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert store._connection.execute("SELECT count(*) FROM entity_text").fetchone()[0] == 546
        assert store._connection.execute("SELECT count(*) FROM relations WHERE relation_type='requires'").fetchone()[0] == 179

    inspected = _cli("inspect", "--index", str(index))
    assert inspected.returncode == 0, inspected.stderr
    assert json.loads(inspected.stdout)["searchable_entities"] == 546

    exact = _cli("search", "--index", str(index), "--query", "KellyErrorEstimator.estimate", "--json")
    assert exact.returncode == 0, exact.stderr
    exact_payload = json.loads(exact.stdout)
    assert exact_payload["results"][0]["entity"]["signature"] == (
        "dealii.KellyErrorEstimator.estimate(u, *, mapping=None, quadrature=None)"
    )
    assert "name" in exact_payload["results"][0]["matched_by"]
    evidence = [item for hit in exact_payload["results"] for item in hit["evidence"]]
    assert any(item["path"] == "examples/step-6/step-6.cc" and item["start_line"] == 406 and item["end_line"] == 410 for item in evidence)
    assert any(item["path"] == "examples/step6/step6.py" and item["start_line"] == 464 and item["end_line"] == 464 for item in evidence)
    assert any(item["revision"] == DEAL_REV for item in evidence)
    assert any(item["revision"] == PY_REV for item in evidence)
    assert any(hit["entity"]["entity_kind"] == "symbol" and hit["evidence"] for hit in exact_payload["results"])
    templated = search_api("KellyErrorEstimator<dim>::estimate", index=index, limit=20)
    assert any(
        item.path == "examples/step-6/step-6.cc" and item.start_line == 406
        for hit in templated for item in hit.evidence
    )

    phrase_hits = search_api("adaptive refinement", index=index)
    assert phrase_hits[0].entity.qualified_name == "step-6"
    assert "synonym" in phrase_hits[0].matched_by
    assert any(any(source.startswith("relation:") for source in hit.matched_by) for hit in phrase_hits)
    assert any(hit.entity.qualified_name == "dealii.AffineConstraints" for hit in search_api("hanging nodes", index=index))
    assert search_api("not-an-api-entity-9999", index=index) == ()
    ambiguous = search_api("estimate", limit=10, index=index)
    assert len(ambiguous) > 1
    assert ambiguous == search_api("estimate", limit=10, index=index)
    direct_id = exact_payload["results"][0]["entity"]["entity_id"]
    assert search_api(direct_id, index=index)[0].entity.entity_id == direct_id
    assert search_api('" OR (NEAR(Kelly)) --', index=index) == ()


@pytest.mark.parametrize("damage", ["altered", "missing", "inconsistent"])
def test_invalid_input_fails_without_replacing_active_index(tmp_path, damage):
    source = Path(INPUTS)
    damaged = tmp_path / "pilot-inputs-copy"
    shutil.copytree(source, damaged)
    index = tmp_path / "active.sqlite"
    initial = _build(index)
    if damage == "altered":
        (damaged / "step6.py").write_bytes((damaged / "step6.py").read_bytes() + b"\n# altered after receipt\n")
    elif damage == "missing":
        (damaged / "step6.py").unlink()
    else:
        dimension_path = damaged / "dimension_capabilities.json"
        dimensions = json.loads(dimension_path.read_text(encoding="utf-8"))
        dimensions["columns"][3]["label"] = "(2, 2) triangle"
        dimension_path.write_text(json.dumps(dimensions), encoding="utf-8")
        lines = (damaged / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        digest = hashlib.sha256(dimension_path.read_bytes()).hexdigest()
        (damaged / "SHA256SUMS").write_text(
            "\n".join(f"{digest}  dimension_capabilities.json" if line.endswith("dimension_capabilities.json") else line for line in lines) + "\n",
            encoding="utf-8",
        )
    failure = _cli(
        "build", "--profile", "pilot", "--input", str(damaged),
        "--snapshot", "pilot-980", "--output", str(index),
    )
    assert failure.returncode != 0
    assert any(reason in failure.stderr for reason in (
        "checksum mismatch", "missing or unsafe input file", "do not match", "runtime capability columns"
    ))
    after = _cli("inspect", "--index", str(index))
    assert after.returncode == 0, after.stderr
    assert json.loads(after.stdout)["counts"]["entity"] == initial["entities"]


def test_optional_step8_occurrence_coexists_without_changing_pilot_profile(tmp_path):
    if not DEALII_REPO:
        pytest.skip("MCP_DEALII_DEALII_REPO is not set")
    index = tmp_path / "pilot.sqlite"
    _build(index)
    source = subprocess.run(
        ["git", "-C", DEALII_REPO, "show", f"{DEAL_REV}:examples/step-8/step-8.cc"],
        capture_output=True,
        check=True,
    ).stdout
    step8 = tmp_path / "step-8.cc"
    step8.write_bytes(source)
    context = IngestContext("pilot-980", "deal.II", DEAL_REV, "examples/step-8/step-8.cc")
    step8_records = find_occurrences(step8, "KellyErrorEstimator::estimate", context=context)
    with sqlite3.connect(index) as connection:
        records = [record_from_dict(json.loads(row[0])) for row in connection.execute("SELECT payload FROM records")]
    extended = tmp_path / "step8-regression.sqlite"
    rebuild_store(extended, [*records, *step8_records])
    with open_store(extended, read_only=True) as store:
        store.validate()
        assert store._connection.execute("SELECT count(*) FROM records").fetchone()[0] == 4565
    hits = search_api("KellyErrorEstimator::estimate", index=extended, limit=20)
    evidence = [item for hit in hits for item in hit.evidence]
    assert any(item.path == "examples/step-6/step-6.cc" and item.start_line == 406 and item.end_line == 410 for item in evidence)
    assert any(item.path == "examples/step-8/step-8.cc" and item.start_line == 470 for item in evidence)
