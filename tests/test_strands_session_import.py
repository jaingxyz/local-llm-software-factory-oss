"""Tests for import shadowing fix (factory/engine/strands_engine.py).

Verifies that the real `strands` library can be imported even when
`factory/engine` is first on sys.path, and running strands_session.py
directly without -P works.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_ENGINE_DIR = str(_REPO / "factory" / "engine")
_SESSION = str(_REPO / "factory" / "engine" / "strands_session.py")


def test_import_real_strands_with_engine_dir_first_on_sys_path():
    """Importing strands when factory/engine is sys.path[0] imports the real package."""
    pytest.importorskip("strands")

    # Run in subprocess to test clean sys.path manipulation
    cmd = [
        sys.executable,
        "-c",
        (
            f"import sys; sys.path.insert(0, {repr(_ENGINE_DIR)}); "
            "import strands; "
            "assert hasattr(strands, 'Agent'), 'strands package is missing Agent'; "
            "assert 'strands_engine' not in strands.__file__, 'shadowed by strands_engine'"
        ),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, f"Import failed: {res.stderr}\n{res.stdout}"


def test_strands_session_direct_execution_without_dash_p(tmp_path):
    """Running `python factory/engine/strands_session.py ... --dry-run` without -P succeeds."""
    pf = tmp_path / "prompt.txt"
    pf.write_text("test")
    cmd = [
        sys.executable,
        _SESSION,
        str(tmp_path),
        str(pf),
        "--dry-run",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, f"Direct execution failed: {res.stderr}"
    assert "read_file" in res.stdout


def test_strands_session_module_execution_without_dash_p(tmp_path):
    """Running `python -m factory.engine.strands_session ... --dry-run` succeeds."""
    pf = tmp_path / "prompt.txt"
    pf.write_text("test")
    cmd = [
        sys.executable,
        "-m",
        "factory.engine.strands_session",
        str(tmp_path),
        str(pf),
        "--dry-run",
    ]
    res = subprocess.run(cmd, cwd=str(_REPO), capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, f"Module execution failed: {res.stderr}"
    assert "read_file" in res.stdout
