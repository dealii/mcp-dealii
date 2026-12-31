"""Trusted local installation of versioned, read-only SQLite index releases."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

from .contracts import ContractError, SCHEMA_VERSION
from .store import open_store

READER_VERSION = "0.1.0"
MANIFEST_NAME = "manifest.json"
MAX_MANIFEST_BYTES = 1_000_000
MAX_COMPRESSED_BYTES = 256 * 1024 * 1024
MAX_EXPANDED_BYTES = 1024 * 1024 * 1024
MAX_NOTICE_BYTES = 8 * 1024 * 1024
_TAG = re.compile(r"index-[a-z0-9][a-z0-9.-]*-v[1-9][0-9]*\Z")
_BASENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


class PackageError(ValueError):
    """An untrusted, incompatible or invalid release package."""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_basename(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _BASENAME.fullmatch(value) or value in {".", ".."}:
        raise PackageError(f"{label} must be a safe asset basename")
    return value


def _asset(value: Any, label: str, max_bytes: int) -> tuple[str, int, str]:
    if not isinstance(value, dict):
        raise PackageError(f"{label} metadata must be an object")
    name = _safe_basename(value.get("name"), f"{label} name")
    size, digest = value.get("bytes"), value.get("sha256")
    if type(size) is not int or not 0 <= size <= max_bytes:
        raise PackageError(f"{label} byte count is outside allowed bounds")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise PackageError(f"{label} SHA-256 is malformed")
    return name, size, digest


def _validate_manifest(raw: bytes, trusted_digest: str, tag: str) -> dict[str, Any]:
    if len(raw) > MAX_MANIFEST_BYTES:
        raise PackageError("manifest exceeds the size limit")
    if not isinstance(trusted_digest, str) or not _DIGEST.fullmatch(trusted_digest.lower()):
        raise PackageError("an approved manifest SHA-256 is required")
    if _sha(raw) != trusted_digest.lower():
        raise PackageError("manifest does not match the approved SHA-256")
    try:
        manifest = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageError(f"manifest is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise PackageError("manifest must be an object")
    if type(manifest.get("manifest_version")) is not int or manifest["manifest_version"] != 1:
        raise PackageError("unsupported manifest version")
    if manifest.get("release_tag") != tag or not _TAG.fullmatch(tag):
        raise PackageError("manifest release tag does not match the explicit tag")
    if not isinstance(manifest.get("package_id"), str) or not manifest["package_id"]:
        raise PackageError("manifest package_id is missing")
    if not isinstance(manifest.get("snapshot_id"), str) or not manifest["snapshot_id"]:
        raise PackageError("manifest snapshot_id is missing")
    if type(manifest.get("database_schema_version")) is not int or manifest["database_schema_version"] != SCHEMA_VERSION:
        raise PackageError("manifest database schema is incompatible")
    compatible = manifest.get("compatible_reader_versions")
    if not isinstance(compatible, list) or READER_VERSION not in compatible:
        raise PackageError(f"reader version {READER_VERSION} is not listed as compatible")
    source_pins = manifest.get("source_pins")
    if not isinstance(source_pins, dict) or not source_pins:
        raise PackageError("manifest source_pins must be a non-empty object")
    for key, value in source_pins.items():
        if not isinstance(key, str) or not key or not isinstance(value, str) or not value:
            raise PackageError("manifest source pins must map names to revisions")
    for key in ("build_commit", "platform", "sqlite_version", "generated_at"):
        if not isinstance(manifest.get(key), str) or not manifest[key]:
            raise PackageError(f"manifest {key} is missing")
    for key in ("tool_versions", "features", "counts", "input_digests", "attribution"):
        if key not in manifest:
            raise PackageError(f"manifest {key} is missing")
    checksum = manifest.get("checksum_file")
    checksum_name, checksum_bytes, checksum_hash = _asset(checksum, "checksum file", MAX_MANIFEST_BYTES)
    if checksum_name != "SHA256SUMS":
        raise PackageError("checksum file must be named SHA256SUMS")
    assets = manifest.get("assets")
    if not isinstance(assets, dict) or set(assets) != {"database", "notices"}:
        raise PackageError("manifest must name exactly a database and notices asset")
    database = assets["database"]
    if not isinstance(database, dict):
        raise PackageError("database asset metadata must be an object")
    compressed = _asset(database.get("compressed"), "compressed database", MAX_COMPRESSED_BYTES)
    expanded = _asset(database.get("expanded"), "expanded database", MAX_EXPANDED_BYTES)
    if not compressed[0].endswith(".sqlite.gz") or not expanded[0].endswith(".sqlite"):
        raise PackageError("database asset names must use .sqlite.gz and .sqlite")
    notices = _asset(assets["notices"], "third-party notices", MAX_NOTICE_BYTES)
    if notices[0] != "THIRD-PARTY-NOTICES.md":
        raise PackageError("notices asset has an unexpected name")
    manifest["_validated_assets"] = {
        "checksums": (checksum_name, checksum_bytes, checksum_hash),
        "compressed": compressed,
        "expanded": expanded,
        "notices": notices,
    }
    return manifest


def _read_bounded(path: Path, maximum: int, label: str) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise PackageError(f"missing or unsafe {label}")
    if path.stat().st_size > maximum:
        raise PackageError(f"{label} exceeds the size limit")
    return path.read_bytes()


def _download(url: str, destination: Path, maximum: int) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": f"mcp-dealii/{READER_VERSION}"})
    with urllib.request.urlopen(request, timeout=30) as response:
        if not response.geturl().startswith("https://"):
            raise PackageError("release download did not remain on HTTPS")
        data = response.read(maximum + 1)
    if len(data) > maximum:
        raise PackageError("download exceeds the size limit")
    destination.write_bytes(data)
    return data


def _verify_checksums(raw: bytes, compressed: tuple[str, int, str], notices: tuple[str, int, str]) -> None:
    expected = {compressed[0]: compressed[2], notices[0]: notices[2]}
    actual: dict[str, str] = {}
    try:
        lines = raw.decode("ascii").splitlines()
    except UnicodeDecodeError as exc:
        raise PackageError("SHA256SUMS must be ASCII") from exc
    for line in lines:
        parts = line.split()
        if len(parts) != 2 or not _DIGEST.fullmatch(parts[0]):
            raise PackageError("malformed SHA256SUMS entry")
        name = _safe_basename(parts[1].lstrip("*"), "checksum path")
        if name in actual:
            raise PackageError("duplicate SHA256SUMS entry")
        actual[name] = parts[0]
    if actual != expected:
        raise PackageError("SHA256SUMS does not exactly match the trusted manifest assets")


def _validate_database(path: Path, manifest: dict[str, Any]) -> None:
    try:
        with open_store(path, read_only=True) as store:
            record = store._connection.execute(
                "SELECT record_id, snapshot_id, payload FROM records WHERE kind='snapshot'"
            ).fetchone()
            if record is None or record[0] != manifest["snapshot_id"] or record[1] != manifest["snapshot_id"]:
                raise PackageError("database snapshot does not match the manifest")
            payload = json.loads(record[2])
            if payload.get("schema_version") != manifest["database_schema_version"]:
                raise PackageError("database record schema does not match the manifest")
    except (ContractError, sqlite3.Error, OSError, json.JSONDecodeError) as exc:
        raise PackageError(f"database validation failed: {exc}") from exc


def _release_url(tag: str, name: str) -> str:
    return f"https://github.com/dealii/mcp-dealii/releases/download/{tag}/{name}"


def _load_assets(tag: str, manifest: dict[str, Any], offline_dir: Path | None, staging: Path) -> dict[str, bytes]:
    checksums = manifest["_validated_assets"]["checksums"]
    compressed = manifest["_validated_assets"]["compressed"]
    notices = manifest["_validated_assets"]["notices"]
    expected = {MANIFEST_NAME, checksums[0], compressed[0], notices[0]}
    if offline_dir is not None:
        root = offline_dir.resolve()
        if not root.is_dir():
            raise PackageError("offline asset directory does not exist")
        names = {path.name for path in root.iterdir()}
        if names != expected or any(path.is_symlink() for path in root.iterdir()):
            raise PackageError("offline asset directory contains missing or unexpected files")
        source = root
        get = lambda name, limit: _read_bounded(source / name, limit, name)
    else:
        source = None
        get = lambda name, limit: _download(_release_url(tag, name), staging / name, limit)
    result: dict[str, bytes] = {}
    for name, limit in ((checksums[0], MAX_MANIFEST_BYTES), (compressed[0], MAX_COMPRESSED_BYTES), (notices[0], MAX_NOTICE_BYTES)):
        result[name] = get(name, limit)
        if source is not None:
            (staging / name).write_bytes(result[name])
    if len(result[checksums[0]]) != checksums[1] or _sha(result[checksums[0]]) != checksums[2]:
        raise PackageError("SHA256SUMS does not match the trusted manifest")
    for name, size, digest in (compressed, notices):
        if len(result[name]) != size or _sha(result[name]) != digest:
            raise PackageError(f"asset integrity check failed: {name}")
    _verify_checksums(result[checksums[0]], compressed, notices)
    return result


def _expand_database(compressed: bytes, destination: Path, expected: tuple[str, int, str]) -> None:
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(compressed), mode="rb") as stream:
            size = 0
            digest = hashlib.sha256()
            with destination.open("wb") as output:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > expected[1] or size > MAX_EXPANDED_BYTES:
                        raise PackageError("expanded database exceeds its declared byte count")
                    digest.update(chunk)
                    output.write(chunk)
            if size != expected[1] or digest.hexdigest() != expected[2]:
                raise PackageError("expanded database integrity check failed")
    except (OSError, EOFError) as exc:
        raise PackageError(f"compressed database is invalid: {exc}") from exc


def _active_package(root: Path) -> tuple[Path, dict[str, Any]]:
    pointer = root / "active.json"
    if pointer.is_symlink() or not pointer.is_file():
        raise PackageError("no index is installed")
    try:
        state = json.loads(pointer.read_text(encoding="utf-8"))
        tag = state["release_tag"]
        digest = state["manifest_sha256"]
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise PackageError(f"active index pointer is invalid: {exc}") from exc
    if not isinstance(tag, str) or not _TAG.fullmatch(tag) or not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise PackageError("active index pointer is invalid")
    packages_dir = root / "packages"
    if packages_dir.is_symlink():
        raise PackageError("installed package directory may not be a symlink")
    package_dir = packages_dir / tag
    raw_manifest = _read_bounded(package_dir / MANIFEST_NAME, MAX_MANIFEST_BYTES, "installed manifest")
    manifest = _validate_manifest(raw_manifest, digest, tag)
    _validate_installed_assets(package_dir, manifest)
    return package_dir, manifest


def _validate_installed_assets(package_dir: Path, manifest: dict[str, Any]) -> Path:
    assets = manifest["_validated_assets"]
    expected_names = {MANIFEST_NAME, assets["checksums"][0], assets["compressed"][0], assets["expanded"][0], assets["notices"][0]}
    try:
        children = list(package_dir.iterdir())
    except OSError as exc:
        raise PackageError(f"installed package is unavailable: {exc}") from exc
    if {child.name for child in children} != expected_names or any(child.is_symlink() for child in children):
        raise PackageError("installed package contains missing or unexpected files")
    checksum_data = _read_bounded(package_dir / assets["checksums"][0], MAX_MANIFEST_BYTES, "SHA256SUMS")
    if len(checksum_data) != assets["checksums"][1] or _sha(checksum_data) != assets["checksums"][2]:
        raise PackageError("installed SHA256SUMS does not match the manifest")
    compressed_data = _read_bounded(package_dir / assets["compressed"][0], MAX_COMPRESSED_BYTES, "compressed database")
    notices_data = _read_bounded(package_dir / assets["notices"][0], MAX_NOTICE_BYTES, "third-party notices")
    if len(compressed_data) != assets["compressed"][1] or _sha(compressed_data) != assets["compressed"][2]:
        raise PackageError("installed compressed database does not match the manifest")
    if len(notices_data) != assets["notices"][1] or _sha(notices_data) != assets["notices"][2]:
        raise PackageError("installed notices do not match the manifest")
    _verify_checksums(checksum_data, assets["compressed"], assets["notices"])
    db_path = package_dir / assets["expanded"][0]
    if db_path.is_symlink() or not db_path.is_file() or db_path.stat().st_size != assets["expanded"][1]:
        raise PackageError("installed database is missing or has the wrong size")
    if _file_sha(db_path) != assets["expanded"][2]:
        raise PackageError("installed database digest does not match the manifest")
    _validate_database(db_path, manifest)
    return db_path


def install_index(
    tag: str,
    manifest_sha256: str,
    *,
    data_dir: str | os.PathLike[str] | None = None,
    offline_dir: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """Install one explicitly pinned release from GitHub or local release files."""
    if not isinstance(tag, str) or not _TAG.fullmatch(tag):
        raise PackageError("an exact index release tag is required")
    root = Path(data_dir).expanduser() if data_dir is not None else Path.home() / ".local/share/mcp-dealii"
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise PackageError("installation root may not be a symlink")
    staging = Path(tempfile.mkdtemp(prefix=".index-install-", dir=root))
    try:
        if offline_dir is None:
            raw_manifest = _download(_release_url(tag, MANIFEST_NAME), staging / MANIFEST_NAME, MAX_MANIFEST_BYTES)
        else:
            raw_manifest = _read_bounded(Path(offline_dir).expanduser() / MANIFEST_NAME, MAX_MANIFEST_BYTES, MANIFEST_NAME)
            (staging / MANIFEST_NAME).write_bytes(raw_manifest)
        manifest = _validate_manifest(raw_manifest, manifest_sha256, tag)
        packages_dir = root / "packages"
        if packages_dir.is_symlink():
            raise PackageError("package directory may not be a symlink")
        package_dir = packages_dir / tag
        if package_dir.is_symlink():
            raise PackageError("release installation may not be a symlink")
        if package_dir.exists():
            existing_manifest = _read_bounded(package_dir / MANIFEST_NAME, MAX_MANIFEST_BYTES, "installed manifest")
            if _sha(existing_manifest) != manifest_sha256.lower():
                raise PackageError("immutable release tag is already installed with another manifest")
            database = _validate_installed_assets(package_dir, manifest)
        else:
            assets = _load_assets(
                tag,
                manifest,
                Path(offline_dir).expanduser() if offline_dir is not None else None,
                staging,
            )
            expanded = manifest["_validated_assets"]["expanded"]
            _expand_database(assets[manifest["_validated_assets"]["compressed"][0]], staging / expanded[0], expanded)
            _validate_database(staging / expanded[0], manifest)
            (root / "packages").mkdir(exist_ok=True)
            os.replace(staging, package_dir)
            database = package_dir / expanded[0]
        fd, pointer_name = tempfile.mkstemp(prefix=".active-", suffix=".json.tmp", dir=root)
        pointer_tmp = Path(pointer_name)
        with os.fdopen(fd, "w", encoding="utf-8") as pointer_stream:
            pointer_stream.write(
                json.dumps({"release_tag": tag, "manifest_sha256": manifest_sha256.lower()}, sort_keys=True)
            )
            pointer_stream.flush()
            os.fsync(pointer_stream.fileno())
        os.replace(pointer_tmp, root / "active.json")
        return {"installation_path": str(database), "installed_version": tag, "snapshot": manifest["snapshot_id"]}
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def inspect_installed(data_dir: str | os.PathLike[str] | None = None) -> dict[str, str]:
    """Validate and report the active local index without network access."""
    root = Path(data_dir).expanduser() if data_dir is not None else Path.home() / ".local/share/mcp-dealii"
    package_dir, manifest = _active_package(root)
    database = _validate_installed_assets(package_dir, manifest)
    return {
        "installation_path": str(database),
        "installed_version": manifest["release_tag"],
        "snapshot": manifest["snapshot_id"],
        "package_id": manifest["package_id"],
    }
