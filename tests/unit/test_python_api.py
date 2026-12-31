import hashlib
import json
import os
from pathlib import Path

import pytest

from mcp_dealii.contracts import Capability, ContractError, Entity, Evidence, GeometryColumn, IngestContext, record_to_dict
from mcp_dealii.ingest.python_api import load_python_inventory


REVISION = "df6d25a7cff5ebf73a327d87c490e9e36fcf663f"
COLUMNS = (
    GeometryColumn(1, 1, "interval", "(1, 1) interval"),
    GeometryColumn(1, 2, "interval", "(1, 2) interval"),
    GeometryColumn(1, 3, "interval", "(1, 3) interval"),
    GeometryColumn(2, 2, "quadrilateral", "(2, 2) quadrilateral"),
    GeometryColumn(2, 2, "triangle", "(2, 2) triangle"),
    GeometryColumn(2, 3, "quadrilateral", "(2, 3) quadrilateral"),
    GeometryColumn(3, 3, "hexahedron", "(3, 3) hexahedron"),
)


def _write_inventory(tmp_path, kind="runtime", *, document=None, digest=None):
    distribution = "py-dealii" if kind == "runtime" else "dealii-ufl"
    document = document or {
        "schema": 1,
        "kind": kind,
        "distribution": distribution,
        "version": "0.0.1.dev0",
        "revision": REVISION,
        "contexts": [],
        "modules": [
            {
                "name": "dealii",
                "doc": "module docs",
                "exports": [
                    {
                        "name": "dealii.KellyErrorEstimator",
                        "kind": "class",
                        "doc": "class docs",
                        "signatures": [],
                        "members": [
                            {
                                "name": "dealii.KellyErrorEstimator.estimate",
                                "kind": "method",
                                "doc": "method docs",
                                "signatures": [
                                    {"text": "dealii.KellyErrorEstimator.estimate(u, *, mapping=None, quadrature=None)", "doc": "signature docs"}
                                ],
                                "members": [],
                            }
                        ],
                    }
                ],
            }
        ],
    }
    if kind == "runtime" and "capabilities" not in document:
        document["capabilities"] = {
            "columns": [column.label for column in COLUMNS],
            "operations": [
                {"name": "KellyErrorEstimator", "status": ["Untested"] * 7},
                {"name": "KellyErrorEstimator.estimate", "status": ["Unsupported", "Unsupported", "Unsupported", "Tested", "Tested", "Unsupported", "Unsupported"]},
            ],
        }
    doc_text = json.dumps(document, ensure_ascii=False, separators=(",", ":"))
    path = tmp_path / f"{kind}.json"
    path.write_text(json.dumps({"sha256": digest or hashlib.sha256(doc_text.encode()).hexdigest(), "document": doc_text}), encoding="utf-8")
    (tmp_path / "dimension_capabilities.json").write_text(
        json.dumps({"columns": [{"pair": [c.dim, c.spacedim], "label": c.label} for c in COLUMNS]}), encoding="utf-8"
    )
    return path


def _context(kind="runtime", columns=COLUMNS, revision=REVISION):
    return IngestContext("pilot-test", "py-dealii" if kind == "runtime" else "dealii-ufl", revision, f"exports/{kind}.json", columns)


def test_runtime_recurses_preserves_overload_docs_evidence_and_capabilities(tmp_path):
    path = _write_inventory(tmp_path)
    records = load_python_inventory(path, context=_context())
    entities = [record for record in records if isinstance(record, Entity)]
    estimate = [entity for entity in entities if entity.qualified_name.endswith("estimate")]
    assert len(estimate) == 1
    assert estimate[0].signature == "dealii.KellyErrorEstimator.estimate(u, *, mapping=None, quadrature=None)"
    assert "method docs" in estimate[0].display_text and "signature docs" in estimate[0].display_text
    evidence = {record.evidence_id: record for record in records if isinstance(record, Evidence)}
    assert estimate[0].evidence_ids[0] in evidence
    assert evidence[estimate[0].evidence_ids[0]].json_pointer.endswith("/members/0/signatures/0")
    assert any(entity.qualified_name == "dealii" and "module docs" in entity.display_text for entity in entities)
    caps = [record for record in records if isinstance(record, Capability) and record.operation.endswith("estimate")]
    assert len(caps) == 7
    assert [cap.support for cap in caps] == ["Unsupported"] * 3 + ["Tested"] * 2 + ["Unsupported"] * 2
    assert len({(cap.dim, cap.spacedim, cap.cell) for cap in caps}) == 7
    assert all(cap.evidence_id in evidence for cap in caps)


