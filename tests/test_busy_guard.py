"""Shared installer busy guard (factory/busy_guard.py): only the factory's own work counts as busy;
a person's agy/claude/codex/editor session never does. Synthetic ps output only."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from factory import busy_guard as bg
from factory import self_install as si

ROOT = Path(__file__).resolve().parents[1]
T = "Sat Dec  6 09:00:00 2026"


def _line(pid: int, ppid: int, cmd: str) -> str:
    return f"{pid:>6} {ppid:>6} {T} {cmd}"


USER_AGY = _line(6526, 1, "/opt/homebrew/bin/agy")
USER_AGY_ARGS = _line(6527, 1, "agy --resume")
USER_TOOLS = "\n".join([
    _line(700, 1, "/usr/local/bin/claude"),
    _line(701, 1, "codex"),
    _line(702, 1, "vim /x/ops/hermes/factory-job.sh"),
    _line(703, 1, "tail -f /x/handoffs/jobs/factory-job.sh.log"),
    _line(704, 1, "grep factory-merge-pr.sh"),
])
JOB = _line(900, 1, "/bin/bash /h/bin/factory-job.sh factory-x 2")
MERGE = _line(901, 1, "/bin/bash /h/bin/factory-merge-pr.sh factory-x")
RUNNER = _line(910, 1, "/bin/bash /h/bin/factory-runners/fj-factory-x-claude-r1.sh")
AGY_CHILD = _line(911, 910, "agy -p do-the-card")


def busy(text: str, self_pid: int = 99999):
    return bg.factory_work(bg.parse_ps(text), self_pid=self_pid)


def test_user_agy_is_not_busy():
    assert busy("\n".join([USER_AGY, USER_AGY_ARGS, USER_TOOLS])) == []


@pytest.mark.parametrize("line", [
    JOB, MERGE, RUNNER,
    _line(902, 1, "/h/venv/bin/python3 /h/lib/strands_session.py --card x"),
    _line(903, 1, "/bin/bash /h/bin/factory-runners/unstall-chain-x.sh"),
    _line(904, 1, "/bin/bash /h/bin/factory-runners/req-fix-round.sh card claude 4 claude"),
    _line(905, 1, "/h/bin/factory-job.sh factory-x 1"),
    _line(906, 1, "/usr/bin/env bash /h/bin/factory-merge-pr.sh factory-x"),
])
def test_factory_work_is_busy(line):
    got = busy("\n".join([USER_AGY, line]))
    assert [p.pid for p in got] == [int(line.split()[0])]


def test_agy_child_of_factory_runner_is_busy():
    got = busy("\n".join([USER_AGY, RUNNER, AGY_CHILD]))
    assert {p.pid for p in got} == {910, 911}


def test_callers_own_ancestors_do_not_count():
    # The post-merge self-install runs inside factory-merge-pr.sh: that merge is the caller, not
    # other factory work, so it must not block its own install.
    text = "\n".join([MERGE, _line(950, 901, "python -m factory.self_install run"),
                      _line(951, 950, "python -m factory.busy_guard")])
    assert busy(text, self_pid=951) == []
    assert [p.pid for p in busy(text + "\n" + JOB, self_pid=951)] == [900]


def test_describe_names_pid_start_and_command():
    out = bg.describe(busy(JOB))
    assert "pid 900" in out and T.split()[0] in out and "factory-job.sh factory-x 2" in out


def _fake_ps(tmp: Path, lines: str) -> str:
    d = tmp / "bin"
    d.mkdir(exist_ok=True)
    (d / "ps.out").write_text(lines + "\n")
    ps = d / "ps"
    ps.write_text(f"#!/bin/sh\ncat '{d / 'ps.out'}'\n")
    ps.chmod(0o755)
    return f"{d}{os.pathsep}{os.environ.get('PATH', '')}"


def _cli(tmp: Path, lines: str):
    env = dict(os.environ, PATH=_fake_ps(tmp, lines), PYTHONPATH=str(ROOT))
    return subprocess.run([sys.executable, "-m", "factory.busy_guard"], env=env, capture_output=True,
                          text=True, check=False)


def test_cli_idle_and_busy(tmp_path):
    p = _cli(tmp_path, USER_AGY)
    assert p.returncode == 0, p.stdout + p.stderr
    p = _cli(tmp_path, USER_AGY + "\n" + MERGE)
    assert p.returncode == bg.BUSY_RC
    assert "refused: factory busy" in p.stdout and "pid 901" in p.stdout and "factory-merge-pr.sh" in p.stdout


def test_cli_fails_closed_when_ps_fails(tmp_path):
    d = tmp_path / "bin"
    d.mkdir()
    (d / "ps").write_text("#!/bin/sh\nexit 1\n")
    (d / "ps").chmod(0o755)
    env = dict(os.environ, PATH=f"{d}{os.pathsep}{os.environ['PATH']}", PYTHONPATH=str(ROOT))
    p = subprocess.run([sys.executable, "-m", "factory.busy_guard"], env=env, capture_output=True,
                       text=True, check=False)
    assert p.returncode == bg.BUSY_RC and "could not" in p.stdout


@pytest.mark.parametrize("script", ["ops/hermes/install-factory-requests.sh",
                                    "ops/hermes/install-factory-script.sh"])
def test_installers_share_the_guard(script):
    text = (ROOT / script).read_text()
    assert "factory.busy_guard" in text
    assert "agy" not in text.split("set -euo pipefail", 1)[1]


def _run_requests_installer(tmp: Path, lines: str):
    hh = tmp / "hh"
    env = dict(os.environ, PATH=_fake_ps(tmp, lines), HERMES_HOME=str(hh), FACTORY_PYTHON=sys.executable)
    return subprocess.run(["bash", str(ROOT / "ops/hermes/install-factory-requests.sh"), "--dry-run"],
                          env=env, capture_output=True, text=True, check=False)


def test_requests_installer_dry_run_with_only_user_agy(tmp_path):
    p = _run_requests_installer(tmp_path, USER_AGY)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "refused" not in p.stdout and "dry-run" in p.stdout


@pytest.mark.parametrize("line,pid", [(JOB, "pid 900"), (MERGE, "pid 901")])
def test_requests_installer_refuses_factory_work(tmp_path, line, pid):
    p = _run_requests_installer(tmp_path, USER_AGY + "\n" + line)
    assert p.returncode == 3
    assert "refused: factory busy" in p.stdout and pid in p.stdout


def test_self_install_uses_the_same_predicate():
    assert si.BUSY_RC == bg.BUSY_RC
    assert si.factory_busy is bg.factory_busy
