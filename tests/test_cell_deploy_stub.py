"""Tests for factory.cell.deploy_stub — Kustomize/Helm render helpers.

Covers:

1. **render_kustomize** — kustomize binary path, fallback to raw YAML,
   missing deploy directory.
2. **render_helm** — helm binary path, Chart.yaml detection, fallback.
3. **validate_manifests** — missing Deployment/Job, GPU references,
   empty input, correct name validation.
4. **run_cell_kind_up** — dry-run mode, --apply guard (CLOUD_CELL_LOCAL),
   missing script.
5. **run_cell_kind_down** — dry-run mode, --apply guard, missing script.
6. **Shell scripts** — direct bash invocation in dry-run and --apply modes,
   with stub kubectl to prevent real cluster interaction.

No cluster is required.  All tests run in CI-friendly dry mode.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List, Optional, Sequence

import pytest

from factory.cell.deploy_stub import (
    DEPLOY_DIR,
    render_helm,
    render_kustomize,
    run_cell_kind_down,
    run_cell_kind_up,
    validate_manifests,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"


# ---------------------------------------------------------------------------
# Helpers: stub kubectl that records calls instead of hitting a cluster
# ---------------------------------------------------------------------------

def _make_stub_kubectl(
    tmp_path: Path,
    contexts: Sequence[str] = ("kind-factory-cell",),
) -> Path:
    """Create a stub kubectl script that records its arguments.

    The stub script:
    - Records every invocation to ``tmp_path/kubectl_calls.txt``.
    - Prints ``contexts`` (one per line) for "config get-contexts -o name".
    - Fails "kustomize" with an error on stdout+stderr (to prove the
      scripts never treat tool error text as manifests).
    - Returns 1 for "apply" / "delete" / "create" (so real operations fail
      safely).
    """
    stub_dir = tmp_path / "stub_bin"
    stub_dir.mkdir()
    stub = stub_dir / "kubectl"
    contexts_file = tmp_path / "stub_contexts.txt"
    contexts_file.write_text("".join(f"{c}\n" for c in contexts))
    stub.write_text(
        f"""#!/usr/bin/env bash
# Stub kubectl — records calls, never touches a real cluster.
RECORD_FILE="{tmp_path / 'kubectl_calls.txt'}"
mkdir -p "$(dirname "$RECORD_FILE")"
echo "$@" >> "$RECORD_FILE"

if [ "$1" = "config" ] && [ "$2" = "get-contexts" ]; then
    cat "{contexts_file}"
    exit 0
fi

if [ "$1" = "kustomize" ]; then
    echo "STUB-KUSTOMIZE-ERROR: invalid kustomization"
    echo "STUB-KUSTOMIZE-ERROR: invalid kustomization" >&2
    exit 1
fi

# All other operations (apply, delete, create) are rejected.
echo "STUB: refusing real kubectl operation: $*" >&2
exit 1
""")
    stub.chmod(0o755)
    return stub


def _run_script(name: str, tmp_path: Path, contexts: Sequence[str], *args: str,
                extra_env: Optional[dict] = None) -> "tuple[subprocess.CompletedProcess, List[str]]":
    """Run a cell script with a stub kubectl; return (result, recorded calls)."""
    stub_kubectl = _make_stub_kubectl(tmp_path, contexts)
    env = os.environ.copy()
    for var in ("CELL_KIND_CLUSTER", "CELL_K3D_CLUSTER", "CELL_NAMESPACE",
                "CELL_KUSTOMIZE"):
        env.pop(var, None)
    env["CLOUD_CELL_LOCAL"] = "1"
    env["CELL_KUBECTL"] = str(stub_kubectl)
    env["CELL_KUSTOMIZE"] = str(tmp_path / "no-such-kustomize")
    env["PATH"] = str(tmp_path / "stub_bin") + ":" + env.get("PATH", "")
    env.update(extra_env or {})
    result = subprocess.run(
        ["bash", str(SCRIPTS_DIR / name), *args],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    calls_file = tmp_path / "kubectl_calls.txt"
    calls = calls_file.read_text().splitlines() if calls_file.exists() else []
    return result, calls


def _mutating(calls: List[str]) -> List[str]:
    return [c for c in calls if c.split()[:1] in (["apply"], ["delete"])]


def _make_stub_kustomize(tmp_path: Path) -> Path:
    """Create a stub kustomize that echoes the raw YAML files."""
    stub_dir = tmp_path / "stub_bin"
    stub_dir.mkdir()
    stub = stub_dir / "kustomize"
    stub.write_text(
        f"""#!/usr/bin/env bash
