"""Run the Rust controller's cargo tests inside the pytest suite (factory-job only runs pytest)."""
import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

MANIFEST = Path(__file__).resolve().parents[1] / "controller" / "Cargo.toml"


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not available")
def test_controller_cargo_tests_pass():
    assert MANIFEST.exists(), f"{MANIFEST} missing"
    # Build outside the repo so the worktree stays clean.  One target dir per
    # checkout: a dir shared across worktrees let cargo reuse another
    # branch's stale artifacts and fail tests/cli.rs.
    tag = hashlib.sha256(str(MANIFEST.parent).encode()).hexdigest()[:12]
    target = os.path.join(tempfile.gettempdir(), f"factory-cell-controller-target-{tag}")
    env = dict(os.environ, CARGO_TARGET_DIR=target)
    proc = subprocess.run(
        ["cargo", "test", "--manifest-path", str(MANIFEST), "--quiet"],
        env=env, capture_output=True, text=True, timeout=900,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
