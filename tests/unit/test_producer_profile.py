import copy
import json
from pathlib import Path

import pytest

from scripts.produce_pilot_inputs import (
    ProducerError,
    checksum_entries,
    load_profile,
    sha256,
    verify_envelope,
    verify_inputs,
    write_sums,
)


ROOT = Path(__file__).parents[2]


def test_source_lock_is_versioned_and_keeps_exact_pilot_pins():
    profile = load_profile(ROOT / "profiles" / "pilot-980.json")
    assert profile["source_lock_version"] == 1
    assert profile["snapshot_id"] == "pilot-980"
    assert profile["release_tag"] == "index-pilot-980-v1"
    assert profile["producers"]["deal.II"]["tag"] == "v9.8.0"
    assert profile["producers"]["deal.II"]["commit"] == "02c5025ef5e042381dbd5772a73691520a4b1aea"
    assert profile["producers"]["py-dealii"]["commit"] == "df6d25a7cff5ebf73a327d87c490e9e36fcf663f"
    assert profile["producers"]["code-gallery"]["commit"] == "23740c7288d076a46f6e9566cc914dd6a36f37cb"
    assert profile["producers"]["fenics-ufl"]["version"] == "2026.3.0"
    assert profile["dependency_image"]["reference"].endswith(
        "@sha256:028f976cf73b9c86347b0ddafa86fab8c63360b8cd41a7462076f51c785dd598"
    )
    assert profile["dependency_image"]["platform"] == "linux/amd64"
    assert profile["input_files"] == [
        "compiler.json", "dimension_capabilities.json", "runtime.json", "tutorials.json",
        "upstream.json", "step-6.cc", "step6.py",
    ]


def _envelope(revision, kind, distribution):
    document = json.dumps({
        "schema": 1,
        "revision": revision,
        "kind": kind,
        "distribution": distribution,
    }, separators=(",", ":"))
    return {"sha256": sha256(document.encode()), "document": document}


def _synthetic_inputs(tmp_path, profile):
    for name, kind, distribution in (
        ("runtime.json", "runtime", "py-dealii"),
        ("compiler.json", "compiler", "dealii-ufl"),
    ):
        (tmp_path / name).write_text(json.dumps(_envelope(
            profile["producers"]["py-dealii"]["commit"], kind, distribution,
        )), encoding="utf-8")
    (tmp_path / "dimension_capabilities.json").write_text('{"columns":[]}', encoding="utf-8")
    (tmp_path / "tutorials.json").write_text(json.dumps({
        "schema_version": 1,
        "entries": [
            {"collection": "tutorial", "status": "published", "python": "examples/step1/step1.py"},
            {"collection": "gallery", "status": "planned", "python": None},
        ],
    }), encoding="utf-8")
    (tmp_path / "upstream.json").write_text(json.dumps({
        "tutorial_commit": profile["producers"]["deal.II"]["commit"],
        "tutorial_revision": profile["producers"]["deal.II"]["tag"],
        "gallery_revision": profile["producers"]["code-gallery"]["commit"],
    }), encoding="utf-8")
    (tmp_path / "step-6.cc").write_text("// fixture\n", encoding="utf-8")
    (tmp_path / "step6.py").write_text("# fixture\n", encoding="utf-8")
    write_sums(tmp_path, profile["input_files"])


def test_offline_input_verification_checks_envelope_pins_and_fixed_file_order(tmp_path):
    profile = copy.deepcopy(load_profile(ROOT / "profiles" / "pilot-980.json"))
    profile["expected_counts"] = {"tutorial": 1, "gallery": 1, "published_python_paths": 1}
    _synthetic_inputs(tmp_path, profile)
    summary = verify_inputs(profile, tmp_path)
    assert summary["counts"] == profile["expected_counts"]
    assert list(summary["input_sha256"]) == profile["input_files"]
    assert [name for name, _ in checksum_entries(tmp_path / "SHA256SUMS", profile["input_files"])] == profile["input_files"]


def test_offline_verification_rejects_altered_input_and_bad_envelope(tmp_path):
    profile = copy.deepcopy(load_profile(ROOT / "profiles" / "pilot-980.json"))
    profile["expected_counts"] = {"tutorial": 1, "gallery": 1, "published_python_paths": 1}
    _synthetic_inputs(tmp_path, profile)
    (tmp_path / "step-6.cc").write_text("changed\n", encoding="utf-8")
    with pytest.raises(ProducerError, match="checksum mismatch"):
        verify_inputs(profile, tmp_path)

    path = tmp_path / "runtime.json"
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope["sha256"] = "0" * 64
    path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(ProducerError, match="document digest mismatch"):
        verify_envelope(path, profile["producers"]["py-dealii"]["commit"], "runtime", "py-dealii")


def test_checksum_manifest_rejects_wrong_order(tmp_path):
    profile = load_profile(ROOT / "profiles" / "pilot-980.json")
    (tmp_path / "sums").write_text("0" * 64 + "  compiler.json\n" + "0" * 64 + "  runtime.json\n", encoding="ascii")
    with pytest.raises(ProducerError, match="locked order"):
        checksum_entries(tmp_path / "sums", ["runtime.json", "compiler.json"])
