"""factory-120/155: factory-job.sh target-repo guard.

A card builds this repo (local-llm-software-factory) unless its ``Repo:`` line names another
target listed in ``config/targets.yaml``; unlisted repos end with a foreign-repo needs-action.
The tests run the guard (and the push/PR block) cut out of the real ``ops/hermes/factory-job.sh``
(no hand-copied pattern), with a temp targets config, a fake ``factory-report.sh`` and fake
``git``/``gh`` on PATH, all under ``tmp_path``.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "ops" / "hermes" / "factory-job.sh"
GUARD_START = "# factory-120 target-repo guard"
GUARD_END = "# factory-64 (docs/engine-scope"


def _script() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def _guard() -> str:
    s = _script()
    start = s.index(GUARD_START)
    return s[start:s.index(GUARD_END, start)]


TARGETS_YAML = """\
default: local-llm-software-factory
worktree_root: {root}
targets:
  local-llm-software-factory:
    path: ~/code/local-llm-software-factory
    gh: jaingxyz/local-llm-software-factory
    base: main
    test_command: pytest -q tests
  demo-app:
    path: {demo}
    gh: jaingxyz/demo-app
    base: trunk
    test_command: make test
"""


def _targets_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "targets.yaml"
    cfg.write_text(TARGETS_YAML.format(root=tmp_path / "wt", demo=tmp_path / "demo-app"), encoding="utf-8")
    return cfg


def _run(tmp_path: Path, card_text: str | None, card: str = "card-x", sentinel: str = 'echo PASSED-GUARD',
         fakes: dict[str, str] | None = None, extra_env: dict[str, str] | None = None):
    tasks = tmp_path / "tasks"
    jobs = tmp_path / "jobs"
    fake = tmp_path / "fake-bin"
    hbin = tmp_path / ".hermes" / "bin"
    for d in (tasks, jobs, fake, hbin):
        d.mkdir(parents=True, exist_ok=True)
    if card_text is not None:
        (tasks / f"{card}.md").write_text(card_text, encoding="utf-8")
    reports = tmp_path / "reports.log"
    forbidden = tmp_path / "forbidden.log"
    rep = hbin / "factory-report.sh"
    rep.write_text(f'#!/bin/bash\necho "$*" >> "{reports}"\n')
    rep.chmod(0o755)
    for name in ("git", "gh"):
        p = fake / name
        body = (fakes or {}).get(name, "exit 1")
        p.write_text(f'#!/bin/bash\necho "{name} $*" >> "{forbidden}"\n{body}\n')
        p.chmod(0o755)
    S = jobs / f"{card}.r2"
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{fake}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "T": str(tasks), "J": str(jobs), "S": str(S), "log": f"{S}.log",
        "card": card, "engine": "hermes", "round": "2", "mode": "build",
        "PY": sys.executable, "R": str(REPO_ROOT), "WT": str(tmp_path / "factory-wt" / card),
        "FACTORY_TARGETS_CONFIG": str(_targets_config(tmp_path)),
        **(extra_env or {}),
    }
    # Sentinel after the guard: reached only when the guard lets the card through.
    script = _guard() + f'\n{sentinel}\n'
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    return r, reports, forbidden, S


def _read(p: Path) -> str:
    return p.read_text() if p.exists() else ""


@pytest.mark.parametrize("line", [
    "Repo: sample-app-app. Data class: O.",
    "Repo: sample-app-app",
    "Repo: jaingxyz/sample-app-app.",
    "Repo: someone-else/local-llm-software-factory.",
    "Repo: local-llm-software-factory-fork",
])
def test_foreign_repo_needs_action_without_push_or_pr(tmp_path, line):
    r, reports, forbidden, S = _run(tmp_path, f"# card-x — t\n{line}\nRound cap: 3.\n")
    assert r.returncode == 0, r.stderr
    assert "PASSED-GUARD" not in r.stdout
    rep = _read(reports)
    assert rep.startswith("card-x needs-action r2 engine=hermes foreign-repo:"), rep
    assert _read(Path(f"{S}.status")).strip() == "aborted foreign-repo"
    log = _read(Path(f"{S}.log"))
    assert "REPO MISMATCH" in log and "card=card-x" in log
    assert f"see {S}.log" in rep  # the report points at the log that holds the message
    assert _read(forbidden) == ""  # no git push, no gh pr create — no git/gh at all


@pytest.mark.parametrize("text", [
    "# card-x — t\nRepo: local-llm-software-factory. Data class: O.\n",
    "# card-x — t\nRepo: local-llm-software-factory\n",
    "# card-x — t\nRepo: jaingxyz/local-llm-software-factory. Data class: O.\n",
    "# card-x — t\nData class: O.\nRound cap: 3.\n",  # no Repo: line => this repo
    "# card-x — t\nSee the `Repo: sample-app-app` example in the docs.\n",  # not at line start
    None,  # no task file: the round-cap gate refuses that case, not this guard
])
def test_normal_card_unchanged(tmp_path, text):
    r, reports, forbidden, S = _run(tmp_path, text)
    assert r.returncode == 0, r.stderr
    assert "PASSED-GUARD" in r.stdout
    assert _read(reports) == ""
    assert not Path(f"{S}.status").exists()
    assert not Path(f"{S}.log").exists()
    assert _read(forbidden) == ""


def test_first_repo_line_wins(tmp_path):
    r, reports, _, _ = _run(tmp_path, "Repo: sample-app-app.\nRepo: local-llm-software-factory.\n")
    assert "PASSED-GUARD" not in r.stdout
    assert "'sample-app-app'" in _read(reports)


def test_guard_runs_before_any_side_effecting_step():
    """The guard sits after the round-cap gate and before the job log exec, memgate,
    kanban claim, worktree creation and every git/gh call."""
    s = _script()
    g = s.index(GUARD_START)
    assert s.index("round cap gate refused") < g
    head = s[:g]
    for later in ('exec >>"$log"', "MEMGATE=", "factory.runner.branch_reuse", "gh pr create", "git push", 'gh api "repos/'):
        assert later in s, later
        assert later not in head, later
        assert s.index(later) > g, later
    # the rep() helper is defined exactly once, ahead of its first use
    assert s.count('rep(){ "$HOME/.hermes/bin/factory-report.sh"') == 1


def test_push_visibility_guard_kept():
    """The private-visibility push guard stays; it now checks the resolved slug (default: this repo)."""
    s = _script()
    assert 'GH_REPO="jaingxyz/local-llm-software-factory"' in _guard()
    assert 'gh api "repos/$GH_REPO" --jq .visibility' in s


# --- factory-155: listed target repos (config/targets.yaml via factory.targets) ---

VARS = 'echo "PASSED-GUARD TGT=$TGT GR=$GR GH=$GH_REPO WT=$WT BASE=${FACTORY_BASE:-} TEST=$TGT_TEST"'


@pytest.mark.parametrize("line", ["Repo: demo-app. Data class: O.", "Repo: jaingxyz/demo-app"])
def test_listed_target_accepted_and_resolved(tmp_path, line):
    r, reports, forbidden, S = _run(tmp_path, f"# card-x — t\n{line}\n", sentinel=VARS)
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "PASSED-GUARD TGT=demo-app " in out
    assert f"GR={tmp_path / 'demo-app'} " in out
    assert "GH=jaingxyz/demo-app " in out
    assert f"WT={tmp_path / 'wt' / 'demo-app' / 'card-x'} " in out
    assert "BASE=trunk " in out and "TEST=make test" in out
    assert _read(reports) == "" and not Path(f"{S}.status").exists()
    assert _read(forbidden) == ""


@pytest.mark.parametrize("text", [
    "# card-x — t\nRepo: local-llm-software-factory.\n",
    "# card-x — t\nData class: O.\n",
])
def test_default_target_unchanged(tmp_path, text):
    r, *_ = _run(tmp_path, text, sentinel=VARS)
    assert f"PASSED-GUARD TGT= GR={REPO_ROOT} GH=jaingxyz/local-llm-software-factory " \
           f"WT={tmp_path / 'factory-wt' / 'card-x'} BASE= TEST=" in r.stdout


def test_unlisted_owner_of_listed_name_refused(tmp_path):
    r, reports, _, S = _run(tmp_path, "Repo: someone-else/demo-app.\n")
    assert "PASSED-GUARD" not in r.stdout
    assert "foreign-repo:" in _read(reports) and "not a target listed" in _read(reports)
    assert _read(Path(f"{S}.status")).strip() == "aborted foreign-repo"


def _push_block() -> str:
    s = _script()
    start = s.index("# --- GitHub PR flow")
    return s[start:s.index("# --- factory-57 guest-suite", start)]


GH_FAKE = """case "$1 $2" in
  "api "*) echo "$FAKE_VIS";;
  "pr create") echo https://github.com/x/y/pull/7;;
