"""factory-61: Hermes Kanban control-plane pull lane (claim / worker_pid / heartbeat /
request-review / block / complete), against an in-memory fake Hermes CLI only."""
import os
import re
from pathlib import Path

import pytest

from fake_hermes_kanban import FakeHermes
from factory.kanban import claim_lane as cl
from factory.kanban.board import KanbanBoard

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def env(tmp_path):
    fake = FakeHermes()
    board = KanbanBoard(board=cl.BOARD, runner=fake)
    state = cl.LaneState(str(tmp_path / "jobs"))
    return fake, board, state


def _begin(board, state, fake, card, rnd=1, engine="claude", pid=4321, env_tid=None):
    return cl.begin_round(board, state, card, rnd, engine, pid, env_task_id=env_tid, pid_runner=fake)


def _no_direct_running(fake):
    """Nothing but `claim` may move a task to running (no edit/create/move writes `running`)."""
    for c in fake.calls:
        if c[:2] == ["hermes", "kanban"] and "running" in c:
            assert c[4] in ("list",), c


# --- claim -------------------------------------------------------------------------------

def test_claim_needs_task_id_and_moves_ready_to_running(env):
    fake, board, _ = env
    tid = fake.add("factory-61-x")
    assert not board.claim("factory-61-x", cl.claim_ttl())  # a card slug is not a task id
    assert board.claim(tid, cl.claim_ttl())
    t = fake.tasks[tid]
    assert t["status"] == "running" and t["claim_expires"] - fake.now >= 3600
    assert not board.claim(tid, cl.claim_ttl())  # CAS: second claimer loses
    assert len(fake.runs[tid]) == 1


def test_unclaimed_running_is_rejected(env):
    fake, board, _ = env
    assert board.create_task("factory-1-x", "b", initial_status="running") is None
    assert not fake.tasks


@pytest.mark.parametrize("val,expected", [(None, 3600), ("900", 3600), ("7200", 7200), ("junk", 3600)])
def test_claim_ttl_never_below_an_hour(monkeypatch, val, expected):
    if val is None:
        monkeypatch.delenv("FACTORY_KANBAN_CLAIM_TTL", raising=False)
    else:
        monkeypatch.setenv("FACTORY_KANBAN_CLAIM_TTL", val)
    assert cl.claim_ttl() == expected


# --- begin_round (factory-job.sh start) ---------------------------------------------------

def test_begin_claims_registers_pid_and_heartbeats(env):
    fake, board, state = env
    tid = fake.add("factory-61-x")
    rc, msg = _begin(board, state, fake, "factory-61-x", rnd=1, engine="claude", pid=4321)
    assert rc == cl.RC_OK, msg
    t = fake.tasks[tid]
    assert t["status"] == "running" and t["worker_pid"] == 4321
    assert fake.runs[tid][-1]["ttl"] >= 3600 and fake.runs[tid][-1]["heartbeats"] == 1
    assert "Building on Claude round 1." in t["body"]  # engine + round visible on the In Progress card
    assert state.get("factory-61-x")["round"] == 1
    _no_direct_running(fake)


def test_begin_adopts_tick_claim_but_refuses_double_start(env):
    fake, board, state = env
    tid = fake.add("factory-61-x")
    assert board.claim(tid, cl.claim_ttl())  # the tick claimed it
    # the job the tick launched (FACTORY_KANBAN_TASK_ID) adopts the claim
    rc, _ = _begin(board, state, fake, "factory-61-x", env_tid=tid, pid=111)
    assert rc == cl.RC_OK and fake.tasks[tid]["worker_pid"] == 111
    # an fj- one-shot wrapper for the same card (no task id in its env) must not start
    rc, msg = _begin(board, state, fake, "factory-61-x", env_tid=None, pid=222)
    assert rc == cl.RC_DOUBLE, msg
    assert fake.tasks[tid]["worker_pid"] == 111 and len(fake.runs[tid]) == 1


