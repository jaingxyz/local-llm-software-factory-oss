"""Tests for factory/runner/hooks.py round-check subcommand.

Verifies:
- hooks round-check exits 6 on empty round.
- hooks round-check exits 0 on non-empty round.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from factory.runner import hooks


def _init_git_repo(path: Path) -> str:
    """Initialize a git repo with one commit and return HEAD commit hash."""
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True)
    (path / "file.txt").write_text("initial")
    subprocess.run(["git", "add", "file.txt"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True)
    res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def test_hooks_round_check_empty_exits_6(tmp_path):
    """round-check hook exits 6 when round produces no changes."""
    head = _init_git_repo(tmp_path)
    rc = hooks.main([
        "round-check",
        "--card", "card-123",
        "--worktree", str(tmp_path),
        "--start-head", head,
    ])
    assert rc == 6


def test_hooks_round_check_non_empty_exits_0(tmp_path):
    """round-check hook exits 0 when round produces changes."""
    head = _init_git_repo(tmp_path)
    (tmp_path / "file.txt").write_text("modified")

    rc = hooks.main([
        "round-check",
        "--card", "card-123",
        "--worktree", str(tmp_path),
        "--start-head", head,
    ])
    assert rc == 0


def test_hooks_round_check_session_log_zero_calls_exits_6(tmp_path):
    """round-check hook exits 6 when session log reports tool_calls: 0."""
    head = _init_git_repo(tmp_path)
    (tmp_path / "file.txt").write_text("modified")
    log_file = tmp_path / "session.log"
    log_file.write_text('Session complete: {"kind": "session", "tool_calls": 0}\n')

    rc = hooks.main([
        "round-check",
        "--card", "card-123",
        "--worktree", str(tmp_path),
        "--start-head", head,
        "--session-log", str(log_file),
    ])
    assert rc == 6
