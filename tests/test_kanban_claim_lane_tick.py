"""factory-61: the thin pre-claim orchestrator tick with kanban_claim_lane on (fake Hermes only)."""
import json
import os
from pathlib import Path

import pytest

from fake_hermes_kanban import FakeHermes
from factory.kanban import claim_lane as cl
from factory.kanban.board import KanbanBoard
from factory.kanban.orchestrator import tick


class Env:
    def __init__(self, tmp_path: Path, lane: str = "on"):
        self.tasks = tmp_path / "tasks"
        self.jobs = tmp_path / "jobs"
        self.scripts = tmp_path / "scripts"
        self.learn = tmp_path / "learn"
        for d in (self.tasks, self.jobs, self.scripts, self.learn):
            d.mkdir()
        self.flags = tmp_path / "flags.yaml"
        self.flags.write_text(f"kanban_orchestrator: on\nkanban_claim_lane: {lane}\n")
        self.fake = FakeHermes()
        self.launched = []
        self.next_pid = 5000

    def card(self, name, order=None, body=""):
        (self.tasks / f"{name}.md").write_text(f"# {name}\n" + (f"Order: {order}\n" if order else "") + body)

    def status(self, card, rnd, text, log=""):
        (self.jobs / f"{card}.r{rnd}.status").write_text(text + "\n")
        if log:
            (self.jobs / f"{card}.r{rnd}.log").write_text(log)

    def launch(self, card, engine, rnd, tid):
        self.next_pid += 1
        self.launched.append((card, engine, rnd, tid, self.next_pid))
        return self.next_pid

    def tick(self, **kw):
        kw.setdefault("merged_cards_override", set())
        kw.setdefault("launch_fn", self.launch)
        return tick(tasks_dir=str(self.tasks), jobs_dir=str(self.jobs), scripts_dir=str(self.scripts),
                    flags_path=str(self.flags), state_dir=str(self.learn),
                    board=KanbanBoard(runner=self.fake), runner=self.fake, **kw)

    def no_direct_running(self):
        for c in self.fake.calls:
            if c[:2] == ["hermes", "kanban"]:
                assert "running" not in c[4:], c


@pytest.fixture
def e(tmp_path):
    return Env(tmp_path)


def test_claims_from_board_ready_order_and_launches(e):
    e.card("factory-05-a", 5)
    e.card("factory-10-b", 10)
    e.fake.add("factory-05-a")
    tb = e.fake.add("factory-10-b", priority=3)  # raised on /kanban: goes first
    res = e.tick()
    assert res["status"] == "started" and res["card"] == "factory-10-b" and res["round"] == 1
    t = e.fake.tasks[tb]
    assert t["status"] == "running" and t["worker_pid"] == e.launched[0][4]
    assert e.fake.runs[tb][0]["ttl"] >= 3600
    card, engine, rnd, tid, _ = e.launched[0]
    assert (card, rnd, tid) == ("factory-10-b", 1, tb) and engine == res["engine"]
    assert (e.jobs / "factory-10-b.started").exists()
    assert not list(e.scripts.glob("fj-*"))     # no fj- one-shot cron for a claimed start
    assert not [c for c in e.fake.calls if c[:3] == ["hermes", "cron", "create"]]
    e.no_direct_running()


def test_equal_priority_keeps_factory_order(e):
    e.card("factory-10-b", 10)
    e.card("factory-05-a", 5)
    e.fake.add("factory-10-b")
    e.fake.add("factory-05-a")
    assert e.tick()["card"] == "factory-05-a"


def test_human_hold_is_not_claimed_or_moved(e):
    e.card("factory-05-a", 5)
    e.card("factory-10-b", 10)
    ta = e.fake.add("factory-05-a", status="blocked")      # a human blocked it on the board
    tb = e.fake.add("factory-10-b", status="scheduled")    # and parked this one
    res = e.tick()
    assert res["status"] == "idle"
    assert e.fake.tasks[ta]["status"] == "blocked" and e.fake.tasks[tb]["status"] == "scheduled"
    assert not e.fake.verbs("unblock") and not e.fake.verbs("claim")


