"""Tests for dirty-start worktrees in factory/engine/round_check.py.

Verifies Finding 1:
- check_round reports empty round (exit 6 in hooks) if worktree starts dirty and nothing changes.
- Pre-existing uncommitted modifications do not falsely cause OK('worktree diff').
- Editing an already-modified file during the round is detected as non-empty.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from factory.engine.round_check import (
    FAILED,
    check_round,
    compute_worktree_fingerprint,
)
from factory.runner import hooks


def _init_git_repo(path: Path) -> str:
    """Initialize git repo with one committed file and return HEAD commit hash."""
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True)
    (path / "file.txt").write_text("initial")
    subprocess.run(["git", "add", "file.txt"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True)
    res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def test_dirty_start_unchanged_check_round_fails(tmp_path):
    """When worktree starts dirty and nothing changes, check_round returns FAILED."""
    head = _init_git_repo(tmp_path)
    (tmp_path / "file.txt").write_text("dirty before round")
    start_fp = compute_worktree_fingerprint(tmp_path)

    res = check_round(str(tmp_path), start_head=head, start_state=start_fp)
    assert not res.ok
    assert res == FAILED("empty round")


def test_dirty_start_unchanged_hook_exits_6(tmp_path):
    """When worktree starts dirty and nothing changes, hooks round-check exits 6."""
    head = _init_git_repo(tmp_path)
    (tmp_path / "file.txt").write_text("dirty before round")
    start_fp = compute_worktree_fingerprint(tmp_path)

    rc = hooks.main([
        "round-check",
        "--card", "card-test-dirty",
        "--worktree", str(tmp_path),
        "--start-head", head,
        "--start-state", start_fp,
    ])
    assert rc == 6


def test_dirty_start_with_preflight_hook_exits_6(tmp_path):
    """When preflight captures dirty start state and nothing changes, round-check exits 6."""
    head = _init_git_repo(tmp_path)
    (tmp_path / "file.txt").write_text("dirty before round")
    state_dir = tmp_path / "state"

    hooks.main([
        "preflight",
        "--card", "card-pf",
        "--worktree", str(tmp_path),
        "--state-dir", str(state_dir),
    ])

    rc = hooks.main([
        "round-check",
        "--card", "card-pf",
        "--worktree", str(tmp_path),
        "--start-head", head,
        "--state-dir", str(state_dir),
    ])
    assert rc == 6


def test_dirty_start_then_edited_hook_exits_0(tmp_path):
    """When worktree starts dirty and file is modified during round, round-check exits 0."""
    head = _init_git_repo(tmp_path)
    (tmp_path / "file.txt").write_text("dirty before round")
    start_fp = compute_worktree_fingerprint(tmp_path)

    (tmp_path / "file.txt").write_text("modified during round")

    rc = hooks.main([
        "round-check",
        "--card", "card-test-dirty-mod",
        "--worktree", str(tmp_path),
        "--start-head", head,
        "--start-state", start_fp,
    ])
    assert rc == 0
