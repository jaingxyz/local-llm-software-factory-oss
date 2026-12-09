"""Merge-aware stall alerts (direct/stall-check-merge-aware, 2026-12-07).

Weekend false alarms came from: a merge helper running its pre/post-merge suites (no
factory-job.sh, orchestrator tick busy inside the merge), an approved card waiting for the merge
step, a stale .failed marker after "merged on GitHub but not fast-forwarded", cards that had just
entered the queue, and a queue whose cards were all held.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory import merge_aware as ma
from factory.kanban import idle_watchdog as wd
from factory.runner import stall_escalate as se

NOW = 2_000_000_000.0
MIN = 60.0
CARD = "factory-90-a"


class Fake:
    def __init__(self, rc=0, out="", answers=None):
        self.cmds = []
        self.rc, self.out, self.answers = rc, out, answers or {}

    def __call__(self, cmd):
        self.cmds.append(list(cmd))
        for prefix, (rc, out) in self.answers.items():
            if prefix in " ".join(cmd):
                return SimpleNamespace(returncode=rc, stdout=out)
        return SimpleNamespace(returncode=self.rc, stdout=self.out)


def _iso(ts):
    import datetime as dt
    return dt.datetime.fromtimestamp(ts).astimezone().isoformat()


@pytest.fixture
def env(tmp_path):
    h = tmp_path / "handoffs"
    d = SimpleNamespace(tasks=h / "tasks", jobs=h / "jobs", inbox=h / "inbox", scripts=tmp_path / "scripts",
                        state=tmp_path / "esc", flags=tmp_path / "flags.yaml", cron=tmp_path / "jobs.json",
                        locks=tmp_path / "locks")
    for p in (d.tasks, d.jobs, d.inbox / "state", d.scripts, d.locks):
        p.mkdir(parents=True)
    d.flags.write_text("stall_escalation: on\nstall_escalation_minutes: 15\n")
    crons = [{"name": n, "enabled": True, "state": "scheduled", "last_run_at": _iso(NOW - 2 * MIN),
              "schedule_display": "every 5m"} for n in se.REQUIRED_CRONS]
    d.cron.write_text(json.dumps({"jobs": crons}))
    d.reports = Fake()
    d.procs = Fake(rc=1)            # pgrep: nothing running
    d.runner = Fake(answers={"gh auth status": (0, ""),
                             "gateway status": (0, "Gateway is supervised")})
    (d.tasks / f"{CARD}.md").write_text(f"# {CARD}\n\nBuild.\n")
    return d


def queue(env, *entries):
    cards = [e if isinstance(e, dict) else {"card": e} for e in entries]
    (env.inbox / "state" / "queue.json").write_text(json.dumps({"cards": cards}))


def touch(path: Path, mtime: float, text: str = ""):
    path.write_text(text)
    os.utime(path, (mtime, mtime))


def merge_log(env, card, started: float, written: float, suffix=".log"):
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(started))
    p = env.jobs / f"{card}.merge-{stamp}{suffix}"
    touch(p, written, "=== merge\n")
    return p


def merge_proc(card=CARD, etime="05:00"):
    """pgrep finds only the merge helper; the job-process pattern finds nothing."""
    line = f"4242 bash $HOME/.hermes/bin/factory-merge-pr.sh {card}\n"
    return Fake(rc=1, answers={"pgrep -lf factory-merge-pr.sh": (0, line),
                               "ps -o etime=": (0, f"  {etime}\n")})


def tick_lock(env, age_s):
    d = env.locks / ma.ORCH_LOCK_NAME
    d.mkdir(exist_ok=True)
    os.utime(d, (NOW - age_s, NOW - age_s))
    return str(d)


def approved_status(env, card, at):
    touch(env.jobs / f"{card}.r1.status", at,
          "done engine=claude tests=0 guest=skip verdict=APPROVE\n")


def sctx(env, **over):
    kw = dict(tasks_dir=str(env.tasks), jobs_dir=str(env.jobs), scripts_dir=str(env.scripts),
              inbox_dir=str(env.inbox), cron_jobs=str(env.cron), state_dir=str(env.state),
              flags_path=str(env.flags), runner=env.runner, proc_runner=env.procs,
              report_runner=env.reports, merged_cards=set(), merge_time=1.0,
              orch_lock_dirs=[str(env.locks / ma.ORCH_LOCK_NAME)],
              merged_checker=lambda card: False)
    kw.update(over)
    return se.Ctx(**kw)


def keys(conds):
    return sorted(c.key for c in conds)


def idle(env, now=NOW):
    return wd.check_idle_queue(
        tasks_dir=str(env.tasks), jobs_dir=str(env.jobs), scripts_dir=str(env.scripts),
        inbox_dir=str(env.inbox), state_dir=str(env.state), merged_cards=set(), merge_time=1.0,
        proc_runner=env.procs, checkin_runner=lambda s, m: env.reports(["checkin", s, m]), now=now)


# --- merge helper running ---------------------------------------------------------------------

def test_merge_running_with_fresh_log_is_busy(env):
    queue(env, CARD)
    merge_log(env, CARD, NOW - 12 * MIN, NOW - 3 * MIN, ".pretests.log")
    busy, hung = ma.merge_activity(str(env.jobs), NOW, proc_runner=merge_proc(),
                                   lock_dirs=[str(env.locks / "none")])
    assert busy is not None and busy.kind == "merge-running" and hung is None


def test_merge_running_over_60_min_without_log_progress_is_hung(env):
    queue(env, CARD)
    merge_log(env, CARD, NOW - 75 * MIN, NOW - 70 * MIN)
    busy, hung = ma.merge_activity(str(env.jobs), NOW, proc_runner=merge_proc(etime="01:15:00"),
                                   lock_dirs=[str(env.locks / "none")])
    assert busy is None and hung is not None and hung.kind == "merge-hung"
    conds = se.detect_all(sctx(env, proc_runner=merge_proc(etime="01:15:00")), NOW)
    assert "merge-hung" in keys(conds)


def test_escalation_queue_idle_suppressed_while_merge_runs(env):
    queue(env, CARD)
    touch(env.jobs / "factory-89-x.started", NOW - 40 * MIN)
    merge_log(env, CARD, NOW - 10 * MIN, NOW - 2 * MIN)
    assert "queue-idle" not in keys(se.detect_all(sctx(env, proc_runner=merge_proc()), NOW))


def test_idle_watchdog_busy_while_merge_runs(env):
    queue(env, CARD)
    touch(env.jobs / "factory-89-x.started", NOW - 40 * MIN)
    merge_log(env, CARD, NOW - 10 * MIN, NOW - 2 * MIN)
    env.procs = merge_proc()
    res = idle(env)
    assert res["status"] == "busy" and res["reason"].startswith("merge-running")
    assert env.reports.cmds == []


# --- merge log recently written ----------------------------------------------------------------

def test_recent_merge_log_without_process_is_busy_for_20_min(env):
    queue(env, CARD)
    merge_log(env, CARD, NOW - 30 * MIN, NOW - 15 * MIN, ".tests.log")
    busy, _ = ma.merge_activity(str(env.jobs), NOW, proc_runner=env.procs,
                                lock_dirs=[str(env.locks / "none")])
    assert busy is not None and busy.kind == "merge-log-recent"
    busy, _ = ma.merge_activity(str(env.jobs), NOW + 10 * MIN, proc_runner=env.procs,
                                lock_dirs=[str(env.locks / "none")])
    assert busy is None


# --- approved awaiting merge -------------------------------------------------------------------

def test_approved_card_within_grace_is_busy_then_stalls(env):
    queue(env, CARD)
    approved_status(env, CARD, NOW - 5 * MIN)
    busy, _ = ma.merge_activity(str(env.jobs), NOW, queue=[{"card": CARD}], tasks_dir=str(env.tasks),
                                scripts_dir=str(env.scripts), proc_runner=env.procs,
                                lock_dirs=[str(env.locks / "none")])
    assert busy is not None and busy.kind == "approved-awaiting-merge"
    busy, _ = ma.merge_activity(str(env.jobs), NOW + 20 * MIN, queue=[{"card": CARD}],
                                tasks_dir=str(env.tasks), scripts_dir=str(env.scripts),
                                proc_runner=env.procs, lock_dirs=[str(env.locks / "none")])
    assert busy is None


def test_escalation_reports_approved_awaiting_merge_past_grace(env):
    queue(env, CARD)
    approved_status(env, CARD, NOW - 40 * MIN)
    assert "queue-idle" in keys(se.detect_all(sctx(env), NOW))


def test_escalation_skips_approved_awaiting_merge_within_grace(env):
    queue(env, CARD)
    approved_status(env, CARD, NOW - 6 * MIN)
    assert "queue-idle" not in keys(se.detect_all(sctx(env), NOW))


# --- orchestrator tick lock --------------------------------------------------------------------

def _stale_orchestrator(env):
    crons = json.loads(env.cron.read_text())
    for j in crons["jobs"]:
        if j["name"] == "factory-kanban-orchestrator":
            j["last_run_at"] = _iso(NOW - 18 * MIN)
    env.cron.write_text(json.dumps(crons))


def test_orchestrator_cron_stale_while_tick_holds_lock_is_not_a_stall(env):
    _stale_orchestrator(env)
    tick_lock(env, 17 * MIN)
    cs = se.detect_crons(se.load_cron_jobs(str(env.cron)), NOW, sctx(env))
    assert "cron:factory-kanban-orchestrator" not in keys(cs)


def test_orchestrator_cron_stale_without_lock_is_a_stall(env):
    _stale_orchestrator(env)
    cs = se.detect_crons(se.load_cron_jobs(str(env.cron)), NOW, sctx(env))
    assert "cron:factory-kanban-orchestrator" in keys(cs)


def test_orchestrator_lock_older_than_60_min_is_stale_and_alerts(env):
    _stale_orchestrator(env)
    tick_lock(env, 90 * MIN)
    cs = se.detect_crons(se.load_cron_jobs(str(env.cron)), NOW, sctx(env))
    assert "cron:factory-kanban-orchestrator" in keys(cs)


# --- stale .failed marker, merged on GitHub ----------------------------------------------------

def test_failed_marker_for_pr_merged_on_github_is_not_escalated(env):
    queue(env, CARD)
    touch(env.tasks / f"{CARD}.failed", NOW - 30 * MIN, f"merge failed for {CARD}\n")
    assert "failed-marker" in keys(se.detect_all(sctx(env, merged_checker=lambda c: False), NOW))
    assert "failed-marker" not in keys(se.detect_all(sctx(env, merged_checker=lambda c: True), NOW))


def test_pr_merged_on_github_uses_gh_and_caches(env, tmp_path):
    gh = Fake(answers={"gh pr list": (0, json.dumps([{"headRefName": f"card/{CARD}", "title": "x"}])),
                       "git ": (0, "")})
    assert ma.pr_merged_on_github(CARD, str(tmp_path), str(env.jobs), now=NOW, runner=gh) is True
    n = len(gh.cmds)
    assert ma.pr_merged_on_github(CARD, str(tmp_path), str(env.jobs), now=NOW + 60, runner=gh) is True
    assert len(gh.cmds) == n  # cached


# --- queue recently changed / all held ---------------------------------------------------------

def test_card_that_just_entered_the_queue_is_within_grace(env):
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - 3 * MIN))
    queue(env, {"card": CARD, "ts": ts})
    touch(env.jobs / "factory-89-x.started", NOW - 90 * MIN)
    busy, _ = ma.merge_activity(str(env.jobs), NOW, queue=[{"card": CARD, "ts": ts}],
                                proc_runner=env.procs, lock_dirs=[str(env.locks / "none")])
    assert busy is not None and busy.kind == "queue-recently-changed"


def test_idle_watchdog_all_held_queue_is_deliberate(env):
    queue(env, CARD)
    (env.tasks / f"{CARD}.hold").write_text("held\n")
    touch(env.jobs / "factory-89-x.started", NOW - 90 * MIN)
    res = idle(env)
    assert res["status"] == "held"
    assert env.reports.cmds == []


def test_real_stall_still_detected_nothing_running_nothing_merging(env):
    queue(env, CARD)
    touch(env.jobs / "factory-89-x.started", NOW - 90 * MIN)
    assert "queue-idle" in keys(se.detect_all(sctx(env), NOW))
    res = idle(env)
    assert res["status"] == "pinged"


def test_merge_just_started_with_old_previous_log_is_not_hung(env):
    queue(env, CARD)
    merge_log(env, "factory-80-old", NOW - 5 * 60 * MIN, NOW - 5 * 60 * MIN)
    busy, hung = ma.merge_activity(str(env.jobs), NOW, proc_runner=merge_proc(etime="00:40"),
                                   lock_dirs=[str(env.locks / "none")])
    assert busy is not None and busy.kind == "merge-running" and hung is None


def test_merge_alive_70_min_with_no_log_at_all_is_hung(env):
    queue(env, CARD)
    busy, hung = ma.merge_activity(str(env.jobs), NOW, proc_runner=merge_proc(etime="01:10:00"),
                                   lock_dirs=[str(env.locks / "none")])
    assert busy is None and hung is not None and hung.kind == "merge-hung"


def test_short_tick_lock_does_not_hide_queue_idle(env):
    queue(env, CARD)
    touch(env.jobs / "factory-89-x.started", NOW - 90 * MIN)
    tick_lock(env, 2 * MIN)
    assert "queue-idle" in keys(se.detect_all(sctx(env), NOW))
    tick_lock(env, 15 * MIN)
    assert "queue-idle" not in keys(se.detect_all(sctx(env), NOW))


def test_etime_parsing():
    assert ma._parse_etime("05:00") == 300
    assert ma._parse_etime("01:15:00") == 4500
    assert ma._parse_etime("2-00:00:01") == 2 * 86400 + 1


def test_watchdog_stale_failed_marker_merged_on_github_is_bookkeeping(env, monkeypatch):
    queue(env, CARD)
    touch(env.tasks / f"{CARD}.failed", NOW - 30 * MIN, f"merge failed for {CARD}\n")
    touch(env.jobs / "factory-89-x.started", NOW - 90 * MIN)
    monkeypatch.setattr(ma, "pr_merged_on_github", lambda *a, **k: False)
    assert idle(env)["status"] == "pinged"
    env.reports = Fake()
    monkeypatch.setattr(ma, "pr_merged_on_github", lambda *a, **k: True)
    res = idle(env)
    assert res["status"] == "no-reason" and res["stale_bookkeeping"] == [CARD]
    assert env.reports.cmds == []


def test_watchdog_pings_for_hung_merge_even_when_other_busy_reason_holds(env):
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - 3 * MIN))
    queue(env, {"card": CARD, "ts": ts})
    touch(env.jobs / "factory-89-x.started", NOW - 90 * MIN)
    env.procs = merge_proc(etime="01:20:00")
    res = idle(env)
    assert res["status"] == "pinged"
    assert "no progress" in res["summary"]


def test_queue_recently_changed_suppresses_queue_idle_end_to_end(env):
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - 3 * MIN))
    queue(env, {"card": CARD, "ts": ts})
    touch(env.jobs / "factory-89-x.started", NOW - 90 * MIN)
    assert "queue-idle" not in keys(se.detect_all(sctx(env), NOW))
    assert "queue-idle" in keys(se.detect_all(sctx(env), NOW + 20 * MIN))


def test_long_tick_lock_suppresses_queue_idle_but_stale_lock_does_not(env):
    queue(env, CARD)
    touch(env.jobs / "factory-89-x.started", NOW - 90 * MIN)
    tick_lock(env, 20 * MIN)
    assert "queue-idle" not in keys(se.detect_all(sctx(env), NOW))
    tick_lock(env, 70 * MIN)
    assert "queue-idle" in keys(se.detect_all(sctx(env), NOW))


def test_merge_process_regex_ignores_processes_that_only_mention_the_script():
    out = ("111 vim $HOME/.hermes/bin/factory-merge-pr.sh\n"
           "222 claude -p review factory-merge-pr.sh and factory-job.sh\n"
           "333 pgrep -lf factory-merge-pr.sh\n"
           "444 /bin/bash $HOME/.hermes/scripts/factory-merge-pr.sh factory-90-a\n")
    procs = ma.merge_processes(Fake(rc=0, out=out))
    assert procs == [(444, CARD)]


def test_merge_process_with_interpreter_flags_is_detected():
    out = "555 /bin/bash -x $HOME/.hermes/scripts/factory-merge-pr.sh https://github.com/o/r/pull/9\n"
    assert ma.merge_processes(Fake(rc=0, out=out)) == [(555, "https://github.com/o/r/pull/9")]


def test_failed_merge_attempts_do_not_keep_the_factory_busy(env):
    queue(env, CARD)
    p = merge_log(env, CARD, NOW - 8 * MIN, NOW - 5 * MIN)
    p.write_text("=== merge\nFAIL: PR has merge conflicts\n")
    os.utime(p, (NOW - 5 * MIN, NOW - 5 * MIN))
    busy, _ = ma.merge_activity(str(env.jobs), NOW, proc_runner=env.procs,
                                lock_dirs=[str(env.locks / "none")])
    assert busy is None
    p.write_text("=== merge\nrunning tests\n")
    os.utime(p, (NOW - 5 * MIN, NOW - 5 * MIN))
    busy, _ = ma.merge_activity(str(env.jobs), NOW, proc_runner=env.procs,
                                lock_dirs=[str(env.locks / "none")])
    assert busy is not None and busy.kind == "merge-log-recent"


def test_corrupt_gh_cache_entry_does_not_crash(env, tmp_path):
    (env.jobs / ".stall-gh-merged-cache.json").write_text(json.dumps({CARD: {"merged": False, "ts": "x"}}))
    gh = Fake(answers={"gh pr list": (0, "[]"), "git ": (0, "")})
    assert ma.pr_merged_on_github(CARD, str(tmp_path), str(env.jobs), now=NOW, runner=gh) is False


def test_gh_live_lookup_cap_per_pass(env, tmp_path, monkeypatch):
    calls = []

    def fake_run(cmd, runner, timeout=20):
        calls.append(cmd)
        return 0, "[]"
    monkeypatch.setattr(ma, "_run", fake_run)
    monkeypatch.undo()  # keep fixtures' env, drop the patch above before re-applying only what we need
    monkeypatch.setattr(ma, "_run", fake_run)
    import importlib
    real = importlib.reload(ma)  # drops the conftest guard so the runner=None path is exercised
    real.reset_gh_budget()
    monkeypatch.setattr(real, "_run", fake_run)
    monkeypatch.setattr(real, "get_merged_cards_from_git", lambda *a, **k: set(), raising=False)
    for i in range(5):
        real.pr_merged_on_github(f"c{i}", str(tmp_path), str(env.jobs), now=NOW, use_cache=False)
    gh_calls = [c for c in calls if c and c[0] == "gh"]
    assert len(gh_calls) == real.GITHUB_LOOKUPS_PER_PASS
    real.reset_gh_budget()


def test_merge_hung_still_reported_while_long_tick_lock_suppresses_queue_idle(env):
    queue(env, CARD)
    touch(env.jobs / "factory-89-x.started", NOW - 90 * MIN)
    tick_lock(env, 20 * MIN)
    conds = keys(se.detect_all(sctx(env, proc_runner=merge_proc(etime="01:20:00")), NOW))
    assert "merge-hung" in conds and "queue-idle" not in conds


def test_one_hung_and_one_progressing_merge_helper_counts_as_running(env):
    queue(env, CARD)
    out = ("4242 bash $HOME/.hermes/bin/factory-merge-pr.sh factory-90-a\n"
           "4343 bash $HOME/.hermes/bin/factory-merge-pr.sh factory-91-b\n")

    def runner(cmd):
        if cmd[0] == "ps":
            return SimpleNamespace(returncode=0, stdout=("01:30:00\n" if cmd[-1] == "4242" else "03:00\n"))
        return SimpleNamespace(returncode=0, stdout=out)
    busy, hung = ma.merge_activity(str(env.jobs), NOW, proc_runner=runner,
                                   lock_dirs=[str(env.locks / "none")])
    assert busy is not None and busy.kind == "merge-running" and hung is None
