from __future__ import annotations

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


def _read(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def test_all_workflow_actions_use_full_commit_pins_and_read_only_defaults():
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        refs = [
            ref for ref in re.findall(r"^\s*uses:\s*([^\s]+)", text, re.MULTILINE)
            if not ref.startswith("./")
        ]
        assert refs, path.name
        assert all(re.fullmatch(r"[^@\s]+@[0-9a-f]{40}", ref) for ref in refs), (path.name, refs)
        assert "pull_request_target:" not in text
        assert re.search(r"^permissions:\s*\n\s+contents:\s+read\s*$", text, re.MULTILINE)
        assert "persist-credentials: false" in text


def test_ci_is_fast_locked_synthetic_and_secret_free():
    text = _read("ci.yml")
    assert "pull_request:" in text
    assert "workflow_dispatch:" in text
    assert 'python-version: ["3.11", "3.14"]' in text
    assert "uv sync --locked --extra test" in text
    assert "python -m pytest -q -rs tests/unit" in text
    assert "python -m pytest -q tests/workflows" in text
    assert "uv build" in text and "doctor" in text
    assert "Build and query an offline synthetic index" in text
    assert "No private input" in text or "Pinned producer/input integration tests run" in text
    assert "secrets." not in text


def test_build_workflow_is_trusted_reusable_and_hands_off_verified_data():
    text = _read("build-index.yml")
    assert "workflow_call:" in text and "workflow_dispatch:" in text and "schedule:" in text
    assert "options: [pilot-980]" in text
    assert "dry_run:" in text
    assert "github.ref == 'refs/heads/main'" in text
    assert "packages: read" in text
    assert "case \"$DEPENDENCY_IMAGE\"" in text
    assert "case \"$PROFILE\"" not in text
    assert "scripts/produce_pilot_inputs.py prepare" in text
    assert "verify-inputs" in text
    assert "MCP_DEALII_DEALII_REPO" in text
    assert "python -m pytest -q -rs" in text
    assert "mcp-dealii build --profile pilot" in text
    assert "mcp-dealii inspect --index build/pilot" in text
    assert "mcp-dealii search --index build/pilot" in text
    assert 'inspection["counts"]["entity"] == 546' in text
    assert "candidate_sha256" in text and "clean-consumer:" in text
    assert "actions/download-artifact@" in text
    assert "persist-credentials: false" in text
    assert "pull_request:" not in text
    assert "always()" not in text
    assert "cancel-in-progress: false" not in text


def test_release_is_same_run_main_only_and_fails_closed_before_publication():
    text = _read("release-index.yml")
    assert "workflow_dispatch:" in text
    assert "pull_request:" not in text and "schedule:" not in text
    assert "uses: ./.github/workflows/build-index.yml" in text
    assert "dependency_image: published" in text
    assert "github.ref == 'refs/heads/main'" in text
    assert "needs.tested-candidate.outputs.build_commit" in text
    assert "needs.tested-candidate.outputs.candidate_sha256" in text
    assert "cancel-in-progress: false" in text
    assert "contents: write" in text
    assert "refusing to overwrite existing $label $TAG" in text
    assert "cannot safely check" in text
    assert "reviewed THIRD-PARTY-NOTICES.md is missing" in text
    assert "gh release create" not in text
    assert "gh release upload" not in text
