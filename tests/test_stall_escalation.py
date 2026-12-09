"""Tests for the factory-86 stall escalation detector (factory/runner/stall_escalate.py).

Every test runs against tmp dirs and fake runners: nothing touches the real repo
state/escalations, the real jobs dir, gh, hermes or factory-report.sh.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import List

import pytest

from factory.autonomy_policy import classify
from factory.runner import stall_escalate as se

REPO = Path(__file__).resolve().parent.parent
NOW = 2_000_000_000.0
MIN = 60.0


class Fake:
    """Runner stand-in: records commands; answers per first word(s)."""

    def __init__(self, rc: int = 0, out: str = "", answers=None) -> None:
        self.cmds: List[List[str]] = []
        self.rc, self.out, self.answers = rc, out, answers or {}

    def __call__(self, cmd):
        self.cmds.append(list(cmd))
        for prefix, (rc, out) in self.answers.items():
            if " ".join(cmd).find(prefix) != -1:
                return SimpleNamespace(returncode=rc, stdout=out)
        return SimpleNamespace(returncode=self.rc, stdout=self.out)


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).astimezone().isoformat()


def healthy_crons(now: float = NOW) -> list:
    return [{"name": n, "enabled": True, "state": "scheduled", "last_run_at": _iso(now - 2 * MIN),
             "schedule_display": "every 5m"} for n in se.REQUIRED_CRONS]


@pytest.fixture
def env(tmp_path):
    h = tmp_path / "handoffs"
    d = SimpleNamespace(tasks=h / "tasks", jobs=h / "jobs", inbox=h / "inbox", scripts=tmp_path / "scripts",
                        state=tmp_path / "esc", flags=tmp_path / "flags.yaml", cron=tmp_path / "jobs.json")
    for p in (d.tasks, d.jobs, d.inbox / "state", d.scripts):
        p.mkdir(parents=True)
    d.flags.write_text("stall_escalation: on\nstall_escalation_minutes: 15\nauto_stall_recovery: on\n")
    d.cron.write_text(json.dumps({"jobs": healthy_crons()}))
    d.reports = Fake()
    d.procs = Fake(rc=1)  # pgrep: no factory process
    d.runner = Fake(answers={"gh auth status": (0, ""),
                             "gateway status": (0, "✓ Gateway is supervised by launchd (PID 1)")})
    return d


def ctx(env, **over) -> se.Ctx:
    kw = dict(tasks_dir=str(env.tasks), jobs_dir=str(env.jobs), scripts_dir=str(env.scripts),
              inbox_dir=str(env.inbox), cron_jobs=str(env.cron), state_dir=str(env.state),
              flags_path=str(env.flags), runner=env.runner, proc_runner=env.procs,
              report_runner=env.reports, merged_cards=set(), merge_time=1.0)
    kw.update(over)
    return se.Ctx(**kw)


def card(env, name: str) -> None:
    (env.tasks / f"{name}.md").write_text(f"# {name}\n\nBuild the thing.\n")


def queue(env, *names) -> None:
    (env.inbox / "state" / "queue.json").write_text(json.dumps({"cards": [{"card": n} for n in names]}))


def touch(path: Path, mtime: float, text: str = "") -> None:
    path.write_text(text)
    os.utime(path, (mtime, mtime))


def posts(env) -> List[List[str]]:
    return [c[1:] for c in env.reports.cmds]


def cond(key="queue-idle", card_id="factory", since=None, paused=0.0, reason="r"):
    return se.Condition(key=key, card=card_id, reason=reason, since=since, paused_s=paused)


# --- flag / threshold ---------------------------------------------------------------------

def test_flag_off_is_a_noop(env):
    env.flags.write_text("stall_escalation: off\n")
    assert se.check(ctx(env), now=NOW, conditions=[cond(since=NOW - 3600)]) == {"status": "off"}
    assert not env.state.exists() and posts(env) == []


def test_missing_flag_defaults_off(tmp_path):
    assert se.is_enabled(str(tmp_path / "nope.yaml")) is False


def test_committed_flags_enable_with_15_minutes():
    flags = str(REPO / "config" / "factory-flags.yaml")
    assert se.is_enabled(flags) is True
    assert se.threshold_minutes(flags) == 15


def test_threshold_reads_flag_and_falls_back(env):
    env.flags.write_text("stall_escalation: on\nstall_escalation_minutes: 30\n")
    assert se.threshold_minutes(str(env.flags)) == 30
    env.flags.write_text("stall_escalation: on\nstall_escalation_minutes: soon\n")
    assert se.threshold_minutes(str(env.flags)) == 15


def test_custom_threshold_controls_posting(env):
    env.flags.write_text("stall_escalation: on\nstall_escalation_minutes: 30\n")
    c = ctx(env)
    se.check(c, now=NOW, conditions=[cond(since=NOW - 20 * MIN)])
    assert se.check(c, now=NOW + 5 * MIN, conditions=[cond(since=NOW - 20 * MIN)])["posted"] == []
    assert se.check(c, now=NOW + 10 * MIN, conditions=[cond(since=NOW - 20 * MIN)])["posted"]


# --- lifecycle: first detection, escalate, dedupe, re-escalate, resolve -------------------

def test_first_detection_writes_state_and_never_posts(env):
    res = se.check(ctx(env), now=NOW, conditions=[cond(since=NOW - 3 * 3600)])
    assert res["detected"] == ["factory--queue-idle"] and res["posted"] == []
    st = json.loads((env.state / "factory--queue-idle.json").read_text())
    assert st["first_seen"] == NOW and st["escalated_at"] is None
    assert posts(env) == []


def test_escalates_after_self_fix_window_when_still_stalled(env):
    c = ctx(env)
    se.check(c, now=NOW, conditions=[cond(since=NOW - 14 * MIN, reason="queue has releasable cards")])
    res = se.check(c, now=NOW + 5 * MIN, conditions=[cond(since=NOW - 14 * MIN, reason="queue has releasable cards")])
    assert res["posted"] == ["factory--queue-idle"]
    [p] = posts(env)
    assert p[0] == "factory" and p[1] == "escalation"
    assert p[2].startswith("factory stalled 19 min: queue has releasable cards. Hermes already tried: self-fix window 5 min")
    assert "auto_stall_recovery=on" in p[2] and "Next: " in p[2]


def test_not_posted_below_threshold(env):
    c = ctx(env)
    se.check(c, now=NOW, conditions=[cond()])  # since = first_seen
    assert se.check(c, now=NOW + 14 * MIN, conditions=[cond()])["posted"] == []
    assert se.check(c, now=NOW + 15 * MIN, conditions=[cond()])["posted"] == ["factory--queue-idle"]


def test_dedupe_same_reason_within_60_min_then_reescalate(env):
    c = ctx(env)
    cs = [cond(since=NOW - 30 * MIN)]
    se.check(c, now=NOW, conditions=cs)
    assert se.check(c, now=NOW + 5 * MIN, conditions=cs)["posted"]
    for m in (10, 20, 40, 64):
        assert se.check(c, now=NOW + m * MIN, conditions=cs)["posted"] == []
    assert se.check(c, now=NOW + 65 * MIN, conditions=cs)["posted"] == ["factory--queue-idle"]
    assert len(posts(env)) == 2
    st = json.loads((env.state / "factory--queue-idle.json").read_text())
    assert st["escalations"] == 2


def test_distinct_reasons_each_post_once(env):
    c = ctx(env)
    cs = [cond("queue-idle", since=NOW - 30 * MIN), cond("gh-auth", since=NOW - 30 * MIN),
          cond("failed-marker", "factory-90-a", since=NOW - 30 * MIN)]
    se.check(c, now=NOW, conditions=cs)
    res = se.check(c, now=NOW + 5 * MIN, conditions=cs)
    assert sorted(res["posted"]) == ["factory--gh-auth", "factory--queue-idle", "factory-90-a--failed-marker"]
    # alternating reasons do not re-post each other
    se.check(c, now=NOW + 10 * MIN, conditions=cs[:1])
    se.check(c, now=NOW + 15 * MIN, conditions=cs[1:])
    escalations = [p for p in posts(env) if p[1] == "escalation"]
    assert len(escalations) == 3


def test_same_reason_text_change_keeps_dedupe(env):
    c = ctx(env)
    se.check(c, now=NOW, conditions=[cond(reason="idle 20 min", since=NOW - 30 * MIN)])
    se.check(c, now=NOW + 5 * MIN, conditions=[cond(reason="idle 25 min", since=NOW - 30 * MIN)])
    se.check(c, now=NOW + 10 * MIN, conditions=[cond(reason="idle 30 min", since=NOW - 30 * MIN)])
    assert len(posts(env)) == 1


def test_resolution_posted_once_and_state_removed(env):
    c = ctx(env)
    cs = [cond("no-log-growth", "factory-90-a", since=NOW - 30 * MIN)]
    se.check(c, now=NOW, conditions=cs)
    se.check(c, now=NOW + 5 * MIN, conditions=cs)
    res = se.check(c, now=NOW + 10 * MIN, conditions=[])
    assert res["resolved"] == ["factory-90-a--no-log-growth"]
    assert posts(env)[-1][:2] == ["factory-90-a", "escalation-resolved"]
    assert not (env.state / "factory-90-a--no-log-growth.json").exists()
    se.check(c, now=NOW + 15 * MIN, conditions=[])
    assert len(posts(env)) == 2


def test_self_fixed_before_escalation_posts_nothing(env):
    c = ctx(env)
    se.check(c, now=NOW, conditions=[cond()])
    res = se.check(c, now=NOW + 5 * MIN, conditions=[])
    assert res["resolved"] == [] and posts(env) == []
    assert list(env.state.glob("*.json")) == []


def test_failed_post_is_retried_not_recorded(env):
    env.reports.rc = 1
    c = ctx(env)
    cs = [cond(since=NOW - 30 * MIN)]
    se.check(c, now=NOW, conditions=cs)
    res = se.check(c, now=NOW + 5 * MIN, conditions=cs)
    assert res["posted"] == [] and res["pending"] == ["factory--queue-idle"]
    assert json.loads((env.state / "factory--queue-idle.json").read_text())["escalated_at"] is None
    env.reports.rc = 0
    assert se.check(c, now=NOW + 10 * MIN, conditions=cs)["posted"] == ["factory--queue-idle"]


def test_failed_resolution_is_retried(env):
    c = ctx(env)
    cs = [cond(since=NOW - 30 * MIN)]
    se.check(c, now=NOW, conditions=cs)
    se.check(c, now=NOW + 5 * MIN, conditions=cs)
    env.reports.rc = 1
    assert se.check(c, now=NOW + 10 * MIN, conditions=[])["pending"] == ["factory--queue-idle"]
    env.reports.rc = 0
    assert se.check(c, now=NOW + 15 * MIN, conditions=[])["resolved"] == ["factory--queue-idle"]


def test_paused_time_does_not_count_as_stall(env):
    c = ctx(env)
    cs = [cond("no-log-growth", "factory-90-a", since=NOW - 30 * MIN, paused=20 * MIN)]
    se.check(c, now=NOW, conditions=cs)
    assert se.check(c, now=NOW + 4 * MIN, conditions=cs)["posted"] == []   # 34 - 20 = 14 min
    assert se.check(c, now=NOW + 5 * MIN, conditions=cs)["posted"]         # 35 - 20 = 15 min


def test_secrets_redacted_from_payload(env):
    c = ctx(env)
    cs = [cond(reason="gh failed token=ghp_abcdefghijklmnop Bearer abc.def", since=NOW - 30 * MIN)]
    se.check(c, now=NOW, conditions=cs)
    se.check(c, now=NOW + 5 * MIN, conditions=cs)
    text = posts(env)[0][2]
    assert "ghp_" not in text and "abc.def" not in text and "[redacted]" in text


def test_state_never_written_to_repo_by_default_tests(env):
    assert ctx(env).state_dir == str(env.state)
    assert not (REPO / "state" / "escalations").exists() or not any(
        p.name.startswith(("integration-card", "resolution-card"))
        for p in (REPO / "state" / "escalations").iterdir())


# --- detectors ----------------------------------------------------------------------------

def test_queue_idle_detected_when_releasable_and_nothing_running(env):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    touch(env.jobs / "factory-89-x.started", NOW - 40 * MIN)
    [c] = se.detect_all(ctx(env), NOW)
    assert (c.key, c.card) == ("queue-idle", "factory")
    assert "factory-90-a" in c.reason and c.since == pytest.approx(NOW - 40 * MIN)


def test_queue_idle_not_detected_while_process_runs_or_round_queued(env):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    assert se.detect_all(ctx(env, proc_runner=Fake(rc=0, out="4242\n")), NOW) == []
    jobs = healthy_crons() + [{"name": "fj-factory-90-a-claude-r1", "enabled": True, "state": "scheduled"}]
    env.cron.write_text(json.dumps({"jobs": jobs}))
    assert se.detect_all(ctx(env), NOW) == []


def test_queue_idle_not_detected_for_held_card(env):
    card(env, "factory-90-a")
    (env.tasks / "factory-90-a.hold").write_text("")
    queue(env, "factory-90-a")
    assert se.detect_all(ctx(env), NOW) == []


def test_failed_marker_detected_without_hold_or_next_round(env):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    touch(env.tasks / "factory-90-a.failed", NOW - 50 * MIN, "boom")
    [c] = se.detect_all(ctx(env), NOW)
    assert (c.key, c.card) == ("failed-marker", "factory-90-a")
    assert c.since == pytest.approx(NOW - 50 * MIN)


def test_failed_marker_ignored_with_hold_or_queued_round(env):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    touch(env.tasks / "factory-90-a.failed", NOW - 50 * MIN, "boom")
    jobs = healthy_crons() + [{"name": "fj-factory-90-a-strands-r2", "enabled": True, "state": "scheduled"}]
    env.cron.write_text(json.dumps({"jobs": jobs}))
    assert se.detect_all(ctx(env), NOW) == []
    env.cron.write_text(json.dumps({"jobs": healthy_crons()}))
    (env.tasks / "factory-90-a.hold").write_text("")
    assert se.detect_all(ctx(env), NOW) == []


def _waiting_request(env, card_id, msg):
    rq = env.tasks.parent / "requests"
    (rq / "state").mkdir(parents=True, exist_ok=True)
    (rq / "fix-1.yaml").write_text(f"id: fix-1\naction: fix_round\ncard: {card_id}\nround: 3\n")
    (rq / "state" / "waiting.json").write_text(json.dumps({"fix-1.yaml": msg}))


def test_failed_marker_with_waiting_fix_round_request_is_not_escalated(env):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    touch(env.tasks / "factory-90-a.failed", NOW - 50 * MIN, "boom")
    _waiting_request(env, "factory-90-a", "waiting for factory-89 to merge")
    assert se.detect_all(ctx(env), NOW) == []
    res = se.check(ctx(env), now=NOW)
    assert res["posted"] == [] and res["detected"] == []
    assert res["waiting"] == ["factory-90-a waiting: waiting for factory-89 to merge"]


def test_failed_marker_with_waiting_request_for_another_card_still_escalates(env):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    touch(env.tasks / "factory-90-a.failed", NOW - 50 * MIN, "boom")
    _waiting_request(env, "factory-91-b", "waiting")
    [c] = se.detect_all(ctx(env), NOW)
    assert c.key == "failed-marker"


def _running(env, card_id="factory-90-a", n=2, log_age=20 * MIN, log_text="engine working\n"):
    touch(env.jobs / f"{card_id}.r{n}.status", NOW - 60 * MIN, "running engine=claude")
    touch(env.jobs / f"{card_id}.r{n}.log", NOW - log_age, log_text)


def test_no_log_growth_detected(env):
    _running(env)
    [c] = se.detect_no_log_growth(ctx(env), NOW)
    assert (c.key, c.card) == ("no-log-growth", "factory-90-a")
    assert c.since == pytest.approx(NOW - 20 * MIN) and c.paused_s == 0


def test_growing_log_is_healthy(env):
    _running(env, log_age=2 * MIN)
    assert se.detect_no_log_growth(ctx(env), NOW) == []


def test_finished_round_is_not_a_log_stall(env):
    _running(env)
    touch(env.jobs / "factory-90-a.r2.status", NOW - 10 * MIN, "done verdict=APPROVE tests=0")
    assert se.detect_no_log_growth(ctx(env), NOW) == []


def test_memgate_wait_excluded(env):
    _running(env, log_text="=== start\nmemgate: engine=claude avail=3GB free=8% need>=6GB or >=12%\n")
    assert se.detect_no_log_growth(ctx(env), NOW) == []


def test_overlap_paused_time_excluded(env):
    _running(env, log_age=20 * MIN)
    ovl = {"card": "factory-90-a", "round": 2, "holds": {"x": 1},
           "intervals": [[NOW - 18 * MIN, None]]}
    (env.jobs / "overlap.json").write_text(json.dumps(ovl))
    assert se.detect_no_log_growth(ctx(env), NOW) == []  # only 2 min unpaused idle
    ovl["intervals"] = [[NOW - 18 * MIN, NOW - 8 * MIN]]
    (env.jobs / "overlap.json").write_text(json.dumps(ovl))
    [c] = se.detect_no_log_growth(ctx(env), NOW)
    assert c.paused_s == pytest.approx(10 * MIN)
    st = {"since": c.since, "paused_s": c.paused_s, "first_seen": NOW}
    assert se.stalled_minutes(st, NOW) == pytest.approx(10)


def test_gh_auth_failure_detected(env):
    env.runner.answers["gh auth status"] = (1, "not logged in")
    keys = [c.key for c in se.detect_all(ctx(env), NOW)]
    assert keys == ["gh-auth"]


def test_gateway_down_detected(env):
    env.runner.answers["gateway status"] = (1, "Gateway is not running")
    assert [c.key for c in se.detect_all(ctx(env), NOW)] == ["gateway"]


def test_engine_auth_failure_detected(env):
    touch(env.jobs / "factory-90-a.r3.status", NOW - 10 * MIN, "aborted rc=1 engine=claude")
    touch(env.jobs / "factory-90-a.r3.log", NOW - 10 * MIN, "Invalid API key · Please run /login\n")
    [c] = se.detect_engine_auth(ctx(env), NOW)
    assert c.key == "engine-auth:claude" and "factory-90-a r3" in c.reason
    touch(env.jobs / "factory-90-a.r3.status", NOW - 3 * 3600, "aborted rc=1 engine=claude")
    assert se.detect_engine_auth(ctx(env), NOW) == []  # too old


def test_cron_missing_disabled_or_stale(env):
    jobs = healthy_crons()
    jobs[0]["last_run_at"] = _iso(NOW - 40 * MIN)
    jobs[1]["enabled"] = False
    env.cron.write_text(json.dumps({"jobs": jobs[:2]}))
    cs = {c.key: c for c in se.detect_crons(se.load_cron_jobs(str(env.cron)), NOW)}
    assert set(cs) == {"cron:factory-kanban-orchestrator", "cron:factory-requests", "cron:factory-status-reaper"}
    assert cs["cron:factory-kanban-orchestrator"].since == pytest.approx(NOW - 40 * MIN, abs=1)
    assert se.detect_crons(None, NOW) == []  # unreadable jobs.json: unknown, not a stall


def test_healthy_factory_detects_nothing(env):
    assert se.detect_all(ctx(env), NOW) == []


def test_end_to_end_queue_stall_escalates_and_resolves(env):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    touch(env.jobs / "factory-89-x.started", NOW - 40 * MIN)
    c = ctx(env)

    def at(m):
        env.cron.write_text(json.dumps({"jobs": healthy_crons(NOW + m * MIN)}))  # crons keep ticking
        return se.check(c, now=NOW + m * MIN)

    assert at(0)["detected"] == ["factory--queue-idle"]
    assert at(5)["posted"] == ["factory--queue-idle"]
    assert at(10)["posted"] == []
    c.proc_runner = Fake(rc=0, out="4242\n")  # a job started
    assert at(15)["resolved"] == ["factory--queue-idle"]
    assert [p[1] for p in posts(env)] == ["escalation", "escalation-resolved"]


# --- policy / wiring ----------------------------------------------------------------------

def test_escalation_events_ping_through_autonomy_policy():
    assert classify("factory", "escalation", "factory stalled 20 min: gh auth") == "factory_stalled"
    assert classify("factory-90-a", "escalation-resolved", "progress resumed") == "factory_stalled"


def test_cli_runs_with_flag_off(tmp_path):
    flags = tmp_path / "f.yaml"
    flags.write_text("stall_escalation: off\n")
    r = subprocess.run([sys.executable, "-m", "factory.runner.stall_escalate", "--flags-path", str(flags),
                        "--state-dir", str(tmp_path / "esc")], cwd=REPO, capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout == "" and r.stderr == ""


def test_wrapper_script_runs_module(tmp_path):
    py = tmp_path / "py"
    py.write_text(f'#!/bin/bash\necho "$*" > "{tmp_path}/args"\n')
    py.chmod(0o755)
    env = dict(os.environ, PY=str(py), TMPDIR=str(tmp_path))
    r = subprocess.run(["bash", str(REPO / "scripts" / "factory-stall-escalate.sh")], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0
    assert (tmp_path / "args").read_text().strip() == "-m factory.runner.stall_escalate"


def test_install_creates_stall_cron(tmp_path):
    sys.path.insert(0, str(REPO / "tests"))
    from test_runner_wrappers import _install, _install_env
    home, env = _install_env(tmp_path)
    out = _install(env, "--dry-run")
    assert "Stall cron: would write" in out
    out = _install(env)
    assert "Stall cron: created factory-stall-escalate every 5m" in out
    wrapper = home / ".hermes" / "scripts" / "factory-stall-escalate.sh"
    assert "scripts/factory-stall-escalate.sh" in wrapper.read_text() and os.access(wrapper, os.X_OK)
    assert ("cron create 5m --name factory-stall-escalate --no-agent --script factory-stall-escalate.sh "
            "--deliver local") in (tmp_path / "h.log").read_text()
    (tmp_path / "cron.txt").write_text("abc [active]\n  Name:      factory-stall-escalate\n")
    assert "Stall cron: factory-stall-escalate already exists" in _install(env)
