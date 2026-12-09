"""Post-merge health watch (factory/health_watch.py): idle-with-queue and repeated-failure
triggers, revert as a normal merged PR, hold with reason, queue resumes."""
import json
import os
import types
from pathlib import Path

from factory.health_watch import (
    check, main, maybe_revert_and_hold, record_merged_failure, revert_via_pr,
)
from factory.inbox.processor import load_queue, save_queue

NOW = 1_800_000_000.0
MC = "a" * 40
REVERT_SHA = "b" * 40


def _dirs(tmp_path, queue=("factory-b", "factory-c")):
    tasks, jobs, inbox = tmp_path / "tasks", tmp_path / "jobs", tmp_path / "inbox"
    tasks.mkdir(); jobs.mkdir(); (inbox / "state").mkdir(parents=True)
    save_queue(str(inbox), [{"card": c, "after": None, "order": "listed"} for c in queue])
    return tasks, jobs, inbox


def _merged(jobs, card, age, mc=MC):
    p = jobs / f"{card}.merged"
    p.write_text(f"PR=https://example.invalid/pull/1\nmerge_commit={mc}\nshort={mc[:7]}\n")
    os.utime(p, (NOW - age, NOW - age))
    return p


def _status(jobs, name, age):
    p = jobs / f"{name}.status"
    p.write_text("running\n")
    os.utime(p, (NOW - age, NOW - age))


class FakeRunner:
    def __init__(self, fail_on=None):
        self.calls, self.fail_on = [], fail_on

    def __call__(self, cmd, cwd=None):
        self.calls.append((cmd, cwd))
        rc = 1 if self.fail_on and self.fail_on in cmd else 0
        out = REVERT_SHA + "\n" if cmd[-2:] == ["rev-parse", "HEAD"] else ""
        return types.SimpleNamespace(returncode=rc, stdout=out)


def _run(tmp_path, tasks, jobs, inbox, runner, **kw):
    return maybe_revert_and_hold(tasks_dir=str(tasks), jobs_dir=str(jobs), inbox_dir=str(inbox),
                                 repo="/repo", now=NOW, runner=runner,
                                 workdir=str(tmp_path / "w"), **kw)


def test_idle_30_minutes_with_queue_reverts_holds_and_resumes(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path, queue=("factory-a", "factory-b"))
    _merged(jobs, "factory-old", 7200, mc="c" * 40)
    _merged(jobs, "factory-a", 1801)
    _status(jobs, "factory-a.r2", 4000)  # round before the merge: not a new job
    r = FakeRunner()
    res = _run(tmp_path, tasks, jobs, inbox, r)
    assert res["status"] == "reverted", res
    assert res["offending"] == "factory-a"  # newest .merged marker, not the queue head or an older merge
    hold = (tasks / "factory-a.hold").read_text()
    assert "reason:" in hold and "no factory job started" in hold
    assert [e["card"] for e in load_queue(str(inbox))] == ["factory-b"]
    assert (jobs / "factory-a.reverted").exists()
    assert any(MC in c for c, _ in r.calls)


def _queue_at(inbox, cards_ages):
    import time
    save_queue(str(inbox), [{"card": c, "after": None, "order": "listed",
                             "ts": time.strftime("%F %T", time.localtime(NOW - age))}
                            for c, age in cards_ages])


def test_old_merge_with_freshly_queued_card_does_not_trigger(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path)
    _queue_at(inbox, [("factory-b", 120)])  # queued 2 minutes ago after a quiet night
    _merged(jobs, "factory-a", 15 * 3600)
    r = FakeRunner()
    res = _run(tmp_path, tasks, jobs, inbox, r)
    assert res["status"] == "healthy", res
    assert not r.calls and not list(tasks.glob("*.hold"))


def test_old_merge_with_card_queued_over_30_minutes_triggers(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path)
    _queue_at(inbox, [("factory-b", 1900), ("factory-c", 60)])  # oldest live entry counts
    _merged(jobs, "factory-a", 15 * 3600)
    res = check(tasks_dir=str(tasks), jobs_dir=str(jobs), inbox_dir=str(inbox), now=NOW)
    assert res["status"] == "idle" and res["offending"] == "factory-a", res
    assert "for 31 minutes" in res["reason"]


