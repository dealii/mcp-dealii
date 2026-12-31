#!/usr/bin/env python3
"""Prepare and verify the immutable pilot-980 producer inputs.

The prepare command creates fresh temporary source checkouts at locked commits,
builds the py-dealii wheels and installed image on Linux amd64, and exports the
seven-file input profile. It never writes to a caller's producer checkout.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PROFILE = ROOT / "profiles" / "pilot-980.json"
HEX40 = re.compile(r"[0-9a-f]{40}\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")


class ProducerError(RuntimeError):
    """An invalid source lock, input set, or producer command."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_profile(path: Path) -> dict[str, Any]:
    profile = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(profile, dict) or profile.get("profile_id") != "pilot-980":
        raise ProducerError("unsupported or malformed profile")
    if profile.get("source_lock_version") != 1:
        raise ProducerError("unsupported source lock version")
    for name in ("deal.II", "py-dealii", "code-gallery"):
        producer = profile.get("producers", {}).get(name, {})
        if not HEX40.fullmatch(producer.get("commit", "")):
            raise ProducerError(f"{name} lock must contain a full commit SHA")
    if profile["dependency_image"].get("platform") != "linux/amd64":
        raise ProducerError("pilot image platform must remain linux/amd64")
    return profile


def checksum_entries(path: Path, expected_files: list[str]) -> list[tuple[str, str]]:
    rows = []
    for line_number, line in enumerate(path.read_text(encoding="ascii").splitlines(), 1):
        match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9_.-]+)", line)
        if match is None:
            raise ProducerError(f"invalid checksum line {line_number}")
        rows.append((match.group(2), match.group(1)))
    names = [name for name, _ in rows]
    if names != expected_files:
        raise ProducerError("SHA256SUMS does not list exactly the profile files in locked order")
    return rows


def verify_envelope(path: Path, revision: str, kind: str, distribution: str) -> dict[str, Any]:
    envelope = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(envelope, dict) or not isinstance(envelope.get("document"), str):
        raise ProducerError(f"{path.name}: expected a document-string envelope")
    document = envelope["document"]
    actual = sha256(document.encode("utf-8"))
    if envelope.get("sha256") != actual:
        raise ProducerError(f"{path.name}: document digest mismatch")
    decoded = json.loads(document)
    if (decoded.get("schema") != 1 or decoded.get("revision") != revision
            or decoded.get("kind") != kind or decoded.get("distribution") != distribution):
        raise ProducerError(f"{path.name}: schema or producer pin mismatch")
    return decoded


def verify_inputs(profile: dict[str, Any], directory: Path) -> dict[str, Any]:
    files = profile["input_files"]
    entries = list(directory.iterdir())
    found = {item.name for item in entries if item.is_file()}
    if any(not item.is_file() for item in entries):
        raise ProducerError("input directory cannot contain subdirectories or special files")
    if found != set(files) | {"SHA256SUMS"}:
        raise ProducerError(f"input directory must contain exactly the seven files and SHA256SUMS; found {sorted(found)}")
    rows = checksum_entries(directory / "SHA256SUMS", files)
    input_digests = {}
    for name, expected in rows:
        actual = sha256((directory / name).read_bytes())
        if actual != expected:
            raise ProducerError(f"checksum mismatch: {name}")
        input_digests[name] = actual

    py_revision = profile["producers"]["py-dealii"]["commit"]
    verify_envelope(directory / "runtime.json", py_revision, "runtime", "py-dealii")
    verify_envelope(directory / "compiler.json", py_revision, "compiler", "dealii-ufl")
    upstream = json.loads((directory / "upstream.json").read_text(encoding="utf-8"))
    locked = profile["producers"]
    if upstream.get("tutorial_commit") != locked["deal.II"]["commit"]:
        raise ProducerError("upstream.json deal.II commit does not match source lock")
    if upstream.get("tutorial_revision") != locked["deal.II"]["tag"]:
        raise ProducerError("upstream.json deal.II tag does not match source lock")
    if upstream.get("gallery_revision") != locked["code-gallery"]["commit"]:
        raise ProducerError("upstream.json Gallery commit does not match source lock")
    tutorials = json.loads((directory / "tutorials.json").read_text(encoding="utf-8"))
    if tutorials.get("schema_version") != 1 or not isinstance(tutorials.get("entries"), list):
        raise ProducerError("tutorials.json schema mismatch")
    counts = {"tutorial": 0, "gallery": 0, "published_python_paths": 0}
    for entry in tutorials["entries"]:
        collection = entry.get("collection")
        if collection not in {"tutorial", "gallery"}:
            raise ProducerError("tutorials.json contains an unknown collection")
        counts[collection] += 1
        if collection == "tutorial" and entry.get("status") == "published" and entry.get("python"):
            counts["published_python_paths"] += 1
    if counts != profile["expected_counts"]:
        raise ProducerError(f"tutorial catalog counts differ from the locked pilot: {counts}")
    return {"input_sha256": input_digests, "counts": counts}