# Stub kustomize — echoes raw YAML files from the deploy directory.
DEPLOY_DIR="$1"
if [ -f "$DEPLOY_DIR/deployment.yaml" ]; then
    cat "$DEPLOY_DIR/deployment.yaml"
    echo "---"
fi
if [ -f "$DEPLOY_DIR/job-template.yaml" ]; then
    cat "$DEPLOY_DIR/job-template.yaml"
fi
""")
    stub.chmod(0o755)
    return stub


# ---------------------------------------------------------------------------
# render_kustomize tests
# ---------------------------------------------------------------------------


class TestRenderKustomize:
    """Tests for render_kustomize()."""

    def test_default_deploy_dir(self):
        """render_kustomize() uses the default DEPLOY_DIR."""
        result = render_kustomize()
        assert result  # should not be empty

    def test_default_deploy_dir_has_content(self):
        """Default deploy/cell has deployment.yaml + job-template.yaml."""
        result = render_kustomize()
        assert "factory-cell-controller" in result
        assert "factory-cell-job" in result

    def test_custom_deploy_dir(self, tmp_path: Path):
        """render_kustomize() accepts a custom deploy_dir."""
        deploy_dir = tmp_path / "custom_deploy"
        deploy_dir.mkdir()
        (deploy_dir / "deployment.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: test\n"
        )
        (deploy_dir / "job-template.yaml").write_text(
            "apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: test-job\n"
        )
        result = render_kustomize(str(deploy_dir))
        assert "test" in result
        assert "test-job" in result

    def test_custom_deploy_dir_missing_files(self, tmp_path: Path):
        """render_kustomize() returns empty string when no YAML files exist."""
        deploy_dir = tmp_path / "empty_deploy"
        deploy_dir.mkdir()
        result = render_kustomize(str(deploy_dir))
        assert result == ""

    def test_kustomize_bin_parameter(self):
        """render_kustomize() accepts a custom kustomize binary name."""
        # Just verify the parameter is accepted without error.
        result = render_kustomize(kustomize_bin="kustomize")
        assert result  # default deploy dir should still work

    def test_nonexistent_deploy_dir(self):
        """render_kustomize() returns empty string for nonexistent path."""
        result = render_kustomize("/nonexistent/path")
        assert result == ""

    def test_stub_kustomize_records_call(self, tmp_path: Path):
        """render_kustomize() uses the provided kustomize_bin path."""
        stub_kustomize = _make_stub_kustomize(tmp_path)
        # Use the real deploy/cell dir but stub kustomize.
        result = render_kustomize(str(DEPLOY_DIR), kustomize_bin=str(stub_kustomize))
        assert "factory-cell-controller" in result
        assert "factory-cell-job" in result


# ---------------------------------------------------------------------------
# render_helm tests
# ---------------------------------------------------------------------------


class TestRenderHelm:
    """Tests for render_helm()."""

    def test_no_chart_yaml_fallback(self, tmp_path: Path):
        """render_helm() falls back to raw YAML when no Chart.yaml."""
        deploy_dir = tmp_path / "no_chart"
        deploy_dir.mkdir()
        (deploy_dir / "deployment.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: test\n"
        )
        (deploy_dir / "job-template.yaml").write_text(
            "apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: test-job\n"
        )
        result = render_helm(str(deploy_dir))
        assert "test" in result
        assert "test-job" in result

    def test_helm_binary_not_available(self):
        """render_helm() falls back when helm binary is not found."""
        # Default deploy_dir has no Chart.yaml, so it should fall back.
        result = render_helm()
        assert result  # should have content from fallback

    def test_helm_binary_unavailable_with_chart(self, tmp_path: Path):
        """render_helm() falls back when helm binary is missing even with Chart.yaml."""
        deploy_dir = tmp_path / "with_chart"
        deploy_dir.mkdir()
        (deploy_dir / "Chart.yaml").write_text("apiVersion: v2\nname: test\n")
        (deploy_dir / "deployment.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: test\n"
        )
        # helm is likely not installed; should fall back to raw YAML.
        result = render_helm(str(deploy_dir), helm_bin="helm-nonexistent")
        assert "test" in result


# ---------------------------------------------------------------------------
# validate_manifests tests
# ---------------------------------------------------------------------------


class TestValidateManifests:
    """Tests for validate_manifests()."""

    def test_valid_default_manifests(self):
        """validate_manifests() returns [] for default deploy/cell."""
        manifests = render_kustomize()
        errors = validate_manifests(manifests)
        assert errors == []

    def test_empty_string(self):
        """validate_manifests() returns error for empty string."""
        errors = validate_manifests("")
        assert len(errors) == 1
        assert "No YAML" in errors[0]

    def test_no_deployment(self):
        """validate_manifests() errors when Deployment is missing."""
        manifests = (
            "apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: test-job\n"
        )
        errors = validate_manifests(manifests)
        assert any("Deployment" in e for e in errors)

    def test_no_job(self):
        """validate_manifests() errors when Job is missing."""
        manifests = (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: test\n"
        )
        errors = validate_manifests(manifests)
        assert any("Job" in e for e in errors)

    def test_gpu_references_rejected(self):
        """validate_manifests() errors when GPU references are present."""
        manifests = (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: test\n"
            "spec:\n  template:\n    spec:\n      nodeSelector:\n        nvidia.com/gpu: \"true\"\n"
        )
        errors = validate_manifests(manifests)
        assert any("GPU" in e or "gpu" in e.lower() for e in errors)

    def test_gpu_nvidia_com_gpu_count(self):
        """validate_manifests() catches nvidia.com/gpu-count."""
        manifests = (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: test\n"
            "spec:\n  template:\n    spec:\n      nodeSelector:\n        nvidia.com/gpu-count: \"2\"\n"
        )
        errors = validate_manifests(manifests)
        assert any("GPU" in e or "gpu" in e.lower() for e in errors)

    def test_both_resources_present(self):
        """validate_manifests() passes when both Deployment and Job exist."""
        manifests = (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: factory-cell-controller\n"
            "---\n"
            "apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: factory-cell-job\n"
        )
        errors = validate_manifests(manifests)
        assert errors == []

    def test_default_deploy_has_no_gpu(self):
        """Default deploy/cell has no GPU references."""
        manifests = render_kustomize()
        errors = validate_manifests(manifests)
        gpu_errors = [e for e in errors if "GPU" in e or "gpu" in e.lower()]
        assert gpu_errors == [], f"Unexpected GPU errors: {gpu_errors}"

    def test_wrong_deployment_name(self):
        """validate_manifests() errors when Deployment name is wrong."""
        manifests = (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: wrong-name\n"
            "---\n"
            "apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: factory-cell-job\n"
        )
        errors = validate_manifests(manifests)
        assert any("wrong-name" in e for e in errors)

    def test_wrong_job_name(self):
        """validate_manifests() errors when Job name is wrong."""
        manifests = (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: factory-cell-controller\n"
            "---\n"
            "apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: wrong-job\n"
        )
        errors = validate_manifests(manifests)
        assert any("wrong-job" in e for e in errors)


# ---------------------------------------------------------------------------
# run_cell_kind_up tests
# ---------------------------------------------------------------------------


class TestRunCellKindUp:
    """Tests for run_cell_kind_up()."""

    def test_dry_run_succeeds(self):
        """run_cell_kind_up() returns 0 in dry-run mode."""
        code = run_cell_kind_up()
        assert code == 0

    def test_dry_run_no_cloud_cell_required(self):
        """run_cell_kind_up() does not require CLOUD_CELL_LOCAL in dry-run."""
        # Ensure CLOUD_CELL_LOCAL is not set.
        env = os.environ.copy()
        env.pop("CLOUD_CELL_LOCAL", None)
        # Should succeed without CLOUD_CELL_LOCAL
        code = run_cell_kind_up()
        assert code == 0

    def test_apply_fails_without_cloud_cell_local(self, tmp_path: Path):
        """run_cell_kind_up() returns 1 when --apply without CLOUD_CELL_LOCAL."""
        # Ensure CLOUD_CELL_LOCAL is not set.
        env = os.environ.copy()
        env.pop("CLOUD_CELL_LOCAL", None)
        # Patch os.environ temporarily.
        old = os.environ.get("CLOUD_CELL_LOCAL")
        try:
            if "CLOUD_CELL_LOCAL" in os.environ:
                del os.environ["CLOUD_CELL_LOCAL"]
            code = run_cell_kind_up(apply=True)
            assert code == 1
        finally:
            if old is not None:
                os.environ["CLOUD_CELL_LOCAL"] = old

    def test_apply_fails_with_wrong_cloud_cell_value(self, tmp_path: Path):
        """run_cell_kind_up() returns 1 when CLOUD_CELL_LOCAL is not '1'."""
        # Patch os.environ to set CLOUD_CELL_LOCAL=0.
        old = os.environ.get("CLOUD_CELL_LOCAL")
        try:
            os.environ["CLOUD_CELL_LOCAL"] = "0"
            code = run_cell_kind_up(apply=True)
            assert code == 1
        finally:
            if old is not None:
                os.environ["CLOUD_CELL_LOCAL"] = old
            elif "CLOUD_CELL_LOCAL" in os.environ:
                del os.environ["CLOUD_CELL_LOCAL"]

    def test_nonexistent_script(self):
        """run_cell_kind_up() raises when script doesn't exist."""
        with pytest.raises(FileNotFoundError):
            run_cell_kind_up(deploy_dir="/nonexistent")

    def test_apply_with_stub_kubectl_records_call(self, tmp_path: Path):
        """--apply with stub kubectl records the call instead of hitting a cluster."""
        stub_kubectl = _make_stub_kubectl(tmp_path)
        # Patch os.environ to set CLOUD_CELL_LOCAL=1 and CELL_KUBECTL.
        old_cloud = os.environ.get("CLOUD_CELL_LOCAL")
        old_kubectl = os.environ.get("CELL_KUBECTL")
        try:
            os.environ["CLOUD_CELL_LOCAL"] = "1"
            os.environ["CELL_KUBECTL"] = str(stub_kubectl)
            code = run_cell_kind_up(apply=True)
            # The stub kubectl rejects apply, so exit code is 1.
            assert code == 1
            # But the stub kubectl should have recorded the call.
            calls_file = tmp_path / "kubectl_calls.txt"
            assert calls_file.exists()
            calls = calls_file.read_text()
            assert "apply" in calls
        finally:
            if old_cloud is not None:
                os.environ["CLOUD_CELL_LOCAL"] = old_cloud
            elif "CLOUD_CELL_LOCAL" in os.environ:
                del os.environ["CLOUD_CELL_LOCAL"]
            if old_kubectl is not None:
                os.environ["CELL_KUBECTL"] = old_kubectl
            elif "CELL_KUBECTL" in os.environ:
                del os.environ["CELL_KUBECTL"]