def test_compiler_inventory_has_separate_collection_and_no_runtime_capabilities(tmp_path):
    path = _write_inventory(tmp_path, "compiler")
    records = load_python_inventory(path, context=_context("compiler"))
    assert all(not isinstance(record, Capability) for record in records)
    assert {record.collection for record in records if isinstance(record, Entity)} == {"python:compiler"}


def test_provenance_uses_context_source_path_not_temporary_filename(tmp_path):
    original = _write_inventory(tmp_path, "compiler")
    renamed = tmp_path / "temporary-name.json"
    renamed.write_bytes(original.read_bytes())
    context = _context("compiler")
    first = load_python_inventory(original, context=context)
    second = load_python_inventory(renamed, context=context)
    assert first == second
    assert [record_to_dict(r) for r in first] == [record_to_dict(r) for r in second]
    assert all(r.artifact_key.startswith("exports/compiler.json#") for r in first if isinstance(r, Evidence))

    other_context = IngestContext("pilot-test", "dealii-ufl", REVISION, "vendor/compiler.json")
    third = load_python_inventory(renamed, context=other_context)
    assert third != first
    first_evidence = {r.artifact_key for r in first if isinstance(r, Evidence)}
    third_evidence = {r.artifact_key for r in third if isinstance(r, Evidence)}
    assert first_evidence.isdisjoint(third_evidence)


def test_null_signature_row_is_rejected_with_json_pointer(tmp_path):
    document = {
        "schema": 1,
        "kind": "compiler",
        "distribution": "dealii-ufl",
        "version": "0.0.1.dev0",
        "revision": REVISION,
        "contexts": [],
        "modules": [{"name": "mod", "exports": [{"name": "mod.f", "kind": "function", "doc": "", "signatures": [None], "members": []}]}],
    }
    path = _write_inventory(tmp_path, "compiler", document=document)
    with pytest.raises(ContractError, match=r"/modules/0/exports/0/signatures/0"):
        load_python_inventory(path, context=_context("compiler"))


@pytest.mark.parametrize(
    ("field", "value", "pointer"),
    [
        ("signatures", [{"text": 42}], "/modules/0/exports/0/signatures/0"),
        ("kind", [], "/modules/0/exports/0"),
    ],
)
def test_malformed_signature_and_kind_types_are_contract_errors(tmp_path, field, value, pointer):
    item = {"name": "mod.f", "kind": "function", "doc": "", "signatures": [], "members": []}
    item[field] = value
    document = {
        "schema": 1,
        "kind": "compiler",
        "distribution": "dealii-ufl",
        "version": "0.0.1.dev0",
        "revision": REVISION,
        "contexts": [],
        "modules": [{"name": "mod", "exports": [item]}],
    }
    path = _write_inventory(tmp_path, "compiler", document=document)
    with pytest.raises(ContractError, match=pointer):
        load_python_inventory(path, context=_context("compiler"))


def test_malformed_capability_status_type_is_contract_error(tmp_path):
    document = {
        "schema": 1,
        "kind": "runtime",
        "distribution": "py-dealii",
        "version": "0.0.1.dev0",
        "revision": REVISION,
        "contexts": [],
        "modules": [],
        "capabilities": {
            "columns": [column.label for column in COLUMNS],
            "operations": [{"name": "f", "status": ["Tested"] * 6 + [[]]}],
        },
    }
    path = _write_inventory(tmp_path, document=document)
    with pytest.raises(ContractError, match=r"/capabilities/operations/0/status/6"):
        load_python_inventory(path, context=_context())


def test_geometry_context_mismatch_is_rejected(tmp_path):
    path = _write_inventory(tmp_path)
    mismatch = COLUMNS[:-1]
    with pytest.raises(ContractError, match="context geometry columns"):
        load_python_inventory(path, context=_context(columns=mismatch))