def test_fresh_merge_does_not_trigger(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path)
    _merged(jobs, "factory-a", 600)
    r = FakeRunner()
    res = _run(tmp_path, tasks, jobs, inbox, r)
    assert res["status"] == "healthy" and not r.calls


def test_healthy_queue_with_job_started_does_not_trigger(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path)
    _merged(jobs, "factory-a", 3600)
    _status(jobs, "factory-b.r1", 60)
    r = FakeRunner()
    res = _run(tmp_path, tasks, jobs, inbox, r)
    assert res["status"] == "healthy" and not r.calls
    assert len(load_queue(str(inbox))) == 2
    assert not list(tasks.glob("*.hold"))


def test_idle_with_only_held_cards_queued_does_not_trigger(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path, queue=("factory-b",))
    (tasks / "factory-b.hold").write_text("held by the maintainer\n")
    _merged(jobs, "factory-a", 3600)
    assert check(tasks_dir=str(tasks), jobs_dir=str(jobs), inbox_dir=str(inbox), now=NOW)["status"] == "healthy"


def test_repeated_same_failure_reverts_first_failing_merge(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path)
    _merged(jobs, "factory-a", 600)
    _merged(jobs, "factory-b", 60, mc="d" * 40)
    _status(jobs, "factory-c.r1", 10)  # queue is moving: idle trigger alone would not fire
    record_merged_failure(str(jobs), "factory-a", "tests/test_x.py::test_y", now=NOW - 500)
    record_merged_failure(str(jobs), "factory-b", "tests/test_x.py::test_y", now=NOW - 50)
    r = FakeRunner()
    res = _run(tmp_path, tasks, jobs, inbox, r)
    assert res["status"] == "reverted", res
    assert res["offending"] == "factory-a"
    assert "2 times" in res["reason"]
    assert any(MC in c for c, _ in r.calls)
    assert "reason:" in (tasks / "factory-a.hold").read_text()


def test_two_different_failure_signatures_do_not_trigger(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path)
    _merged(jobs, "factory-a", 60)
    record_merged_failure(str(jobs), "factory-a", "sig-one", now=NOW - 20)
    record_merged_failure(str(jobs), "factory-a", "sig-two", now=NOW - 10)
    r = FakeRunner()
    assert _run(tmp_path, tasks, jobs, inbox, r)["status"] == "healthy"
    assert not r.calls


def test_revert_is_branch_revert_push_pr_and_merge_commit(tmp_path):
    r = FakeRunner()
    ok, detail = revert_via_pr("factory-a", "/repo", MC, "why", runner=r, ts="T",
                               workdir=str(tmp_path))
    assert ok, detail
    wt = str(tmp_path / "wt")
    cmds = [c for c, _ in r.calls]
    assert cmds[0] == ["git", "-C", "/repo", "fetch", "-q", "origin", "main"]
    assert cmds[1] == ["git", "-C", "/repo", "worktree", "add", "-q", "-b", "revert/factory-a-T", wt, "origin/main"]
    assert cmds[2] == ["git", "-C", wt, "revert", "-m", "1", "--no-edit", MC]
    assert cmds[3] == ["git", "-C", wt, "push", "origin", "revert/factory-a-T:refs/heads/revert/factory-a-T"]
    assert cmds[4][:3] == ["gh", "pr", "create"]
    assert cmds[6] == ["gh", "pr", "merge", "revert/factory-a-T", "--merge", "--match-head-commit", REVERT_SHA]
    assert cmds[-1] == ["git", "-C", "/repo", "worktree", "remove", "--force", wt]
    # gh runs inside the worktree, so it acts on this repo
    assert all(cwd == wt for c, cwd in r.calls if c[0] == "gh")
    flat = " ".join(" ".join(c) for c in cmds)
    for bad in ("--force-with-lease", "push --force", "push -f", "--delete-branch", "--squash", "--rebase", "checkout"):
        assert bad not in flat
    assert all("+" not in c[-1] for c in cmds if "push" in c)


