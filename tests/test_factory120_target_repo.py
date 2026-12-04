"""factory-120: factory-job.sh refuses cards whose ``Repo:`` names another repo.

The factory builds only this repo (local-llm-software-factory). The tests run the guard
block cut out of the real ``ops/hermes/factory-job.sh`` (no hand-copied pattern), with a
fake ``factory-report.sh`` and fake ``git``/``gh`` on PATH, all under ``tmp_path``.
"""
from __future__ import annotations

import os
import subprocess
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


def _run(tmp_path: Path, card_text: str | None, card: str = "card-x"):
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
        p.write_text(f'#!/bin/bash\necho "{name} $*" >> "{forbidden}"\nexit 1\n')
        p.chmod(0o755)
    S = jobs / f"{card}.r2"
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{fake}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "T": str(tasks), "J": str(jobs), "S": str(S), "log": f"{S}.log",
        "card": card, "engine": "hermes", "round": "2", "mode": "build",
    }
    # Sentinel after the guard: reached only when the guard lets the card through.
    script = _guard() + '\necho PASSED-GUARD\n'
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
    for later in ('exec >>"$log"', "MEMGATE=", "worktree add", "gh pr create", "git push", "gh api repos/"):
        assert later in s, later
        assert later not in head, later
        assert s.index(later) > g, later
    # the rep() helper is defined exactly once, ahead of its first use
    assert s.count('rep(){ "$HOME/.hermes/bin/factory-report.sh"') == 1


def test_push_visibility_guard_kept():
    """factory-120 must not weaken the existing private-visibility push guard."""
    s = _script()
    assert "gh api repos/jaingxyz/local-llm-software-factory --jq .visibility" in s