def test_begin_next_round_while_earlier_claim_still_running_is_stale_not_dropped(env):
    fake, board, state = env
    tid = fake.add("factory-61-x")
    assert _begin(board, state, fake, "factory-61-x", rnd=1, pid=111)[0] == cl.RC_OK
    # r1's fin() write-back has not landed yet; the fj- one-shot for r2 fires
    rc, msg = _begin(board, state, fake, "factory-61-x", rnd=2, pid=222)
    assert rc == cl.RC_STALE and "r1" in msg, msg
    assert fake.tasks[tid]["worker_pid"] == 111 and len(fake.runs[tid]) == 1


def test_fj_wrapper_first_then_tick_cannot_claim(env):
    fake, board, state = env
    tid = fake.add("factory-61-x")
    assert _begin(board, state, fake, "factory-61-x")[0] == cl.RC_OK  # fj- wrapper claimed
    assert not board.claim(tid, cl.claim_ttl())  # the tick's CAS loses: no second start


@pytest.mark.parametrize("status", ["blocked", "scheduled", "todo", "triage"])
def test_begin_respects_human_hold(env, status):
    fake, board, state = env
    tid = fake.add("factory-61-x", status=status)
    rc, msg = _begin(board, state, fake, "factory-61-x")
    assert rc == cl.RC_HOLD, msg
    assert fake.tasks[tid]["status"] == status
    assert not fake.verbs("unblock") and not fake.verbs("claim")


def test_begin_releases_own_factory_block(env):
    fake, board, state = env
    tid = fake.add("factory-61-x")
    assert cl.factory_block(board, state, "factory-61-x", tid, "r1 failed")
    rc, _ = _begin(board, state, fake, "factory-61-x", rnd=2)
    assert rc == cl.RC_OK and fake.tasks[tid]["status"] == "running"
    assert not state.is_factory_hold("factory-61-x")


def test_two_failed_rounds_land_in_triage_and_are_released_not_held(env):
    """Hermes routes the 2nd untyped block after an unblock to triage (BLOCK_RECURRENCE_LIMIT);
    that is the factory's own park, not a human hold, so r3 still starts."""
    fake, board, state = env
    card = "factory-61-x"
    tid = fake.add(card)
    assert _begin(board, state, fake, card, rnd=1)[0] == cl.RC_OK
    cl.end_round(board, state, card, 1, "claude", "aborted stalled")
    assert fake.tasks[tid]["status"] == "blocked"
    assert _begin(board, state, fake, card, rnd=2, engine="agy")[0] == cl.RC_OK
    cl.end_round(board, state, card, 2, "agy", "failed engine=agy rc=1")
    assert fake.tasks[tid]["status"] == "triage"  # Hermes block-loop breaker
    assert state.get(card)["parked"] == "triage" and not cl.is_human_hold(card, "triage", state)
    rc, msg = _begin(board, state, fake, card, rnd=3, engine="claude")
    assert rc == cl.RC_OK, msg
    assert fake.tasks[tid]["status"] == "running" and len(fake.runs[tid]) == 3
    assert not state.is_factory_hold(card) and not state.get(card).get("parked")
    _no_direct_running(fake)


def test_tick_releases_factory_triage_park_to_ready(env):
    fake, board, state = env
    card = "factory-61-x"
    tid = fake.add(card)
    for rnd in (1, 2):
        _begin(board, state, fake, card, rnd=rnd)
        cl.end_round(board, state, card, rnd, "claude", "aborted stalled")
    assert fake.tasks[tid]["status"] == "triage"
    # a further factory block keeps the park (reason refreshed), a release returns it to Ready
    assert cl.lane_move(board, state, card, tid, "blocked", "stuck") is None
    assert state.is_factory_hold(card)
    assert cl.lane_move(board, state, card, tid, "ready", ".failed cleared", runner=fake) == "ready"
    assert fake.tasks[tid]["status"] == "ready"


def test_human_triage_park_is_not_released(env):
    fake, board, state = env
    tid = fake.add("factory-61-x", status="triage")
    state.update("factory-61-x", tid=tid, factory_hold="factory: old", parked=None)
    assert cl.is_human_hold("factory-61-x", "triage", state)
    assert cl.lane_move(board, state, "factory-61-x", tid, "ready", "x", runner=fake) is None
    assert fake.tasks[tid]["status"] == "triage"
    assert not [c for c in fake.calls if len(c) > 2 and "specify_triage_task" in c[2]]


