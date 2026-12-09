"""Unused card worktrees are reset to the card base at first job start; used ones are not."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from factory.runner import worktree_refresh as wr

REPO = Path(__file__).resolve().parents[1]
JOB_SH = REPO / "ops" / "hermes" / "factory-job.sh"
CARD = "factory-demo-card"


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], check=check, capture_output=True, text=True)


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "README").write_text("one\n")
    _git(root, "add", "README")
    _git(root, "commit", "-m", "first")
    # A second commit so a stale worktree can sit behind main.
    (root / "README").write_text("two\n")
    _git(root, "add", "README")
    _git(root, "commit", "-m", "second")
    return root


def _worktree(root: Path, at: str = "HEAD~1") -> Path:
    wt = root.parent / "wt"
    _git(root, "worktree", "add", "-b", f"card/{CARD}", str(wt), at)
    return wt


def test_factory_job_calls_refresh_when_the_worktree_already_exists():
    text = JOB_SH.read_text(encoding="utf-8")
    assert "factory.runner.branch_reuse" in text  # first-time add goes through branch_reuse
    assert "factory.runner.worktree_refresh" in text
    assert 'if [ ! -d "$WT" ]' in text
    # The refresh is the else branch of the worktree-add check, so a first-time
    # add is unchanged and only an existing tree is considered.
    assert 'else $PY -m factory.runner.worktree_refresh' in text


def test_history_files_ignore_launch_markers_and_current_round_prestart_files(tmp_path):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    for name in (f"{CARD}.started", f"{CARD}.state", f"{CARD}.r1.log", f"{CARD}.r1.status"):
        (jobs / name).write_text("x\n")
    assert wr.history_files(str(jobs), CARD, 1) == []
    (jobs / f"{CARD}.r1.prompt").write_text("x\n")
    (jobs / f"{CARD}.r2.log").write_text("x\n")
    assert wr.history_files(str(jobs), CARD, 1) == [f"{CARD}.r1.prompt", f"{CARD}.r2.log"]
    # A neighbour card's files are not this card's history.
    (jobs / "factory-demo-card-other.r1.prompt").write_text("x\n")
    assert wr.history_files(str(jobs), CARD, 1) == [f"{CARD}.r1.prompt", f"{CARD}.r2.log"]


def test_refresh_moves_an_unused_clean_tree_to_the_start_ref(tmp_path):
    root = _repo(tmp_path)
    wt = _worktree(root)
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / f"{CARD}.started").write_text("launched\n")
    (jobs / f"{CARD}.r1.log").write_text("=== start\n")
    (jobs / f"{CARD}.r1.status").write_text("running\n")
    stale = _git(wt, "rev-parse", "HEAD").stdout.strip()
    main = _git(root, "rev-parse", "main").stdout.strip()
    assert stale != main
    action, reason = wr.decide(str(wt), "main", str(jobs), CARD, 1)
    assert action == "refresh" and "unused" in reason
    line = wr.run(str(wt), "main", str(jobs), CARD, 1)
    assert line.startswith("WORKTREE REFRESH") and "old=" in line and "new=" in line
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() == main
    assert _git(wt, "status", "--porcelain").stdout.strip() == ""


def test_already_at_base_is_left_alone(tmp_path):
    root = _repo(tmp_path)
    wt = _worktree(root, at="main")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / f"{CARD}.r1.log").write_text("x\n")
    (jobs / f"{CARD}.r1.status").write_text("running\n")
    before = _git(wt, "rev-parse", "HEAD").stdout.strip()
    line = wr.run(str(wt), "main", str(jobs), CARD, 1)
    assert line.startswith("WORKTREE FRESH")
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() == before


def test_does_not_reset_with_unique_commits(tmp_path):
    root = _repo(tmp_path)
    wt = _worktree(root)
    (wt / "extra.txt").write_text("mine\n")
    _git(wt, "add", "extra.txt")
    _git(wt, "commit", "-m", "unique work")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / f"{CARD}.r1.log").write_text("x\n")
    sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
    line = wr.run(str(wt), "main", str(jobs), CARD, 1)
    assert line.startswith("WORKTREE KEEP") and "unique commit" in line
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() == sha


def test_does_not_reset_a_dirty_tree(tmp_path):
    root = _repo(tmp_path)
    wt = _worktree(root)
    (wt / "dirty.txt").write_text("nope\n")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / f"{CARD}.r1.log").write_text("x\n")
    stale = _git(wt, "rev-parse", "HEAD").stdout.strip()
    line = wr.run(str(wt), "main", str(jobs), CARD, 1)
    assert line.startswith("WORKTREE KEEP") and "uncommitted" in line
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() == stale
    assert (wt / "dirty.txt").read_text() == "nope\n"


@pytest.mark.parametrize("round_num,extra", [
    (2, []),
    (1, [f"{CARD}.r1.prompt"]),
    (1, [f"{CARD}.r1.hermes.out"]),
])
def test_does_not_reset_with_round_history(tmp_path, round_num, extra):
    root = _repo(tmp_path)
    wt = _worktree(root)
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / f"{CARD}.started").write_text("x\n")
    (jobs / f"{CARD}.r1.log").write_text("x\n")
    (jobs / f"{CARD}.r1.status").write_text("running\n")
    for name in extra:
        (jobs / name).write_text("x\n")
    if round_num != 1:
        (jobs / f"{CARD}.r{round_num}.log").write_text("x\n")
        (jobs / f"{CARD}.r{round_num}.status").write_text("running\n")
    stale = _git(wt, "rev-parse", "HEAD").stdout.strip()
    line = wr.run(str(wt), "main", str(jobs), CARD, round_num)
    assert line.startswith("WORKTREE KEEP") and "round history" in line
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() == stale
