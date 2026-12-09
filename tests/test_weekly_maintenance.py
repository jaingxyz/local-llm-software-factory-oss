"""factory-139-weekly-maintenance-a: weekly branch/worktree prune (factory/maintenance/weekly.py).

Fixtures only: a tmp_path bare repo is ``origin``, a clone is the "factory repo", card worktrees live under
tmp_path, and queue/tasks/jobs dirs are fake. ``gh`` is always an injected fake; the real one is never used.
Nothing here touches the live checkout, a live worktree or ~/.hermes.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from factory.maintenance import weekly

REPO_ROOT = Path(__file__).resolve().parents[1]


def git(*args, cwd=None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def refs(repo) -> str:
    return git("-C", str(repo), "for-each-ref", "--format=%(refname) %(objectname)")


class FakeGh:
    def __init__(self, prs=None, rc=0):
        self.prs, self.rc, self.calls = prs or [], rc, []

    def __call__(self, args, cwd):
        self.calls.append(list(args))
        if self.rc:
            return self.rc, "", "gh: not logged in"
        return 0, json.dumps(self.prs), ""


class Recorder:
    """Real git (in tmp_path) plus an argv log and optional per-call hooks."""

    def __init__(self):
        self.calls, self.hooks = [], []

    def __call__(self, cmd, cwd=None):
        self.calls.append(list(cmd))
        for h in self.hooks:
            h(cmd)
        return weekly.default_run(cmd, cwd)

    def index(self, pred):
        return next(i for i, c in enumerate(self.calls) if pred(c))


@pytest.fixture(autouse=True)
def _git_env(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def _no_real_gh(*a, **k):
        raise AssertionError("real gh must not be used in tests")
    monkeypatch.setattr(weekly, "_real_gh", _no_real_gh)


@pytest.fixture
def fx(tmp_path):
    """origin.git (bare) + repo clone. Branches: card/a (merged, worktree wt/a), card/b (merged, no
    worktree), card/c (unmerged, worktree wt/c), card/gone (merged, deleted on origin -> pruned)."""
    origin, repo, wtroot = tmp_path / "origin.git", tmp_path / "repo", tmp_path / "wt"
    git("init", "--bare", "-b", "main", str(origin))
    git("clone", str(origin), str(repo))
    (repo / ".gitignore").write_text("*.pyc\n")
    (repo / "f.txt").write_text("base\n")
    git("add", ".", cwd=repo)
    git("commit", "-m", "base", cwd=repo)
    for b in ("a", "b", "gone"):
        git("checkout", "-b", f"card/{b}", "main", cwd=repo)
        (repo / f"{b}.txt").write_text(b)
        git("add", ".", cwd=repo)
        git("commit", "-m", b, cwd=repo)
        git("checkout", "main", cwd=repo)
        git("merge", "--no-ff", "-m", f"merge {b}", f"card/{b}", cwd=repo)
    git("checkout", "-b", "card/c", "main", cwd=repo)
    (repo / "c.txt").write_text("c")
    git("add", ".", cwd=repo)
    git("commit", "-m", "c", cwd=repo)
    git("checkout", "main", cwd=repo)
    git("push", "origin", "main", "card/a", "card/b", "card/c", "card/gone", cwd=repo)
    git("worktree", "add", str(wtroot / "a"), "card/a", cwd=repo)
    git("worktree", "add", str(wtroot / "c"), "card/c", cwd=repo)
    git("-C", str(origin), "branch", "-D", "card/gone")  # deleted on origin: fetch --prune drops it
    hand = tmp_path / "handoffs"
    for d in ("jobs", "tasks", "inbox/state"):
        (hand / d).mkdir(parents=True)
    (hand / "inbox" / "state" / "queue.json").write_text(json.dumps({"cards": []}))
    sha = {b: git("rev-parse", f"card/{b}", cwd=repo).strip() for b in ("a", "b", "c", "gone")}
    return {"origin": origin, "repo": repo, "wt": wtroot, "jobs": hand / "jobs", "tasks": hand / "tasks",
            "inbox": hand / "inbox", "sha": sha}


def merged_prs(fx, *branches):
    return [{"headRefName": f"card/{b}", "headRefOid": fx["sha"][b], "state": "MERGED",
             "isCrossRepository": False} for b in branches]


def do(fx, apply=False, gh=None, run=None):
    return weekly.run_pass(str(fx["repo"]), str(fx["jobs"]), str(fx["tasks"]), str(fx["inbox"]), apply=apply,
                           gh=gh if gh is not None else FakeGh(), run=run)


def branches(repo) -> set:
    return set(git("branch", "--format=%(refname:short)", cwd=repo).split())


def origin_branches(origin) -> set:
    return set(git("-C", str(origin), "branch", "--format=%(refname:short)").split())


def deletes(rec):
    return [c for c in rec.calls if ("branch" in c and "-d" in c) or ("worktree" in c and "remove" in c)
            or ("push" in c and "--delete" in c)]


# ------------------------------------------------------------------ backup, dry-run, fail-closed

def test_dry_run_changes_no_ref_and_deletes_nothing(fx):
    before_repo, before_origin = refs(fx["repo"]), refs(fx["origin"])
    wts_before = git("worktree", "list", "--porcelain", cwd=fx["repo"])
    rec = Recorder()
    rep = do(fx, run=rec, gh=FakeGh(merged_prs(fx, "a", "b")))
    assert rep.exit_code == 0
    assert refs(fx["repo"]) == before_repo and refs(fx["origin"]) == before_origin
    assert git("worktree", "list", "--porcelain", cwd=fx["repo"]) == wts_before
    assert (fx["wt"] / "a").is_dir()
    assert deletes(rec) == []
    assert ["git", "-C", str(fx["repo"]), "-c", "remote.origin.followRemoteHEAD=never",
            "fetch", "--prune", "--dry-run", "origin"] in rec.calls
    text = "\n".join(rep.lines)
    assert "would prune remote-tracking origin/card/gone" in text
    assert f"would remove worktree {fx['wt'] / 'a'}" in text
    assert "would delete branch card/b" in text and "would delete branch card/a" in text
    assert "would delete branch card/c" not in text
    assert "would delete remote branch origin/card/b" in text
    assert "nothing is deleted" in text and "--apply" in text
    assert rep.backup and os.path.exists(rep.backup)


def test_backup_lists_pre_fetch_refs_and_is_written_before_fetch(fx):
    rec = Recorder()
    seen = {}

    def hook(cmd):
        if "fetch" in cmd:
            files = list((fx["jobs"] / weekly.BACKUP_DIRNAME).glob("backup-*.txt"))
            seen["files"] = [f.read_text() for f in files]
    rec.hooks.append(hook)
    rep = do(fx, apply=True, run=rec)
    assert len(seen["files"]) == 1
    body = seen["files"][0]
    assert f"remote-tracking refs/remotes/origin/card/gone {fx['sha']['gone']}" in body
    assert f"branch card/a {fx['sha']['a']}" in body
    assert f"worktree {fx['wt'] / 'a'} card/a {fx['sha']['a']}" in body
    with open(rep.backup, encoding="utf-8") as fh:
        rep_backup = fh.read()
    assert rep_backup == body


def test_backups_are_never_overwritten(fx):
    r1 = do(fx)
    first = open(r1.backup).read()
    r2 = do(fx)
    assert r1.backup != r2.backup
    with open(r1.backup, encoding="utf-8") as fh:
        r1_backup = fh.read()
    assert r1_backup == first
    assert re.search(rf"backup-\d{{8}}-\d{{6}}-{os.getpid()}-[0-9a-f]{{8}}\.txt$", r2.backup)


def test_no_backup_means_nothing_deleted(fx):
    (fx["jobs"] / weekly.BACKUP_DIRNAME).write_text("not a dir")
    rec = Recorder()
    rep = do(fx, apply=True, run=rec)
    assert rep.exit_code == 1
    assert deletes(rec) == [] and not any("fetch" in c for c in rec.calls)
    assert (fx["wt"] / "a").is_dir() and "card/b" in branches(fx["repo"])


def test_lock_held_skips_everything(fx):
    (fx["jobs"] / weekly.LOCK_DIRNAME).mkdir()
    rec = Recorder()
    for apply in (False, True):
        rep = do(fx, apply=apply, run=rec)
        assert rep.exit_code == 0 and "skipped: lock held" in rep.lines
    assert rec.calls == []
    assert (fx["jobs"] / weekly.LOCK_DIRNAME).is_dir()  # someone else's lock is left alone


def test_lock_is_released_after_a_pass(fx):
    do(fx)
    assert not (fx["jobs"] / weekly.LOCK_DIRNAME).exists()


@pytest.mark.parametrize("breakage", ["bad-queue", "bad-waiting", "no-tasks", "unreadable-status",
                                      "no-inbox-state"])
def test_fail_closed_when_protection_state_unknown(fx, breakage):
    if breakage == "bad-queue":
        (fx["inbox"] / "state" / "queue.json").write_text("{not json")
    elif breakage == "bad-waiting":
        (fx["inbox"] / "state" / "waiting.json").write_text("[1, 2")
    elif breakage == "no-tasks":
        fx["tasks"].rmdir()
    elif breakage == "unreadable-status":
        (fx["jobs"] / "x.r1.status").mkdir()  # open() fails
    else:
        (fx["inbox"] / "state" / "queue.json").unlink()
        (fx["inbox"] / "state").rmdir()
    rec = Recorder()
    gh = FakeGh(merged_prs(fx, "a", "b"))
    rep = do(fx, apply=True, run=rec, gh=gh)
    assert rep.exit_code == 0
    assert rep.skips.get("running state unknown") == 1
    assert deletes(rec) == []
    assert (fx["wt"] / "a").is_dir() and {"card/a", "card/b"} <= branches(fx["repo"])
    assert {"card/a", "card/b"} <= origin_branches(fx["origin"])


@pytest.mark.parametrize("how", ["queued", "waiting", "held", "running-status", "started-marker"])
def test_protected_cards_keep_worktree_and_branches(fx, how):
    if how == "queued":
        (fx["inbox"] / "state" / "queue.json").write_text(json.dumps({"cards": [{"card": "a"}]}))
    elif how == "waiting":
        (fx["inbox"] / "state" / "waiting.json").write_text(json.dumps({"a": {"after": "z"}}))
    elif how == "held":
        (fx["tasks"] / "a.hold").write_text("held\n")
    elif how == "running-status":
        (fx["jobs"] / "a.r2.status").write_text("running engine=hermes\n")
    else:
        (fx["jobs"] / "a.started").write_text("")
    rec = Recorder()
    rep = do(fx, apply=True, run=rec, gh=FakeGh(merged_prs(fx, "a", "b")))
    assert rep.exit_code == 0
    assert (fx["wt"] / "a").is_dir()
    assert "card/a" in branches(fx["repo"]) and "card/a" in origin_branches(fx["origin"])
    assert "card/b" not in branches(fx["repo"])  # unprotected merged branch still pruned
    assert "card/b" not in origin_branches(fx["origin"])


def test_protection_by_worktree_path(fx):
    # a worktree whose directory name is a protected card is kept even when its branch name differs
    git("branch", "other-name", "card/b", cwd=fx["repo"])
    git("worktree", "add", str(fx["wt"] / "d"), "other-name", cwd=fx["repo"])
    (fx["tasks"] / "d.hold").write_text("")
    do(fx, apply=True)
    assert (fx["wt"] / "d").is_dir() and "other-name" in branches(fx["repo"])


def test_finished_started_marker_does_not_protect(fx):
    (fx["jobs"] / "a.started").write_text("")
    (fx["jobs"] / "a.merged").write_text("")
    do(fx, apply=True)
    assert not (fx["wt"] / "a").exists()


@pytest.mark.parametrize("kind", ["untracked", "modified", "ignored"])
def test_dirty_worktree_is_kept(fx, kind):
    a = fx["wt"] / "a"
    if kind == "untracked":
        (a / "new.txt").write_text("x")
    elif kind == "modified":
        (a / "a.txt").write_text("changed")
    else:
        (a / "cache.pyc").write_text("x")
    for apply in (False, True):
        rep = do(fx, apply=apply)
        assert a.is_dir() and (a / "a.txt").exists()
        if kind == "ignored":
            assert rep.skips.get("dirty (ignored only)") == 1
            assert "dirty (ignored only): 1" in rep.lines
        else:
            assert rep.skips.get("dirty") == 1
    assert "card/a" in branches(fx["repo"])  # still checked out in the kept worktree


def test_protection_rechecked_right_before_delete(fx):
    rec = Recorder()

    def hook(cmd):  # card a gets queued between the snapshot and the delete
        if "status" in cmd and str(fx["wt"] / "a") in cmd:
            (fx["inbox"] / "state" / "queue.json").write_text(json.dumps({"cards": [{"card": "a"}]}))
    rec.hooks.append(hook)
    rep = do(fx, apply=True, run=rec)
    assert (fx["wt"] / "a").is_dir() and "card/a" in branches(fx["repo"])
    assert any("became queued/held/running" in ln for ln in rep.lines)


def test_running_state_lost_mid_pass_stops_all_deletes(fx):
    rec = Recorder()

    def hook(cmd):
        if "status" in cmd and str(fx["wt"] / "a") in cmd:
            (fx["inbox"] / "state" / "queue.json").write_text("{broken")
    rec.hooks.append(hook)
    rep = do(fx, apply=True, run=rec, gh=FakeGh(merged_prs(fx, "b")))
    assert deletes(rec) == []
    assert rep.exit_code == 0 and rep.skips.get("running state unknown") == 1


# ------------------------------------------------------------------ apply path

def test_apply_prunes_only_safe_items_in_order(fx):
    rec = Recorder()
    gh = FakeGh(merged_prs(fx, "a", "b"))
    rep = do(fx, apply=True, run=rec, gh=gh)
    assert rep.exit_code == 0, rep.lines
    assert not (fx["wt"] / "a").exists() and (fx["wt"] / "c").is_dir()
    left = branches(fx["repo"])
    assert "main" in left and "card/c" in left
    assert not {"card/a", "card/b", "card/gone"} & left
    assert "refs/remotes/origin/card/gone" not in refs(fx["repo"])  # fetch --prune
    assert origin_branches(fx["origin"]) == {"main", "card/c"}
    # order: worktree remove -> worktree prune -> branch -d
    i_rm = rec.index(lambda c: c[3:5] == ["worktree", "remove"])
    i_prune = rec.index(lambda c: c[3:] == ["worktree", "prune"])
    i_del = rec.index(lambda c: c[3:5] == ["branch", "-d"])
    i_fetch = rec.index(lambda c: c[5:] == ["fetch", "--prune", "origin"])
    assert i_fetch < i_rm < i_prune < i_del
    assert rec.calls[i_rm] == ["git", "-C", str(fx["repo"]), "worktree", "remove", str(fx["wt"] / "a")]
    for c in rec.calls:
        assert "-D" not in c and "--force" not in c and "-f" not in c and "--force-with-lease" not in c
    assert gh.calls == [["pr", "list", "--state", "all", "--json",
                         "headRefName,headRefOid,state,isCrossRepository", "--limit", "1000"]]


def test_apply_never_deletes_main_or_checked_out_branch(fx):
    git("checkout", "card/b", cwd=fx["repo"])
    do(fx, apply=True, gh=FakeGh(merged_prs(fx, "b")))
    assert {"main", "card/b"} <= branches(fx["repo"])
    assert "main" in origin_branches(fx["origin"])


def test_second_apply_is_a_no_op(fx):
    do(fx, apply=True, gh=FakeGh(merged_prs(fx, "a", "b")))
    before, before_o = refs(fx["repo"]), refs(fx["origin"])
    rec = Recorder()
    rep = do(fx, apply=True, run=rec, gh=FakeGh(merged_prs(fx, "a", "b")))
    assert rep.exit_code == 0 and deletes(rec) == []
    assert refs(fx["repo"]) == before and refs(fx["origin"]) == before_o


@pytest.mark.parametrize("pr", [
    {"state": "OPEN"},
    {"state": "CLOSED"},
    {"state": "MERGED", "headRefOid": "0" * 40},
    {"state": "MERGED", "isCrossRepository": True},
    None,
])
def test_remote_branch_kept_unless_pr_merged_at_that_commit(fx, pr):
    prs = merged_prs(fx, "a")
    if pr is not None:
        prs += [{**merged_prs(fx, "b")[0], **pr}]
    rec = Recorder()
    do(fx, apply=True, run=rec, gh=FakeGh(prs))
    assert "card/b" in origin_branches(fx["origin"])
    assert "card/a" not in origin_branches(fx["origin"])
    assert not any("--delete" in c and "card/b" in c for c in rec.calls)


def test_open_pr_wins_over_an_older_merged_one(fx):
    prs = merged_prs(fx, "b") + [{"headRefName": "card/b", "headRefOid": fx["sha"]["b"], "state": "OPEN",
                                  "isCrossRepository": False}]
    do(fx, apply=True, gh=FakeGh(prs))
    assert "card/b" in origin_branches(fx["origin"])


def test_gh_failure_skips_remote_section_but_runs_local(fx):
    rec = Recorder()
    for apply in (False, True):
        rep = do(fx, apply=apply, run=rec, gh=FakeGh(rc=4))
        assert rep.exit_code == 0
        assert any(ln.startswith("remote section unavailable") for ln in rep.lines)
    assert not any("push" in c for c in rec.calls)
    assert {"card/a", "card/b", "card/c"} <= origin_branches(fx["origin"])
    assert not (fx["wt"] / "a").exists() and "card/b" not in branches(fx["repo"])


def test_remote_branch_that_appears_during_fetch_is_skipped(fx, tmp_path):
    other = tmp_path / "other"
    git("clone", str(fx["origin"]), str(other))
    git("checkout", "-b", "card/new", cwd=other)
    git("push", "origin", "card/new", cwd=other)
    new_sha = git("rev-parse", "HEAD", cwd=other).strip()
    prs = [{"headRefName": "card/new", "headRefOid": new_sha, "state": "MERGED", "isCrossRepository": False}]
    rep = do(fx, apply=True, gh=FakeGh(prs))
    assert "card/new" in origin_branches(fx["origin"])
    assert any("not in backup" in ln and "card/new" in ln for ln in rep.lines)


def test_real_gh_is_never_resolved(fx, monkeypatch):
    import shutil

    def boom(*a, **k):
        raise AssertionError("gh resolved")
    monkeypatch.setattr(shutil, "which", boom)
    rec = Recorder()
    do(fx, run=rec)
    do(fx, apply=True, run=rec)
    assert not any(c[0] == "gh" for c in rec.calls)
    with pytest.raises(ValueError):
        weekly.run_pass(str(fx["repo"]), str(fx["jobs"]), str(fx["tasks"]), str(fx["inbox"]))


# ------------------------------------------------------------------ no force, wrapper

NON_TEST_FILES = [REPO_ROOT / "factory" / "maintenance" / "weekly.py",
                  REPO_ROOT / "scripts" / "factory-weekly-maintenance.sh"]


def test_no_force_in_non_test_files():
    py = NON_TEST_FILES[0].read_text()
    for lit in ('"-D"', '"--force"', '"-f"', '"--force-with-lease"', "'-D'", "'--force'"):
        assert lit not in py
    sh = [ln for ln in NON_TEST_FILES[1].read_text().splitlines() if not ln.lstrip().startswith("#")]
    for ln in sh:
        assert "--force" not in ln and " -D" not in ln and "--apply" not in ln


def test_wrapper_runs_dry_run_logs_and_always_exits_zero(tmp_path):
    home = tmp_path / "home"
    py = tmp_path / "py"
    py.write_text(f'#!/bin/bash\necho "args:$*"\necho "pp:$PYTHONPATH" >&2\nexit 3\n')
    py.chmod(0o755)
    env = dict(os.environ, HOME=str(home), PY=str(py))
    script = REPO_ROOT / "scripts" / "factory-weekly-maintenance.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    r = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout == ""
    log = (home / ".hermes" / "handoffs" / "jobs" / "weekly-maintenance.log").read_text()
    assert "args:-m factory.maintenance.weekly\n" in log
    assert f"pp:{REPO_ROOT}" in log