def test_todo_parked_card_is_not_claimed(e):
    e.card("factory-05-a", 5)
    ta = e.fake.add("factory-05-a", status="todo")
    assert e.tick()["status"] == "idle"
    assert e.fake.tasks[ta]["status"] == "todo"


def test_pre_claim_gate_refusal_claims_nothing(e):
    e.card("factory-05-a", 5)
    ta = e.fake.add("factory-05-a")
    e.fake.agent_running = True                 # another factory-job.sh is live
    res = e.tick()
    assert res["status"] == "running" and res["action"] == "deferred"
    assert e.fake.tasks[ta]["status"] == "ready" and not e.fake.verbs("claim") and not e.launched


def test_live_fj_cron_blocks_the_tick(e):
    e.card("factory-05-a", 5)
    e.card("factory-10-b", 10)
    e.fake.add("factory-05-a")
    tb = e.fake.add("factory-10-b")
    e.fake.crons = "abc [active]\n  Name: fj-factory-05-a-r2\n"
    res = e.tick()
    assert res["action"] == "deferred" and not e.launched
    assert e.fake.tasks[tb]["status"] == "ready"


def test_claim_lost_means_no_launch(e):
    e.card("factory-05-a", 5)
    ta = e.fake.add("factory-05-a")
    e.fake.fail_verbs.add("claim")              # another runner won the CAS
    res = e.tick()
    assert res["status"] == "claim-lost" and not e.launched
    assert e.fake.tasks[ta]["status"] == "ready"


def test_launch_failure_releases_the_claim(e):
    e.card("factory-05-a", 5)
    ta = e.fake.add("factory-05-a")
    res = e.tick(launch_fn=lambda *a: None)
    assert res["status"] == "error"
    assert e.fake.tasks[ta]["status"] == "ready" and e.fake.verbs("reclaim")


def test_new_card_created_on_pull_lane_and_released_to_ready(e):
    e.card("factory-05-a", 5)
    res = e.tick()
    t = e.fake.by_title("factory-05-a")
    assert t["assignee"] == cl.ASSIGNEE
    assert res["status"] == "started" and t["status"] == "running"


def test_legacy_mirror_assignee_is_adopted(e):
    e.card("factory-05-a", 5)
    e.fake.add("factory-05-a", assignee="factory-mirror")
    e.tick()
    assert e.fake.by_title("factory-05-a")["assignee"] == cl.ASSIGNEE
    assert not [c for c in e.fake.verbs("assign") if c[-1] != cl.ASSIGNEE]  # never a real profile


def test_live_round_is_never_moved_by_the_tick(e):
    e.card("factory-05-a", 5)
    ta = e.fake.add("factory-05-a")
    KanbanBoard(runner=e.fake).claim(ta, 3600)
    e.status("factory-05-a", 1, "running", "=== card=factory-05-a engine=claude round=1\nENGINE EXIT 0\nTESTS rc=0")
    before = len(e.fake.calls)
    e.tick()
    moves = [c for c in e.fake.calls[before:] if c[:2] == ["hermes", "kanban"] and len(c) > 4
             and c[4] in ("reclaim", "block", "request-review", "unblock", "reopen-review", "complete")]
    assert moves == [] and e.fake.tasks[ta]["status"] == "running"


def test_stuck_round_blocks_with_reason_and_failed_marker(e):
    e.card("factory-05-a", 5)
    ta = e.fake.add("factory-05-a")
    KanbanBoard(runner=e.fake).claim(ta, 3600)
    e.status("factory-05-a", 1, "aborted stalled", "card=factory-05-a engine=strands")
    e.tick()
    assert e.fake.tasks[ta]["status"] == "running"     # the round's own claim: only the job writes it back
    e.fake.now += 3700                                   # job died without fin(): Hermes reclaims the dead claim
    assert e.fake.release_stale_claims() == [ta]
    e.tick()
    t = e.fake.tasks[ta]
    assert t["status"] == "blocked" and "aborted stalled" in t["events"][-1]["reason"]
    assert (e.tasks / "factory-05-a.failed").exists()


