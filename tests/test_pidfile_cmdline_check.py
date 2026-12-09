"""A pid file is live only if the process command line is a factory job.

Hermetic: temp HOME / FACTORY_HERMES_HOME. The "live" pid is a short `sleep` started by the test
(so kill -0 succeeds); its reported command line is faked (a fake `ps` first on PATH for
factory-detach.sh, a stubbed pid_command for factory-requests.py), so the tests do not depend on
`ps` being able to see other processes.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DETACH = ROOT / "ops" / "hermes" / "factory-detach.sh"
REQUESTS = ROOT / "ops" / "hermes" / "factory-requests.py"

UNRELATED = "/usr/bin/python3 -m pip install semgrep"
FACTORY_JOB = "/bin/bash /x/.hermes/bin/factory-job.sh card-x 1 hermes"
REQ_FIX_ROUND = "/bin/bash /x/factory-runners/req-fix-round.sh card claude 4 claude"


def _dead_pid() -> int:
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


@pytest.fixture
def live():
    p = subprocess.Popen(["sleep", "30"])
    yield p.pid
    p.kill()
    p.wait()


# ---- factory-detach.sh ----------------------------------------------------------------------

@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    fb = h / ".local" / "bin"
    fb.mkdir(parents=True)
    ps = fb / "ps"  # factory-detach.sh puts $HOME/.local/bin first on PATH
    ps.write_text('#!/bin/bash\n[ -n "${FAKE_PS_CMD:-}" ] || exit 1\necho "$FAKE_PS_CMD"\n')
    ps.chmod(0o755)
    (h / ".hermes" / "handoffs" / "jobs").mkdir(parents=True)
    return h


def _detach(home: Path, name: str, marker: Path, ps_cmd: str = ""):
    env = dict(os.environ, HOME=str(home), FAKE_PS_CMD=ps_cmd)
    return subprocess.run(["bash", str(DETACH), name, "/usr/bin/touch", str(marker)],
                          env=env, capture_output=True, text=True, timeout=30)


def _pidfile(home: Path, name: str) -> Path:
    return home / ".hermes" / "handoffs" / "jobs" / f"{name}.pid"


def _wait(path: Path) -> bool:
    for _ in range(50):
        if path.exists():
            return True
        time.sleep(0.1)
    return False


def test_detach_reused_pid_is_stale_and_backed_up(tmp_path, home, live):
    name = "fj-card-x-hermes-r1"
    _pidfile(home, name).write_text(f"{live}\n")
    marker = tmp_path / "ran"
    r = _detach(home, name, marker, UNRELATED)
    assert "already running" not in r.stdout
    assert _wait(marker), r.stdout + r.stderr
    backups = list((home / "factory-backups").glob(f"stale-pidfiles-*/{name}.pid"))
    assert len(backups) == 1
    assert backups[0].read_text().strip() == str(live)


def test_detach_unknown_cmdline_is_stale(tmp_path, home, live):
    name = "fj-card-u-hermes-r1"
    _pidfile(home, name).write_text(f"{live}\n")
    marker = tmp_path / "ran"
    _detach(home, name, marker, "")  # ps cannot show the command
    assert _wait(marker)
    assert list((home / "factory-backups").glob(f"stale-pidfiles-*/{name}.pid"))


def test_detach_backup_failure_keeps_pidfile(tmp_path, home, live):
    name = "fj-card-b-hermes-r1"
    _pidfile(home, name).write_text(f"{live}\n")
    (home / "factory-backups").write_text("not a dir")  # mkdir -p of the backup dir fails
    marker = tmp_path / "ran"
    r = _detach(home, name, marker, UNRELATED)
    assert r.returncode != 0
    time.sleep(0.5)
    assert not marker.exists()
    assert _pidfile(home, name).read_text().strip() == str(live)


@pytest.mark.parametrize("cmd", [FACTORY_JOB, "/bin/bash /x/factory-runners/fj-card-y-hermes-r1.sh",
                                 REQ_FIX_ROUND])
def test_detach_live_factory_job_still_running(tmp_path, home, live, cmd):
    name = "fj-card-y-hermes-r1"
    _pidfile(home, name).write_text(f"{live}\n")
    marker = tmp_path / "ran"
    r = _detach(home, name, marker, cmd)
    assert "already running" in r.stdout
    time.sleep(0.5)
    assert not marker.exists()
    assert _pidfile(home, name).read_text().strip() == str(live)
    assert not (home / "factory-backups").exists()


def test_detach_dead_pid_starts_without_backup(tmp_path, home):
    name = "fj-card-z-hermes-r1"
    _pidfile(home, name).write_text(f"{_dead_pid()}\n")
    marker = tmp_path / "ran"
    r = _detach(home, name, marker, FACTORY_JOB)
    assert _wait(marker), r.stdout + r.stderr
    assert not (home / "factory-backups").exists()


def test_detach_missing_pidfile_starts(tmp_path, home):
    marker = tmp_path / "ran"
    _detach(home, "fj-card-w-hermes-r1", marker)
    assert _wait(marker)


# ---- factory-requests.py --------------------------------------------------------------------

@pytest.fixture
def req(tmp_path, monkeypatch):
    h = tmp_path / "hermes"
    for d in ("handoffs/requests", "handoffs/jobs", "handoffs/tasks", "handoffs/reports", "bin", "cron"):
        (h / d).mkdir(parents=True, exist_ok=True)
    (h / "cron" / "jobs.json").write_text('{"jobs": []}')
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    monkeypatch.setenv("FACTORY_HERMES_HOME", str(h))
    monkeypatch.setenv("FACTORY_REPO", str(repo))
    spec = importlib.util.spec_from_file_location("factory_requests_t152", REQUESTS)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.ps = lambda: []
    return m, h / "handoffs" / "jobs"


def test_requests_reused_pid_not_alive(req, live, monkeypatch):
    m, jobs = req
    monkeypatch.setattr(m, "pid_command", lambda pid: UNRELATED)
    (jobs / "req-20261205-0036-x-r4-claude.pid").write_text(f"{live}\n")
    assert not m.pidfile_alive("req-20261205-0036-x-r4-claude")
    assert m.busy_reason() == ""


def test_requests_live_factory_job_alive(req, live, monkeypatch):
    m, jobs = req
    monkeypatch.setattr(m, "pid_command", lambda pid: FACTORY_JOB)
    (jobs / "unstall-chain-x.pid").write_text(f"{live}\n")
    assert m.pidfile_alive("unstall-chain-x")
    assert m.busy_reason() == "detached runner unstall-chain-x alive"


def test_requests_wrapper_name_match_alive(req, live, monkeypatch):
    m, _ = req
    monkeypatch.setattr(m, "pid_command", lambda pid: "/bin/bash /tmp/elsewhere/req-abc.sh")
    assert m.alive(live, "req-abc")
    assert not m.alive(live, "req-other")


def test_requests_real_req_fix_round_runner_alive(req, live, monkeypatch):
    # launch_fix_round detaches req-<rid> running factory-runners/req-fix-round.sh; the command
    # line contains neither a factory script name nor req-<rid>, yet it is a live runner.
    m, jobs = req
    monkeypatch.setattr(m, "pid_command", lambda pid: REQ_FIX_ROUND)
    (jobs / "req-20261205-1500-x-r4-claude.pid").write_text(f"{live}\n")
    assert m.pidfile_alive("req-20261205-1500-x-r4-claude")
    assert m.busy_reason() == "detached runner req-20261205-1500-x-r4-claude alive"


def test_requests_dead_or_missing_pid_not_alive(req, monkeypatch):
    m, jobs = req
    monkeypatch.setattr(m, "pid_command", lambda pid: FACTORY_JOB)
    (jobs / "req-dead.pid").write_text(f"{_dead_pid()}\n")
    assert not m.pidfile_alive("req-dead")
    assert not m.pidfile_alive("req-missing")