@pytest.mark.parametrize("mutation", ["bad_digest", "wrong_revision", "unknown_schema", "missing_columns", "contradictory_status"])
def test_runtime_rejects_corrupt_or_inconsistent_inputs(tmp_path, mutation):
    document = {
        "schema": 1,
        "kind": "runtime",
        "distribution": "py-dealii",
        "version": "0.0.1.dev0",
        "revision": REVISION,
        "contexts": [],
        "modules": [],
        "capabilities": {"columns": [column.label for column in COLUMNS], "operations": []},
    }
    digest = None
    if mutation == "wrong_revision":
        document["revision"] = "wrong"
    elif mutation == "unknown_schema":
        document["schema"] = 2
    elif mutation == "missing_columns":
        document["capabilities"]["columns"] = document["capabilities"]["columns"][:-1]
    elif mutation == "contradictory_status":
        document["capabilities"]["operations"] = [{"name": "x", "status": ["Tested"] * 6 + ["NotSupported"]}]
    elif mutation == "bad_digest":
        digest = "0" * 64
    path = _write_inventory(tmp_path, document=document, digest=digest)
    with pytest.raises(ContractError):
        load_python_inventory(path, context=_context())


def test_malformed_outer_json_and_malformed_document_are_rejected(tmp_path):
    path = tmp_path / "runtime.json"
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ContractError):
        load_python_inventory(path, context=_context())
    path.write_text(json.dumps({"sha256": hashlib.sha256(b"{").hexdigest(), "document": "{"}), encoding="utf-8")
    with pytest.raises(ContractError):
        load_python_inventory(path, context=_context())


def test_real_inventories_have_expected_counts_signature_and_seven_method_contexts(tmp_path):
    raw_inputs = os.environ.get("MCP_DEALII_INPUTS")
    if not raw_inputs:
        pytest.skip("pilot producer inputs unavailable")
    inputs = Path(raw_inputs)
    columns = tuple(
        GeometryColumn(dim, spacedim, label.split(") ", 1)[1], label)
        for dim, spacedim, label in [
            (1, 1, "(1, 1) interval"), (1, 2, "(1, 2) interval"), (1, 3, "(1, 3) interval"),
            (2, 2, "(2, 2) quadrilateral"), (2, 2, "(2, 2) triangle"),
            (2, 3, "(2, 3) quadrilateral"), (3, 3, "(3, 3) hexahedron"),
        ]
    )
    context = _context(columns=columns)
    records = load_python_inventory(inputs / "runtime.json", context=context)
    assert len(records) == 4080
    runtime_document = json.loads(json.loads((inputs / "runtime.json").read_text(encoding="utf-8"))["document"])
    assert len(runtime_document["contexts"]) == 6
    assert len(runtime_document["capabilities"]["columns"]) == 7
    matching = [r for r in records if isinstance(r, Entity) and r.qualified_name == "dealii.KellyErrorEstimator.estimate"]
    assert [r.signature for r in matching] == ["dealii.KellyErrorEstimator.estimate(u, *, mapping=None, quadrature=None)"]
    caps = [r for r in records if isinstance(r, Capability) and r.operation == "KellyErrorEstimator.estimate"]
    assert len(caps) == 7
    assert [(r.dim, r.spacedim, r.cell, r.support) for r in caps] == [
        (1, 1, "interval", "Unsupported"), (1, 2, "interval", "Unsupported"),
        (1, 3, "interval", "Unsupported"), (2, 2, "quadrilateral", "Tested"),
        (2, 2, "triangle", "Tested"), (2, 3, "quadrilateral", "Unsupported"),
        (3, 3, "hexahedron", "Unsupported"),
    ]
    class_caps = [r for r in records if isinstance(r, Capability) and r.operation == "KellyErrorEstimator"]
    assert len(class_caps) == 7
    assert {r.support for r in class_caps} == {"Untested"}

    compiler_context = IngestContext(
        "pilot-980", "dealii-ufl", REVISION, "generated/compiler.json"
    )
    compiler_path = inputs / "compiler.json"
    compiler_records = load_python_inventory(compiler_path, context=compiler_context)
    assert len(compiler_records) == 48
    copied_compiler = tmp_path / "renamed-copy.json"
    copied_compiler.write_bytes(compiler_path.read_bytes())
    assert load_python_inventory(copied_compiler, context=compiler_context) == compiler_records
    compiler_evidence = [r for r in compiler_records if isinstance(r, Evidence)]
    assert all(r.artifact_key.startswith("generated/compiler.json#") for r in compiler_evidence)