def test_review_card_can_be_factory_blocked(env):
    """Hermes only blocks running/ready: a card in Review (stuck / .failed / merge failed) is
    reopened first, then blocked with the reason."""
    fake, board, state = env
    card = "factory-61-x"
    tid = fake.add(card)
    _begin(board, state, fake, card, rnd=1)
    cl.end_round(board, state, card, 1, "claude", "done engine=claude verdict=CHANGES")
    assert fake.tasks[tid]["status"] == "review"
    assert cl.lane_move(board, state, card, tid, "blocked", "stuck: escalated after r1") == "blocked"
    t = fake.tasks[tid]
    assert t["status"] == "blocked" and "stuck: escalated after r1" in t["events"][-1]["reason"]
    assert fake.verbs("reopen-review") and state.is_factory_hold(card)
    # and the factory may release it for the next round
    assert _begin(board, state, fake, card, rnd=2)[0] == cl.RC_OK


def test_review_block_fails_cleanly_if_reopen_refused(env):
    fake, board, state = env
    tid = fake.add("factory-61-x", status="review")
    fake.fail_verbs.add("reopen-review")
    assert cl.lane_move(board, state, "factory-61-x", tid, "blocked", "x") is None
    assert fake.tasks[tid]["status"] == "review" and not state.is_factory_hold("factory-61-x")


def test_begin_fix_round_reopens_review(env):
    fake, board, state = env
    tid = fake.add("factory-61-x")
    board.claim(tid, 3600)
    board.request_review(tid, "r1 done")
    rc, _ = _begin(board, state, fake, "factory-61-x", rnd=2, engine="strands")
    assert rc == cl.RC_OK and fake.tasks[tid]["status"] == "running"
    assert len(fake.runs[tid]) == 2  # run history: one run per round


def test_begin_never_reopens_done(env):
    fake, board, state = env
    tid = fake.add("factory-61-x")
    board.complete(tid, "merged")
    assert _begin(board, state, fake, "factory-61-x")[0] == cl.RC_DONE
    assert fake.tasks[tid]["status"] == "done"


def test_begin_fails_open_without_board(env):
    fake, board, state = env
    fake.fail_verbs.add("list")
    assert _begin(board, state, fake, "factory-61-x")[0] == cl.RC_OK


# --- heartbeat / stale claims -------------------------------------------------------------

def test_heartbeat_only_on_running(env):
    fake, board, state = env
    tid = fake.add("factory-61-x")
    assert "skipped" in cl.heartbeat(board, "factory-61-x", "n")
    _begin(board, state, fake, "factory-61-x")
    assert "ok" in cl.heartbeat(board, "factory-61-x", "r1 engine=claude elapsed=300s")
    assert fake.runs[tid][-1]["heartbeats"] == 2


def test_stale_claim_without_pid_is_reclaimed_but_live_worker_kept(env):
    fake, board, state = env
    bare = fake.add("factory-1-bare")
    live = fake.add("factory-2-live")
    board.claim(bare, 900)                       # old-style claim: default TTL, no pid, no heartbeat
    _begin(board, state, fake, "factory-2-live", pid=4321)
    fake.alive_pids.add(4321)
    fake.now += 50 * 60                          # 50-minute round
    cl.heartbeat(board, "factory-2-live", "watchdog")
    assert fake.release_stale_claims() == [bare]
    assert fake.tasks[bare]["status"] == "ready"
    assert fake.tasks[live]["status"] == "running"  # long TTL + pid + heartbeat: never reclaimed mid-round
    fake.now += 20 * 60
    cl.heartbeat(board, "factory-2-live", "watchdog")
    assert fake.release_stale_claims() == [] and fake.tasks[live]["status"] == "running"


# --- end_round (factory-job.sh fin) --------------------------------------------------------

