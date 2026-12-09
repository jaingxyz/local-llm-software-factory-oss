"""A card round must always be able to commit: the sandbox allows the card branch ref and reflog
by exact path, but not creating a missing ``refs/heads/card`` directory (git prunes empty ref
dirs once branches live only in packed-refs). The launcher pre-creates the directories, outside
the sandbox, in the repo the card commits through (this repo, or a listed target checkout). The
profile deliberately does NOT allow the directories themselves (that would permit rmdir, rename
and symlink of them, i.e. redirecting every card's refs). Mocked / offline.
"""
from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path

import pytest

from factory.runner import scope

CARD = "factory-99-ref-dir"


class _CP:
    def __init__(self, rc=0, stdout=""):
        self.returncode, self.stdout = rc, stdout


def _layout(tmp_path, target=""):
    """(spec, common git dir). Linked worktree whose refs/heads/card dirs were pruned: refs/heads
    exists but not refs/heads/card (nor logs/refs/heads/card)."""
    home = tmp_path / "home"
    base = home / "code" / "factory-wt"
    wt = (base / target / CARD) if target else (base / CARD)
    wt.mkdir(parents=True)
    repo = home / "code" / ("target-repo" if target else "local-llm-software-factory")
    common = repo / ".git"
    for d in ("objects", "hooks", "info", "refs/heads", "logs/refs/heads", "worktrees/" + CARD):
        (common / d).mkdir(parents=True)
    (common / "config").write_text("[core]\n")
    (common / "packed-refs").write_text("0" * 40 + f" refs/heads/card/{CARD}\n")
    (common / "worktrees" / CARD / "commondir").write_text("../..\n")
    (wt / ".git").write_text("gitdir: " + os.path.realpath(common / "worktrees" / CARD) + "\n")
    jobs = home / ".hermes" / "handoffs" / "jobs"
    jobs.mkdir(parents=True)
    spec = scope.Spec(card=CARD, round=1, engine="hermes", worktree=str(wt), jobs_dir=str(jobs),
                      repo=str(home / "code" / "local-llm-software-factory"), python="/venv/bin/python",
                      home=str(home), temp_dirs=(), target=target,
                      git_repo=str(repo) if target else "")
    return spec, common


def _sandbox(tmp_path):
    p = tmp_path / "sandbox-exec"
    p.write_text("#!/bin/sh\n")
    return str(p)


@pytest.mark.parametrize("target", ["", "plumerize"])
def test_ensure_ref_dirs_creates_missing_parents_in_the_commit_repo(tmp_path, target):
    spec, common = _layout(tmp_path, target)
    assert not (common / "refs" / "heads" / "card").exists()
    made = scope.ensure_ref_dirs(spec)
    assert (common / "refs" / "heads" / "card").is_dir()
    assert (common / "logs" / "refs" / "heads" / "card").is_dir()
    assert set(made) == {str(common / "refs/heads/card"), str(common / "logs/refs/heads/card")}
    # idempotent, and additive: an existing loose ref survives
    (common / "refs" / "heads" / "card" / CARD).write_text("1" * 40 + "\n")
    scope.ensure_ref_dirs(spec)
    assert (common / "refs" / "heads" / "card" / CARD).read_text() == "1" * 40 + "\n"


def test_ensure_ref_dirs_never_raises(tmp_path):
    spec, common = _layout(tmp_path)
    (common / "refs" / "heads").rmdir()
    (common / "refs" / "heads").write_text("a file, so the dir cannot be made")
    scope.ensure_ref_dirs(spec)  # OSError swallowed: the launch proceeds as before


def test_profile_does_not_allow_the_ref_dirs_themselves(tmp_path):
    """Allowing the directory path would permit rmdir/rename/symlink of refs/heads/card (review of
    PR 297): only the card's own ref + reflog files (and their .lock) are allowed."""
    spec, common = _layout(tmp_path)
    allow = scope.git_write_rules(spec, "deny-git")[0]
    assert "(literal" not in allow
    assert "refs/heads/card/factory\\-99\\-ref\\-dir" in allow
    assert "refs/heads/main" not in allow


def test_run_engine_and_run_step_precreate_the_dirs_before_launch(tmp_path):
    for target in ("", "plumerize"):
        spec, common = _layout(tmp_path / (target or "own"), target)
        seen = {}

        def popen(argv, **kw):
            seen["existed"] = (common / "refs" / "heads" / "card").is_dir()
            return _CP(0, "")

        spec.engine = "strands"
        scope.run_engine(spec, str(tmp_path / "p"), cwd=spec.worktree, popen=popen,
                         log_runner=lambda *a, **k: _CP(0, ""), sandbox_exec=_sandbox(tmp_path),
                         out=io.StringIO())
        assert seen["existed"], "engine launched before refs/heads/card existed"
        os.rmdir(common / "refs" / "heads" / "card")
        seen.clear()
        spec.step = "tests"
        scope.run_step(spec, ["true"], log=str(tmp_path / "log"), popen=popen,
                       log_runner=lambda *a, **k: _CP(0, ""), sandbox_exec=_sandbox(tmp_path))
        assert seen["existed"], "job step launched before refs/heads/card existed"


def _nestable() -> bool:
    if not os.path.exists(scope.SANDBOX_EXEC):
        return False
    return subprocess.run([scope.SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                          capture_output=True).returncode == 0


@pytest.mark.skipif(not _nestable(), reason="needs macOS sandbox-exec, not nested in one")
@pytest.mark.parametrize("engine", ["claude", "strands", "hermes", "job"])
def test_real_sandbox_commits_a_ref_in_the_precreated_dir_but_cannot_redirect_it(tmp_path, engine):
    """Real Seatbelt: after the launcher pre-creates refs/heads/card the round can write the ref
    (+ .lock) and reflog, but cannot rmdir / rename / symlink the ref dirs (which would redirect
    every card's refs), create sibling ref dirs, or write main/hooks."""
    spec, common = _layout(tmp_path)
    spec.engine = engine
    spec.step = "tests" if engine == "job" else ""
    scope.ensure_ref_dirs(spec)
    real = Path(os.path.realpath(common))
    other = real / "refs/heads/card/factory-98-other"
    other.write_text("2" * 40 + "\n")
    (real / "logs/refs/heads/card/factory-98-other").write_text("log\n")
    prof = scope.seatbelt_profile(spec)

    def sh(cmd):
        return subprocess.run([scope.SANDBOX_EXEC, "-p", prof, "/bin/sh", "-c", cmd],
                              capture_output=True, cwd=spec.worktree).returncode

    ref = real / "refs/heads/card" / CARD
    assert sh(f"echo x > {ref}.lock && echo x > {real}/logs/refs/heads/card/{CARD} && mv {ref}.lock {ref}") == 0
    assert ref.exists()
    wt = spec.worktree
    for d in ("refs/heads/card", "logs/refs/heads/card"):
        assert sh(f"mv {real}/{d} {wt}/moved") != 0
        assert sh(f"rmdir {real}/{d}") != 0
        assert sh(f"rm -rf {real}/{d}") != 0
        assert sh(f"ln -s {wt} {real}/{d}.link") != 0
        assert (real / d).is_dir() and not (real / d).is_symlink()
    assert other.read_text() == "2" * 40 + "\n"
    assert sh(f"mkdir {real}/refs/heads/evil") != 0
    assert sh(f"echo x > {real}/refs/heads/main") != 0
    assert sh(f"echo x > {real}/hooks/post-commit") != 0