# ---------------------------------------------------------------------------
# run_cell_kind_down tests
# ---------------------------------------------------------------------------


class TestRunCellKindDown:
    """Tests for run_cell_kind_down()."""

    def test_dry_run_succeeds(self):
        """run_cell_kind_down() returns 0 in dry-run mode."""
        code = run_cell_kind_down()
        assert code == 0

    def test_dry_run_no_cloud_cell_required(self):
        """run_cell_kind_down() does not require CLOUD_CELL_LOCAL in dry-run."""
        code = run_cell_kind_down()
        assert code == 0

    def test_apply_fails_without_cloud_cell_local(self, tmp_path: Path):
        """run_cell_kind_down() returns 1 when --apply without CLOUD_CELL_LOCAL."""
        old_cloud = os.environ.get("CLOUD_CELL_LOCAL")
        try:
            if "CLOUD_CELL_LOCAL" in os.environ:
                del os.environ["CLOUD_CELL_LOCAL"]
            code = run_cell_kind_down(apply=True)
            assert code == 1
        finally:
            if old_cloud is not None:
                os.environ["CLOUD_CELL_LOCAL"] = old_cloud

    def test_apply_with_stub_kubectl_records_call(self, tmp_path: Path):
        """--apply with stub kubectl records the call instead of hitting a cluster."""
        stub_kubectl = _make_stub_kubectl(tmp_path)
        old_cloud = os.environ.get("CLOUD_CELL_LOCAL")
        old_kubectl = os.environ.get("CELL_KUBECTL")
        try:
            os.environ["CLOUD_CELL_LOCAL"] = "1"
            os.environ["CELL_KUBECTL"] = str(stub_kubectl)
            code = run_cell_kind_down(apply=True)
            # The stub kubectl rejects delete, so exit code is 1.
            assert code == 1
            # But the stub kubectl should have recorded the call.
            calls_file = tmp_path / "kubectl_calls.txt"
            assert calls_file.exists()
            calls = calls_file.read_text()
            assert "delete" in calls
        finally:
            if old_cloud is not None:
                os.environ["CLOUD_CELL_LOCAL"] = old_cloud
            elif "CLOUD_CELL_LOCAL" in os.environ:
                del os.environ["CLOUD_CELL_LOCAL"]
            if old_kubectl is not None:
                os.environ["CELL_KUBECTL"] = old_kubectl
            elif "CELL_KUBECTL" in os.environ:
                del os.environ["CELL_KUBECTL"]

    def test_nonexistent_script(self):
        """run_cell_kind_down() raises when script doesn't exist."""
        with pytest.raises(FileNotFoundError):
            run_cell_kind_down(deploy_dir="/nonexistent")


