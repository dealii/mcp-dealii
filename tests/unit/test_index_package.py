"""Local release reader trust, bounds and atomic activation tests."""

from __future__ import annotations

import gzip
import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest

from mcp_dealii.cli import main
from mcp_dealii.contracts import Entity, Snapshot
from mcp_dealii.index_package import PackageError, inspect_installed, install_index
from mcp_dealii.store import rebuild_store


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_release(directory: Path, *, tag: str = "index-pilot-980-v1", snapshot_id: str = "pilot-980") -> str:
    directory.mkdir(parents=True, exist_ok=True)
    database_path = directory / "source.sqlite"
    snapshot = Snapshot(snapshot_id, 1, {"deal.II": "02c5025"})
    entity = Entity(
        snapshot_id, "deal.II", "function", "UniqueMarker", "UniqueMarker()",
        "UniqueMarker()", f"entity-{snapshot_id}", signature="UniqueMarker()",
    )
    rebuild_store(database_path, [entity, snapshot])
    expanded = database_path.read_bytes()
    database_path.unlink()
    compressed = gzip.compress(expanded, mtime=0)
    compressed_name = "pilot-980-v1.sqlite.gz"
    notices_name = "THIRD-PARTY-NOTICES.md"
    notices = b"Synthetic fixture notices.\n"
    checksum_data = (
        f"{_digest(compressed)}  {compressed_name}\n"
        f"{_digest(notices)}  {notices_name}\n"
    ).encode("ascii")
    manifest = {
        "manifest_version": 1,
        "release_tag": tag,
        "package_id": "pilot-980-v1",
        "snapshot_id": snapshot_id,
        "database_schema_version": 1,
        "compatible_reader_versions": ["0.1.0"],
        "source_pins": {"deal.II": "02c5025ef5e042381dbd5772a73691520a4b1aea"},
        "build_commit": "a" * 40,
        "platform": "any",
        "sqlite_version": sqlite3.sqlite_version,
        "tool_versions": {"mcp-dealii": "0.1.0"},
        "generated_at": "2026-12-31T00:00:00Z",
        "features": {"available": ["search"], "missing": []},
        "counts": {"entities": 1, "records": 2},
        "input_digests": {"synthetic": "b" * 64},
        "attribution": ["Synthetic test record"],
        "checksum_file": {
            "name": "SHA256SUMS", "bytes": len(checksum_data), "sha256": _digest(checksum_data),
        },
        "assets": {
            "database": {
                "compressed": {
                    "name": compressed_name, "bytes": len(compressed), "sha256": _digest(compressed),
                },
                "expanded": {
                    "name": "pilot-980-v1.sqlite", "bytes": len(expanded), "sha256": _digest(expanded),
                },
            },
            "notices": {"name": notices_name, "bytes": len(notices), "sha256": _digest(notices)},
        },
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    (directory / "manifest.json").write_bytes(manifest_bytes)
    (directory / "SHA256SUMS").write_bytes(checksum_data)
    (directory / compressed_name).write_bytes(compressed)
    (directory / notices_name).write_bytes(notices)
    return _digest(manifest_bytes)


def test_offline_install_inspect_and_search_use_installed_database(tmp_path, capsys):
    assets = tmp_path / "release"
    trusted_digest = make_release(assets)
    data_dir = tmp_path / "reader"

    assert main([
        "index", "install", "--tag", "index-pilot-980-v1",
        "--manifest-sha256", trusted_digest, "--offline-dir", str(assets),
        "--data-dir", str(data_dir),
    ]) == 0
    installed = json.loads(capsys.readouterr().out)
    assert installed["snapshot"] == "pilot-980"
    assert Path(installed["installation_path"]).is_file()

    assert main(["index", "inspect", "--data-dir", str(data_dir)]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["installed_version"] == "index-pilot-980-v1"
    assert info["snapshot"] == "pilot-980"

    assert main([
        "search", "--index", info["installation_path"], "--query", "UniqueMarker", "--json",
    ]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["count"] == 1
    assert result["results"][0]["entity"]["qualified_name"] == "UniqueMarker"


def test_untrusted_manifest_and_unexpected_offline_files_are_rejected(tmp_path):
    assets = tmp_path / "release"
    trusted_digest = make_release(assets)
    data_dir = tmp_path / "reader"
    with pytest.raises(PackageError, match="approved SHA-256"):
        install_index("index-pilot-980-v1", "0" * 64, offline_dir=assets, data_dir=data_dir)
    (assets / "surprise.txt").write_text("no", encoding="utf-8")
    with pytest.raises(PackageError, match="unexpected files"):
        install_index("index-pilot-980-v1", trusted_digest, offline_dir=assets, data_dir=data_dir)
    assert not (data_dir / "active.json").exists()


def test_failed_new_install_preserves_previous_active_index(tmp_path):
    good_assets = tmp_path / "good"
    good_digest = make_release(good_assets)
    data_dir = tmp_path / "reader"
    install_index("index-pilot-980-v1", good_digest, offline_dir=good_assets, data_dir=data_dir)
    before = inspect_installed(data_dir)

    bad_assets = tmp_path / "bad"
    bad_digest = make_release(bad_assets, tag="index-pilot-981-v1", snapshot_id="pilot-981")
    manifest_path = bad_assets / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["snapshot_id"] = "wrong-snapshot"
    manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    manifest_path.write_bytes(manifest_bytes)
    bad_digest = _digest(manifest_bytes)
    with pytest.raises(PackageError, match="snapshot does not match"):
        install_index("index-pilot-981-v1", bad_digest, offline_dir=bad_assets, data_dir=data_dir)
    assert inspect_installed(data_dir) == before


def test_corrupt_release_asset_digest_cannot_replace_last_good_index(tmp_path):
    good_assets = tmp_path / "good"
    good_digest = make_release(good_assets)
    data_dir = tmp_path / "reader"
    install_index("index-pilot-980-v1", good_digest, offline_dir=good_assets, data_dir=data_dir)
    before = inspect_installed(data_dir)

    bad_assets = tmp_path / "bad"
    bad_digest = make_release(bad_assets, tag="index-pilot-981-v1", snapshot_id="pilot-981")
    compressed = bad_assets / "pilot-980-v1.sqlite.gz"
    compressed.write_bytes(compressed.read_bytes() + b"altered")
    with pytest.raises(PackageError, match="asset integrity check failed"):
        install_index("index-pilot-981-v1", bad_digest, offline_dir=bad_assets, data_dir=data_dir)
    assert inspect_installed(data_dir) == before


def test_manifest_rejects_path_traversal_and_wrong_release_tag(tmp_path):
    assets = tmp_path / "release"
    trusted_digest = make_release(assets)
    path = assets / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["assets"]["database"]["compressed"]["name"] = "../payload.sqlite.gz"
    data = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    path.write_bytes(data)
    with pytest.raises(PackageError, match="approved SHA-256"):
        install_index("index-pilot-980-v1", trusted_digest, offline_dir=assets, data_dir=tmp_path / "one")
    with pytest.raises(PackageError, match="safe asset basename"):
        install_index("index-pilot-980-v1", _digest(data), offline_dir=assets, data_dir=tmp_path / "two")
    good_assets = tmp_path / "good-release"
    good_digest = make_release(good_assets)
    with pytest.raises(PackageError, match="explicit tag"):
        install_index("index-pilot-981-v1", good_digest, offline_dir=good_assets, data_dir=tmp_path / "three")


def test_installed_package_detects_post_install_corruption(tmp_path):
    assets = tmp_path / "release"
    trusted_digest = make_release(assets)
    data_dir = tmp_path / "reader"
    install_index("index-pilot-980-v1", trusted_digest, offline_dir=assets, data_dir=data_dir)
    info = inspect_installed(data_dir)
    Path(info["installation_path"]).write_bytes(b"corrupt")
    with pytest.raises(PackageError, match="wrong size|digest"):
        inspect_installed(data_dir)


def test_online_install_downloads_only_the_explicit_tag_assets(tmp_path, monkeypatch):
    release = tmp_path / "release"
    trusted_digest = make_release(release)
    assets = {path.name: path.read_bytes() for path in release.iterdir()}
    requested: list[str] = []

    class Response:
        def __init__(self, url: str, data: bytes) -> None:
            self.url = url
            self.data = data

        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def geturl(self) -> str:
            return self.url

        def read(self, limit: int) -> bytes:
            return self.data[:limit]

    def fake_open(request, timeout):
        url = request.full_url
        requested.append(url)
        name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
        return Response(url, assets[name])

    monkeypatch.setattr("mcp_dealii.index_package.urllib.request.urlopen", fake_open)
    info = install_index(
        "index-pilot-980-v1", trusted_digest, data_dir=tmp_path / "reader"
    )
    assert info["snapshot"] == "pilot-980"
    assert len(requested) == 4
    assert all("/index-pilot-980-v1/" in url for url in requested)


def test_manifest_asset_bounds_are_checked_before_package_read(tmp_path):
    assets = tmp_path / "release"
    digest = make_release(assets)
    path = assets / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["assets"]["database"]["expanded"]["bytes"] = 2**40
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    path.write_bytes(raw)
    with pytest.raises(PackageError, match="byte count"):
        install_index(
            "index-pilot-980-v1", _digest(raw), offline_dir=assets, data_dir=tmp_path / "reader"
        )
