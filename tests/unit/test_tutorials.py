import json
import os
from pathlib import Path
import subprocess

import pytest

from mcp_dealii.contracts import ContractError, Entity, Evidence, IngestContext, Relation
from mcp_dealii.ingest.occurrences import find_occurrences
from mcp_dealii.ingest.tutorials import load_tutorial_catalog


def context(path="tutorials.json", producer="py-dealii", revision="py-pin"):
    return IngestContext("pilot-980", producer, revision, path)


def write_catalog(path, entries):
    path.write_text(json.dumps({"schema_version": 1, "entries": entries}), encoding="utf-8")
    return path


def entry(collection, identifier, *, prerequisites=(), **extra):
    return {
        "collection": collection,
        "id": identifier,
        "title": identifier,
        "description": f"Tooltip for {identifier}",
        "status": "published",
        "prerequisites": list(prerequisites),
        "upstream": {
            "documentation": f"https://docs.example/{identifier}",
            "source": f"https://source.example/{identifier}",
            "program": f"https://source.example/{identifier}/main.cc",
            "license": "https://source.example/LICENSE",
            "authors": ["Ada Lovelace"],
            "licenses": ["LGPL-2.1-or-later"],
        },
        **extra,
    }


def test_import_preserves_exact_gallery_id_links_and_prerequisite(tmp_path):
    catalog = write_catalog(tmp_path / "catalog.json", [
        entry("tutorial", "step-5"),
        entry("tutorial", "step-6", prerequisites=("step-5",), page=None, python="examples/step6/step6.py"),
        entry("gallery", "MCMC-Laplace", prerequisites=("step-6",), python=None),
        entry("gallery", "upstream-only-entry", page=None, python=None),
    ])
    records = load_tutorial_catalog(catalog, context=context())
    entities = [record for record in records if isinstance(record, Entity)]
    evidence = [record for record in records if isinstance(record, Evidence)]
    relations = [record for record in records if isinstance(record, Relation)]
    by_key = {(record.collection, record.tutorial.tutorial_id): record for record in entities if record.tutorial}

    step6 = by_key[("tutorial", "step-6")]
    assert step6.tutorial.prerequisites == ("step-5",)
    assert step6.tutorial.python_path == "examples/step6/step6.py"
    assert step6.tutorial.upstream_url == "https://docs.example/step-6"
    assert "https://source.example/step-6/main.cc" in step6.tutorial.original_links
    assert step6.tutorial.authors == ("Ada Lovelace",)
    assert step6.tutorial.licenses == ("LGPL-2.1-or-later",)
    assert by_key[("gallery", "MCMC-Laplace")].qualified_name == "MCMC-Laplace"
    assert by_key[("gallery", "upstream-only-entry")].tutorial.python_path is None
    assert sum(record.collection == "gallery" for record in entities) == 2
    assert all(record.evidence_ids for record in entities if record.tutorial)
    assert all(record.extraction_method == "curated_metadata" for record in evidence)
    assert all("content omitted" in record.source for record in evidence if "Gallery" in record.source)
    assert any(record.relation_type == "requires" and record.to_id == by_key[("tutorial", "step-5")].entity_id for record in relations)


@pytest.mark.parametrize("entries, message", [
    ([entry("tutorial", "x"), entry("tutorial", "x")], "duplicate"),
    ([entry("tutorial", "x", prerequisites=("absent",))], "missing"),
    ([entry("tutorial", "x", prerequisites=("y",)), entry("tutorial", "y", prerequisites=("x",))], "cycle"),
])
def test_catalog_rejects_duplicate_missing_and_cyclic_prerequisites(tmp_path, entries, message):
    with pytest.raises(ContractError, match=message):
        load_tutorial_catalog(write_catalog(tmp_path / "bad.json", entries), context=context())