def test_stuck_round_does_not_clobber_human_hold(e):
    e.card("factory-05-a", 5)
    ta = e.fake.add("factory-05-a", status="scheduled")
    e.status("factory-05-a", 1, "aborted stalled", "card=factory-05-a engine=strands")
    e.tick()
    assert e.fake.tasks[ta]["status"] == "scheduled"


def test_approved_merge_completes_with_pr_and_round(e, tmp_path):
    e.card("factory-05-a", 5)
    ta = e.fake.add("factory-05-a")
    board = KanbanBoard(runner=e.fake)
    board.claim(ta, 3600)
    state = cl.LaneState(str(e.jobs))
    cl.end_round(board, state, "factory-05-a", 2, "claude", "done engine=claude tests=0 verdict=APPROVE",
                 "https://github.com/o/r/pull/77")
    e.status("factory-05-a", 2, "done engine=claude tests=0 guest=skip review_route=x verdict=APPROVE")
    merged = {"git": set()}

    def runner(cmd):
        if "factory-merge-pr.sh" in cmd[0]:
            merged["git"] = {"factory-05-a"}
            return type("P", (), {"returncode": 0, "stdout": ""})()
        if cmd[:1] == ["git"] or (len(cmd) > 2 and cmd[0].endswith("git")):
            out = "Merge pull request #77 from o/card/factory-05-a\n" if merged["git"] else ""
            return type("P", (), {"returncode": 0, "stdout": out})()
        return e.fake(cmd)

    res = tick(tasks_dir=str(e.tasks), jobs_dir=str(e.jobs), scripts_dir=str(e.scripts),
               flags_path=str(e.flags), state_dir=str(e.learn), board=KanbanBoard(runner=e.fake),
               runner=runner, launch_fn=e.launch, merged_cards_override=set())
    t = e.fake.tasks[ta]
    assert t["status"] == "done", (res, t["events"])
    assert "pull/77" in t["events"][-1]["result"] and "r2" in t["events"][-1]["result"]


def test_board_held_round_resumes_when_moved_back_to_ready(e):
    e.card("factory-05-a", 5)
    ta = e.fake.add("factory-05-a", status="blocked")   # human hold
    e.status("factory-05-a", 1, "done engine=strands tests=1 guest=skip review_route=x verdict=CHANGES REQUESTED")
    e.status("factory-05-a", 2, "held board-hold engine=claude round=2")
    assert e.tick()["status"] == "idle" and e.fake.tasks[ta]["status"] == "blocked"
    e.fake.tasks[ta]["status"] = "ready"                 # human drags it back to Ready
    res = e.tick()
    assert res["status"] == "started" and res["round"] == 2 and res["engine"] == "claude"
    assert e.launched[-1][:3] == ("factory-05-a", "claude", 2)
    assert not (e.tasks / "factory-05-a.failed").exists()


def test_inbox_waiter_still_holds_back_a_card(e):
    """Waiters (queue.json `after`) are unchanged: 61 waits for 50 even if raised on the board."""
    e.card("factory-50-x", 50)
    e.card("factory-61-y", 50)
    e.fake.add("factory-50-x", status="scheduled")
    e.fake.add("factory-61-y", priority=9)
    inbox = e.tasks.parent / "inbox" / "state"
    inbox.mkdir(parents=True)
    (inbox / "queue.json").write_text(json.dumps({"cards": [{"card": "factory-50-x"},
                                                                     {"card": "factory-61-y", "after": "factory-50-x"}]}))
    res = e.tick(report_runner=lambda cmd: None)
    assert res["status"] == "idle" and not e.launched


def test_lane_off_keeps_legacy_tick(tmp_path):
    e = Env(tmp_path, lane="off")
    e.card("factory-05-a", 5)
    e.fake.add("factory-05-a", assignee="factory-mirror")
    res = e.tick()
    assert res["status"] == "started" and not e.launched
    assert list(e.scripts.glob("fj-factory-05-a-*-r1.sh"))   # legacy fj- one-shot path
    assert e.fake.by_title("factory-05-a")["assignee"] == "factory-mirror"