def test_failed_revert_writes_no_hold_and_is_not_retried(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path)
    _merged(jobs, "factory-a", 3600)
    r = FakeRunner(fail_on="push")
    res = _run(tmp_path, tasks, jobs, inbox, r)
    assert res["status"] == "revert-failed"
    assert not (tasks / "factory-a.hold").exists()
    assert len(load_queue(str(inbox))) == 2
    r2 = FakeRunner()
    assert _run(tmp_path, tasks, jobs, inbox, r2)["status"] == "healthy" and not r2.calls


def test_missing_merge_commit_does_not_revert(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path)
    (jobs / "factory-a.merged").write_text("PR=x\n")
    os.utime(jobs / "factory-a.merged", (NOW - 3600, NOW - 3600))
    r = FakeRunner()
    res = _run(tmp_path, tasks, jobs, inbox, r)
    assert res["status"] == "revert-failed" and not r.calls


def test_dry_run_does_not_revert_or_hold(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path)
    _merged(jobs, "factory-a", 3600)
    r = FakeRunner()
    res = _run(tmp_path, tasks, jobs, inbox, r, dry_run=True)
    assert res["status"] == "idle" and not r.calls
    assert not (tasks / "factory-a.hold").exists()


def test_cli_record_failure_writes_marker(tmp_path):
    assert main(["--jobs-dir", str(tmp_path), "--record-failure", "--card", "c", "--signature", "s"]) == 0
    (f,) = tmp_path.glob("c.merged-fail-*.json")
    assert json.loads(f.read_text())["signature"] == "s"
    assert main(["--jobs-dir", str(tmp_path), "--record-failure", "--card", "c"]) == 2


# --- status-reaper tick wiring -------------------------------------------------------
import subprocess

REAPER = Path(__file__).resolve().parent.parent / "ops" / "hermes" / "factory-status-reaper.sh"