def test_occurrence_is_line_numbered_textual_mention(tmp_path):
    source = tmp_path / "step-6.cc"
    source.write_text("before\nKellyErrorEstimator<dim>::estimate(\n  a,\n  b);\nafter\n", encoding="utf-8")
    records = find_occurrences(source, "KellyErrorEstimator::estimate", context=context("examples/step-6/step-6.cc", "deal.II", "deal-pin"))
    entities = [record for record in records if isinstance(record, Entity)]
    evidence = [record for record in records if isinstance(record, Evidence)]
    relations = [record for record in records if isinstance(record, Relation)]
    occurrence = next(record for record in entities if record.entity_kind == "source_occurrence")
    assert len(evidence) == 1
    assert evidence[0].extraction_method == "textual_occurrence"
    assert evidence[0].path == "examples/step-6/step-6.cc"
    assert (evidence[0].start_line, evidence[0].end_line) == (2, 4)
    assert relations[0].relation_type == "mentions"
    assert relations[0].from_id == occurrence.entity_id


def _records_by_id(records):
    result = {}
    for record in records:
        previous = result.setdefault(record.entity_id if isinstance(record, Entity) else
                                     record.evidence_id if isinstance(record, Evidence) else
                                     record.relation_id, record)
        assert previous == record, "repeated IDs must have identical payloads"
    return result


def test_symbol_target_is_invariant_across_files_and_namespaced_by_producer(tmp_path):
    first = tmp_path / "step-6.cc"
    second = tmp_path / "step-8.cc"
    first.write_text("KellyErrorEstimator<dim>::estimate(a);\n", encoding="utf-8")
    second.write_text("KellyErrorEstimator<dim>::estimate(b);\n", encoding="utf-8")
    first_records = find_occurrences(first, "KellyErrorEstimator::estimate", context=context("examples/step-6/step-6.cc", "deal.II", "deal-pin"))
    second_records = find_occurrences(second, "KellyErrorEstimator::estimate", context=context("examples/step-8/step-8.cc", "deal.II", "deal-pin"))

    combined = _records_by_id((*first_records, *second_records))
    targets = [record for record in combined.values() if isinstance(record, Entity) and record.entity_kind == "symbol"]
    occurrences = [record for record in combined.values() if isinstance(record, Entity) and record.entity_kind == "source_occurrence"]
    mentions = [record for record in combined.values() if isinstance(record, Relation) and record.relation_type == "mentions"]
    evidence = [record for record in combined.values() if isinstance(record, Evidence)]
    assert len(targets) == 1
    assert targets[0].evidence_ids == ()
    assert len(occurrences) == len(mentions) == len(evidence) == 2
    assert {record.path for record in evidence} == {"examples/step-6/step-6.cc", "examples/step-8/step-8.cc"}

    reversed_records = _records_by_id((*second_records, *first_records))
    assert combined == reversed_records
    another_producer = find_occurrences(first, "KellyErrorEstimator::estimate", context=context("examples/step-6/step-6.cc", "other-producer", "other-pin"))
    other_target = next(record for record in another_producer if isinstance(record, Entity) and record.entity_kind == "symbol")
    assert other_target.entity_id != targets[0].entity_id


def test_repeated_same_line_mentions_have_one_evidence_record(tmp_path):
    source = tmp_path / "repeated.py"
    source.write_text("f(x) + f(y)\n", encoding="utf-8")
    records = find_occurrences(source, "f", context=context("examples/repeated.py", "py-dealii", "py-pin"))
    occurrences = [record for record in records if isinstance(record, Entity) and record.entity_kind == "source_occurrence"]
    mentions = [record for record in records if isinstance(record, Relation) and record.relation_type == "mentions"]
    evidence = [record for record in records if isinstance(record, Evidence)]
    assert len(occurrences) == len(mentions) == 2
    assert len(evidence) == 1
    assert len({record.evidence_ids[0] for record in occurrences}) == 1
    assert len({record.evidence_ids[0] for record in mentions}) == 1