def test_end_finished_round_requests_review_with_engine_round_pr(env):
    fake, board, state = env
    tid = fake.add("factory-61-x")
    _begin(board, state, fake, "factory-61-x", rnd=2, engine="claude")
    msg = cl.end_round(board, state, "factory-61-x", 2, "claude",
                       "done engine=claude tests=0 guest=skip review_route=x verdict=APPROVE",
                       "https://github.com/o/r/pull/9")
    assert "request-review ok" in msg
    t = fake.tasks[tid]
    assert t["status"] == "review"
    summary = t["events"][-1]["summary"]
    assert "r2" in summary and "engine=claude" in summary and "pull/9" in summary
    assert fake.runs[tid][-1]["outcome"] == "review_requested"


@pytest.mark.parametrize("status", ["aborted stalled", "aborted watchdog-timeout", "failed empty round engine=strands rc=0",
                                    "aborted rc=1 (exit)", "running"])
def test_end_failed_round_blocks_with_reason(env, status):
    fake, board, state = env
    tid = fake.add("factory-61-x")
    _begin(board, state, fake, "factory-61-x", rnd=1, engine="strands")
    cl.end_round(board, state, "factory-61-x", 1, "strands", status)
    t = fake.tasks[tid]
    assert t["status"] == "blocked"
    reason = t["events"][-1]["reason"]
    assert status in reason and "r1" in reason and "engine=strands" in reason
    assert state.is_factory_hold("factory-61-x")  # the factory may release it for the next round


def test_end_does_not_clobber_a_human_move(env):
    fake, board, state = env
    tid = fake.add("factory-61-x")
    _begin(board, state, fake, "factory-61-x")
    fake.tasks[tid]["status"] = "blocked"  # a human blocked it on /kanban mid-round
    msg = cl.end_round(board, state, "factory-61-x", 1, "claude", "done engine=claude verdict=APPROVE")
    assert "not clobbering" in msg and fake.tasks[tid]["status"] == "blocked"
    assert not fake.verbs("request-review")


# --- tick-side moves ------------------------------------------------------------------------

def test_ready_order_priority_then_factory_order():
    tasks = {"a": {"status": "ready", "priority": 0}, "b": {"status": "ready", "priority": 0},
             "c": {"status": "ready", "priority": 5}, "d": {"status": "blocked", "priority": 9}}
    assert cl.ready_order(["a", "b", "c", "d"], tasks) == ["c", "a", "b"]


def test_lane_move_never_writes_running_and_respects_holds(env):
    fake, board, state = env
    human = fake.add("factory-1-h", status="blocked")
    rdy = fake.add("factory-2-r")
    assert cl.lane_move(board, state, "factory-2-r", rdy, "running", "start") is None
    assert fake.tasks[rdy]["status"] == "ready"
    for target in ("ready", "review", "blocked", "scheduled"):
        assert cl.lane_move(board, state, "factory-1-h", human, target, "x") is None
    assert fake.tasks[human]["status"] == "blocked"
    # factory block, then released by the factory
    assert cl.lane_move(board, state, "factory-2-r", rdy, "blocked", "stuck: r1 aborted") == "blocked"
    assert "stuck: r1 aborted" in fake.tasks[rdy]["events"][-1]["reason"]
    assert cl.lane_move(board, state, "factory-2-r", rdy, "ready", ".failed cleared") == "ready"
    # a claimed (running) task is left to its round, except a merge completing it
    board.claim(rdy, 3600)
    for target in ("ready", "review", "blocked", "scheduled"):
        assert cl.lane_move(board, state, "factory-2-r", rdy, target, "x") is None
    assert fake.tasks[rdy]["status"] == "running"
    assert cl.lane_move(board, state, "factory-2-r", rdy, "done", "merged") == "complete"
    _no_direct_running(fake)


def test_complete_merged_carries_pr_and_round(env):
    fake, board, state = env
    tid = fake.add("factory-61-x")
    _begin(board, state, fake, "factory-61-x", rnd=3, engine="claude")
    cl.end_round(board, state, "factory-61-x", 3, "claude", "done verdict=APPROVE", "https://github.com/o/r/pull/86")
    assert cl.lane_move(board, state, "factory-61-x", tid, "done", "merged", 3, "claude") == "complete"
    t = fake.tasks[tid]
    assert t["status"] == "done"
    assert "pull/86" in t["events"][-1]["result"] and "r3" in t["events"][-1]["result"]


