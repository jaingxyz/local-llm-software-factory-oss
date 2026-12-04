"""WIP branch, path validation, and child worktree base for timeout-split."""
import subprocess
from pathlib import Path

import pytest

from factory.inbox.processor import load_queue
from factory.runner import timeout_split
from tests.test_timeout_split import PARENT, SPLIT_PLAN, _parent_text


@pytest.fixture
def env(tmp_path):
    tasks, jobs, inbox, flags, wt = (tmp_path / n for n in ("tasks", "jobs", "inbox", "flags", "wt"))
    for p in (tasks, jobs, inbox, flags, wt):
        p.mkdir()
    (inbox / "state").mkdir()
    (inbox / "state" / "queue.json").write_text('{"cards": [], "updated": "2026-12-01 00:00:00"}\n')
    (flags / "factory-flags.yaml").write_text("hermes_timeout_split: on\nengine: hermes\n")
    (tasks / f"{PARENT}.md").write_text(_parent_text())
    (jobs / f"{PARENT}.r1.log").write_text("ENGINE START engine=hermes\nWATCHDOG timeout 3480s\n")
    (wt / "README").write_text("worktree\n")
    return {
        "tasks": str(tasks), "jobs": str(jobs), "inbox": str(inbox),
        "flags": str(flags / "factory-flags.yaml"), "worktree": str(wt),
        "scripts": str(tmp_path / "scripts"),
        "learn": str(tmp_path / "learn"),
    }


def _git(cwd, *args, check=True):
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr or proc.stdout}")
    return proc


def _init_repo(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "factory@example.test")
    _git(path, "config", "user.name", "Factory Test")
    (path / "README.md").write_text("root\n")
    (path / "factory").mkdir()
    (path / "factory" / "vm_ondemand.py").write_text("# existing module\n")
    _git(path, "add", "README.md", "factory/vm_ondemand.py")
    _git(path, "commit", "-qm", "init")
    _git(path, "branch", "-M", "main")
    return path


def test_extract_referenced_paths_and_new_markers():
    existing, new = timeout_split.classify_referenced_paths(
        [
            "Finish the uncommitted `factory/s0/intake_plan_apply.py` and its tests.",
            "Add factory/vm_ondemand.py ensure-up",
            "Create `ops/lib/new_helper.sh` for the flag.",
            "Do not edit ~/.hermes/config.yaml or https://example.com/foo.py",
        ]
    )
    assert "factory/s0/intake_plan_apply.py" in existing
    assert "factory/vm_ondemand.py" in new
    assert "ops/lib/new_helper.sh" in new
    assert "factory/s0/intake_plan_apply.py" not in new
    assert not any(p.startswith("~") or p.startswith("http") for p in existing | new)
    # Bare filenames must not be treated as required root-level paths.
    existing2, new2 = timeout_split.classify_referenced_paths(
        ["Finish the retry logic in `timeout_split.py` and factory-job.sh"]
    )
    assert "timeout_split.py" not in existing2
    assert "factory-job.sh" not in existing2
    assert not existing2 and not new2


def test_validate_subcard_paths_rejects_missing_existing_and_allows_new(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    ok = timeout_split.SubCard(
        card_id=f"{PARENT}-a", title="Ok", order=1,
        scope=["Finish `factory/vm_ondemand.py`", "Add `factory/brand_new.py`"],
        tests=["tests for brand_new"],
    )
    bad = timeout_split.SubCard(
        card_id=f"{PARENT}-b", title="Bad", order=2,
        scope=["Finish the settings in `config/does-not-exist.env`"],
        tests=[],
    )
    errors = timeout_split.validate_subcard_paths([ok, bad], str(repo))
    assert errors
    assert any("config/does-not-exist.env" in e for e in errors)
    assert not any("brand_new.py" in e for e in errors)
    assert timeout_split.validate_subcard_paths([ok], str(repo)) == []


def test_save_partial_wip_commits_uncommitted_work_onto_branch(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    (repo / "factory" / "vm_ondemand.py").write_text("# partial work\n")
    (repo / "factory" / "new_mod.py").write_text("# untracked new file\n")
    (repo / "factory" / "notes.bak").write_text("should not be committed\n")
    branch = timeout_split.save_partial_wip(str(repo), PARENT, 1)
    assert branch == f"wip/timeout-split/{PARENT}-r1"
    got = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    assert got == "main"  # parent worktree stays on its original branch
    main_tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    wip_tip = _git(repo, "rev-parse", branch).stdout.strip()
    assert wip_tip != main_tip  # main is not advanced
    show = _git(repo, "show", "--stat", "--name-only", branch).stdout
    assert "factory/vm_ondemand.py" in show
    assert "factory/new_mod.py" in show
    assert "notes.bak" not in show
    # Parent working tree is left dirty; a second save reuses the same tree.
    status = _git(repo, "status", "--porcelain").stdout
    assert "factory/vm_ondemand.py" in status or "factory/new_mod.py" in status
    assert "notes.bak" in status
    again = timeout_split.save_partial_wip(str(repo), PARENT, 1)
    assert again == branch
    assert _git(repo, "rev-parse", branch).stdout.strip() == wip_tip
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == main_tip


def test_save_partial_wip_returns_none_when_clean_and_on_main(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    assert timeout_split.save_partial_wip(str(repo), PARENT, 1) is None


def test_apply_saves_wip_sets_child_base_and_prepares_worktrees(tmp_path, env):
    repo = _init_repo(tmp_path / "parent-wt")
    (repo / "factory" / "vm_ondemand.py").write_text("# parent partial\n")
    child_root = tmp_path / "factory-wt"
    child_root.mkdir()
    env = dict(env)
    env["worktree"] = str(repo)
    result = timeout_split.apply(
        card=PARENT, rnd=1, status="aborted watchdog-timeout",
        tasks_dir=env["tasks"], jobs_dir=env["jobs"], worktree=env["worktree"],
        inbox_dir=env["inbox"], flags_path=env["flags"],
        claude_fn=lambda prompt: SPLIT_PLAN,
        worktree_root=str(child_root),
    )
    assert result.ok is True
    assert result.wip_branch == f"wip/timeout-split/{PARENT}-r1"
    a = Path(env["tasks"], f"{PARENT}-a.md").read_text()
    assert f"Base: {result.wip_branch}." in a
    assert "Engine: hermes (fallback: agy)." in a
    dest = child_root / f"{PARENT}-a"
    assert dest.is_dir()
    assert "parent partial" in (dest / "factory" / "vm_ondemand.py").read_text()


def test_apply_refuses_split_when_child_paths_are_missing(env):
    plan = f"""
VERDICT: SPLIT

### {PARENT}-a
Title: Touch a file that does not exist
Order: 1
Depends on: none
Scope:
- Finish and commit `config/imaginary-settings.env`
Tests:
- pytest
"""
    result = timeout_split.apply(
        card=PARENT, rnd=1, status="aborted watchdog-timeout",
        tasks_dir=env["tasks"], jobs_dir=env["jobs"], worktree=env["worktree"],
        inbox_dir=env["inbox"], flags_path=env["flags"],
        claude_fn=lambda prompt: plan,
    )
    assert result.ok is False
    assert "imaginary-settings.env" in result.reason
    assert not Path(env["tasks"], f"{PARENT}-a.md").exists()
    assert Path(env["tasks"], f"{PARENT}.hold").exists()
    assert load_queue(env["inbox"]) == []
