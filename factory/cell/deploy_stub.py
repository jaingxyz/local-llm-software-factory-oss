"""Kustomize/Helm render helpers for the cell deployment stub (factory-46b-s8).

This module provides Python functions that:

1. **Render** the Kustomize base (or raw YAML) without requiring a cluster.
2. **Validate** the rendered manifests against a simple schema.
3. **Run** the shell scripts in ``--dry-run`` mode (default).

No cluster is required.  Tests call these functions to verify that the
Kustomize output is well-formed YAML and contains the expected resources.

Usage::

    from factory.cell.deploy_stub import render_kustomize, validate_manifests

    manifests = render_kustomize("/path/to/deploy/cell")
    errors = validate_manifests(manifests)
    assert not errors
"""
from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import Dict, List, Optional


log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEPLOY_DIR = REPO_ROOT / "deploy" / "cell"


def _find_deploy_dir(deploy_dir: Optional[str] = None) -> Path:
    """Return the deploy/cell directory path."""
    if deploy_dir:
        return Path(deploy_dir)
    return DEPLOY_DIR


def render_kustomize(
    deploy_dir: Optional[str] = None,
    kustomize_bin: str = "kustomize",
) -> str:
    """Run ``kustomize build`` on the deploy/cell directory.

    If ``kustomize`` is not available, falls back to concatenating the
    raw YAML files (deployment.yaml + job-template.yaml).

    Args:
        deploy_dir: Path to the deploy/cell directory.  Defaults to
            ``deploy/cell`` relative to the repo root.
        kustomize_bin: Name or path of the kustomize binary.

    Returns:
        The rendered YAML as a string (may be empty if no tools are
        available and no raw files exist).
    """
    deploy_path = _find_deploy_dir(deploy_dir)

    # Try kustomize first.
    try:
        result = subprocess.run(
            [kustomize_bin, "build", str(deploy_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
        # The tool exists but the build failed: say so instead of silently
        # masking a broken kustomization.yaml with the raw-YAML fallback.
        log.warning(
            "%s build %s failed (exit %d); falling back to raw YAML: %s",
            kustomize_bin, deploy_path, result.returncode,
            result.stderr.strip(),
        )
    except FileNotFoundError:
        pass  # kustomize not installed; raw-YAML fallback is expected.
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("%s build failed (%s); falling back to raw YAML", kustomize_bin, exc)

    # Fallback: concatenate raw YAML files.
    manifests: List[str] = []
    for fname in ("deployment.yaml", "job-template.yaml"):
        fpath = deploy_path / fname
        if fpath.exists():
            manifests.append(fpath.read_text())

    return "\n---\n".join(manifests)


def render_helm(
    deploy_dir: Optional[str] = None,
    helm_bin: str = "helm",
) -> str:
    """Run ``helm template`` on the deploy/cell directory.

    If ``helm`` is not available or no Chart.yaml exists, returns the
    raw YAML concatenation (same as ``render_kustomize``).

    Args:
        deploy_dir: Path to the deploy/cell directory.
        helm_bin: Name or path of the helm binary.

    Returns:
        The rendered Helm template as a string.
    """
    deploy_path = _find_deploy_dir(deploy_dir)

    # Try helm if Chart.yaml exists.
    chart_yaml = deploy_path / "Chart.yaml"
    if chart_yaml.exists():
        try:
            result = subprocess.run(
                [helm_bin, "template", "factory-cell", str(deploy_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass

    # Fallback: raw YAML.
    return render_kustomize(str(deploy_path), kustomize_bin="kustomize")


def validate_manifests(manifests: str) -> List[str]:
    """Validate that the rendered YAML contains expected resources.

    Checks:
    - At least one YAML document exists.
    - Contains a Deployment named ``factory-cell-controller``.
    - Contains a Job named ``factory-cell-job``.
    - No GPU nodeSelector or nodeAffinity (stub only).

    Args:
        manifests: The YAML string from ``render_kustomize`` or
            ``render_helm``.

    Returns:
        A list of error messages (empty when valid).
    """
    errors: List[str] = []

    if not manifests.strip():
        return ["No YAML documents rendered"]

    # Split into documents using yaml.safe_load_all for correctness.
    try:
        import yaml
        docs = list(yaml.safe_load_all(manifests))
        # Filter out None documents (empty separators).
        docs = [d for d in docs if d is not None]
    except Exception:
        # Fallback: naive split by --- (original behavior).
        docs = [d.strip() for d in manifests.split("---") if d.strip()]
        if not docs:
            return ["No YAML documents found"]
        # If we got here via fallback, do substring checks.
        has_deployment = False
        has_job = False
        has_gpu = False
        for doc in docs:
            if "kind: Deployment" in doc:
                has_deployment = True
            if "kind: Job" in doc:
                has_job = True
            if "nvidia.com/gpu" in doc or "nvidia.com/gpu-count" in doc:
                has_gpu = True
        if not has_deployment:
            errors.append("Missing Deployment resource")
        if not has_job:
            errors.append("Missing Job resource")
        if has_gpu:
            errors.append("GPU references found (stub should not have GPU)")
        return errors

    if not docs:
        return ["No YAML documents found"]

    has_deployment = False
    has_job = False
    has_gpu = False

    for doc in docs:
        kind = doc.get("kind", "")
        metadata = doc.get("metadata", {})
        name = metadata.get("name", "")

        if kind == "Deployment":
            has_deployment = True
            if name != "factory-cell-controller":
                errors.append(
                    f"Deployment '{name}' is not 'factory-cell-controller'"
                )
        elif kind == "Job":
            has_job = True
            if name != "factory-cell-job":
                errors.append(f"Job '{name}' is not 'factory-cell-job'")

        # Check for GPU references (should not be in stub).
        doc_str = str(doc)
        if "nvidia.com/gpu" in doc_str or "nvidia.com/gpu-count" in doc_str:
            has_gpu = True

    if not has_deployment:
        errors.append("Missing Deployment resource")
    if not has_job:
        errors.append("Missing Job resource")
    if has_gpu:
        errors.append("GPU references found (stub should not have GPU)")

    return errors


def run_cell_kind_up(
    deploy_dir: Optional[str] = None,
    apply: bool = False,
) -> int:
    """Run the cell-kind-up.sh script.

    Args:
        deploy_dir: Path to the deploy/cell directory.
        apply: If True, the script attempts to actually apply resources
            (requires CLOUD_CELL_LOCAL=1).

    Returns:
        The exit code of the script.

    Raises:
        FileNotFoundError: When the script does not exist at the expected path.
    """
    deploy_path = _find_deploy_dir(deploy_dir)
    repo_root = deploy_path.parent.parent
    script = repo_root / "scripts" / "cell-kind-up.sh"

    if not script.exists():
        raise FileNotFoundError(f"Script not found: {script}")

    args = ["bash", str(script)]
    if apply:
        args.append("--apply")
    else:
        args.append("--dry-run")

    env = os.environ.copy()
    env["CELL_KIND_CLUSTER"] = env.get("CELL_KIND_CLUSTER", "factory-cell")
    env["CELL_NAMESPACE"] = env.get("CELL_NAMESPACE", "factory")

    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    return result.returncode


def run_cell_kind_down(
    deploy_dir: Optional[str] = None,
    apply: bool = False,
) -> int:
    """Run the cell-kind-down.sh script.

    Args:
        deploy_dir: Path to the deploy/cell directory.
        apply: If True, the script attempts to actually delete resources
            (requires CLOUD_CELL_LOCAL=1).

    Returns:
        The exit code of the script.

    Raises:
        FileNotFoundError: When the script does not exist at the expected path.
    """
    deploy_path = _find_deploy_dir(deploy_dir)
    repo_root = deploy_path.parent.parent
    script = repo_root / "scripts" / "cell-kind-down.sh"

    if not script.exists():
        raise FileNotFoundError(f"Script not found: {script}")

    args = ["bash", str(script)]
    if apply:
        args.append("--apply")
    else:
        args.append("--dry-run")

    env = os.environ.copy()
    env["CELL_KIND_CLUSTER"] = env.get("CELL_KIND_CLUSTER", "factory-cell")
    env["CELL_NAMESPACE"] = env.get("CELL_NAMESPACE", "factory")

    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    return result.returncode