def _reaper(tmp_path, with_merged, py_rc=0):
    home = tmp_path / "home"
    jobs = home / ".hermes" / "handoffs" / "jobs"; jobs.mkdir(parents=True)
    rep = home / ".hermes" / "bin" / "factory-report.sh"; rep.parent.mkdir(parents=True)
    rep.write_text(f'#!/bin/bash\necho "$*" >> "{tmp_path}/rep.log"\n'); rep.chmod(0o755)
    if with_merged:
        (jobs / "factory-a.merged").write_text(f"merge_commit={MC}\n")
    repo = tmp_path / "repo"; (repo / "factory").mkdir(parents=True)
    calls = tmp_path / "py.calls"
    py = tmp_path / "fakepy"; py.write_text(f'#!/bin/bash\necho "$*" >> "{calls}"\nexit {py_rc}\n'); py.chmod(0o755)
    ps = tmp_path / "fakeps"; ps.write_text("#!/bin/bash\ntrue\n"); ps.chmod(0o755)
    env = dict(os.environ, HOME=str(home), HERMES_HOME=str(tmp_path / "hh"), REAPER_PS=str(ps),
               FACTORY_REPO=str(repo), FACTORY_PY=str(py))
    r = subprocess.run(["bash", str(REAPER)], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout == "", r.stdout + r.stderr
    rep_log = tmp_path / "rep.log"
    return (calls.read_text() if calls.exists() else ""), jobs, home, (rep_log.read_text() if rep_log.exists() else "")


def test_reaper_tick_runs_health_watch_for_real_after_a_merge(tmp_path):
    calls, jobs, home, rep = _reaper(tmp_path, with_merged=True)
    tasks = home / ".hermes" / "handoffs" / "tasks"
    assert calls.strip() == (f"-m factory.health_watch --jobs-dir {jobs} --tasks-dir {tasks} "
                             f"--inbox-dir {tasks.parent / 'inbox'} --repo {tmp_path / 'repo'}")
    assert "--dry-run" not in calls and rep == ""


def test_reaper_tick_alerts_when_watch_reverts(tmp_path):
    _, _, _, rep = _reaper(tmp_path, with_merged=True, py_rc=1)
    assert rep.startswith("health-watch needs-action post-merge health watch rc=1")


def test_reaper_tick_skips_watch_before_any_merge(tmp_path):
    calls, _, _, _ = _reaper(tmp_path, with_merged=False)
    assert calls == ""


def test_failed_queued_card_does_not_revert_a_healthy_merge(tmp_path):
    """A card that already hit its cap stays in the queue unheld; that is not a stall after the merge."""
    tasks, jobs, inbox = _dirs(tmp_path, queue=())
    _queue_at(inbox, [("factory-b", 1900)])
    (tasks / "factory-b.failed").write_text("stuck: review verdict=CHANGES REQUESTED r4, no more auto rounds\n")
    _merged(jobs, "factory-a", 1801)
    r = FakeRunner()
    res = _run(tmp_path, tasks, jobs, inbox, r)
    assert res["status"] == "healthy", res
    assert not r.calls and not list(tasks.glob("factory-a.hold"))


def test_queued_card_waiting_on_unmerged_after_does_not_trigger(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path, queue=())
    import time
    save_queue(str(inbox), [{"card": "factory-c", "after": "factory-b", "order": "sequential",
                             "ts": time.strftime("%F %T", time.localtime(NOW - 1900))}])
    _merged(jobs, "factory-a", 1801)
    r = FakeRunner()
    res = _run(tmp_path, tasks, jobs, inbox, r)
    assert res["status"] == "healthy", res
    assert not r.calls and not list(tasks.glob("factory-a.hold"))


def test_live_card_beside_a_failed_one_still_triggers(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path, queue=())
    _queue_at(inbox, [("factory-b", 1900), ("factory-c", 1900)])
    (tasks / "factory-b.failed").write_text("stuck: cap reached\n")
    _merged(jobs, "factory-a", 1801)
    res = check(tasks_dir=str(tasks), jobs_dir=str(jobs), inbox_dir=str(inbox), now=NOW)
    assert res["status"] == "idle" and res["offending"] == "factory-a", res


# --- legitimate stalls: a running round, memory deferral or pause, a waiting request ---------
FJ_CMD = "/bin/bash /h/bin/factory-job.sh factory-154 2 claude"


def _idle_setup(tmp_path):
    tasks, jobs, inbox = _dirs(tmp_path, queue=("factory-b",))
    _merged(jobs, "factory-a", 1900)
    return tasks, jobs, inbox


def _check(tasks, jobs, inbox, **kw):
    return check(tasks_dir=str(tasks), jobs_dir=str(jobs), inbox_dir=str(inbox), now=NOW, **kw)


def test_idle_without_any_cause_still_reverts_and_names_the_evidence(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    (jobs / "fj-factory-x-claude-r1.pid").write_text(f"{os.getpid()}\n")
    gate = tmp_path / "memgate.sh"
    gate.write_text("#!/bin/bash\nexit 0\n")
    gate.chmod(0o755)
    r = FakeRunner()
    res = _run(tmp_path, tasks, jobs, inbox, r, pid_command=lambda pid: "sleep 999",
               memgate=str(gate), pause_dir=str(tmp_path / "state"))
    assert res["status"] == "reverted", res
    assert "no round in flight" in res["reason"] and "memory" in res["reason"]


def test_long_round_started_before_the_merge_is_healthy(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    _status(jobs, "factory-154.r2", 6000)  # started before the merge, still running
    (jobs / "fj-factory-154-claude-r2.pid").write_text(f"{os.getpid()}\n")
    res = _check(tasks, jobs, inbox, pid_command=lambda pid: FJ_CMD)
    assert res["status"] == "healthy", res
    assert "round in flight" in res["reason"] and "fj-factory-154-claude-r2" in res["reason"]


def test_reused_pid_with_unrelated_command_is_not_a_running_round(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    (jobs / "fj-factory-154-claude-r2.pid").write_text(f"{os.getpid()}\n")
    res = _check(tasks, jobs, inbox, pid_command=lambda pid: "python -m pip install foo")
    assert res["status"] == "idle", res


def test_req_runner_pid_counts_as_running(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    (jobs / "req-r1.pid").write_text(f"{os.getpid()}\n")
    res = _check(tasks, jobs, inbox,
                 pid_command=lambda pid: "/bin/bash /h/bin/factory-runners/req-fix-round.sh")
    assert res["status"] == "healthy" and "req-r1" in res["reason"], res


def test_recently_written_round_log_counts_as_running(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    log = jobs / "factory-154.r2.log"
    log.write_text("engine working\n")
    os.utime(log, (NOW - 120, NOW - 120))
    res = _check(tasks, jobs, inbox)
    assert res["status"] == "healthy" and "factory-154.r2.log" in res["reason"], res


def test_stale_round_log_does_not_count(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    log = jobs / "factory-154.r2.log"
    log.write_text("old\n")
    os.utime(log, (NOW - 4000, NOW - 4000))
    assert _check(tasks, jobs, inbox)["status"] == "idle"


def _status_text(jobs, name, age, text):
    p = jobs / f"{name}.status"
    p.write_text(text + "\n")
    os.utime(p, (NOW - age, NOW - age))


def test_low_memory_deferral_after_the_merge_is_healthy(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    _status_text(jobs, "factory-b.r1", 600, "deferred: low memory")
    res = _check(tasks, jobs, inbox)
    assert res["status"] == "healthy" and "deferred: low memory" in res["reason"], res


def test_oom_resumable_round_after_the_merge_is_healthy(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    _status_text(jobs, "factory-b.r1", 900, "running engine=hermes")
    _status_text(jobs, "factory-b.r2", 600, "aborted oom-resumable engine=hermes rc=1")
    res = _check(tasks, jobs, inbox)
    assert res["status"] == "healthy" and "aborted oom-resumable" in res["reason"], res


def test_memory_status_older_than_the_merge_does_not_count(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    _status_text(jobs, "factory-b.r1", 5000, "deferred: low memory")
    assert _check(tasks, jobs, inbox)["status"] == "idle"


def test_memory_pause_is_healthy(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    (state / "memory-pause.json").write_text(
        json.dumps({"paused": True, "reason": "headroom 2 GB", "pending": []}))
    res = _check(tasks, jobs, inbox, pause_dir=str(state))
    assert res["status"] == "healthy" and "memory pause" in res["reason"], res


def test_unreadable_memory_pause_fails_open(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    (state / "memory-pause.json").write_text("{not json")
    assert _check(tasks, jobs, inbox, pause_dir=str(state))["status"] == "idle"


def test_memgate_low_is_healthy_and_missing_memgate_is_not_low(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    gate = tmp_path / "memgate.sh"
    gate.write_text("#!/bin/bash\necho memgate: avail=3GB\nexit 1\n")
    gate.chmod(0o755)
    res = _check(tasks, jobs, inbox, memgate=str(gate))
    assert res["status"] == "healthy" and "memgate" in res["reason"], res
    assert _check(tasks, jobs, inbox, memgate=str(tmp_path / "nope.sh"))["status"] == "idle"


def _waiting(tmp_path, card, msg="after: factory-z not merged yet"):
    rq = tmp_path / "requests"
    (rq / "state").mkdir(parents=True, exist_ok=True)
    (rq / "fix-1.yaml").write_text(f"id: fix-1\naction: fix_round\ncard: {card}\nround: 3\n")
    (rq / "state" / "waiting.json").write_text(json.dumps({"fix-1.yaml": msg}))


def test_waiting_request_for_the_queue_head_is_healthy(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    _waiting(tmp_path, "factory-b")
    res = _check(tasks, jobs, inbox)
    assert res["status"] == "healthy" and "waiting" in res["reason"] and "factory-b" in res["reason"], res


def test_waiting_request_for_another_card_does_not_hide_a_stall(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    _waiting(tmp_path, "factory-other")
    assert _check(tasks, jobs, inbox)["status"] == "idle"


def test_failure_trigger_fires_even_with_a_round_in_flight(tmp_path):
    tasks, jobs, inbox = _idle_setup(tmp_path)
    (jobs / "fj-factory-154-claude-r2.pid").write_text(f"{os.getpid()}\n")
    record_merged_failure(str(jobs), "factory-a", "sig", now=NOW - 500)
    record_merged_failure(str(jobs), "factory-a", "sig", now=NOW - 50)
    res = _check(tasks, jobs, inbox, pid_command=lambda pid: FJ_CMD)
    assert res["status"] == "failures" and res["offending"] == "factory-a", res
