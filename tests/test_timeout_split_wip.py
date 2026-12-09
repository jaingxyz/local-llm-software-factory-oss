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


def test_bare_path_before_question_mark_is_checked_but_unquoted_globs_are_skipped():
    existing, _new = timeout_split.classify_referenced_paths(
        [
            "Does factory/runner/timeout_split.py? need a change",
            "Is tests/test_x.py?",
            "Run tests/test_kb_*.py and tests/test_a[bc].py and tests/test_q?.py",
        ]
    )
    assert "factory/runner/timeout_split.py" in existing
    assert "tests/test_x.py" in existing
    assert not any(p.startswith(("tests/test_kb_", "tests/test_a", "tests/test_q")) for p in existing)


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
    assert "Engine: hermes (fallback: claude)." in a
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
    # A refused split within the round cap no longer dead-ends the parent (no hold);
    # the caller queues one parent continuation round instead.
    assert result.continuation is True
    assert not Path(env["tasks"], f"{PARENT}.hold").exists()
    assert load_queue(env["inbox"]) == []


def test_symbol_suffixes_and_missing_py_do_not_refuse_a_split(tmp_path):
    """A split is refused only for a missing file, never for a symbol, line number or node id after
    the path, and a path without its extension matches the real file (4 Dec 2026: 147-d and 148)."""
    repo = _init_repo(tmp_path / "repo")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_pr_description.py").write_text("# t\n")
    (repo / "tests" / "test_kb_a.py").write_text("# t\n")
    (repo / "tests" / "test_kb_b.py").write_text("# t\n")
    sub = timeout_split.SubCard(
        card_id=f"{PARENT}-a", title="Symbols", order=1,
        scope=[
            "Reuse `factory/vm_ondemand.py:ensure_up` and `factory/vm_ondemand.py::Cls.method`",
            "Read `factory/vm_ondemand.py:12` and `factory/vm_ondemand.py#anchor`",
        ],
        tests=["Extend `tests/test_pr_description` and `tests/test_kb_*.py`",
               "Run `tests/test_pr_description.py::test_title`"],
    )
    assert timeout_split.validate_subcard_paths([sub], str(repo)) == []
    existing, _new = timeout_split.classify_referenced_paths(sub.scope + sub.tests)
    assert "factory/vm_ondemand.py" in existing  # symbols and line numbers are stripped
    assert not any(":" in p or "#" in p for p in existing)


def test_missing_file_is_still_refused_even_with_a_symbol_or_no_extension(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    sub = timeout_split.SubCard(
        card_id=f"{PARENT}-a", title="Missing", order=1,
        scope=["Reuse `factory/not_there.py:func`"],
        tests=["Extend `tests/test_not_there`"],
    )
    errors = timeout_split.validate_subcard_paths([sub], str(repo))
    assert any("factory/not_there.py" in e and ":func" not in e for e in errors)
    assert any("tests/test_not_there" in e for e in errors)


def test_path_exists_extension_and_glob_rules(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("")
    assert timeout_split.path_exists(str(tmp_path), "tests/test_x")
    assert timeout_split.path_exists(str(tmp_path), "tests/test_x.py")
    assert timeout_split.path_exists(str(tmp_path), "tests/test_*.py")
    assert not timeout_split.path_exists(str(tmp_path), "tests/test_y")
    assert not timeout_split.path_exists(str(tmp_path), "tests/test_y.py")


def test_path_exists_is_exact_and_stays_inside_the_root(tmp_path):
    root = tmp_path / "wt"
    (root / "tests").mkdir(parents=True)
    (root / "factory" / "runner").mkdir(parents=True)
    (root / "tests" / "test_x_other.py").write_text("")
    (tmp_path / "outside.py").write_text("")
    # a sibling that merely starts with the name does not count
    assert not timeout_split.path_exists(str(root), "tests/test_x")
    # a directory prefix does not count
    assert not timeout_split.path_exists(str(root), "factory/run")
    assert timeout_split.path_exists(str(root), "factory/runner")
    # nothing outside the root, with or without a glob
    assert not timeout_split.path_exists(str(root), "factory/../../outside.py")
    assert not timeout_split.path_exists(str(root), "factory/../../*")
    assert not timeout_split._is_repo_path("factory/../../etc/hosts")
