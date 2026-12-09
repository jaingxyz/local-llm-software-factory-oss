"""Timeout-split children of a target-repo card must start in the worktree the job expects.

Bug: split pre-created children at <worktree_root>/<child> while factory-job.sh
looks for <worktree_root>/<target>/<child>, so the job ran `git worktree add -b
card/<child>` against an existing branch and aborted ("a branch named ... already
exists"). Fixes: the split derives the root from the parent's worktree, and the job
reuses an existing card branch (attach / move a misplaced clean pre-created tree).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from factory.runner import branch_reuse as br
from factory.runner import timeout_split
from tests.test_timeout_split import PARENT, SPLIT_PLAN
from tests.test_timeout_split_wip import _git, _init_repo, env  # noqa: F401  (env fixture)

CARD = "factory-demo-card-a"
BRANCH = f"card/{CARD}"


def _repo_with_seed(tmp_path: Path):
    repo = _init_repo(tmp_path / "target")
    _git(repo, "checkout", "-q", "-b", "wip/timeout-split/parent-r2")
    (repo / "partial.txt").write_text("partial\n")
    _git(repo, "add", "partial.txt")
    _git(repo, "commit", "-qm", "WIP")
    seed = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "main")
    return repo, seed


def test_split_children_use_the_parent_worktrees_directory(tmp_path, env):  # noqa: F811
    root = tmp_path / "wt-root" / "plumerize"
    root.mkdir(parents=True)
    repo = _init_repo(tmp_path / "target-repo")
    parent_wt = root / PARENT
    _git(repo, "worktree", "add", "-q", "-b", f"card/{PARENT}", str(parent_wt), "main")
    (parent_wt / "factory" / "vm_ondemand.py").write_text("# parent partial\n")
    result = timeout_split.apply(
        card=PARENT, rnd=1, status="aborted watchdog-timeout",
        tasks_dir=env["tasks"], jobs_dir=env["jobs"], worktree=str(parent_wt),
        inbox_dir=env["inbox"], flags_path=env["flags"],
        claude_fn=lambda prompt: SPLIT_PLAN,
    )
    assert result.ok is True
    # Nested next to the parent (what factory-job.sh's target resolver expects), not the flat default root.
    assert (root / f"{PARENT}-a").is_dir()


def test_child_root_is_the_parent_dir_for_default_and_nested_layouts(tmp_path):
    assert timeout_split.child_worktree_root(str(tmp_path / "wt" / "card-x")) == str(tmp_path / "wt")
    assert timeout_split.child_worktree_root(str(tmp_path / "wt" / "plumerize" / "card-x")) == str(tmp_path / "wt" / "plumerize")
    assert timeout_split.child_worktree_root(None).endswith("code/factory-wt")


def test_plan_create_when_branch_missing(tmp_path):
    repo, seed = _repo_with_seed(tmp_path)
    assert br.plan(str(repo), BRANCH, str(tmp_path / "wt" / CARD), seed).action == "create"


def test_attach_existing_branch_equal_to_seed(tmp_path):
    repo, seed = _repo_with_seed(tmp_path)
    _git(repo, "branch", BRANCH, seed)
    wt = tmp_path / "wt" / "plumerize" / CARD
    assert br.ensure_worktree(str(repo), CARD, str(wt), seed) == 0
    assert (wt / "partial.txt").read_text() == "partial\n"
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == BRANCH
    assert _git(repo, "rev-parse", BRANCH).stdout.strip() == seed  # nothing reset


def test_attach_keeps_commits_when_branch_is_ahead_of_seed(tmp_path):
    repo, seed = _repo_with_seed(tmp_path)
    _git(repo, "checkout", "-q", "-b", BRANCH, seed)
    (repo / "more.txt").write_text("m\n")
    _git(repo, "add", "more.txt")
    _git(repo, "commit", "-qm", "round 1 work")
    tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "main")
    wt = tmp_path / "wt" / CARD
    assert br.ensure_worktree(str(repo), CARD, str(wt), seed) == 0
    assert _git(repo, "rev-parse", BRANCH).stdout.strip() == tip


def test_refuse_diverged_branch(tmp_path):
    repo, seed = _repo_with_seed(tmp_path)
    _git(repo, "checkout", "-q", "-b", BRANCH, "main")
    (repo / "other.txt").write_text("o\n")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-qm", "diverged")
    tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "main")
    wt = tmp_path / "wt" / CARD
    p = br.plan(str(repo), BRANCH, str(wt), seed)
    assert p.action == "refuse" and "diverge" in p.reason
    assert br.ensure_worktree(str(repo), CARD, str(wt), seed) != 0
    assert not wt.exists()
    assert _git(repo, "rev-parse", BRANCH).stdout.strip() == tip


def test_move_clean_misplaced_precreated_worktree(tmp_path):
    repo, seed = _repo_with_seed(tmp_path)
    flat = tmp_path / "wt" / CARD
    _git(repo, "worktree", "add", "-q", "-b", BRANCH, str(flat), seed)
    nested = tmp_path / "wt" / "plumerize" / CARD
    assert br.ensure_worktree(str(repo), CARD, str(nested), seed) == 0
    assert nested.is_dir() and not flat.exists()
    assert (nested / "partial.txt").exists()
    assert _git(repo, "rev-parse", BRANCH).stdout.strip() == seed


def test_refuse_dirty_misplaced_worktree_and_keep_it(tmp_path):
    repo, seed = _repo_with_seed(tmp_path)
    flat = tmp_path / "wt" / CARD
    _git(repo, "worktree", "add", "-q", "-b", BRANCH, str(flat), seed)
    (flat / "scratch.txt").write_text("uncommitted\n")
    nested = tmp_path / "wt" / "plumerize" / CARD
    assert br.ensure_worktree(str(repo), CARD, str(nested), seed) != 0
    assert (flat / "scratch.txt").exists() and not nested.exists()


def test_refuse_branch_checked_out_in_unrelated_worktree(tmp_path):
    repo, seed = _repo_with_seed(tmp_path)
    other = tmp_path / "elsewhere" / "something-else"
    _git(repo, "worktree", "add", "-q", "-b", BRANCH, str(other), seed)
    assert br.ensure_worktree(str(repo), CARD, str(tmp_path / "wt" / CARD), seed) != 0
    assert other.is_dir()


def test_stale_registration_for_missing_dir_is_overridden_not_pruned(tmp_path):
    import shutil
    repo, seed = _repo_with_seed(tmp_path)
    flat = tmp_path / "wt" / CARD
    _git(repo, "worktree", "add", "-q", "-b", BRANCH, str(flat), seed)
    shutil.rmtree(flat)
    nested = tmp_path / "wt" / "plumerize" / CARD
    assert br.ensure_worktree(str(repo), CARD, str(nested), seed) == 0
    assert (nested / "partial.txt").exists()


def test_job_script_reuses_existing_branch():
    text = (Path(__file__).resolve().parents[1] / "ops" / "hermes" / "factory-job.sh").read_text()
    assert "factory.runner.branch_reuse" in text


def test_wip_base_line_wins_over_the_copied_main_header():
    from factory.runner import card_base
    text = (
        "Repo: jaingxyz/plumerize (private fork). Base: main. Round cap: 3.\n\n"
        "Context: Split from `p` ...\nBase: wip/timeout-split/factory-184-plum-job-runner-r2.\n"
    )
    assert card_base.parse_base(text) == "wip/timeout-split/factory-184-plum-job-runner-r2"
    assert card_base.parse_base("Base: main.\n") == "main"
    assert card_base.parse_base("Base: origin/evil\nBase: main.\n") is None
    assert card_base.parse_base("Base: origin/evil\n") is None


def test_quoted_review_in_body_does_not_redirect_a_main_child():
    from factory.runner import card_base
    text = "Repo: x. Base: main.\n\n## Context\nreview said Base: wip/timeout-split/other-r1.\n"
    assert card_base.parse_base(text) == "main"


def test_stale_registration_at_the_same_missing_worktree_path(tmp_path):
    import shutil
    repo, seed = _repo_with_seed(tmp_path)
    wt = tmp_path / "wt" / CARD
    _git(repo, "worktree", "add", "-q", "-b", BRANCH, str(wt), seed)
    shutil.rmtree(wt)
    assert br.ensure_worktree(str(repo), CARD, str(wt), seed) == 0
    assert (wt / "partial.txt").exists()


def test_attach_to_branch_behind_start_ref_logs_it_and_keeps_tip(tmp_path, capsys):
    repo, seed = _repo_with_seed(tmp_path)
    _git(repo, "branch", BRANCH, "main")
    wt = tmp_path / "wt" / CARD
    assert br.ensure_worktree(str(repo), CARD, str(wt), seed, out=__import__("sys").stdout) == 0
    assert "behind" in capsys.readouterr().out
    assert _git(repo, "rev-parse", BRANCH).stdout.strip() == _git(repo, "rev-parse", "main").stdout.strip()


def test_job_script_calls_branch_reuse_in_the_missing_dir_branch():
    text = (Path(__file__).resolve().parents[1] / "ops" / "hermes" / "factory-job.sh").read_text()
    line = [l for l in text.splitlines() if "factory.runner.branch_reuse --repo" in l][0]
    assert line.startswith('if [ ! -d "$WT" ]; then ')
    assert 'echo "worktree failed" > "$S.status"; exit 1' in line
