"""Hermes maintenance pause (factory/maintenance/lock.py, docs/oom-guard.md). Hermetic: tmp paths only."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.maintenance import lock
from factory.runner import stall_escalate as se

NOW = 1_800_000_000.0
REPO = Path(__file__).resolve().parent.parent


def alive(pid):
    return pid == 4242


@pytest.fixture
def lp(tmp_path):
    return tmp_path / "state" / "maintenance.lock"


def test_controller_refuses_to_start_while_held_and_resumes_after_release(lp):
    lock.acquire("memory-dreaming", lp, pid=4242, now=lambda: NOW)
    requeued = []
    assert lock.check(lp, now=lambda: NOW + 60, pid_alive=alive, requeue=requeued.append) == lock.EXIT_HELD
    # A round that tries to start is deferred, not started.
    assert lock.gate("c1", 2, "hermes", path=lp, now=lambda: NOW + 60, pid_alive=alive) == lock.EXIT_HELD
    assert lock.gate("c1", 2, "hermes", path=lp, now=lambda: NOW + 90, pid_alive=alive) == lock.EXIT_HELD
    assert requeued == []
    assert lock.release(lp, pid=4242)
    rc = lock.check(lp, now=lambda: NOW + 120, pid_alive=alive, requeue=lambda i: requeued.append(i) or True)
    assert rc == 0
    assert [(i["card"], i["round"], i["engine"]) for i in requeued] == [("c1", 2, "hermes")]
    assert lock.gate("c1", 2, "hermes", path=lp, now=lambda: NOW + 130, pid_alive=alive) == 0
    assert lock.check(lp, now=lambda: NOW + 180, pid_alive=alive, requeue=lambda i: pytest.fail("twice")) == 0


def test_failed_requeue_stays_pending(lp):
    lock.defer_round("c1", 3, "hermes", path=lp, now=lambda: NOW)
    assert lock.check(lp, now=lambda: NOW, pid_alive=alive, requeue=lambda i: False) == 0
    got = []
    lock.check(lp, now=lambda: NOW, pid_alive=alive, requeue=lambda i: got.append(i) or True)
    assert [i["round"] for i in got] == [3]


def test_release_only_removes_own_lock(lp):
    lock.acquire("x", lp, pid=4242)
    assert not lock.release(lp, pid=1)
    assert lp.exists()


@pytest.mark.parametrize("pid,age,why", [(999, 60, "pid not running"), (4242, 2 * 3600 + 1, "older than 7200s")])
def test_stale_lock_is_ignored_and_logged(lp, pid, age, why):
    lock.acquire("skill-curation", lp, pid=pid, now=lambda: NOW)
    assert lock.held(lp, now=lambda: NOW + age, pid_alive=alive) is None
    assert lock.check(lp, now=lambda: NOW + age, pid_alive=alive, requeue=lambda i: True) == 0
    log = (lp.parent / "maintenance-lock.log").read_text()
    assert "ignored stale maintenance lock job=skill-curation" in log and why in log


def test_max_age_is_configurable(lp, monkeypatch):
    monkeypatch.setenv(lock.MAX_AGE_ENV, "600")
    lock.acquire("x", lp, pid=4242, now=lambda: NOW)
    assert lock.held(lp, now=lambda: NOW + 601, pid_alive=alive) is None


def test_run_wrapper_holds_lock_during_command_and_releases(lp):
    seen = []

    def runner(cmd):
        seen.append(lock.held(lp, pid_alive=lambda p: p == os.getpid()))
        return SimpleNamespace(returncode=3)
    assert lock.run("weekly-maintenance", ["true"], path=lp, runner=runner) == 3
    assert seen[0]["job"] == "weekly-maintenance"
    assert not lp.exists()


def test_run_wrapper_releases_on_error(lp):
    def runner(cmd):
        raise OSError("boom")
    with pytest.raises(OSError):
        lock.run("x", ["true"], path=lp, runner=runner)
    assert not lp.exists()


def test_discovers_maintenance_jobs_from_cron_list_and_allowlist(tmp_path):
    cron = tmp_path / "jobs.json"
    cron.write_text(json.dumps({"jobs": [
        {"name": "memory-dreaming"}, {"name": "skill-curation"}, {"name": "memory-prune"},
        {"name": "factory-weekly-maintenance"}, {"name": "nightly-thing", "tags": ["maintenance"]},
        {"name": "factory-kanban-orchestrator"}, {"name": "fj-card-maint-r1"}, {"name": "factory-requests"}]}))
    allow = tmp_path / "allow.txt"
    allow.write_text("# extra\nkb-reindex\n")
    assert lock.discover_jobs(str(cron), allow) == sorted(
        ["memory-dreaming", "skill-curation", "memory-prune", "factory-weekly-maintenance", "nightly-thing",
         "kb-reindex"])


def test_stall_escalation_reports_paused_not_stuck(tmp_path):
    flags = tmp_path / "flags.yaml"
    flags.write_text("stall_escalation: on\nstall_escalation_minutes: 15\n")
    sent = []
    held = {"job": "memory-dreaming", "pid": 4242, "started": NOW}
    ctx = se.Ctx(tasks_dir=str(tmp_path), jobs_dir=str(tmp_path), scripts_dir=str(tmp_path),
                 inbox_dir=str(tmp_path), cron_jobs=str(tmp_path / "none.json"), state_dir=str(tmp_path / "esc"),
                 flags_path=str(flags), report_runner=lambda cmd: sent.append(cmd) or SimpleNamespace(returncode=0),
                 maintenance=lambda: held)
    cond = se.Condition(key="no-log-growth:c1", card="c1", reason="log has not grown", since=NOW - 7200)
    se.save_state(ctx.state_dir, {"id": cond.id, "key": cond.key, "card": "c1", "first_seen": NOW - 7200,
                                  "escalated_at": None, "escalations": 0})
    res = se.check(ctx, now=NOW, conditions=[cond])
    assert res["status"] == "paused" and res["reason"] == "paused: Hermes maintenance (memory-dreaming)"
    assert res["posted"] == [] and sent == []
    # After the pause the condition starts over with a fresh self-fix grace: no immediate alert.
    ctx.maintenance = lambda: None
    res = se.check(ctx, now=NOW + 60, conditions=[cond])
    assert res["status"] == "ok" and res["posted"] == [] and sent == []


def test_cli_held_reports_paused(tmp_path):
    lp = tmp_path / "m.lock"
    lp.write_text(json.dumps({"job": "memory-dreaming", "pid": os.getpid(), "started": __import__("time").time()}))
    env = dict(os.environ, FACTORY_MAINTENANCE_LOCK=str(lp), PYTHONPATH=str(REPO))
    cp = subprocess.run([sys.executable, "-m", "factory.maintenance.lock", "held"], env=env,
                        capture_output=True, text=True, timeout=60)
    assert cp.returncode == lock.EXIT_HELD and "paused: Hermes maintenance (memory-dreaming)" in cp.stdout
    lp.unlink()
    cp = subprocess.run([sys.executable, "-m", "factory.maintenance.lock", "held"], env=env,
                        capture_output=True, text=True, timeout=60)
    assert cp.returncode == 0


def test_requests_processor_is_busy_during_maintenance(tmp_path, monkeypatch):
    import importlib.util
    monkeypatch.setenv("FACTORY_HERMES_HOME", str(tmp_path / "hermes"))  # the import creates dirs: keep them in tmp
    monkeypatch.setenv("FACTORY_REPO", str(tmp_path / "repo"))
    spec = importlib.util.spec_from_file_location("factory_requests_m", REPO / "ops/hermes/factory-requests.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    lp = tmp_path / "m.lock"
    monkeypatch.setenv("FACTORY_MAINTENANCE_LOCK", str(lp))
    mod.H = str(tmp_path)
    assert mod.maintenance_reason() == ""
    lp.write_text(json.dumps({"job": "skill-curation", "pid": os.getpid(), "started": __import__("time").time()}))
    assert mod.maintenance_reason() == "paused: Hermes maintenance (skill-curation)"
    assert mod.busy_reason() == "paused: Hermes maintenance (skill-curation)"
    lp.write_text(json.dumps({"job": "skill-curation", "pid": os.getpid(), "started": 1.0}))
    assert mod.maintenance_reason() == ""
