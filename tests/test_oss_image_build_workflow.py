"""Public image-build workflow template: export mapping, pins, and triggers."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import factory.export_pipeline as ep

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = REPO / "ops" / "oss" / "image-build.yml"
PRIVATE_WF = REPO / ".github" / "workflows" / "image-build.yml"
SMOKE = REPO / "scripts" / "cell-images-smoke.sh"

REQUIRED_PATHS = (
    "deploy/cell/images/worker/Dockerfile",
    "deploy/cell/images/stub-model/Dockerfile",
    "deploy/cell/images/worker/requirements.txt",
    "scripts/cell-images-build.sh",
    "scripts/cell-images-smoke.sh",
    "ops/oss/image-build.yml",
    ".github/workflows/image-build.yml",
)


def test_template_is_exported_and_kept_in_sync():
    assert (
        "ops/oss/image-build.yml",
        ".github/workflows/image-build.yml",
    ) in ep.EXPORT_TEMPLATES
    assert TEMPLATE.is_file()
    assert PRIVATE_WF.is_file()
    assert PRIVATE_WF.read_text(encoding="utf-8") == TEMPLATE.read_text(encoding="utf-8")


def test_workflow_is_least_privilege_and_sha_pinned():
    text = TEMPLATE.read_text(encoding="utf-8")
    assert "permissions:" in text
    assert "contents: read" in text
    assert "contents: write" not in text
    assert "id-token" not in text
    assert "secrets." not in text
    assert "${{ secrets" not in text
    uses = re.findall(r"(?m)^\s+- uses:\s*(\S+)", text)
    assert uses
    for ref in uses:
        assert re.search(r"@[0-9a-f]{40}$", ref), ref


def test_workflow_triggers_and_reuses_build_script():
    text = TEMPLATE.read_text(encoding="utf-8")
    assert "pull_request:" in text
    assert "push:" in text
    assert "branches: [main]" in text
    assert "schedule:" in text
    assert "cron:" in text
    for path in REQUIRED_PATHS:
        assert path in text, path
    assert "scripts/cell-images-build.sh --build --only" in text
    assert "scripts/cell-images-smoke.sh" in text
    assert "CELL_IMAGES_REQUIRE_DOCKER" in text


def test_smoke_script_usage_and_missing_dockerfile(tmp_path):
    r = subprocess.run(["bash", str(SMOKE)], capture_output=True, text=True, timeout=10)
    assert r.returncode == 64
    missing = tmp_path / "no.Dockerfile"
    r = subprocess.run(
        ["bash", str(SMOKE), "factory-stub-model:local", str(missing)],
        capture_output=True, text=True, timeout=10,
    )
    assert r.returncode == 64
    assert "not found" in r.stderr