def run(command: list[str], *, cwd: Path | None = None, capture: bool = False) -> str:
    try:
        result = subprocess.run(command, cwd=cwd, check=True, text=True,
                                stdout=subprocess.PIPE if capture else None,
                                stderr=subprocess.PIPE if capture else None)
    except FileNotFoundError as exc:
        raise ProducerError(f"required command is unavailable: {command[0]}") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise ProducerError(f"command failed ({exc.returncode}): {' '.join(command)}\n{detail}") from exc
    return result.stdout.strip() if capture else ""


def fetch_checkout(url: str, commit: str, directory: Path) -> Path:
    run(["git", "clone", "--filter=blob:none", "--no-checkout", url, str(directory)])
    run(["git", "-C", str(directory), "fetch", "--depth", "1", "origin", commit])
    run(["git", "-C", str(directory), "checkout", "--detach", "FETCH_HEAD"])
    actual = run(["git", "-C", str(directory), "rev-parse", "HEAD"], capture=True)
    if actual != commit:
        raise ProducerError(f"checkout revision mismatch for {url}: {actual}")
    return directory


def image_info(reference: str) -> dict[str, Any]:
    raw = run(["docker", "image", "inspect", reference], capture=True)
    info = json.loads(raw)[0]
    if info.get("Os") != "linux" or info.get("Architecture") != "amd64":
        raise ProducerError("producer image must be linux/amd64")
    return {"id": info["Id"], "os": info["Os"], "architecture": info["Architecture"],
            "repo_digests": sorted(info.get("RepoDigests") or [])}


