from pathlib import Path
import hashlib

import pytest

from mcp_dealii.contracts import Entity, Snapshot, make_record_id
from mcp_dealii import build as build_module
from mcp_dealii.search import search_api
from mcp_dealii.store import rebuild_store


def _small_index(path: Path) -> tuple[str, str]:
    snapshot = Snapshot("tiny", 1, {"deal.II": "r1"})
    records = [snapshot]
    names = ["dealii::KellyErrorEstimator::estimate", "other::estimate", "GridRefinement"]
    ids = []
    for name in names:
        canonical = f"deal.II::{name}"
        entity_id = make_record_id("tiny", "entity", canonical)
        ids.append(entity_id)
        records.append(Entity("tiny", "deal.II", "function", name, canonical, f"{name} adaptive refinement", entity_id))
    rebuild_store(path, records)
    return ids[0], ids[1]


def test_search_direct_id_punctuation_short_name_and_deterministic_ties(tmp_path):
    index = tmp_path / "tiny.sqlite"
    direct_id, _ = _small_index(index)
    assert search_api(direct_id, index=index)[0].entity.entity_id == direct_id
    assert search_api("KellyErrorEstimator::estimate", index=index)[0].entity.qualified_name == "dealii::KellyErrorEstimator::estimate"
    assert search_api("KellyErrorEstimator", index=index)
    assert search_api("KellyError", index=index)[0].matched_by == ("name",)
    tied = search_api("estimate", limit=10, index=index)
    assert [hit.entity.entity_id for hit in tied] == [hit.entity.entity_id for hit in search_api("estimate", limit=10, index=index)]
    assert len(search_api("estimate", limit=1, index=index)) == 1


def test_search_bounds_invalid_empty_pathological_and_no_match_queries(tmp_path):
    index = tmp_path / "tiny.sqlite"
    _small_index(index)
    with pytest.raises(ValueError, match="non-empty"):
        search_api("  ", index=index)
    with pytest.raises(ValueError, match="256"):
        search_api("x" * 257, index=index)
    with pytest.raises(ValueError, match="limit"):
        search_api("estimate", limit=51, index=index)
    assert search_api('" OR (NEAR(foo)) --', index=index) == ()
    assert search_api("no-such-symbol-92837", index=index) == ()


def test_search_requires_an_index_and_valid_snapshot(tmp_path):
    with pytest.raises(FileNotFoundError):
        search_api("estimate", index=tmp_path / "missing")
    index = tmp_path / "tiny.sqlite"
    _small_index(index)
    with pytest.raises(ValueError, match="not present"):
        search_api("estimate", snapshot="wrong", index=index)


def test_pilot_input_file_size_cap_is_checked_before_parsing(tmp_path, monkeypatch):
    payload = b"too large"
    (tmp_path / "runtime.json").write_bytes(payload)
    (tmp_path / "SHA256SUMS").write_text(
        f"{hashlib.sha256(payload).hexdigest()}  runtime.json\n", encoding="utf-8"
    )
    monkeypatch.setattr(build_module, "MAX_INPUT_FILE_BYTES", len(payload) - 1)
    with pytest.raises(ValueError, match="input file exceeds"):
        build_module.verify_input_checksums(tmp_path)
