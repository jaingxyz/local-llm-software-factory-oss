"""factory-72: held / unmet deps of inbox-queued cards are reported, never a silent batch-finished."""
import json
import os
from pathlib import Path

from factory.inbox.processor import load_queue, process_inbox, save_queue
from factory.kanban import held_dep_eligibility as hde
from factory.kanban.orchestrator import tick


def _env(tmp_path: Path):
    d = {k: str(tmp_path / k) for k in ("tasks", "jobs", "scripts", "learn", "inbox")}
    for p in d.values():
        os.makedirs(p, exist_ok=True)
    d["flags"] = str(tmp_path / "flags.yaml")
    with open(d["flags"], "w") as f:
        f.write("kanban_orchestrator: true\nauto_stall_recovery: false\n")
    return d


def _card(tasks, name, header=""):
    with open(os.path.join(tasks, f"{name}.md"), "w") as f:
        f.write(f"# {name}\n{header}\n")


def _touch(path, text="x\n"):
    with open(path, "w") as f:
        f.write(text)


def _fake_runner(cmd):
    if "boards" in cmd and "list" in cmd:
        return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
    if "list" in cmd:
        return type("P", (), {"stdout": "[]", "returncode": 0})()
    if "cron" in cmd:
        return type("P", (), {"stdout": "", "returncode": 0})()
    if "pgrep" in cmd:
        return type("P", (), {"stdout": "", "returncode": 1})()
    return type("P", (), {"stdout": "ok", "returncode": 0})()


def _tick(d, reports, merged):
    return tick(
        tasks_dir=d["tasks"], jobs_dir=d["jobs"], scripts_dir=d["scripts"], flags_path=d["flags"],
        state_dir=d["learn"], inbox_dir=d["inbox"], runner=_fake_runner,
        report_runner=lambda cmd: reports.append(cmd), merged_cards_override=merged,
    )


def _queue(inbox, *cards):
    save_queue(inbox, [{"card": c, "after": None, "order": "listed", "rebase_to": "main",
                        "source": "t", "ts": "now"} for c in cards])


def _setup_55a(d):
    """RCA shape: queue head 55a depends on held 53b; 69 is merged."""
    _card(d["tasks"], "factory-69-done")
    _card(d["tasks"], "factory-53b-notify")
    _touch(os.path.join(d["tasks"], "factory-53b-notify.hold"), "held by focus decision\n")
    _card(d["tasks"], "factory-55a-next", "Depends on: factory-53b-notify")
    _queue(d["inbox"], "factory-55a-next")


# --- tick ---------------------------------------------------------------------------------------