def test_complete_merged_even_from_a_human_hold(env):
    fake, board, state = env
    tid = fake.add("factory-61-x", status="blocked")
    assert cl.lane_move(board, state, "factory-61-x", tid, "done", "merged") == "complete"


def test_adopt_legacy_assignees(env):
    fake, board, _ = env
    fake.add("factory-1-a", assignee="factory-mirror")
    fake.add("factory-2-b", assignee="someone")
    tasks = board.get_tasks_by_title()
    assert cl.adopt_legacy_assignees(board, tasks, tasks) == ["factory-1-a"]
    assert fake.by_title("factory-1-a")["assignee"] == cl.ASSIGNEE
    assert fake.by_title("factory-2-b")["assignee"] == "someone"


def test_register_worker_pid_uses_hermes_api_not_a_patch(env):
    fake, _, _ = env
    fake.add("factory-61-x")
    cmd = []
    cl.register_worker_pid("t_1", 7, runner=lambda c: cmd.append(c) or type("P", (), {"returncode": 0})())
    assert "adopt_worker_pid" in cmd[0][2] and cmd[0][3:] == [cl.BOARD, "t_1", "7"]


# --- CLI gating ------------------------------------------------------------------------------

def test_cli_is_a_noop_when_flag_off(tmp_path, monkeypatch):
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_claim_lane: off\n")
    monkeypatch.setattr(KanbanBoard, "_default_runner", staticmethod(lambda cmd: pytest.fail(f"ran {cmd}")))
    assert cl._main(["begin", "--card", "factory-61-x", "--round", "1", "--flags-path", str(flags),
                     "--jobs-dir", str(tmp_path)]) == 0


def test_cli_begin_returns_hold_rc(tmp_path, monkeypatch):
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_claim_lane: on\n")
    fake = FakeHermes()
    fake.add("factory-61-x", status="scheduled")
    monkeypatch.setattr(KanbanBoard, "_default_runner", staticmethod(fake))
    rc = cl._main(["begin", "--card", "factory-61-x", "--round", "2", "--pid", "5",
                   "--flags-path", str(flags), "--jobs-dir", str(tmp_path)])
    assert rc == cl.RC_HOLD


def test_cli_swallows_errors(tmp_path, monkeypatch):
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_claim_lane: on\n")
    def boom(cmd):
        raise RuntimeError("hermes down")
    monkeypatch.setattr(KanbanBoard, "_default_runner", staticmethod(boom))
    for action in ("begin", "heartbeat", "end"):
        assert cl._main([action, "--card", "c", "--flags-path", str(flags), "--jobs-dir", str(tmp_path)]) == 0


def test_flag_ships_off():
    from factory.flags import get_flag
    assert get_flag("kanban_claim_lane", "x", str(REPO / "config" / "factory-flags.yaml")) == "off"


# --- execution plane wiring (static checks on the shell scripts) -----------------------------

JOB = (REPO / "ops" / "hermes" / "factory-job.sh").read_text()


def test_job_claims_before_marking_running_and_honours_rcs():
    begin = JOB.index("kanban begin --pid $$")
    assert begin < JOB.index('echo running > "$S.status"')
    assert begin < JOB.index("trap 'rc=$?")  # refused starts never run fin() on the other run's status
    block = JOB[begin:JOB.index('echo running > "$S.status"')]
    assert re.search(r"10\)\s*echo \"held board-hold engine=\$engine round=\$round\"", block)
    assert "11|12)" in block and "exit 0" in block
    # rc 13: an earlier round's claim is still live -> this round is marked, not silently dropped
    assert re.search(r"13\)\s*echo \"aborted kanban-double-start\" > \"\$S.status\"", block)
    assert JOB.index("# memgate-end") < begin  # a memory-deferred round never claims
    mg = JOB[JOB.index("MEMGATE="):JOB.index("# memgate-end")]
    assert 'kanban end --status "deferred: low memory"' in mg  # a tick claim is written back
    assert JOB.index("kanban(){") < JOB.index("MEMGATE=")
    assert "factory.kanban.claim_lane" in JOB and 'cd "$R"' in JOB