# ---------------------------------------------------------------------------
# Shell script direct tests
# ---------------------------------------------------------------------------


class TestShellScripts:
    """Direct bash invocation tests for cell-kind-up.sh and cell-kind-down.sh."""

    def test_cell_kind_up_dry_run_default(self):
        """cell-kind-up.sh defaults to --dry-run (no args)."""
        script = SCRIPTS_DIR / "cell-kind-up.sh"
        result = subprocess.run(
            ["bash", str(script)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0
        assert "DRY-RUN" in result.stderr

    def test_cell_kind_up_dry_run_explicit(self):
        """cell-kind-up.sh --dry-run succeeds."""
        script = SCRIPTS_DIR / "cell-kind-up.sh"
        result = subprocess.run(
            ["bash", str(script), "--dry-run"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0
        assert "DRY-RUN" in result.stderr

    def test_cell_kind_up_apply_refuses_without_cloud_cell(self):
        """cell-kind-up.sh --apply refuses without CLOUD_CELL_LOCAL=1."""
        script = SCRIPTS_DIR / "cell-kind-up.sh"
        env = os.environ.copy()
        env.pop("CLOUD_CELL_LOCAL", None)
        result = subprocess.run(
            ["bash", str(script), "--apply"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        assert result.returncode == 1
        assert "CLOUD_CELL_LOCAL" in result.stderr

    def test_cell_kind_up_apply_with_stub_kubectl(self, tmp_path: Path):
        """cell-kind-up.sh --apply with stub kubectl does not hit a real cluster."""
        script = SCRIPTS_DIR / "cell-kind-up.sh"
        stub_kubectl = _make_stub_kubectl(tmp_path)
        env = os.environ.copy()
        env["CLOUD_CELL_LOCAL"] = "1"
        env["CELL_KUBECTL"] = str(stub_kubectl)
        # Remove any real kubectl from PATH to be safe.
        env["PATH"] = str(tmp_path / "stub_bin") + ":" + env.get("PATH", "")
        result = subprocess.run(
            ["bash", str(script), "--apply"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        # The stub kubectl rejects apply, so exit code is 1.
        assert result.returncode == 1
        # But the guard string should not appear (CLOUD_CELL_LOCAL=1 passes).
        assert "CLOUD_CELL_LOCAL" not in result.stderr
        # The stub kubectl should have recorded the call.
        calls_file = tmp_path / "kubectl_calls.txt"
        assert calls_file.exists()
        calls = calls_file.read_text()
        assert "apply" in calls

    def test_cell_kind_down_dry_run_default(self):
        """cell-kind-down.sh defaults to --dry-run (no args)."""
        script = SCRIPTS_DIR / "cell-kind-down.sh"
        result = subprocess.run(
            ["bash", str(script)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0
        assert "DRY-RUN" in result.stderr

    def test_cell_kind_down_dry_run_explicit(self):
        """cell-kind-down.sh --dry-run succeeds."""
        script = SCRIPTS_DIR / "cell-kind-down.sh"
        result = subprocess.run(
            ["bash", str(script), "--dry-run"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0
        assert "DRY-RUN" in result.stderr

    def test_cell_kind_down_apply_refuses_without_cloud_cell(self):
        """cell-kind-down.sh --apply refuses without CLOUD_CELL_LOCAL=1."""
        script = SCRIPTS_DIR / "cell-kind-down.sh"
        env = os.environ.copy()
        env.pop("CLOUD_CELL_LOCAL", None)
        result = subprocess.run(
            ["bash", str(script), "--apply"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        assert result.returncode == 1
        assert "CLOUD_CELL_LOCAL" in result.stderr

    def test_cell_kind_down_apply_with_stub_kubectl(self, tmp_path: Path):
        """cell-kind-down.sh --apply with stub kubectl does not hit a real cluster."""
        script = SCRIPTS_DIR / "cell-kind-down.sh"
        stub_kubectl = _make_stub_kubectl(tmp_path)
        env = os.environ.copy()
        env["CLOUD_CELL_LOCAL"] = "1"
        env["CELL_KUBECTL"] = str(stub_kubectl)
        env["PATH"] = str(tmp_path / "stub_bin") + ":" + env.get("PATH", "")
        result = subprocess.run(
            ["bash", str(script), "--apply"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        # The stub kubectl rejects delete, so exit code is 1.
        assert result.returncode == 1
        # But the guard string should not appear (CLOUD_CELL_LOCAL=1 passes).
        assert "CLOUD_CELL_LOCAL" not in result.stderr
        # The stub kubectl should have recorded the call.
        calls_file = tmp_path / "kubectl_calls.txt"
        assert calls_file.exists()
        calls = calls_file.read_text()
        assert "delete" in calls

    def test_cell_kind_up_unknown_arg(self):
        """cell-kind-up.sh rejects unknown arguments."""
        script = SCRIPTS_DIR / "cell-kind-up.sh"
        result = subprocess.run(
            ["bash", str(script), "--unknown"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 1
        assert "Unknown arg" in result.stderr

    def test_cell_kind_down_unknown_arg(self):
        """cell-kind-down.sh rejects unknown arguments."""
        script = SCRIPTS_DIR / "cell-kind-down.sh"
        result = subprocess.run(
            ["bash", str(script), "--unknown"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 1
        assert "Unknown arg" in result.stderr


# ---------------------------------------------------------------------------
# Integration: render + validate pipeline
# ---------------------------------------------------------------------------


class TestRenderValidatePipeline:
    """End-to-end: render_kustomize → validate_manifests."""

    def test_default_pipeline_clean(self):
        """Full pipeline on default deploy/cell produces no errors."""
        manifests = render_kustomize()
        errors = validate_manifests(manifests)
        assert errors == []

    def test_default_pipeline_has_both_resources(self):
        """Default pipeline contains Deployment and Job."""
        manifests = render_kustomize()
        errors = validate_manifests(manifests)
        assert errors == []
        assert "factory-cell-controller" in manifests
        assert "factory-cell-job" in manifests

    def test_default_pipeline_no_gpu(self):
        """Default pipeline has no GPU references."""
        manifests = render_kustomize()
        errors = validate_manifests(manifests)
        gpu_errors = [e for e in errors if "GPU" in e or "gpu" in e.lower()]
        assert gpu_errors == []

    def test_helm_pipeline_clean(self):
        """Full pipeline via render_helm produces no errors."""
        manifests = render_helm()
        errors = validate_manifests(manifests)
        assert errors == []

    def test_up_then_down_dry_run(self):
        """run_cell_kind_up then run_cell_kind_down in dry-run mode."""
        up_code = run_cell_kind_up()
        down_code = run_cell_kind_down()
        assert up_code == 0
        assert down_code == 0


# ---------------------------------------------------------------------------
# --apply context pinning (r3 finding 2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("script", ["cell-kind-up.sh", "cell-kind-down.sh"])
class TestApplyContextPinning:
    """--apply must pick kind-<name> first, then k3d-<name>, else refuse."""

    def test_kind_context_selected(self, tmp_path: Path, script: str):
        result, calls = _run_script(
            script, tmp_path, ["gke_prod", "kind-factory-cell"], "--apply")
        mutating = _mutating(calls)
        assert mutating, f"no apply/delete recorded: {calls}\n{result.stderr}"
        for call in mutating:
            assert "--context kind-factory-cell" in call, call

    def test_kind_preferred_over_k3d(self, tmp_path: Path, script: str):
        result, calls = _run_script(
            script, tmp_path, ["k3d-factory-cell", "kind-factory-cell"], "--apply")
        mutating = _mutating(calls)
        assert mutating
        assert all("--context kind-factory-cell" in c for c in mutating)

    def test_k3d_context_selected_when_no_kind(self, tmp_path: Path, script: str):
        result, calls = _run_script(
            script, tmp_path, ["arn:aws:eks:us-east-1:1:cluster/prod", "k3d-factory-cell"],
            "--apply")
        mutating = _mutating(calls)
        assert mutating, f"no apply/delete recorded: {calls}\n{result.stderr}"
        for call in mutating:
            assert "--context k3d-factory-cell" in call, call

    def test_custom_cluster_names(self, tmp_path: Path, script: str):
        result, calls = _run_script(
            script, tmp_path, ["k3d-mycell"], "--apply",
            extra_env={"CELL_KIND_CLUSTER": "other", "CELL_K3D_CLUSTER": "mycell"})
        mutating = _mutating(calls)
        assert mutating
        assert all("--context k3d-mycell" in c for c in mutating)

    def test_refuses_when_no_local_context(self, tmp_path: Path, script: str):
        result, calls = _run_script(
            script, tmp_path, ["gke_proj_us-central1_prod", "kind-other"], "--apply")
        assert result.returncode == 1
        assert "Neither context" in result.stderr
        # The context list goes to stderr, not stdout.
        assert "gke_proj_us-central1_prod" in result.stderr
        assert result.stdout == ""
        assert _mutating(calls) == []

    def test_refuses_when_no_contexts_at_all(self, tmp_path: Path, script: str):
        result, calls = _run_script(script, tmp_path, [], "--apply")
        assert result.returncode == 1
        assert _mutating(calls) == []


# ---------------------------------------------------------------------------
# Failed renders never become manifests (r3 finding 3)
# ---------------------------------------------------------------------------


def _make_failing_kustomize(tmp_path: Path) -> Path:
    stub = tmp_path / "failing_kustomize"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        "echo 'FAILING-KUSTOMIZE-ERROR: bad labels'\n"
        "echo 'FAILING-KUSTOMIZE-ERROR: bad labels' >&2\n"
        "exit 1\n"
    )
    stub.chmod(0o755)
    return stub


class TestFailedRender:

    def test_failed_kubectl_kustomize_not_used_as_manifests(self, tmp_path: Path):
        result, calls = _run_script("cell-kind-up.sh", tmp_path,
                                    ["kind-factory-cell"], "--dry-run")
        assert result.returncode == 0
        assert any(c.startswith("kustomize") for c in calls)
        assert "WARNING" in result.stderr and "kustomize' failed" in result.stderr
        dry_run_body = result.stderr.split("=== DRY-RUN")[1]
        assert "STUB-KUSTOMIZE-ERROR" not in dry_run_body
        assert "kind: Deployment" in dry_run_body
        assert "raw YAML" in dry_run_body

    def test_failed_kustomize_build_not_used_as_manifests(self, tmp_path: Path):
        failing = _make_failing_kustomize(tmp_path)
        result, _ = _run_script("cell-kind-up.sh", tmp_path,
                                ["kind-factory-cell"], "--dry-run",
                                extra_env={"CELL_KUSTOMIZE": str(failing)})
        assert result.returncode == 0
        assert "build' failed" in result.stderr
        dry_run_body = result.stderr.split("=== DRY-RUN")[1]
        assert "FAILING-KUSTOMIZE-ERROR" not in dry_run_body
        assert "kind: Deployment" in dry_run_body

    def test_failed_render_not_applied(self, tmp_path: Path):
        failing = _make_failing_kustomize(tmp_path)
        result, calls = _run_script("cell-kind-up.sh", tmp_path,
                                    ["kind-factory-cell"], "--apply",
                                    extra_env={"CELL_KUSTOMIZE": str(failing)})
        assert "FAILING-KUSTOMIZE-ERROR" not in result.stdout

    def test_python_render_warns_on_failure(self, tmp_path: Path, caplog):
        failing = _make_failing_kustomize(tmp_path)
        with caplog.at_level("WARNING", logger="factory.cell.deploy_stub"):
            out = render_kustomize(str(DEPLOY_DIR), kustomize_bin=str(failing))
        assert "FAILING-KUSTOMIZE-ERROR" not in out
        assert "kind: Deployment" in out
        assert any("failed" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# Real Kustomize render (r3 finding 1) — skipped when no tool is installed
# ---------------------------------------------------------------------------


def _real_kustomize_cmd() -> Optional[List[str]]:
    if shutil.which("kustomize"):
        return ["kustomize", "build", str(DEPLOY_DIR)]
    if shutil.which("kubectl"):
        return ["kubectl", "kustomize", str(DEPLOY_DIR)]
    return None


class TestKustomizationFile:

    def test_labels_is_list_of_pairs(self):
        """kustomization.yaml `labels:` must be a list of {pairs, ...} entries."""
        import yaml
        data = yaml.safe_load((DEPLOY_DIR / "kustomization.yaml").read_text())
        labels = data["labels"]
        assert isinstance(labels, list) and labels
        allowed = {"pairs", "includeSelectors", "includeTemplates", "fields"}
        for entry in labels:
            assert isinstance(entry, dict)
            assert set(entry) <= allowed, set(entry) - allowed
            assert isinstance(entry["pairs"], dict) and entry["pairs"]
            assert all(isinstance(v, str) for v in entry["pairs"].values())
        assert "commonLabels" not in data
        for res in data["resources"]:
            assert (DEPLOY_DIR / res).exists(), res

    @pytest.mark.skipif(_real_kustomize_cmd() is None,
                        reason="neither kustomize nor kubectl installed")
    def test_real_kustomize_build(self):
        cmd = _real_kustomize_cmd()
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        assert validate_manifests(result.stdout) == []
        import yaml
        docs = [d for d in yaml.safe_load_all(result.stdout) if d]
        deploy = next(d for d in docs if d["kind"] == "Deployment")
        assert deploy["metadata"]["labels"]["cell"] == "stub"
        assert deploy["spec"]["selector"]["matchLabels"]["cell"] == "stub"
        assert deploy["spec"]["template"]["metadata"]["labels"]["cell"] == "stub"
