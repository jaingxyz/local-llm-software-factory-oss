"""Tests for non-empty round detection in factory/engine/round_check.py.

Verifies:
- OK when a new commit is made.
- OK when an existing tracked file is edited.
- OK when a new file is created.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from factory.engine.round_check import check_round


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


def test_non_empty_round_commit(tmp_path):
    """When a new commit is made, check_round returns OK."""
    head = _init_git_repo(tmp_path)
    (tmp_path / "init.txt").write_text("updated")
    subprocess.run(["git", "commit", "-am", "second commit"], cwd=tmp_path, check=True)

    res = check_round(str(tmp_path), start_head=head)
    assert res.ok
    assert res.status == "ok"


def test_non_empty_round_edit(tmp_path):
    """When an existing tracked file is modified without commit, check_round returns OK."""
    head = _init_git_repo(tmp_path)
    (tmp_path / "init.txt").write_text("edited content")

    res = check_round(str(tmp_path), start_head=head)
    assert res.ok
    assert res.status == "ok"


def test_non_empty_round_new_file(tmp_path):
    """When a new untracked file is added, check_round returns OK."""
    head = _init_git_repo(tmp_path)
    (tmp_path / "new_file.py").write_text("print('hello')")

    res = check_round(str(tmp_path), start_head=head)
    assert res.ok
    assert res.status == "ok"


def test_non_empty_round_with_positive_tool_calls(tmp_path):
    """When session log has tool_calls > 0 and files changed, check_round returns OK."""
    head = _init_git_repo(tmp_path)
    (tmp_path / "new.txt").write_text("hello")
    log = 'Session complete: {"kind": "session", "tool_calls": 4}'

    res = check_round(str(tmp_path), start_head=head, session_log=log)
    assert res.ok
    assert res.status == "ok"
