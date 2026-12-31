"""Pinned pilot assembly and pre-activation input validation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath

from .contracts import GeometryColumn, IngestContext, Snapshot, make_record_id
from .ingest.occurrences import find_occurrences
from .ingest.python_api import load_python_inventory
from .ingest.tutorials import load_tutorial_catalog
from .store import open_store, rebuild_store

PY_REV = "df6d25a7cff5ebf73a327d87c490e9e36fcf663f"
DEAL_REV = "02c5025ef5e042381dbd5772a73691520a4b1aea"
GALLERY_REV = "23740c7288d076a46f6e9566cc914dd6a36f37cb"
REQUIRED_FILES = {
    "compiler.json", "dimension_capabilities.json", "runtime.json", "tutorials.json",
    "upstream.json", "step-6.cc", "step6.py",
}
MAX_INPUT_FILE_BYTES = 16 * 1024 * 1024
MAX_TOTAL_INPUT_BYTES = 64 * 1024 * 1024


def verify_input_checksums(input_dir: str | Path) -> dict[str, str]:
    root = Path(input_dir).resolve()
    manifest_path = root / "SHA256SUMS"
    if not manifest_path.is_file():
        raise ValueError(f"missing input checksum manifest: {manifest_path.name}")
    parsed: dict[str, str] = {}
    total_bytes = 0
    for line_number, line in enumerate(manifest_path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        parts = line.split(maxsplit=1)
        if len(parts) != 2 or len(parts[0]) != 64:
            raise ValueError(f"malformed checksum manifest at line {line_number}")
        digest, raw_path = parts
        relative = PurePosixPath(raw_path.lstrip("*"))
        if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
            raise ValueError(f"unsafe checksum path at line {line_number}")
        path = (root / relative.as_posix()).resolve()
        if root not in path.parents or not path.is_file():
            raise ValueError(f"missing or unsafe input file: {raw_path}")
        if raw_path in parsed:
            raise ValueError(f"duplicate checksum entry: {raw_path}")
        size = path.stat().st_size
        if size > MAX_INPUT_FILE_BYTES:
            raise ValueError(f"input file exceeds {MAX_INPUT_FILE_BYTES} bytes: {raw_path}")
        total_bytes += size
        if total_bytes > MAX_TOTAL_INPUT_BYTES:
            raise ValueError(f"pilot inputs exceed {MAX_TOTAL_INPUT_BYTES} bytes")
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != digest.lower():
            raise ValueError(f"input checksum mismatch: {raw_path}")
        parsed[raw_path] = actual
    if set(parsed) != REQUIRED_FILES:
        missing, extra = sorted(REQUIRED_FILES - set(parsed)), sorted(set(parsed) - REQUIRED_FILES)
        raise ValueError(f"pilot checksum manifest file set mismatch (missing={missing}, extra={extra})")
    return parsed


def _geometry_columns(input_dir: Path) -> tuple[GeometryColumn, ...]:
    try:
        raw = json.loads((input_dir / "dimension_capabilities.json").read_text(encoding="utf-8"))
        return tuple(
            GeometryColumn(
                dim=item["pair"][0],
                spacedim=item["pair"][1],
                cell=item["label"].split(") ", 1)[1],
                label=item["label"],
            )
            for item in raw["columns"]
        )
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, IndexError) as exc:
        raise ValueError(f"invalid structured geometry columns: {exc}") from exc


def build_pilot(input_dir: str | Path, snapshot_id: str, output: str | Path) -> dict[str, object]:
    """Build and atomically activate a complete seven-input pilot index."""
    if not isinstance(snapshot_id, str) or not snapshot_id.strip():
        raise ValueError("snapshot must be a non-empty ID")
    root = Path(input_dir).resolve()
    checksums = verify_input_checksums(root)
    geometry = _geometry_columns(root)
    py_context = IngestContext(snapshot_id, "py-dealii", PY_REV, "runtime.json", geometry)
    compiler_context = IngestContext(snapshot_id, "dealii-ufl", PY_REV, "compiler.json", geometry)
    catalog_context = IngestContext(snapshot_id, "py-dealii", PY_REV, "tutorials.json")
    cpp_context = IngestContext(snapshot_id, "deal.II", DEAL_REV, "examples/step-6/step-6.cc")
    python_source_context = IngestContext(snapshot_id, "py-dealii", PY_REV, "examples/step6/step6.py")

    producers = {
        "deal.II": f"9.8.0+{DEAL_REV}",
        "py-dealii": PY_REV,
        "dealii-ufl": f"0.0.1.dev0+{PY_REV}",
        "Code Gallery": GALLERY_REV,
    }
    snapshot = Snapshot(
        snapshot_id=snapshot_id,
        schema_version=1,
        producers=producers,
        source_urls=(
            "https://github.com/dealii/dealii",
            "https://github.com/dealii/py-dealii",
            "https://github.com/dealii/code-gallery",
        ),
        licenses=(),
        extraction_tools={"mcp-dealii": "0.1.0"},
        enabled_features=("python_runtime", "dealii_ufl_compiler", "tutorial_catalog", "step6_occurrences", "capabilities"),
        completeness={
            "profile": "pilot_partial",
            "cpp_api": "unavailable: Doxygen XML is not generated",
            "gallery_content": "metadata_only",
            "checksums": "verified",
        },
        kind="snapshot",
    )
    records = [snapshot]
    records.extend(load_python_inventory(root / "runtime.json", context=py_context))
    records.extend(load_python_inventory(root / "compiler.json", context=compiler_context))
    records.extend(load_tutorial_catalog(root / "tutorials.json", context=catalog_context))
    records.extend(find_occurrences(root / "step-6.cc", "KellyErrorEstimator::estimate", context=cpp_context))
    records.extend(find_occurrences(root / "step6.py", "d.KellyErrorEstimator.estimate", context=python_source_context))

    # All parsing and normalization finish before rebuild_store creates its
    # staged database. Failed checks or adapters therefore leave the active
    # index untouched; rebuild_store validates and replaces atomically.
    rebuild_store(output, records)
    with open_store(output, read_only=True) as store:
        store.validate()
    return {
        "snapshot": snapshot_id,
        "index": str(output),
        "input_files": len(checksums),
        "records": len(records),
        "entities": sum(record.kind == "entity" for record in records),
        "evidence": sum(record.kind == "evidence" for record in records),
        "relations": sum(record.kind == "relation" for record in records),
        "capabilities": sum(record.kind == "capability" for record in records),
        "profile": "pilot_partial",
    }


def inspect_index(index: str | Path) -> dict[str, object]:
    with open_store(index, read_only=True) as store:
        store.validate()
        connection = store._connection  # M04 inspection uses read-only aggregate queries.
        snapshot_record = connection.execute("SELECT payload FROM records WHERE kind='snapshot'").fetchone()
        snapshot = json.loads(snapshot_record[0]) if snapshot_record else {}
        counts = {
            row[0]: row[1]
            for row in connection.execute("SELECT kind, count(*) FROM records GROUP BY kind ORDER BY kind")
        }
        fts_count = connection.execute("SELECT count(*) FROM entity_text").fetchone()[0]
    return {
        "snapshot": snapshot.get("snapshot_id"),
        "schema_version": snapshot.get("schema_version"),
        "producers": snapshot.get("producers", {}),
        "profile": snapshot.get("completeness", {}).get("profile"),
        "counts": counts,
        "searchable_entities": fts_count,
    }
