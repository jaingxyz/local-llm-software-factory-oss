"""factory-230: boards steer the one global run line (fake Hermes boards only; tmp dirs only)."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from fake_hermes_kanban import FakeHermes
from factory.inbox import processor as inbox
from factory.kanban import board_order as bo
from factory.kanban import claim_lane as cl
from factory.kanban.board import KanbanBoard

TARGETS = ({"local-llm-software-factory": {"gh": "jaingxyz/local-llm-software-factory"},
            "plumerize": {"gh": "jaingxyz/plumerize"}}, "local-llm-software-factory")


def _p(rc=0, out=""):
    return SimpleNamespace(returncode=rc, stdout=out, stderr="")


class Boards:
    """Several fake boards behind one runner, routed by ``--board``."""

    def __init__(self, slugs=("software-factory", "plumerize")):
        self.b = {s: FakeHermes() for s in slugs}
        self.down = False

    def __call__(self, cmd):
        if self.down:
            return _p(1)
        if cmd[:4] == ["hermes", "kanban", "boards", "list"]:
            return _p(0, "\n".join(["default", *self.b, "lineage-x"]) + "\n")
        if cmd[:3] == ["hermes", "kanban", "--board"]:
            return self.b[cmd[3]](cmd)
        if len(cmd) > 3 and cmd[1] == "-c":
            return self.b[cmd[3]](cmd)
        return _p(0, "ok")

    def add(self, slug, card, status="ready", priority=0, title=None, body=None):
        return self.b[slug].add(title or card, status=status, priority=priority,
                                body=body if body is not None else f"Status: queued\n\nCard: {card}")

    def task(self, slug, tid):
        return self.b[slug].tasks[tid]


class Env:
    def __init__(self, tmp: Path):
        self.tasks, self.jobs, self.inbox = tmp / "tasks", tmp / "jobs", tmp / "inbox"
        for d in (self.tasks, self.jobs, self.inbox):
            d.mkdir()
        self.boards = Boards()
        self.reports = []
        self.factory = bo.make_board_factory(KanbanBoard(runner=self.boards), runner=self.boards)

    def card(self, name, repo="jaingxyz/local-llm-software-factory"):
        (self.tasks / f"{name}.md").write_text(f"# {name} — do a thing\n\nRepo: {repo}. Base: main.\n")

    def queue(self, *cards, after=None):
        inbox.save_queue(str(self.inbox), [{"card": c, "after": (after or {}).get(c), "order": "listed",
                                            "rebase_to": "main", "source": "t", "ts": "x"} for c in cards])

    def queued(self):
        return [e["card"] for e in inbox.load_queue(str(self.inbox))]

    def sync(self):
        return bo.sync_tick(str(self.tasks), str(self.jobs), str(self.inbox), self.factory,
                            runner=self.boards, report=self.reports.append, targets=TARGETS)

    def held(self, card):
        return (self.tasks / f"{card}.hold").exists()


@pytest.fixture
def e(tmp_path):
    return Env(tmp_path)


# --- reorder and cross-board order ------------------------------------------------------

def test_board_priority_orders_across_boards_ties_keep_queue_order(e):
    for c in ("factory-a", "factory-b", "factory-c"):
        e.card(c)
    e.card("factory-p", repo="jaingxyz/plumerize")
    e.queue("factory-a", "factory-b", "factory-p", "factory-c")
    e.boards.add("software-factory", "factory-a")
    e.boards.add("software-factory", "factory-b")
    e.boards.add("software-factory", "factory-c", priority=2)
    e.boards.add("software-factory", "factory-p")              # factory copy
    e.boards.add("plumerize", "factory-p", priority=5)          # home: raised on its own board
    res = e.sync()
    assert res["board_up"] and res["priorities"]["factory-p"] == 5
    rows = bo.run_order(inbox.load_queue(str(e.inbox)), res["priorities"], {}, (), {},
                        str(e.tasks), done=lambda c: False)
    assert [r["card"] for r in rows] == ["factory-p", "factory-c", "factory-a", "factory-b"]
    # queue.json carries the board priority (board -> queue sync)
    assert {x["card"]: x["priority"] for x in inbox.load_queue(str(e.inbox))}["factory-p"] == 5
    tasks = {c: {"status": "ready", "priority": 0} for c in ("factory-a", "factory-b", "factory-p", "factory-c")}
    assert cl.ready_order(["factory-a", "factory-b", "factory-p", "factory-c"], tasks,
                          priorities=res["priorities"])[0] == "factory-p"


def test_reorder_by_drag_updates_queue_priority_next_tick(e):
    e.card("factory-a")
    e.card("factory-b")
    e.queue("factory-a", "factory-b")
    e.boards.add("software-factory", "factory-a")
    tb = e.boards.add("software-factory", "factory-b")
    e.sync()
    e.boards.task("software-factory", tb)["priority"] = 3
    res = e.sync()
    assert res["priorities"]["factory-b"] == 3
    assert {x["card"]: x.get("priority") for x in inbox.load_queue(str(e.inbox))}["factory-b"] == 3


# --- hold / release from the board --------------------------------------------------------

@pytest.mark.parametrize("column", ["blocked", "scheduled", "todo"])
def test_board_hold_then_release(e, column):
    e.card("factory-a")
    e.queue("factory-a")
    ta = e.boards.add("software-factory", "factory-a")
    e.sync()                                                    # first sight: baseline only
    assert not e.held("factory-a")
    e.boards.task("software-factory", ta)["status"] = column     # human move
    assert e.sync()["held"] == ["factory-a"]
    assert e.held("factory-a") and bo.BOARD_HOLD_TEXT in (e.tasks / "factory-a.hold").read_text()
    e.sync()                                                    # steady: nothing more
    e.boards.task("software-factory", ta)["status"] = "ready"    # drag back to Ready
    res = e.sync()
    assert res["released"] == ["factory-a"] and not e.held("factory-a")
    assert list((e.tasks / "hold-backup").iterdir())            # marker moved aside, never deleted
    assert e.queued() == ["factory-a"]


def test_board_release_puts_an_unqueued_card_in_the_queue(e):
    e.card("factory-a")
    ta = e.boards.add("software-factory", "factory-a", status="blocked")
    e.sync()
    e.boards.task("software-factory", ta)["status"] = "ready"
    e.sync()
    assert e.queued() == ["factory-a"]


def test_factory_failure_block_is_not_a_human_hold(e):
    e.card("factory-a")
    ta = e.boards.add("software-factory", "factory-a")
    e.sync()
    lane = cl.LaneState(str(e.jobs))
    board = KanbanBoard(runner=e.boards)
    assert cl.factory_block(board, lane, "factory-a", ta, "r1 failed")
    e.sync()
    assert not e.held("factory-a")


def test_hold_on_target_board_holds_the_card(e):
    e.card("factory-p", repo="jaingxyz/plumerize")
    e.boards.add("software-factory", "factory-p")
    tp = e.boards.add("plumerize", "factory-p")
    e.sync()
    e.boards.task("plumerize", tp)["status"] = "blocked"
    e.sync()
    assert e.held("factory-p")


# --- inbox -> board ------------------------------------------------------------------------

def test_inbox_hold_and_release_show_on_the_board_next_tick(e):
    e.card("factory-a")
    e.queue("factory-a")
    ta = e.boards.add("software-factory", "factory-a")
    e.sync()
    inbox.place_hold("factory-a", str(e.tasks), "inbox-file")
    assert e.sync()["board_held"] == ["factory-a"]
    assert e.boards.task("software-factory", ta)["status"] == "blocked"
    e.sync()
    assert e.boards.task("software-factory", ta)["status"] == "blocked" and e.held("factory-a")
    inbox.release_hold("factory-a", str(e.tasks))
    assert e.sync()["board_released"] == ["factory-a"]
    assert e.boards.task("software-factory", ta)["status"] == "ready"


def test_inbox_release_of_a_board_hold_moves_it_to_ready(e):
    e.card("factory-a")
    ta = e.boards.add("software-factory", "factory-a")
    e.sync()
    e.boards.task("software-factory", ta)["status"] = "todo"
    e.sync()
    inbox.release_hold("factory-a", str(e.tasks))
    e.sync()
    assert e.boards.task("software-factory", ta)["status"] == "ready" and not e.held("factory-a")


def test_conflict_board_move_wins_and_is_logged(e):
    e.card("factory-a")
    ta = e.boards.add("software-factory", "factory-a", status="review")
    inbox.place_hold("factory-a", str(e.tasks), "inbox-file")     # held by inbox while in review
    e.sync()
    # same tick: inbox releases it, and a human drags the card to Blocked
    inbox.release_hold("factory-a", str(e.tasks))
    e.boards.task("software-factory", ta)["status"] = "blocked"
    res = e.sync()
    assert res["conflicts"] == ["factory-a"]
    assert e.held("factory-a") and e.boards.task("software-factory", ta)["status"] == "blocked"
    assert "conflict on factory-a: board hold wins" in (e.inbox / "state" / "inbox.log").read_text()


# --- position display -----------------------------------------------------------------------

def test_positions_and_reasons_on_every_board(e):
    for c in ("factory-a", "factory-b", "factory-c", "factory-d", "factory-r"):
        e.card(c)
    e.queue("factory-a", "factory-b", "factory-c", "factory-d", after={"factory-b": "factory-a"})
    ta = e.boards.add("software-factory", "factory-a", title="Do A (factory-a)")
    tb = e.boards.add("software-factory", "factory-b")
    tc = e.boards.add("software-factory", "factory-c")
    td = e.boards.add("software-factory", "factory-d")
    tr = e.boards.add("software-factory", "factory-r", status="review")
    tpb = e.boards.add("plumerize", "factory-b")
    (e.tasks / "factory-c.hold").write_text("intake plan gate: needs-locks: 2 open question(s)\n")
    (e.tasks / "factory-d.hold").write_text("intake plan gate: not approved\n")
    res = e.sync()
    states = {"factory-r": ("building", "", 2, "claude")}
    titles = {"factory-a": "Do A (factory-a)"}
    rows = bo.run_order(inbox.load_queue(str(e.inbox)), res["priorities"], states,
                        ("building",), titles, str(e.tasks), done=lambda c: False)
    edits = bo.publish_order(rows, res["boards"], str(e.inbox), e.factory)
    body = lambda s, t: e.boards.task(s, t)["body"]
    assert body("software-factory", ta).split("\n")[:2] == ["Status: queued", "Line: #1 of 4 in the run line"]
    assert "Line: #2 of 4 in the run line — waiting on Do A (factory-a)" in body("software-factory", tb)
    assert "Line: #2 of 4" in body("plumerize", tpb)                       # every board
    assert "— needs-locks" in body("software-factory", tc)
    assert "— plan check" in body("software-factory", td)
    assert "Line: running now — Claude round 2" in body("software-factory", tr)
    assert edits == 6
    # unchanged next time: no churn
    assert bo.publish_order(rows, res["boards"], str(e.inbox), e.factory) == 0
    saved = bo.read_order(str(e.inbox))
    assert saved["board_up"] and [r["card"] for r in saved["rows"]][0] == "factory-r"


def test_line_is_replaced_and_removed():
    body = "Status: queued\nPR: x\n\nsummary\n\nCard: factory-a"
    one = bo.with_line(body, "#1 of 2 in the run line")
    assert one.split("\n")[2] == "Line: #1 of 2 in the run line"
    assert bo.with_line(one, "#2 of 2 in the run line").count("Line: ") == 1
    assert bo.with_line(one, None) == body


def test_status_cli_prints_the_run_line(e, capsys):
    from factory.inbox.__main__ import main
    bo.publish_order([{"card": "factory-a", "position": 1, "total": 1, "text": "#1 of 1 in the run line"}],
                     None, str(e.inbox), e.factory)
    assert main(["--tasks-dir", str(e.tasks), "--inbox-dir", str(e.inbox), "status"]) == 0
    out = capsys.readouterr().out
    assert "run line (from queue.json (board unreachable)" in out and "factory-a: #1 of 1 in the run line" in out


def test_factory_status_prints_the_same_run_line(e, capsys):
    bo.publish_order([{"card": "factory-a", "position": 0, "text": "running now — Claude round 2"},
                      {"card": "factory-b", "position": 1, "total": 1, "text": "#1 of 1 in the run line"}],
                     None, str(e.inbox), e.factory)
    assert bo.main(["--tasks-dir", str(e.tasks), "--inbox-dir", str(e.inbox), "status"]) == 0
    out = capsys.readouterr().out
    assert "factory-a: running now — Claude round 2" in out and "factory-b: #1 of 1 in the run line" in out
    script = (Path(__file__).resolve().parent.parent / "scripts" / "factory-status.sh").read_text()
    assert "-m factory.kanban.board_order status" in script


def test_factory_status_before_first_publish(tmp_path, capsys):
    assert bo.main(["--inbox-dir", str(tmp_path / "inbox"), "status"]) == 0
    assert "run line: (not published yet)" in capsys.readouterr().out


def test_eligible_cards_not_in_queue_follow_the_queued_ones(e):
    e.queue("factory-a", "factory-b")
    rows = bo.run_order(inbox.load_queue(str(e.inbox)), {}, {}, (), {}, str(e.tasks),
                        done=lambda c: False, eligible=["factory-x", "factory-a", "factory-b"])
    assert [(r["card"], r["text"]) for r in rows] == [
        ("factory-a", "#1 of 3 in the run line"), ("factory-b", "#2 of 3 in the run line"),
        ("factory-x", "#3 of 3 in the run line")]


@pytest.mark.parametrize("state,label", [("in-review", "in review"),
                                         ("approved", "approved, waiting to merge"),
                                         ("changes-requested", "review asked for changes — next round queued")])
def test_review_states_are_not_shown_as_running(e, state, label):
    rows = bo.run_order([], {}, {"factory-r": (state, "", 2, "claude")}, (state,), {}, str(e.tasks),
                        done=lambda c: False)
    assert rows == [{"card": "factory-r", "position": 0, "text": label}]


# --- hand-made cards ------------------------------------------------------------------------

def test_hand_made_card_is_imported_held_then_released(e):
    e.boards.add("plumerize", "x", title="Old note", body="already here")    # pre-existing: never imported
    e.sync()
    tid = e.boards.add("plumerize", "x", status="triage", title="Add a dark mode toggle",
                       body="Users want dark mode on the settings page.")
    res = e.sync()
    assert res["imported"] == ["factory-add-a-dark-mode-toggle"]
    md = (e.tasks / "factory-add-a-dark-mode-toggle.md").read_text()
    for want in ("Repo: jaingxyz/plumerize.", "Base: main", "Round cap: 3", "Engine: hermes (fallback: claude)",
                 "Never force-push", "Users want dark mode on the settings page."):
        assert want in md
    assert e.held("factory-add-a-dark-mode-toggle")
    assert "Card: factory-add-a-dark-mode-toggle" in e.boards.task("plumerize", tid)["body"]
    assert not (e.tasks / "factory-old-note.md").exists()
    assert e.sync()["imported"] == []                                      # idempotent
    e.boards.task("plumerize", tid)["status"] = "ready"                    # Ready means released
    e.sync()
    assert not e.held("factory-add-a-dark-mode-toggle")
    assert e.queued() == ["factory-add-a-dark-mode-toggle"]


def test_hand_made_card_without_description_stays_in_triage_reported_once(e):
    e.sync()
    tid = e.boards.add("software-factory", "x", status="triage", title="Something vague", body="")
    e.sync()
    e.sync()
    assert not list(e.tasks.glob("*.md"))
    assert len(e.reports) == 1 and "no description" in e.reports[0]
    assert e.boards.task("software-factory", tid)["status"] == "triage"


def test_hand_made_card_id_never_collides_and_is_safe(e):
    e.sync()
    e.card("factory-fix-it")
    e.boards.add("software-factory", "x", status="todo", title="Fix it!", body="Fix it please.")
    e.boards.add("software-factory", "x", status="todo", title="../../etc", body="sneaky")
    res = e.sync()
    assert res["imported"][0].startswith("factory-fix-it-") and len(res["imported"]) == 2
    assert all(bo._CARD_ID.fullmatch(c) for c in res["imported"])
    assert all(Path(p).parent == e.tasks for p in e.tasks.glob("*.md"))


# --- board down -----------------------------------------------------------------------------

def test_board_down_falls_back_and_logs_once_an_hour(e):
    e.card("factory-a")
    e.queue("factory-a")
    e.boards.down = True
    res = e.sync()
    assert res == {"board_up": False, "boards": None, "priorities": {}}
    e.sync()
    log = (e.inbox / "state" / "inbox.log").read_text()
    assert log.count("board unreachable") == 1
    assert bo.note_board_down(str(e.jobs), str(e.inbox), now=os.path.getmtime(e.jobs / bo.DOWN_STATE) + 3700)
    assert bo.publish_order([], None, str(e.inbox), e.factory) == 0
    assert not bo.read_order(str(e.inbox))["board_up"]


def test_one_unreadable_board_counts_as_down(e):
    e.boards.b["plumerize"].fail_verbs.add("list")
    assert e.sync()["board_up"] is False


def test_tick_with_board_down_still_starts_from_queue(tmp_path, monkeypatch):
    from factory.kanban import orchestrator
    tasks, jobs, scripts, learn = (tmp_path / d for d in ("tasks", "jobs", "scripts", "learn"))
    for d in (tasks, jobs, scripts, learn):
        d.mkdir()
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_orchestrator: on\nkanban_claim_lane: on\n")
    (tasks / "factory-05-a.md").write_text("# factory-05-a\nOrder: 5\n")
    started = []
    monkeypatch.setattr(orchestrator, "start_round", lambda **kw: started.append(kw["card"]) or True)

    def runner(cmd):
        if cmd[:2] == ["hermes", "kanban"]:
            return _p(1)
        if cmd[:3] == ["hermes", "cron", "list"]:
            return _p(0, "")
        return _p(1, "")
    res = orchestrator.tick(tasks_dir=str(tasks), jobs_dir=str(jobs), scripts_dir=str(scripts),
                            flags_path=str(flags), state_dir=str(learn), board=KanbanBoard(runner=runner),
                            runner=runner, merged_cards_override=set(),
                            launch_fn=lambda *a: pytest.fail("no claim while the board is down"))
    assert started == ["factory-05-a"], res
    assert not bo.read_order(str(tmp_path / "inbox"))["board_up"]