esac
exit 0"""
GIT_FAKE = """case "$1 $2" in
  "remote get-url") echo "$FAKE_ORIGIN";;
esac
exit 0"""


def _run_push(tmp_path: Path, card_text: str, vis: str, origin: str):
    fpy = tmp_path / "fake-py"
    fpy.write_text("#!/bin/bash\nexit 0\n")
    fpy.chmod(0o755)
    # Guard (resolves the target) then the real push/PR block, with tests green.
    sentinel = f'PY="{fpy}"; trc=0; base=HEAD; FACTORY_BASE=${{FACTORY_BASE:-main}}\n' + _push_block()
    return _run(tmp_path, card_text, sentinel=sentinel, fakes={"gh": GH_FAKE, "git": GIT_FAKE},
                extra_env={"FAKE_VIS": vis, "FAKE_ORIGIN": origin})


def test_listed_private_target_pushes_card_branch_and_opens_pr_on_target_base(tmp_path):
    r, reports, calls, _ = _run_push(tmp_path, "Repo: demo-app.\n", "private", "git@github.com:jaingxyz/demo-app.git")
    log = _read(calls)
    assert "gh api repos/jaingxyz/demo-app --jq .visibility" in log
    assert "git push -q origin card/card-x:refs/heads/card/card-x" in log
    assert "gh pr create --repo jaingxyz/demo-app --base trunk --head card/card-x" in log
    assert "needs-action" not in _read(reports)


def test_public_target_refused_before_push(tmp_path):
    r, reports, calls, _ = _run_push(tmp_path, "Repo: demo-app.\n", "public", "git@github.com:jaingxyz/demo-app.git")
    log = _read(calls)
    assert "gh api repos/jaingxyz/demo-app" in log
    assert "git push" not in log and "pr create" not in log
    assert "visibility='public'" in _read(reports) and "NOT pushing card/card-x" in _read(reports)


def test_target_with_foreign_origin_refused_before_push(tmp_path):
    r, reports, calls, _ = _run_push(tmp_path, "Repo: demo-app.\n", "private", "https://github.com/upstream/demo-app.git")
    log = _read(calls)
    assert "git push" not in log and "pr create" not in log
    assert "origin remote" in _read(reports) and "NOT pushing" in _read(reports)


def test_default_card_push_unchanged(tmp_path):
    r, reports, calls, _ = _run_push(tmp_path, "Data class: O.\n", "private", "unused")
    log = _read(calls)
    assert "gh api repos/jaingxyz/local-llm-software-factory --jq .visibility" in log
    assert "git remote get-url" not in log  # the origin check applies only to non-default targets
    assert "git push -q origin card/card-x:refs/heads/card/card-x" in log
    assert "gh pr create --repo jaingxyz/local-llm-software-factory --base main" in log


def test_target_test_command_and_git_steps_use_resolved_values():
    s = _script()
    assert 'git -C "$GR" fetch -q origin "$FACTORY_BASE"' in s
    assert 'factory.runner.branch_reuse --repo "$GR" --card "$card" --worktree "$WT"' in s
    assert 'scoped_step tests /bin/bash -c "$TGT_TEST"' in s
    assert 'scoped_step tests env PYTHONDONTWRITEBYTECODE=1 "$PY" -m pytest' in s  # default unchanged


# --- scope sandbox for a listed non-default target (nested worktree, target .git) -----------

sys.path.insert(0, str(REPO_ROOT))
from factory.runner import scope as _scope  # noqa: E402


def _nested(tmp_path: Path, target: str = "other-repo", card: str = "card-x"):
    home = tmp_path / "home"
    wt = home / "code" / "factory-wt" / target / card
    wt.mkdir(parents=True)
    gr = home / "code" / target
    (gr / ".git" / "worktrees" / card).mkdir(parents=True)
    (wt / ".git").write_text(f"gitdir: {gr / '.git' / 'worktrees' / card}\n", encoding="utf-8")
    (tmp_path / "jobs").mkdir()
    spec = _scope.Spec(card=card, round=1, engine="claude", worktree=str(wt), jobs_dir=str(tmp_path / "jobs"),
                       repo=str(tmp_path / "factory"), python=sys.executable, home=str(home),
                       target=target, git_repo=str(gr))
    return spec, wt, gr


def test_scope_canonical_worktree_nested_for_target(tmp_path):
    assert _scope.canonical_worktree("c", str(tmp_path)) == str(tmp_path / "code" / "factory-wt" / "c")
    assert _scope.canonical_worktree("c", str(tmp_path), "t") == str(tmp_path / "code" / "factory-wt" / "t" / "c")
    for bad in ("..", ".", "a/b", "x y"):
        with pytest.raises(ValueError):
            _scope.canonical_worktree("c", str(tmp_path), bad)


def test_scope_preflight_accepts_nested_target_worktree(tmp_path):
    spec, wt, _ = _nested(tmp_path)
    assert _scope.preflight(spec, str(wt), str(wt)) is None
    spec.target = ""  # without the target the nested path is still refused
    assert _scope.preflight(spec, str(wt), str(wt)).startswith("worktree-not-canonical")
    spec.target = "another"
    assert _scope.preflight(spec, str(wt), str(wt)).startswith("worktree-not-canonical")


def test_scope_run_step_accepts_nested_target_worktree(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_REPORTS_DIR", str(tmp_path / "reports"))
    spec, wt, _ = _nested(tmp_path)
    spec.step = "tests"
    seen = {}

    def popen(argv, **kw):
        seen["cwd"] = kw["cwd"]
        return subprocess.CompletedProcess(argv, 0)

    fake_sb = tmp_path / "sandbox-exec"
    fake_sb.write_text("", encoding="utf-8")
    quiet = lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="")  # noqa: E731
    rc = _scope.run_step(spec, ["true"], log=str(tmp_path / "log"), popen=popen, log_runner=quiet,
                         sandbox_exec=str(fake_sb))
    assert rc == 0 and seen["cwd"] == str(wt.resolve())
    spec.target = ""
    assert _scope.run_step(spec, ["true"], log=str(tmp_path / "log"), popen=popen, log_runner=quiet,
                           sandbox_exec=str(fake_sb)) == 2


def test_scope_git_permissions_come_from_target_repo(tmp_path):
    spec, wt, gr = _nested(tmp_path)
    git = str(gr.resolve() / ".git")
    allowed = _scope.read_allow_paths(spec)
    assert git in allowed
    assert str((tmp_path / "factory").resolve() / ".git") not in allowed
    common, admin = _scope.git_dirs(spec)
    assert common == git and admin == os.path.join(git, "worktrees", "card-x")
    assert os.path.join(git, "objects") in " ".join(_scope.git_write_rules(spec, ""))
    spec.git_repo = ""  # default: --repo, exactly as before
    assert _scope.git_dirs(spec)[0] == str((tmp_path / "factory").resolve() / ".git")


def test_scope_cli_takes_target_and_git_repo(tmp_path):
    spec, wt, gr = _nested(tmp_path)
    out = subprocess.run([sys.executable, "-P", str(REPO_ROOT / "factory" / "runner" / "scope.py"), "exec",
                          "--card", "card-x", "--round", "1", "--step", "nope", "--worktree", str(wt),
                          "--jobs-dir", str(tmp_path / "jobs"), "--repo", str(tmp_path / "factory"),
                          "--python", sys.executable, "--log", str(tmp_path / "log"),
                          "--target", "other-repo", "--git-repo", str(gr), "--", "true"],
                         capture_output=True, text=True, timeout=60,
                         env={**os.environ, "HOME": str(tmp_path / "home"),
                              "FACTORY_REPORTS_DIR": str(tmp_path / "reports")})
    assert out.returncode == 2, out.stderr  # arguments parsed; refused only for the bad step name
    assert "step-not-allowed" in (tmp_path / "log").read_text(encoding="utf-8")


def test_job_passes_target_and_git_repo_to_scope_helpers():
    s = _script()
    assert 'SCOPE_TGT=(--target "$TGT" --git-repo "$GR")' in s
    for helper in ('scope.py" exec', "factory.runner.scope run", "factory.runner.scope hermes"):
        line = next(l for l in s.splitlines() if helper in l)
        assert '"${SCOPE_TGT[@]}"' in line, helper
    review = next(l for l in s.splitlines() if "--step review-tests" in l)
    assert "${TGT:+--target $TGT --git-repo $GR}" in review