def test_tick_reports_held_dep_instead_of_batch_finished(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    reports = []

    res = _tick(d, reports, {"factory-69-done"})

    assert res["status"] == "idle"
    assert res["queue_blocked"] == [{"card": "factory-55a-next",
                                     "reason": "held dependency factory-53b-notify (.hold marker)"}]
    events = [c[2] for c in reports]
    assert "batch-finished" not in events
    assert not os.path.exists(os.path.join(d["jobs"], "kanban-batch-finished.flag"))
    blocked = [c for c in reports if c[2] == "needs-action"]
    assert len(blocked) == 1
    assert blocked[0][1] == "factory"
    assert blocked[0][3].startswith("queue blocked (no eligible card): queue head factory-55a-next: held dependency factory-53b-notify")
    # the held dep itself is not unheld or started
    assert os.path.exists(os.path.join(d["tasks"], "factory-53b-notify.hold"))


def test_tick_blocked_report_is_deduped_and_rearms_on_change(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    reports = []
    _tick(d, reports, {"factory-69-done"})
    _tick(d, reports, {"factory-69-done"})
    assert len([c for c in reports if c[2] == "needs-action"]) == 1

    # reason changes (dep hold released but dep still unmerged) -> one new report
    os.remove(os.path.join(d["tasks"], "factory-53b-notify.hold"))
    _touch(os.path.join(d["tasks"], "factory-53b-notify.failed"), "stuck\n")
    _tick(d, reports, {"factory-69-done"})
    blocked = [c[3] for c in reports if c[2] == "needs-action"]
    assert len(blocked) == 2
    assert "unmet dependency factory-53b-notify" in blocked[1]


def test_tick_unmet_unmerged_dep_reported(tmp_path):
    """46e shape: the dep is a real, unmerged card (not held)."""
    d = _env(tmp_path)
    _card(d["tasks"], "factory-69-done")
    _card(d["tasks"], "factory-46c-x")
    _touch(os.path.join(d["tasks"], "factory-46c-x.failed"), "stuck\n")
    _card(d["tasks"], "factory-46e-y", "Depends on: factory-46c-x")
    _queue(d["inbox"], "factory-46e-y")
    reports = []

    res = _tick(d, reports, {"factory-69-done"})

    reason = res["queue_blocked"][0]["reason"]
    assert reason.startswith("unmet dependency factory-46c-x (blocked")
    assert "batch-finished" not in [c[2] for c in reports]


def test_tick_card_markers_reported(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-69-done")
    for name in ("factory-80-held", "factory-81-failed", "factory-82-started", "factory-83-wrapper"):
        _card(d["tasks"], name)
    _touch(os.path.join(d["tasks"], "factory-80-held.hold"))
    _touch(os.path.join(d["tasks"], "factory-81-failed.failed"))
    _touch(os.path.join(d["jobs"], "factory-82-started.started"))
    _touch(os.path.join(d["scripts"], "fj-factory-83-wrapper-strands-r1.sh"))
    _queue(d["inbox"], "factory-80-held", "factory-81-failed", "factory-82-started", "factory-83-wrapper")
    reports = []

    res = _tick(d, reports, {"factory-69-done"})

    got = {b["card"]: b["reason"] for b in res["queue_blocked"]}
    assert got["factory-80-held"] == "held (.hold marker)"
    assert got["factory-81-failed"] == "blocked (.failed marker)"
    assert got["factory-82-started"].startswith("start marker jobs/factory-82-started.started")
    assert got["factory-83-wrapper"].startswith("stale fj- wrapper fj-factory-83-wrapper-strands-r1.sh")
    assert "+" not in res["reason"]  # exactly four listed


def test_tick_removes_stale_batch_finished_flag_when_queue_blocked(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    _touch(os.path.join(d["jobs"], "kanban-batch-finished.flag"), "batch finished earlier\n")
    reports = []

    _tick(d, reports, {"factory-69-done"})

    assert not os.path.exists(os.path.join(d["jobs"], "kanban-batch-finished.flag"))


def test_tick_empty_queue_still_batch_finishes(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-69-done")
    _card(d["tasks"], "factory-70-blocked")
    _touch(os.path.join(d["tasks"], "factory-70-blocked.failed"))
    reports = []

    res = _tick(d, reports, {"factory-69-done"})

    assert "queue_blocked" not in res
    assert "batch-finished" in [c[2] for c in reports]
    assert not os.path.exists(os.path.join(d["jobs"], hde.BLOCKED_FILE))


def test_tick_queue_of_merged_cards_batch_finishes(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-69-done")
    _queue(d["inbox"], "factory-69-done")
    reports = []

    res = _tick(d, reports, {"factory-69-done"})

    assert "queue_blocked" not in res
    assert "batch-finished" in [c[2] for c in reports]


def test_tick_clears_blocked_marker_once_card_is_eligible(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    reports = []
    _tick(d, reports, {"factory-69-done"})
    assert os.path.exists(os.path.join(d["jobs"], hde.BLOCKED_FILE))

    _tick(d, reports, {"factory-69-done", "factory-53b-notify"})  # dep merged -> 55a eligible

    assert not os.path.exists(os.path.join(d["jobs"], hde.BLOCKED_FILE))


# --- helpers ------------------------------------------------------------------------------------

def test_queue_blockers_board_parked_card(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-90-x")
    q = [{"card": "factory-90-x"}]
    assert hde.queue_blockers(q, d["tasks"], d["jobs"], d["scripts"], set()) == [
        ("factory-90-x", "eligible to start but not started")]
    got = hde.queue_blockers(q, d["tasks"], d["jobs"], d["scripts"], set(),
                             board_status={"factory-90-x": "todo"})
    assert got == [("factory-90-x", "board status todo (move the card to Ready to start)")]
    got = hde.queue_blockers(q, d["tasks"], d["jobs"], d["scripts"], set(),
                             board_status={}, require_ready=True)
    assert got[0][1].startswith("board status missing")


def test_build_blocked_summary_caps_listing():
    blockers = [(f"factory-{i}", "r") for i in range(6)]
    s = hde.build_blocked_summary(blockers)
    assert s.startswith("queue blocked (no eligible card): queue head factory-0: r")
    assert "factory-3: r" in s and "factory-4" not in s and s.endswith("+2 more queued")


def test_hold_dependents_depends_and_after_and_waiting(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-47a-s9-adapter-interface")
    _card(d["tasks"], "factory-47b-s9-trial", "Depends on: factory-47a-s9-adapter-interface")
    _card(d["tasks"], "factory-47c", "Depends on: factory-47a")  # prefix token
    _card(d["tasks"], "factory-48")
    _card(d["tasks"], "factory-49")
    _card(d["tasks"], "factory-50")
    queue = [{"card": "factory-47b-s9-trial"}, {"card": "factory-47c"},
             {"card": "factory-48", "after": "factory-47a-s9-adapter-interface"}, {"card": "factory-49"}]
    waiting = {"factory-50": {"after": "factory-47a-s9-adapter-interface", "after_state": "held"}}

    got = hde.hold_dependents(["factory-47a-s9-adapter-interface", "factory-49"], queue, waiting, d["tasks"])

    assert got == {"factory-47a-s9-adapter-interface":
                   ["factory-47b-s9-trial", "factory-47c", "factory-48", "factory-50"]}


# --- inbox hold ack ------------------------------------------------------------------------------

def test_inbox_hold_ack_names_queued_and_waiting_dependents(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-53b-notify")
    _card(d["tasks"], "factory-55a-next", "Depends on: factory-53b-notify")
    _card(d["tasks"], "factory-55b-more")
    _card(d["tasks"], "factory-60-other")
    _queue(d["inbox"], "factory-53b-notify", "factory-55a-next", "factory-60-other")
    os.makedirs(os.path.join(d["inbox"], "state"), exist_ok=True)
    with open(os.path.join(d["inbox"], "state", "waiting.json"), "w") as f:
        json.dump({"factory-55b-more": {"after": "factory-53b-notify", "after_state": "queued"}}, f)
    _touch(os.path.join(d["inbox"], "h.yaml"), "hold: [factory-53b]\n")
    reports = []

    res = process_inbox(d["inbox"], d["tasks"], report_runner=lambda c: reports.append(c))

    assert res[0]["status"] == "processed"
    assert res[0]["held_dependents"] == {"factory-53b-notify": ["factory-55a-next", "factory-55b-more"]}
    ack = reports[0][3]
    assert ack.startswith("accepted h.yaml: hold=[factory-53b-notify]")
    assert ("held dependents (will not start until released): "
            "factory-55a-next, factory-55b-more depend on factory-53b-notify") in ack
    assert [e["card"] for e in load_queue(d["inbox"])] == ["factory-55a-next", "factory-60-other"]


def test_inbox_hold_without_dependents_ack_unchanged(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-31")
    _touch(os.path.join(d["inbox"], "h.yaml"), "hold: factory-31\n")
    reports = []

    res = process_inbox(d["inbox"], d["tasks"], report_runner=lambda c: reports.append(c))

    assert res[0]["held_dependents"] == {}
    assert "held dependents" not in reports[0][3]
