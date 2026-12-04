"""Tests for empty round detection in factory/engine/round_check.py.

Verifies:
- FAILED("empty round") when HEAD is unchanged and worktree has no diffs.
- FAILED("empty round") when session log reports tool_calls: 0.
- Session log parser prefers the last Session complete summary line.
- RoundCheckResult is hashable and enforces strict equality.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from factory.engine.round_check import FAILED, OK, RoundCheckResult, _parse_session_tool_calls, check_round


def _init_git_repo(path: Path) -> str:
    """Initialize a git repo with one commit and return HEAD commit hash."""
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True)
    (path / "init.txt").write_text("initial")
    subprocess.run(["git", "add", "init.txt"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True)
    res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def test_empty_round_no_commits_no_diff(tmp_path):
    """When no commits are made and no files changed, check_round returns FAILED('empty round')."""
    head = _init_git_repo(tmp_path)
    res = check_round(str(tmp_path), start_head=head)
    assert not res.ok
    assert res.status == "failed"
    assert res.reason == "empty round"
    assert res == FAILED("empty round")


def test_empty_round_from_session_log_zero_calls(tmp_path):
    """When session log reports tool_calls: 0, check_round returns FAILED('empty round')."""
    head = _init_git_repo(tmp_path)
    (tmp_path / "modified.txt").write_text("change")
    log_content = 'Session complete: {"kind": "session", "tool_calls": 0, "error": null}'
    res = check_round(str(tmp_path), start_head=head, session_log=log_content)
    assert not res.ok
    assert res == FAILED("empty round")


def test_session_log_parser_picks_last_summary():
    """Parser picks the last 'Session complete:' line in appended logs."""
    log = (
        'Session complete: {"kind": "session", "tool_calls": 0}\n'
        're-running round...\n'
        'Session complete: {"kind": "session", "tool_calls": 5}\n'
    )
    assert _parse_session_tool_calls(log) == 5


def test_session_log_parser_ignores_tool_calls_in_assistant_text():
    """Assistant text containing json with tool_calls: 0 does not override final summary."""
    log = (
        'Final assistant text:\n'
        'Here is the JSON format: {"tool_calls": 0, "status": "none"}\n'
        'Session complete: {"kind": "session", "tool_calls": 3}\n'
    )
    assert _parse_session_tool_calls(log) == 3


def test_round_check_result_hashable_and_strict_eq():
    """RoundCheckResult is hashable and does not loosely match random strings."""
    r1 = OK("done")
    r2 = OK("done")
    f1 = FAILED("empty round")

    assert r1 == r2
    assert r1 != f1
    assert r1 != "ok"
    assert r1 != "done"
    assert f1 != "empty round"

    s = {r1, f1}
    assert r2 in s