def _local_dependency_image(py_checkout: Path, profile: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    recipe = py_checkout / ".github" / "dependencies"
    dockerfile = recipe / "Dockerfile"
    requirements = recipe / "requirements.lock"
    text = dockerfile.read_text(encoding="utf-8")
    base = re.search(r"^ARG BASE_IMAGE=(\S+)", text, re.M)
    uv_base = re.search(r"^FROM (\S+) AS uv", text, re.M)
    if base is None or uv_base is None or "@sha256:" not in base[1] or "@sha256:" not in uv_base[1]:
        raise ProducerError("dependency recipe must use pinned base image digests")
    recipe_hash = sha256(dockerfile.read_bytes() + b"\0" + requirements.read_bytes())
    local_tag = f"mcp-dealii-py-dealii-deps:{profile['producers']['py-dealii']['commit'][:12]}"
    run(["docker", "build", "--platform", "linux/amd64", "--file", str(dockerfile),
         "--build-arg", f"BASE_IMAGE={base[1]}", "--tag", local_tag, str(recipe)])
    info = image_info(local_tag)
    return local_tag, {"image_id": info["id"], "base_image": base[1], "uv_image": uv_base[1],
                       "recipe_sha256": recipe_hash, "architecture": info["architecture"]}


def _container_exports(py_checkout: Path, dealii_checkout: Path, output: Path,
                       profile: dict[str, Any], image_reference: str, receipt: dict[str, Any]) -> None:
    expected_image = profile["dependency_image"]["reference"]
    if image_reference == "published":
        run(["docker", "pull", "--platform", "linux/amd64", expected_image])
        base_reference = expected_image
        base_info = image_info(expected_image)
        pinned_digest = expected_image.rsplit("@", 1)[1]
        if not any(item.endswith(pinned_digest) for item in base_info["repo_digests"]):
            raise ProducerError("pulled dependency image lacks the exact locked repository digest")
        image_mode = {"mode": "published-pinned", "base": expected_image, "image": base_info}
    else:
        base_reference, fallback_info = _local_dependency_image(
            py_checkout, profile)
        image_mode = {"mode": "local-rebuild", "base": base_reference, **fallback_info}

    dockerfile = py_checkout / "docker" / "Dockerfile"
    image_tag = f"mcp-dealii-py-dealii-installed:{profile['producers']['py-dealii']['commit'][:12]}"
    run(["docker", "build", "--platform", "linux/amd64", "--target", "installed",
         "--file", str(dockerfile), "--build-arg", f"BASE_IMAGE={base_reference}",
         "--tag", image_tag, str(py_checkout)])
    installed = image_info(image_tag)
    if image_mode["mode"] == "published-pinned":
        image_mode["installed_image"] = installed
    else:
        image_mode["installed_image_id"] = installed["id"]
    version_probe = (
        "import importlib.metadata as m,json,platform; "
        "names=['py-dealii','dealii-ufl','fenics-ufl','numpy']; "
        "print(json.dumps({'python':platform.python_version(),'platform':platform.platform(),"
        "'packages':{n:m.version(n) for n in names}}))"
    )
    versions = run(["docker", "run", "--rm", "--platform", "linux/amd64", "--network", "none",
                    "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m",
                    "--entrypoint", "python", image_tag, "-c", version_probe], capture=True)
    try:
        image_mode["installed_versions"] = json.loads(versions)
    except json.JSONDecodeError as exc:
        raise ProducerError("installed image version probe returned malformed JSON") from exc
    receipt["container"] = image_mode

    wheels_tag = f"mcp-dealii-py-dealii-wheels:{profile['producers']['py-dealii']['commit'][:12]}"
    run(["docker", "build", "--platform", "linux/amd64", "--target", "wheels",
         "--file", str(dockerfile), "--build-arg", f"BASE_IMAGE={base_reference}",
         "--tag", wheels_tag, str(py_checkout)])
    container_id = run(["docker", "create", wheels_tag], capture=True)
    with tempfile.TemporaryDirectory(prefix="mcp-dealii-wheels-", dir=output.parent) as wheel_temp:
        wheels_dir = Path(wheel_temp)
        try:
            run(["docker", "cp", f"{container_id}:/home/dealii/wheels/.", str(wheels_dir)])
        finally:
            run(["docker", "rm", container_id], capture=True)
        wheel_files = sorted(file for file in wheels_dir.iterdir() if file.is_file() and file.suffix == ".whl")
        if len(wheel_files) != 2:
            raise ProducerError(f"expected exactly two built wheels, got {len(wheel_files)}")
        receipt["wheels"] = {file.name: sha256(file.read_bytes()) for file in wheel_files}

    common = ["docker", "run", "--rm", "--platform", "linux/amd64", "--network", "none",
              "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
              "--mount", f"type=bind,src={py_checkout},dst=/py-dealii,readonly",
              "--mount", f"type=bind,src={output},dst=/out"]
    pyrev = profile["producers"]["py-dealii"]["commit"]
    run(common + ["--workdir", "/py-dealii", "--entrypoint", "python", image_tag,
                  "/py-dealii/scripts/generate_api_reference.py", "--package", "all",
                  "--revision", pyrev, "--output", "/out"])
    # tutorial_catalog writes JSON to stdout; retain that output on the host
    # without giving the container a writable source mount.
    tutorials = run(common + ["--workdir", "/py-dealii", "--entrypoint", "python", image_tag,
                              "/py-dealii/scripts/tutorial_catalog.py"], capture=True)
    (output / "tutorials.json").write_text(tutorials + "\n", encoding="utf-8")
    shutil.copyfile(py_checkout / "scripts" / "dimension_capabilities.json", output / "dimension_capabilities.json")
    shutil.copyfile(py_checkout / "site" / "catalog" / "upstream.json", output / "upstream.json")
    shutil.copyfile(dealii_checkout / "examples" / "step-6" / "step-6.cc", output / "step-6.cc")
    shutil.copyfile(py_checkout / "examples" / "step6" / "step6.py", output / "step6.py")


def write_sums(directory: Path, files: list[str]) -> None:
    lines = [f"{sha256((directory / name).read_bytes())}  {name}" for name in files]
    (directory / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="ascii")


def prepare(profile: dict[str, Any], output: Path, receipt_path: Path, dependency_image: str,
            build_commit: str) -> dict[str, Any]:
    if not HEX40.fullmatch(build_commit):
        raise ProducerError("build commit must be a full 40-character SHA")
    if output.exists() and any(output.iterdir()):
        raise ProducerError("output directory must be absent or empty")
    output.mkdir(parents=True, exist_ok=True)
    receipt: dict[str, Any] = {
        "profile_id": profile["profile_id"],
        "snapshot_id": profile["snapshot_id"],
        "release_tag": profile["release_tag"],
        "source_lock_version": profile["source_lock_version"],
        "database_schema_version": profile["database_schema_version"],
        "mcp_dealii_build_commit": build_commit,
        "producer_commits": {name: info["commit"] for name, info in profile["producers"].items() if "commit" in info},
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    with tempfile.TemporaryDirectory(prefix="mcp-dealii-producer-") as temporary:
        work = Path(temporary)
        dealii = profile["producers"]["deal.II"]
        pydeal = profile["producers"]["py-dealii"]
        dealii_checkout = fetch_checkout(dealii["repository"], dealii["commit"], work / "dealii")
        tag_commit = run(["git", "-C", str(dealii_checkout), "rev-parse", f"{dealii['tag']}^{{commit}}"], capture=True)
        if tag_commit != dealii["commit"]:
            raise ProducerError("deal.II release tag does not resolve to the locked commit")
        py_checkout = fetch_checkout(pydeal["repository"], pydeal["commit"], work / "py-dealii")
        receipt["source_tree"] = {
            "deal.II": {"commit": dealii["commit"], "tag": dealii["tag"]},
            "py-dealii": {"commit": pydeal["commit"]},
        }
        _container_exports(py_checkout, dealii_checkout, output, profile, dependency_image, receipt)
    write_sums(output, profile["input_files"])
    receipt.update(verify_inputs(profile, output))
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    verify = subparsers.add_parser("verify-inputs", help="offline validation of an existing seven-file profile")
    verify.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    verify.add_argument("--input", type=Path, required=True)
    prepare_parser = subparsers.add_parser("prepare", help="fetch pinned sources and produce the seven inputs")
    prepare_parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    prepare_parser.add_argument("--output", type=Path, required=True)
    prepare_parser.add_argument("--receipt", type=Path, required=True)
    prepare_parser.add_argument("--dependency-image", choices=("published", "local-rebuild"), default="published")
    prepare_parser.add_argument("--build-commit", default=os.environ.get("GITHUB_SHA", ""))
    args = parser.parse_args(argv)
    try:
        profile = load_profile(args.profile)
        if args.command == "verify-inputs":
            print(json.dumps(verify_inputs(profile, args.input), sort_keys=True))
        else:
            result = prepare(profile, args.output, args.receipt, args.dependency_image, args.build_commit)
            print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, ProducerError, json.JSONDecodeError) as exc:
        print(f"producer: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
