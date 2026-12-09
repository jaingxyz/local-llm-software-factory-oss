"""Live smoke tests for the Strands session runner against local :8000 (marker: live).

1. "create hello.txt containing hi using write_file" -> hello.txt contains "hi".
2. Change one line in a 120-line file -> only that line changes (edit_file path).
Both assert tool_calls >= 1 and rc == 0.

Opt-in only: these talk to the live model on :8000 and are not deterministic
(the served model, memory pressure, or a busy endpoint can fail them). They
run only when FACTORY_RUN_LIVE=1. They also skip if FACTORY_SKIP_LIVE=1
(factory-122 merge helper), if strands is not installed, if :8000/v1/models
does not answer within 2s, or if the session times out (model busy).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

def _live_enabled() -> bool:
    """True only when the operator explicitly opts in to live-model tests."""
    if os.environ.get("FACTORY_SKIP_LIVE") == "1":
        return False
    return os.environ.get("FACTORY_RUN_LIVE") == "1"


pytestmark = pytest.mark.skipif(
    not _live_enabled(),
    reason="live: set FACTORY_RUN_LIVE=1 to enable (also skipped when FACTORY_SKIP_LIVE=1)",
)

_REPO = Path(__file__).resolve().parent.parent
_SESSION = str(_REPO / "factory" / "engine" / "strands_session.py")
_SESSION_TIMEOUT_S = 300


def _check_endpoint_or_skip() -> None:
    pytest.importorskip("strands")
    try:
        req = urllib.request.Request("http://127.0.0.1:8000/v1/models")
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            if resp.status != 200:
                pytest.skip(f":8000/v1/models returned HTTP {resp.status}")
    except Exception as e:
        pytest.skip(f":8000/v1/models not reachable within 2s: {e}")


def _init_git_repo(path: Path, files: dict[str, str]) -> None:
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True)
    for name, text in {"README.md": "# Test Repo\n", **files}.items():
        (path / name).write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)


def _run_session(tmp_path: Path, repo: Path, prompt: str) -> subprocess.CompletedProcess:
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text(prompt)
    res = None
    try:
        res = subprocess.run(
            [sys.executable, _SESSION, str(repo), str(prompt_file)],
            capture_output=True, text=True, timeout=_SESSION_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        pytest.skip(f"live session exceeded {_SESSION_TIMEOUT_S}s (model busy?)")
    assert res is not None and res.returncode == 0, (
        f"Session failed (rc={res.returncode if res else 'timeout'}):\n"
        f"STDOUT:\n{res.stdout if res else ''}\nSTDERR:\n{res.stderr if res else ''}"
    )
    return res


def _tool_calls(stdout: str) -> int | None:
    for line in stdout.splitlines():
        if line.startswith("Session complete:"):
            return json.loads(line[line.find("{"):]).get("tool_calls")
    return None


def test_strands_session_live_create_hello(tmp_path):
    """Run real session against 127.0.0.1:8000 to create hello.txt using write_file."""
    _check_endpoint_or_skip()
    repo = tmp_path / "repo"
    _init_git_repo(repo, {})

    res = _run_session(tmp_path, repo, "create hello.txt containing hi using write_file")

    hello = repo / "hello.txt"
    assert hello.exists(), f"hello.txt was not created. stdout: {res.stdout}"
    assert "hi" in hello.read_text()
    assert (_tool_calls(res.stdout) or 0) >= 1, res.stdout


def test_strands_session_live_edit_one_line(tmp_path):
    """Edit one line in a longer file; every other line must be untouched."""
    _check_endpoint_or_skip()
    lines = [f"VALUE_{i} = {i}" for i in range(1, 121)]
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"consts.py": "\n".join(lines) + "\n"})

    res = _run_session(
        tmp_path, repo,
        "In consts.py change the line `VALUE_60 = 60` to `VALUE_60 = 600`. "
        "Change nothing else. Use read_file then edit_file.",
    )

    got = (repo / "consts.py").read_text().splitlines()
    want = list(lines)
    want[59] = "VALUE_60 = 600"
    assert got == want, f"unexpected consts.py; stdout: {res.stdout}"
    assert (_tool_calls(res.stdout) or 0) >= 2, res.stdout