def test_watchdog_heartbeats_and_fin_writes_back():
    wd = JOB[JOB.index("LIMIT=${JOB_LIMIT:-3480}"):JOB.index(") & WD=$!")]
    assert "kanban heartbeat" in wd and "STEP=300" in wd
    fin = next(l for l in JOB.splitlines() if "oom_check --settle" in l)
    assert "kanban end --status" in fin and '--pr "${PRURL:-}"' in fin and "|| true" in fin


def _run_report_hook(tmp_path, flag):
    """Run factory-report.sh with a minimal test environment.

    When kanban_claim_lane is "off", the hook copies the maintained copy from
    FACTORY_REPO/ops/hermes/factory-kanban-sync.sh into ~/.hermes/bin/ and runs it.
    We set up a minimal repo copy that just touches the marker file.
    When kanban_claim_lane is "on", the hook skips the mirror entirely.
    """
    import subprocess
    import time
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    (home / ".hermes" / "bin").mkdir(parents=True)
    (home / ".hermes" / "handoffs" / "jobs").mkdir(parents=True)
    (repo / "ops" / "hermes").mkdir(parents=True)
    marker = tmp_path / "sync-ran"
    # Write a minimal maintained copy that just touches the marker.
    # This replaces the old approach of writing directly to ~/.hermes/bin/.
    sync = repo / "ops" / "hermes" / "factory-kanban-sync.sh"
    sync.write_text(f"#!/bin/sh\ntouch {marker}\nexit 0\n")
    sync.chmod(0o755)
    flags = tmp_path / "flags.yaml"
    flags.write_text(f"kanban_claim_lane: {flag}\n")
    res = subprocess.run(["bash", str(REPO / "ops" / "hermes" / "factory-report.sh"), "factory-1-x", "started", "s"],
                         env={"HOME": str(home), "PATH": "/usr/bin:/bin", "FACTORY_FLAGS": str(flags),
                               "FACTORY_REPO": str(repo)},
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    for _ in range(50):  # the mirror runs in the background
        if marker.exists():
            break
        time.sleep(0.05)
    return marker.exists()


def test_report_hook_mirror_hard_disabled_while_lane_on(tmp_path):
    """When kanban_claim_lane is on, the hook skips the mirror entirely."""
    assert not _run_report_hook(tmp_path, "on")
    # The maintained copy now exists (factory-75); the retired copy also exists.
    assert (REPO / "ops" / "hermes" / "factory-kanban-sync.sh").exists()
    assert (REPO / "ops" / "hermes" / "retired" / "factory-kanban-sync.sh").exists()
    rep = (REPO / "ops" / "hermes" / "factory-report.sh").read_text()
    calls = [l for l in rep.splitlines() if "factory-kanban-sync" in l and not l.lstrip().startswith("#")]
    assert calls and all("kanban_claim_lane" in rep for _ in calls)


def test_report_hook_keeps_mirror_on_legacy_path(tmp_path):
    """Between ops/install.sh and the cutover (flag off) and after rollback, the mirror still runs."""
    assert _run_report_hook(tmp_path, "off")


def test_retired_sync_refuses_while_lane_on(tmp_path):
    import subprocess
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_claim_lane: on\n")
    log = tmp_path / "hermes.log"
    fb = tmp_path / "bin"
    fb.mkdir()
    (fb / "hermes").write_text(f"#!/bin/sh\necho \"$@\" >> {log}\n")
    (fb / "hermes").chmod(0o755)
    res = subprocess.run(["bash", str(REPO / "ops" / "hermes" / "retired" / "factory-kanban-sync.sh")],
                         env={"HOME": str(tmp_path), "PATH": f"{fb}:/usr/bin:/bin", "FACTORY_FLAGS": str(flags)},
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0 and "retired" in res.stderr
    assert not log.exists()