def test_identifier_boundaries_and_unattached_bare_symbol_span(tmp_path):
    source = tmp_path / "fixture.cc"
    source.write_text("SomeFooBar(1)\nFoo\ninterstitial\notherfunc()\n", encoding="utf-8")
    records = find_occurrences(source, "Foo", context=context("fixture.cc", "deal.II", "fixture-pin"))
    evidence = [record for record in records if isinstance(record, Evidence)]
    assert [(record.start_line, record.end_line) for record in evidence] == [(2, 2)]


def test_live_step6_and_step8_symbols_coexist(tmp_path):
    inputs = os.environ.get("MCP_DEALII_INPUTS")
    repository = os.environ.get("MCP_DEALII_DEALII_REPO")
    if not inputs or not repository:
        pytest.skip("set MCP_DEALII_INPUTS and MCP_DEALII_DEALII_REPO for pinned cross-file integration")
    inputs_path = Path(inputs)
    source = subprocess.check_output([
        "git", "-C", repository, "show",
        "02c5025ef5e042381dbd5772a73691520a4b1aea:examples/step-8/step-8.cc",
    ])
    step8 = tmp_path / "step-8-review.cc"
    step8.write_bytes(source)
    try:
        first = find_occurrences(
            inputs_path / "step-6.cc", "KellyErrorEstimator::estimate",
            context=context("examples/step-6/step-6.cc", "deal.II", "02c5025ef5e042381dbd5772a73691520a4b1aea"),
        )
        second = find_occurrences(
            step8, "KellyErrorEstimator::estimate",
            context=context("examples/step-8/step-8.cc", "deal.II", "02c5025ef5e042381dbd5772a73691520a4b1aea"),
        )
    finally:
        step8.unlink()
    combined = _records_by_id((*first, *second))
    evidence = [record for record in combined.values() if isinstance(record, Evidence)]
    assert {(record.path, record.start_line, record.end_line) for record in evidence} == {
        ("examples/step-6/step-6.cc", 406, 410),
        ("examples/step-8/step-8.cc", 470, 474),
    }


def test_live_pilot_catalog_counts_and_step6_occurrence():
    root = os.environ.get("MCP_DEALII_INPUTS")
    if not root:
        pytest.skip("set MCP_DEALII_INPUTS to run the pinned producer integration check")
    root = Path(root)
    records = load_tutorial_catalog(root / "tutorials.json", context=context())
    entities = [record for record in records if isinstance(record, Entity) and record.tutorial]
    assert sum(record.collection == "tutorial" for record in entities) == 91
    assert sum(record.collection == "gallery" for record in entities) == 32
    by_key = {(record.collection, record.tutorial.tutorial_id): record for record in entities}
    assert by_key[("tutorial", "step-6")].tutorial.prerequisites == ("step-5",)
    assert by_key[("gallery", "MCMC-Laplace")].tutorial.tutorial_id == "MCMC-Laplace"
    assert by_key[("tutorial", "step-8")].tutorial.python_path is None
    assert sum(record.collection == "tutorial" and bool(record.tutorial.python_path) for record in entities) == 7

    cpp_context = context("examples/step-6/step-6.cc", "deal.II", "02c5025ef5e042381dbd5772a73691520a4b1aea")
    python_context = context("examples/step6/step6.py", "py-dealii", "df6d25a7cff5ebf73a327d87c490e9e36fcf663f")
    cpp = find_occurrences(root / "step-6.cc", "KellyErrorEstimator::estimate", context=cpp_context)
    py = find_occurrences(root / "step6.py", "KellyErrorEstimator.estimate", context=python_context)
    cpp_evidence = next(record for record in cpp if isinstance(record, Evidence))
    py_evidence = next(record for record in py if isinstance(record, Evidence))
    assert (cpp_evidence.start_line, cpp_evidence.end_line) == (406, 410)
    assert (py_evidence.start_line, py_evidence.end_line) == (464, 464)
