"""Intake plan gate asks everything at once and takes answers automatically.

Covers: single-pass multi-question parsing (numbered, defaults, dedupe), the locks-needed list,
one check-in per gate pass (a fake check-in script stands in for curl), the intake pass cap
applying defaults, answer_locks (backup, decisions, only the gate's own hold removed), the
re-run treating answers as locked, the queue passing a card that waits on locks, and the
inbox running while a gate pass holds the orchestrator lock. No network, no model calls.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from factory.inbox import processor as inbox_proc
from factory.kanban.orchestrator import tick
from factory.s0 import intake_locks as il
from factory.s0 import intake_plan_apply as ipa

ROOT = Path(__file__).resolve().parents[1]
CARD = "factory-950-locks"

GRILL_ALL = """VERDICT: NEEDS-LOCKS
- the plan is otherwise fine
NEEDS-LOCKS:
1. Where does the hub checkout live?
   Default: under ~/code/hub
   Reason: matches the other checkouts
2. Who merges the hub PR?
   Default: the factory merge gate
   Reason: same path as every other PR
3. Where does the hub checkout live?
   Default: duplicate
4. Should the sync run hourly? Default: yes. Reason: cheap.
"""


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_BACKUPS_DIR", str(tmp_path / "backups"))
    monkeypatch.delenv("FACTORY_CHECKIN_SCRIPT", raising=False)


def _card(tasks: Path, extra: str = "") -> Path:
    tasks.mkdir(parents=True, exist_ok=True)
    p = tasks / f"{CARD}.md"
    p.write_text(f"# {CARD} — demo\nRepo: r. Data class: O. Round cap: 3.\n"
                 f"Engine: hermes (fallback: claude).\n\n## Scope\n- do the work\n{extra}",
                 encoding="utf-8")
    return p


def _fake_checkin(tmp_path, monkeypatch, rc=0) -> Path:
    """Stand-in for the deployed check-in script (and so for curl): records its argv."""
    log = tmp_path / "checkin.log"
    s = tmp_path / "fake-checkin.sh"
    s.write_text(f'#!/bin/sh\nprintf "%s\\t%s\\n" "$1" "$2" >> "{log}"\nexit {rc}\n')
    s.chmod(0o755)
    monkeypatch.setenv("FACTORY_CHECKIN_SCRIPT", str(s))
    return log


def _posts(log: Path):
    return [l.split("\t", 1) for l in log.read_text().splitlines()] if log.exists() else []


# --- single pass -----------------------------------------------------------------------------

def test_one_pass_collects_every_question_numbered_with_defaults_and_deduped(tmp_path):
    _card(tmp_path / "tasks")
    grills = []
    out = ipa.plan_gate([CARD], tasks_dir=str(tmp_path / "tasks"), state_dir=str(tmp_path / "state"),
                        flag="on", plan_fn=lambda p: "Plan\n",
                        grill_fn=lambda p: grills.append(p) or GRILL_ALL)
    st = out[0]
    assert st["action"] == "needs-locks" and st["rounds"] == 1 and len(grills) == 1
    assert [i["question"] for i in st["lock_items"]] == [
        "Where does the hub checkout live?", "Who merges the hub PR?", "Should the sync run hourly?"]
    assert st["lock_items"][0]["default"] == "under ~/code/hub"
    assert st["lock_items"][1]["reason"] == "same path as every other PR"
    assert st["lock_items"][2] == {"question": "Should the sync run hourly?", "default": "yes.",
                                   "reason": "cheap."}
    assert st["reason"] == "needs-locks: 3 open question(s)"
    # The grill is told to list everything at once, with defaults, and to answer what it can.
    assert "list every open decision at once" in grills[0]
    assert "Default: <the answer you recommend>" in grills[0]
    assert "Do not ask what you can answer yourself" in grills[0]


def test_locks_needed_file_lists_questions_with_recommended_defaults(tmp_path):
    tasks = tmp_path / "tasks"
    _card(tasks)
    items = il.parse_lock_items(GRILL_ALL.split("NEEDS-LOCKS:\n", 1)[1])
    out = il.handle_needs_locks(CARD, items, tasks_dir=str(tasks), state_dir=str(tmp_path / "s"),
                                board="sample-app", post=lambda s, st: True)
    assert out["action"] == "hold" and out["notified"] is True
    assert out["reason"] == f"intake plan gate: needs-locks: 3 open question(s); full list in {CARD}.locks-needed.md"
    text = (tasks / f"{CARD}.locks-needed.md").read_text()
    assert "1. Where does the hub checkout live?\n   Recommended default: under ~/code/hub\n" in text
    assert "   Reason: matches the other checkouts" in text
    assert "3. Should the sync run hourly?" in text
    assert il.parse_locks_needed(text) == items


# --- notification ----------------------------------------------------------------------------

def test_one_check_in_per_pass_through_the_checkin_script(tmp_path, monkeypatch):
    log = _fake_checkin(tmp_path, monkeypatch)
    tasks = tmp_path / "tasks"
    _card(tasks)
    items = [{"question": f"Question number {n}?", "default": f"d{n}", "reason": "r"} for n in range(1, 4)]
    out = il.handle_needs_locks(CARD, items, tasks_dir=str(tasks), state_dir=str(tmp_path / "s"),
                                board="sample-app")
    posts = _posts(log)
    assert out["notified"] is True and len(posts) == 1
    status, summary = posts[0]
    assert status == "needs-locks"
    assert CARD in summary and "board sample-app" in summary
    assert "1. Question number 1? (default: d1)" in summary and "3. Question number 3?" in summary
    assert summary.endswith(f"Full list: {CARD}.locks-needed.md")


def test_summary_is_trimmed_with_a_pointer_to_the_file():
    items = [{"question": "q" * 300 + f" {n}?", "default": "x", "reason": ""} for n in range(10)]
    s = il.summary(CARD, "software-factory", items, il.STATUS_ASK)
    assert len(s) <= il.SUMMARY_LIMIT and s.endswith(f"Full list: {CARD}.locks-needed.md") and "..." in s


def test_failed_check_in_still_holds_and_is_not_retried(tmp_path, monkeypatch):
    log = _fake_checkin(tmp_path, monkeypatch, rc=7)
    tasks = tmp_path / "tasks"
    _card(tasks)
    out = il.handle_needs_locks(CARD, [{"question": "Q?", "default": "", "reason": ""}],
                                tasks_dir=str(tasks), state_dir=str(tmp_path / "s"), board="b")
    assert out["action"] == "hold" and out["notified"] is False and len(_posts(log)) == 1


# --- intake pass cap -------------------------------------------------------------------------

def test_intake_pass_cap_applies_defaults_and_proceeds(tmp_path):
    tasks, state = tmp_path / "tasks", str(tmp_path / "s")
    task = _card(tasks)
    items = [{"question": "Pick A or B?", "default": "A", "reason": "simpler"}]
    seen = []
    post = lambda s, st: seen.append(st) or True  # noqa: E731
    assert il.handle_needs_locks(CARD, items, tasks_dir=str(tasks), state_dir=state, board="b", post=post)["action"] == "hold"
    assert (tasks / f"{CARD}.locks-needed.md").is_file()
    # The second full pass is the last: it applies the defaults instead of holding again.
    out = il.handle_needs_locks(CARD, items, tasks_dir=str(tasks), state_dir=state, board="b", post=post)
    assert out["action"] == "proceed" and out["pass"] == 2
    assert seen == ["needs-locks", "needs-locks-defaulted"]
    assert not (tasks / f"{CARD}.locks-needed.md").exists()
    body = task.read_text()
    assert "## Decisions (locked)" in body and "1. Pick A or B?\n   Answer: A (default)" in body
    assert Path(out["backup"]).is_file() and str(tmp_path / "backups") in out["backup"]
    assert "## Decisions (locked)" not in Path(out["backup"]).read_text()


# --- orchestrator ----------------------------------------------------------------------------

def _runner(cmd):
    class P:
        def __init__(self, out="[]", rc=0):
            self.stdout, self.returncode = out, rc
    if "boards" in cmd and "list" in cmd:
        return P("software-factory\n")
    if "list" in cmd:
        return P("[]")
    if "pgrep" in cmd:
        return P("", 1)
    return P("ok")


def _tick_env(tmp_path):
    d = {k: tmp_path / k for k in ("tasks", "jobs", "scripts", "state")}
    for p in d.values():
        p.mkdir(parents=True, exist_ok=True)
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_orchestrator: true\ncard_intake_plan: on\n")
    return dict(tasks_dir=str(d["tasks"]), jobs_dir=str(d["jobs"]), scripts_dir=str(d["scripts"]),
                state_dir=str(d["state"]), flags_path=str(flags), runner=_runner,
                merged_cards_override={"factory-22"})


def test_gate_hold_writes_list_and_notifies_once_across_ticks(tmp_path, monkeypatch):
    log = _fake_checkin(tmp_path, monkeypatch)
    kw = _tick_env(tmp_path)
    _card(Path(kw["tasks_dir"]))
    passes = []

    def fake_plan_gate(card_ids, **k):
        passes.append(1)
        return [{"card": CARD, "flag": "on", "action": "needs-locks", "approved": False,
                 "execution_allowed": False, "gate": True, "reason": "needs-locks: 2 open question(s)",
                 "plan": "p", "challenges": "", "rounds": 1, "locks": ["A?", "B?"],
                 "lock_items": [{"question": "A?", "default": "a", "reason": ""},
                                {"question": "B?", "default": "b", "reason": ""}]}]

    monkeypatch.setattr(ipa, "plan_gate", fake_plan_gate)
    assert tick(**kw)["status"] == "held"
    second = tick(**kw)  # the held card is not gated again, so no second check-in
    assert second.get("card") != f"{CARD}.locks-needed"  # the list is never treated as a card
    assert len(passes) == 1 and len(_posts(log)) == 1
    hold = Path(kw["tasks_dir"], f"{CARD}.hold").read_text()
    assert il.is_gate_hold(hold) and "locks-needed.md" in hold and len(hold) < 120
    assert il.waiting_on_locks(CARD, kw["tasks_dir"])


# --- answer_locks ----------------------------------------------------------------------------

class Req:
    def __init__(self, tmp: Path, monkeypatch):
        self.h = tmp / "hermes"
        repo = tmp / "repo"
        (repo / "config").mkdir(parents=True)
        (repo / "config" / "factory-flags.yaml").write_text("kill_switch: off\n")
        for d in ("handoffs/requests", "handoffs/jobs", "handoffs/tasks", "cron"):
            (self.h / d).mkdir(parents=True, exist_ok=True)
        (self.h / "cron" / "jobs.json").write_text('{"jobs": []}')
        monkeypatch.setenv("FACTORY_HERMES_HOME", str(self.h))
        monkeypatch.setenv("FACTORY_REPO", str(repo))
        monkeypatch.setenv("FACTORY_AUTO_CAP_RAISE", "0")
        spec = importlib.util.spec_from_file_location("factory_requests_locks",
                                                      ROOT / "ops" / "hermes" / "factory-requests.py")
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.m.ps = lambda: []
        self.m.report = lambda *a: None
        self.m.auto_scan = lambda *a, **k: None
        self.tasks = self.h / "handoffs" / "tasks"
        self.rq = self.h / "handoffs" / "requests"

    def file(self, **r):
        (self.rq / f"{r['id']}.yaml").write_text(yaml.safe_dump(r))

    def result(self, rid, where):
        return (self.rq / where / f"{rid}.yaml.result").read_text()


def _held_with_list(env: Req, hold_text: str):
    task = _card(env.tasks)
    items = [{"question": "Where does it live?", "default": "~/code/hub", "reason": "r1"},
             {"question": "Who merges?", "default": "the merge gate", "reason": "r2"}]
    (env.tasks / f"{CARD}.locks-needed.md").write_text(il.render_locks_needed(CARD, items, 1))
    (env.tasks / f"{CARD}.hold").write_text(hold_text)
    return task


def test_answer_locks_appends_decisions_with_backup_and_clears_the_gate_hold(tmp_path, monkeypatch):
    env = Req(tmp_path, monkeypatch)
    task = _held_with_list(env, il.hold_reason(CARD, 2) + "\n")
    before = task.read_text()
    env.file(id="a1", action="answer_locks", card=CARD, **{"from": "phone"}, approved_by="owner",
             answers="1. Under /srv/hub\n   on the shared disk\n", note="thanks")
    env.m.main()
    msg = env.result("a1", "processed")
    assert "1 answer(s), 1 default(s) locked" in msg and "intake gate hold removed" in msg
    body = task.read_text()
    assert body.startswith(before.rstrip("\n"))
    assert "## Decisions (locked)" in body
    assert "1. Where does it live?\n   Answer: Under /srv/hub on the shared disk\n" in body
    assert "2. Who merges?\n   Answer: the merge gate (default)" in body
    assert "Note: thanks" in body
    assert not (env.tasks / f"{CARD}.hold").exists()
    assert list((env.tasks / "hold-backup").glob(f"{CARD}.hold.*"))
    baks = list((tmp_path / "backups").glob(f"{CARD}.md.bak-before-answer-locks-*"))
    assert len(baks) == 1 and baks[0].read_text() == before
    # The answered list is retired out of tasks/, so a repeated request is refused.
    assert not (env.tasks / f"{CARD}.locks-needed.md").exists()
    assert list((env.tasks / "hold-backup").glob(f"{CARD}.locks-answered.md.*"))
    env.file(id="a1b", action="answer_locks", card=CARD, answers="1. again\n")
    env.m.main()
    assert "no open locks list" in env.result("a1b", "rejected")
    assert task.read_text() == body


@pytest.mark.parametrize("hold_text", [
    "held by inbox decision 20261212.yaml\n",
    il.hold_reason(CARD, 2) + "\nheld by a human too\n",
])
def test_answer_locks_never_removes_another_hold(tmp_path, monkeypatch, hold_text):
    env = Req(tmp_path, monkeypatch)
    task = _held_with_list(env, hold_text)
    env.file(id="a2", action="answer_locks", card=CARD, answers="2. me\n")
    env.m.main()
    assert ".hold kept (not written by the intake gate)" in env.result("a2", "processed")
    assert (env.tasks / f"{CARD}.hold").read_text() == hold_text
    assert "2. Who merges?\n   Answer: me\n" in task.read_text()


@pytest.mark.parametrize("req,why", [
    ({"answers": "3. out of range\n"}, "out of range"),
    ({"answers": "1. a\n1. b\n"}, "given twice"),
    ({"answers": "free text\n"}, "numbered"),
    ({"answers": ""}, "non-empty"),
    ({"answers": "1. a", "extra": 1}, "unknown keys"),
    ({"answers": "1. a", "card": "factory-nope"}, "unknown card"),
])
def test_answer_locks_rejects_bad_requests(tmp_path, monkeypatch, req, why):
    env = Req(tmp_path, monkeypatch)
    task = _held_with_list(env, il.hold_reason(CARD, 2) + "\n")
    before = task.read_text()
    env.file(**{"id": "bad", "action": "answer_locks", "card": CARD, **req})
    env.m.main()
    assert why in env.result("bad", "rejected")
    assert task.read_text() == before and (env.tasks / f"{CARD}.hold").exists()


def test_answer_locks_without_an_open_list_is_rejected(tmp_path, monkeypatch):
    env = Req(tmp_path, monkeypatch)
    _card(env.tasks)
    env.file(id="nol", action="answer_locks", card=CARD, answers="1. a\n")
    env.m.main()
    assert "no open locks list" in env.result("nol", "rejected")


# --- re-run treats answers as locked ---------------------------------------------------------

def test_rerun_treats_answered_questions_as_locked(tmp_path):
    tasks = tmp_path / "tasks"
    _card(tasks)
    items = il.parse_lock_items(GRILL_ALL.split("NEEDS-LOCKS:\n", 1)[1])
    (tasks / f"{CARD}.locks-needed.md").write_text(il.render_locks_needed(CARD, items, 1))
    il.apply_answers(CARD, str(tasks), "1. /srv/hub\n")
    grills = []

    def grill(prompt):
        grills.append(prompt)
        if len(grills) == 1:  # re-asks the answered ones plus one genuinely new question
            return GRILL_ALL + "5. Which disk quota applies to /srv/hub?\n   Default: 10 GB\n"
        return GRILL_ALL

    out = ipa.plan_gate([CARD], tasks_dir=str(tasks), state_dir=str(tmp_path / "state"), flag="on",
                        plan_fn=lambda p: "Plan\n", grill_fn=grill)
    st = out[0]
    assert st["action"] == "needs-locks"
    assert st["locks"] == ["Which disk quota applies to /srv/hub?"]
    locked = grills[0].split("LOCKED DECISIONS (authoritative; do not re-open):", 1)[1]
    assert "Answer: /srv/hub" in locked and "Answer: yes. (default)" in locked


def test_rerun_with_only_answered_questions_approves(tmp_path):
    tasks = tmp_path / "tasks"
    _card(tasks)
    items = il.parse_lock_items(GRILL_ALL.split("NEEDS-LOCKS:\n", 1)[1])
    (tasks / f"{CARD}.locks-needed.md").write_text(il.render_locks_needed(CARD, items, 1))
    il.apply_answers(CARD, str(tasks), "2. me\n")
    out = ipa.plan_gate([CARD], tasks_dir=str(tasks), state_dir=str(tmp_path / "state"), flag="on",
                        plan_fn=lambda p: "Plan\n", grill_fn=lambda p: GRILL_ALL)
    assert out[0]["approved"] is True and out[0]["execution_allowed"] is True


# --- stall guard -----------------------------------------------------------------------------

def _queue(inbox: Path, entries):
    inbox_proc.save_queue(str(inbox), entries)


def _guard(tasks):
    from factory.kanban import held_dep_eligibility
    return lambda c, a: (il.waiting_on_locks(a, str(tasks))
                         and not held_dep_eligibility._depends_on(c, a, str(tasks)))


def test_queue_starts_the_next_independent_card_while_one_waits_on_locks(tmp_path):
    tasks, inbox = tmp_path / "tasks", tmp_path / "inbox"
    _card(tasks)
    (tasks / "factory-951-next.md").write_text("# factory-951-next — x\nRound cap: 3.\n")
    (tasks / f"{CARD}.locks-needed.md").write_text("1. Q?\n")
    (tasks / f"{CARD}.hold").write_text(il.hold_reason(CARD, 1) + "\n")
    _queue(inbox, [{"card": CARD, "order": "sequential"},
                   {"card": "factory-951-next", "order": "sequential", "after": CARD}])
    states = {CARD: "held", "factory-951-next": "queued"}
    quiet = lambda cmd: None  # noqa: E731
    # Without the guard the successor waits; with it, it may start.
    assert inbox_proc.order_eligible(["factory-951-next"], states, set(), str(inbox),
                                     report_runner=quiet) == []
    assert inbox_proc.order_eligible(["factory-951-next"], states, set(), str(inbox), report_runner=quiet,
                                     pass_through=_guard(tasks)) == ["factory-951-next"]


@pytest.mark.parametrize("why", ["depends", "human-hold"])
def test_queue_still_waits_for_a_dependent_card_or_a_human_hold(tmp_path, why):
    tasks, inbox = tmp_path / "tasks", tmp_path / "inbox"
    _card(tasks)
    dep = f"Depends: {CARD}.\n" if why == "depends" else ""
    (tasks / "factory-951-next.md").write_text(f"# factory-951-next — x\nRound cap: 3.\n{dep}")
    (tasks / f"{CARD}.locks-needed.md").write_text("1. Q?\n")
    (tasks / f"{CARD}.hold").write_text(
        il.hold_reason(CARD, 1) + "\n" if why == "depends" else "held by a human\n")
    _queue(inbox, [{"card": CARD, "order": "sequential"},
                   {"card": "factory-951-next", "order": "sequential", "after": CARD}])
    out = inbox_proc.order_eligible(["factory-951-next"], {CARD: "held", "factory-951-next": "queued"},
                                    set(), str(inbox), report_runner=lambda cmd: None,
                                    pass_through=_guard(tasks))
    assert out == []


def _locks_tick(tmp_path, controller, binary=None, hold="gate", depends=False):
    """A full orchestrator tick: factory-05 waits on locks, factory-07 is queued after it."""
    from tests.test_rust_next_card_authority import _run_tick, _setup_env, _write_cards
    tasks, jobs, scripts, flags, state, stub = _setup_env(tmp_path, controller=controller)
    _write_cards(tasks, 5, 7)
    if depends:
        with open(os.path.join(tasks, "factory-07.md"), "a") as f:
            f.write("Depends: factory-05.\n")
    Path(tasks, "factory-05.locks-needed.md").write_text("1. Q?\n")
    Path(tasks, "factory-05.hold").write_text(
        (il.hold_reason("factory-05", 1) if hold == "gate" else "held by a human") + "\n")
    _queue(tmp_path / "inbox", [{"card": "factory-05", "order": "sequential"},
                                {"card": "factory-07", "order": "sequential", "after": "factory-05"}])
    return _run_tick(tmp_path, tasks, jobs, scripts, flags, state, binary or stub)


@pytest.mark.parametrize("hold,depends,started", [
    ("gate", False, True), ("gate", True, False), ("human", False, False)])
def test_tick_starts_the_next_independent_card_python_controller(tmp_path, hold, depends, started):
    res = _locks_tick(tmp_path, "python", hold=hold, depends=depends)
    assert (res.get("status") == "started" and res.get("card") == "factory-07") is started, res


@pytest.mark.skipif(__import__("shutil").which("cargo") is None, reason="cargo not available")
@pytest.mark.parametrize("hold,depends,started", [
    ("gate", False, True), ("gate", True, False), ("human", False, False)])
def test_tick_starts_the_next_independent_card_rust_controller(tmp_path, hold, depends, started):
    """The live controller (controller: rust) applies the same stall guard in its ready set."""
    from factory.kanban.controller_parity import target_dir
    manifest = ROOT / "controller" / "Cargo.toml"
    target = target_dir(str(ROOT))
    proc = subprocess.run(["cargo", "build", "--release", "--quiet", "--manifest-path", str(manifest)],
                          env=dict(os.environ, CARGO_TARGET_DIR=target),
                          capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, proc.stderr
    binary = os.path.join(target, "release", "factory-cell-controller")
    res = _locks_tick(tmp_path, "rust", binary=binary, hold=hold, depends=depends)
    assert (res.get("status") == "started" and res.get("card") == "factory-07") is started, res


# --- inbox never waits on a gate pass --------------------------------------------------------

def test_inbox_is_processed_while_a_gate_pass_holds_the_orchestrator_lock(tmp_path):
    tmpdir = tmp_path / "tmp"
    (tmpdir / "factory-kanban-orchestrator.lock.d").mkdir(parents=True)
    calls = tmp_path / "calls.log"
    py = tmp_path / "fake-python"
    py.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\n')
    py.chmod(0o755)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": str(tmpdir), "PY": str(py),
           "HOME": str(tmp_path)}
    cp = subprocess.run(["bash", str(ROOT / "scripts" / "factory-kanban-orchestrator.sh")],
                        env=env, capture_output=True, text=True, timeout=30)
    assert cp.returncode == 0
    lines = calls.read_text().splitlines()
    assert lines == ["-m factory.inbox process"]  # no orchestrator tick, lock left alone
    assert (tmpdir / "factory-kanban-orchestrator.lock.d").is_dir()
