"""Contract test for Antigravity engine CLI (plan v3 step S4).

Gated by FACTORY_CONTRACT=1.
Runs `agy --version` only.
"""
from __future__ import annotations

import os
import subprocess
import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("FACTORY_CONTRACT") != "1",
    reason="Contract tests skipped unless FACTORY_CONTRACT=1",
)


def test_contract_antigravity_version():
    """Verify that the agy binary is available and reports a valid version."""
    proc = subprocess.run(
        ["agy", "--version"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0
    assert len(proc.stdout.strip()) > 0
