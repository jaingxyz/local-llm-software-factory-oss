"""factory-76: dependency auditor (factory/queue/dep_audit.py) and its tick wiring."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from factory.inbox.processor import load_queue, save_queue
from factory.inbox.schema import load_decision
from factory.kanban.cards import load_card_metadata
from factory.kanban.held_dep_eligibility import classify_dep
from factory.kanban.orchestrator import tick
from factory.queue import dep_audit as da


# --- fixtures -----------------------------------------------------------------------------------

def _env(tmp_path: Path, mode: str = "off"):
    d = {k: str(tmp_path / "handoffs" / k) for k in ("tasks", "jobs", "inbox", "reports")}
    d.update({"scripts": str(tmp_path / "scripts"), "learn": str(tmp_path / "learn"),
              "backups": str(tmp_path / "backups"),
              "lessons": str(tmp_path / "skills" / "lessons-learned.md")})
    for k in ("tasks", "jobs", "inbox", "scripts", "learn"):
        os.makedirs(d[k], exist_ok=True)
    d["handoffs"] = str(tmp_path / "handoffs")
    d["flags"] = str(tmp_path / "flags.yaml")
    with open(d["flags"], "w") as f:
        f.write(f"kanban_orchestrator: true\nauto_stall_recovery: false\ndep_auditor: {mode}\n")
    return d


def _card(tasks, name, header="", body=""):
    with open(os.path.join(tasks, f"{name}.md"), "w") as f:
        f.write(f"# {name}\n{header}\n\n## Scope\n{body}\n")


def _touch(path, text="x\n"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def _queue(inbox, *cards, after=None):
    save_queue(inbox, [{"card": c, "after": (after or {}).get(c), "order": "listed", "rebase_to": "main",
                        "source": "t", "ts": "now"} for c in cards])


class Judge:
    def __init__(self, verdict="NOT_NEEDED", reason="only a prose reference"):
        self.verdict, self.reason, self.prompts = verdict, reason, []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return f"VERDICT: {self.verdict}\nREASON: {self.reason}\n" if self.verdict else None


def _audit(d, merged, mode="on", judge=None, in_flight=(), reports=None):
    return da.run_audit(
        d["tasks"], d["jobs"], d["inbox"], set(merged), mode=mode, judge_fn=judge,
        in_flight=in_flight, report_runner=(reports.append if reports is not None else lambda c: None),
        backups_dir=d["backups"], lessons_path=d["lessons"], reports_dir=d["reports"],
    )


def _deps(d, card):
    return load_card_metadata(card, d["tasks"]).depends


def _setup_55a(d, hold_text="held by inbox decision focus.yaml at 2026-11-17 07:00:00\n"):
    """RCA shape: queue head 55a depends on held 53b."""
    _card(d["tasks"], "factory-53b-notify")
    _touch(os.path.join(d["tasks"], "factory-53b-notify.hold"), hold_text)
    _card(d["tasks"], "factory-55a-next", "Depends on: factory-53b-notify")
    _queue(d["inbox"], "factory-55a-next")


def _files(path):
    return sorted(os.listdir(path)) if os.path.isdir(path) else []


# --- 55a: held dependency ----------------------------------------------------------------------------

def test_55a_off_mode_reports_held_dep_and_changes_nothing(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    judge = Judge()

    res = _audit(d, set(), mode="off", judge=judge)

    assert [(f["card"], f["kind"], f["dep_card"]) for f in res["findings"]] == [
        ("factory-55a-next", "held", "factory-53b-notify")]
    assert res["actions"] == [] and res["applied"] == []
    assert judge.prompts == []  # no LLM pass when off
    assert _deps(d, "factory-55a-next") == ["factory-53b-notify"]
    saved = json.load(open(os.path.join(d["jobs"], da.AUDIT_FILE)))
    assert saved["findings"][0]["kind"] == "held"


def test_55a_not_needed_drops_token_with_backup_report_and_lesson(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    reports = []
    before = open(os.path.join(d["tasks"], "factory-55a-next.md")).read()

    res = _audit(d, set(), judge=Judge("NOT_NEEDED", "55a only documents code; 53b adds no contract"),
                 reports=reports)

    assert _deps(d, "factory-55a-next") == []
    with open(os.path.join(d["tasks"], "factory-55a-next.md"), encoding="utf-8") as fh:
        next_body = fh.read()
    assert "Depends on: none" in next_body
    (drop,) = [a for a in res["applied"] if a["action"] == "drop_token"]
    with open(drop["backup"], encoding="utf-8") as fh:
        backup_body = fh.read()
    assert backup_body == before
    assert drop["backup"].startswith(d["backups"])
    # one-command rollback restores the original file
    subprocess.run(drop["rollback"], shell=True, check=True)
    with open(os.path.join(d["tasks"], "factory-55a-next.md"), encoding="utf-8") as fh:
        check_body = fh.read()
    assert check_body == before
    assert res["edited"] == ["factory-55a-next"]
    report = open(res["report"]).read()
    assert "factory-53b-notify" in report and "53b adds no contract" in report and "cp " in report
    lesson = open(d["lessons"]).read()
    assert lesson.startswith("- [") and "factory-55a-next" in lesson and res["report"] in lesson
    assert [r[2] for r in reports] == ["dep-audit"]
    assert not os.path.exists(os.path.join(d["tasks"], "factory-53b-notify.hold.released"))
    assert os.path.exists(os.path.join(d["tasks"], "factory-53b-notify.hold"))  # hold untouched


def test_55a_needed_inbox_hold_is_released_through_the_inbox(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)

    res = _audit(d, set(), judge=Judge("NEEDED", "55a imports factory/notify from 53b"))

    (rel,) = [a for a in res["applied"] if a["action"] == "release"]
    assert rel["card"] == "factory-53b-notify"
    assert os.path.dirname(rel["decision"]) == d["inbox"]
    dec = load_decision(rel["decision"], d["tasks"])  # a valid inbox decision
    assert dec.release == ["factory-53b-notify"] and dec.info.get("from") == "dep-auditor"
    assert _deps(d, "factory-55a-next") == ["factory-53b-notify"]  # token kept
    assert os.path.exists(os.path.join(d["tasks"], "factory-53b-notify.hold"))  # inbox moves it, not us
    assert not [f for f in _files(d["inbox"]) if f.startswith(".")]  # no .part left behind

    again = _audit(d, set(), judge=Judge("NEEDED"))  # dedupe: same hold, no second decision
    assert not [a for a in again["applied"] if a["action"] == "release"]


@pytest.mark.parametrize("text", [
    "held: spend approval pending\n",
    "held: cloud_cell trial\n",
    "held for chotu\n",
    "held: security review\n",
])
def test_protected_hold_never_auto_released_without_approval(tmp_path, text):
    d = _env(tmp_path)
    _setup_55a(d, hold_text=text)
    reports = []

    res = _audit(d, set(), judge=Judge("NEEDED"), reports=reports)

    assert not [a for a in res["applied"] if a["action"] == "release"]
    assert not [f for f in _files(d["inbox"]) if f.endswith(".yaml")]
    blockers = [r for r in reports if r[2] == "needs-action"]
    assert len(blockers) == 1 and "approval" in blockers[0][3]
    _audit(d, set(), judge=Judge("NEEDED"), reports=reports)
    assert len([r for r in reports if r[2] == "needs-action"]) == 1  # reported once


def test_protected_hold_via_decision_note_needs_approval_then_releases(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    _touch(os.path.join(d["inbox"], "processed", "focus.yaml"),
           "hold: [factory-53b-notify]\nnote: hold until cloud_cell budget approved\n")
    assert not [a for a in _audit(d, set(), judge=Judge("NEEDED"))["applied"] if a["action"] == "release"]

    _touch(os.path.join(d["handoffs"], "approvals", "factory-53b-notify.yaml"),
           "approved_by: the maintainer\ncategories: [cloud_cell, spend]\n")
    res = _audit(d, set(), judge=Judge("NEEDED"))
    assert [a["card"] for a in res["applied"] if a["action"] == "release"] == ["factory-53b-notify"]


def test_hand_written_hold_is_not_released(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d, hold_text="")
    reports = []
    res = _audit(d, set(), judge=Judge("NEEDED"), reports=reports)
    assert not [a for a in res["applied"] if a["action"] == "release"]
    assert "release by hand" in [r for r in reports if r[2] == "needs-action"][0][3]


def test_shadow_mode_judges_and_plans_but_changes_nothing(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    judge = Judge("NOT_NEEDED")
    before = open(os.path.join(d["tasks"], "factory-55a-next.md")).read()

    res = _audit(d, set(), mode="shadow", judge=judge)

    assert len(judge.prompts) == 1 and "factory-55a-next" in judge.prompts[0]
    assert [a["action"] for a in res["actions"]] == ["drop_token"]
    assert res["applied"] == [] and res["report"] is None
    with open(os.path.join(d["tasks"], "factory-55a-next.md"), encoding="utf-8") as fh:
        check_body = fh.read()
    assert check_body == before
    assert not os.path.exists(d["lessons"]) and not os.path.exists(d["backups"])


def test_verdict_is_cached_per_card_text(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    judge = Judge("NEEDED")
    _audit(d, set(), mode="shadow", judge=judge)
    _audit(d, set(), mode="shadow", judge=judge)
    assert len(judge.prompts) == 1
    _card(d["tasks"], "factory-55a-next", "Depends on: factory-53b-notify", body="edited")
    _audit(d, set(), mode="shadow", judge=judge)
    assert len(judge.prompts) == 2


def test_unavailable_judgment_takes_no_action(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    res = _audit(d, set(), judge=Judge(verdict=None))
    assert [a["action"] for a in res["actions"]] == ["pending_judgment"]
    assert res["applied"] == [] and _deps(d, "factory-55a-next") == ["factory-53b-notify"]


# --- 67: phantom prose token card-64 ------------------------------------------------------------------

def _setup_67(d, header="Depends on: factory-64-engine-scope (merged; see the card-64 scope gate)"):
    _card(d["tasks"], "factory-64-engine-scope")
    _card(d["tasks"], "factory-67-vm", header)
    _queue(d["inbox"], "factory-67-vm")


def test_67_card_64_alias_of_merged_card_is_dropped_without_llm(tmp_path):
    d = _env(tmp_path)
    _setup_67(d)
    merged = {"factory-64-engine-scope"}
    assert _deps(d, "factory-67-vm") == ["factory-64-engine-scope", "card-64"]
    judge = Judge("NEEDED")

    res = _audit(d, merged, judge=judge)

    assert [f["kind"] for f in res["findings"]] == ["alias_merged"]
    assert judge.prompts == []
    assert _deps(d, "factory-67-vm") == ["factory-64-engine-scope"]  # only the prose token removed
    text = open(os.path.join(d["tasks"], "factory-67-vm.md")).read()
    assert "card-64" not in text and "factory-64-engine-scope (merged; see the scope gate)" in text


def test_67_phantom_without_real_card_goes_to_judge_and_blocks_when_needed(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-67-vm", "Depends on: card-99")
    _queue(d["inbox"], "factory-67-vm")
    reports = []

    res = _audit(d, set(), judge=Judge("NEEDED"), reports=reports)

    assert res["findings"][0]["kind"] == "phantom"
    assert [r for r in reports if r[2] == "needs-action"]
    assert _deps(d, "factory-67-vm") == ["card-99"]


def test_classify_unmerged_alias_is_phantom_with_hint(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-64-engine-scope")
    issue = classify_dep("card-64", d["tasks"], d["jobs"], set())
    assert issue.kind == "phantom" and "did you mean factory-64-engine-scope" in issue.detail


# --- 58 / 59: 46d already merged / not a functional need ----------------------------------------------

def _setup_58_59(d, header58="Depends on: factory-46d-s8-cloud-cell-flag",
                 header59="Depends on: factory-46d-s8-cloud-cell-flag"):
    _card(d["tasks"], "factory-46d-s8-cloud-cell-flag")
    _card(d["tasks"], "factory-58-dashboard", header58)
    _card(d["tasks"], "factory-59-token-ledger", header59)
    _queue(d["inbox"], "factory-58-dashboard", "factory-59-token-ledger")


def test_58_59_dep_merged_in_git_is_not_a_finding(tmp_path):
    d = _env(tmp_path)
    _setup_58_59(d)
    judge = Judge()
    res = _audit(d, {"factory-46d-s8-cloud-cell-flag"}, judge=judge)
    assert res["findings"] == [] and res["applied"] == [] and judge.prompts == []


def test_58_59_merged_marker_without_git_merge_dropped_when_not_needed(tmp_path):
    d = _env(tmp_path)
    _setup_58_59(d)
    _touch(os.path.join(d["jobs"], "factory-46d-s8-cloud-cell-flag.merged"))  # PR merged via another branch
    judge = Judge("NOT_NEEDED", "dashboard and ledger read no cloud_cell code or flag")

    res = _audit(d, set(), judge=judge)

    assert {(f["card"], f["kind"]) for f in res["findings"]} == {
        ("factory-58-dashboard", "merged_unrecognized"), ("factory-59-token-ledger", "merged_unrecognized")}
    assert "never recommend flipping a flag" in judge.prompts[0].lower()
    assert _deps(d, "factory-58-dashboard") == [] and _deps(d, "factory-59-token-ledger") == []
    flags_untouched = open(d["flags"]).read()
    assert "cloud_cell" not in flags_untouched


def test_58_59_orphan_dep_not_queued_not_needed_is_dropped(tmp_path):
    d = _env(tmp_path)
    _setup_58_59(d)  # 46d not merged, not queued, not running: nothing will ever build it
    res = _audit(d, set(), judge=Judge("NOT_NEEDED"))
    assert {f["kind"] for f in res["findings"]} == {"orphan"}
    assert _deps(d, "factory-58-dashboard") == []


def test_58_59_cycle_detected_and_one_edge_dropped(tmp_path):
    d = _env(tmp_path)
    _setup_58_59(d, header58="Depends on: factory-59-token-ledger",
                 header59="Depends on: factory-58-dashboard (before 58 so 58 can display it)")

    off = _audit(d, set(), mode="off")
    assert off["cycles"] == [["factory-58-dashboard", "factory-59-token-ledger"]]
    assert {f["kind"] for f in off["findings"]} == {"cycle"}

    res = _audit(d, set(), judge=Judge("NOT_NEEDED"))
    drops = [a for a in res["applied"] if a["action"] == "drop_token"]
    assert len(drops) == 1  # breaking one edge is enough
    remaining = _deps(d, "factory-58-dashboard") + _deps(d, "factory-59-token-ledger")
    assert len(remaining) == 1


# --- failed / stalled dependency -> fix_round or blocker ----------------------------------------------

def _stuck_dep(d, cap=3, rounds=1, status="failed empty round engine=strands rc=5"):
    _card(d["tasks"], "factory-70-dep", f"Round cap: {cap}")
    for n in range(1, rounds + 1):
        _touch(os.path.join(d["jobs"], f"factory-70-dep.r{n}.status"), status + "\n")
    _card(d["tasks"], "factory-71-user", "Depends on: factory-70-dep")
    _queue(d["inbox"], "factory-71-user")


def test_stalled_needed_dep_gets_fix_round_request(tmp_path):
    d = _env(tmp_path)
    _stuck_dep(d)
    res = _audit(d, set(), judge=Judge("NEEDED"))
    assert res["findings"][0]["kind"] == "stalled"
    (fx,) = [a for a in res["applied"] if a["action"] == "fix_round"]
    body = open(fx["request"]).read()
    assert "action: fix_round" in body and "card: factory-70-dep" in body and "round: 2" in body
    assert os.path.dirname(fx["request"]) == os.path.join(d["handoffs"], "requests")
    again = _audit(d, set(), judge=Judge("NEEDED"))
    assert not [a for a in again["applied"] if a["action"] == "fix_round"]


def test_stalled_dep_at_round_cap_is_a_blocker_never_a_cap_raise(tmp_path):
    d = _env(tmp_path)
    _stuck_dep(d, cap=2, rounds=2)
    reports = []
    res = _audit(d, set(), judge=Judge("NEEDED"), reports=reports)
    assert not [a for a in res["applied"] if a["action"] == "fix_round"]
    assert "round cap" in [r for r in reports if r[2] == "needs-action"][0][3]
    with open(os.path.join(d["tasks"], "factory-70-dep.md"), encoding="utf-8") as fh:
        dep_body = fh.read()
    assert "Round cap: 2" in dep_body


def test_in_flight_dep_gets_no_fix_round(tmp_path):
    d = _env(tmp_path)
    _stuck_dep(d)
    res = _audit(d, set(), judge=Judge("NEEDED"), in_flight={"factory-70-dep"})
    assert not [a for a in res["actions"] if a["action"] in ("fix_round", "blocker")]


def test_in_flight_card_is_never_edited(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    judge = Judge("NOT_NEEDED")
    res = _audit(d, set(), judge=judge, in_flight={"factory-55a-next"})
    assert judge.prompts == [] and res["applied"] == []
    assert _deps(d, "factory-55a-next") == ["factory-53b-notify"]


def test_change_cap_per_tick(tmp_path):
    d = _env(tmp_path)
    cards = [f"factory-8{i}-c" for i in range(5)]
    for c in cards:
        _card(d["tasks"], c, "Depends on: card-64")
    _card(d["tasks"], "factory-64-x")
    _queue(d["inbox"], *cards)
    res = _audit(d, {"factory-64-x"})
    assert len([a for a in res["applied"] if a["action"] == "drop_token"]) == da.MAX_CHANGES_PER_TICK


# --- stale hold -------------------------------------------------------------------------------------

def test_stale_hold_superseded_by_later_release_is_released(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-53b-notify")
    _touch(os.path.join(d["tasks"], "factory-53b-notify.hold"),
           "held by inbox decision focus.yaml at 2026-11-17 07:00:00\n")
    _touch(os.path.join(d["inbox"], "state", "inbox.log"),
           "2026-11-17 07:00:01 accepted focus.yaml: hold=[factory-53b-notify]; queue: (empty)\n"
           "2026-11-17 09:00:00 accepted go.yaml: release=[factory-53b-notify] order=listed rebase_to=main; "
           "queue: factory-53b-notify\n")

    off = _audit(d, set(), mode="off")
    assert off["stale_holds"]["factory-53b-notify"]["stale_by"] == "go.yaml"

    res = _audit(d, set(), judge=Judge())
    assert [a["card"] for a in res["applied"] if a["action"] == "release"] == ["factory-53b-notify"]


def test_hold_released_before_it_was_placed_is_not_stale(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-53b-notify")
    _touch(os.path.join(d["tasks"], "factory-53b-notify.hold"),
           "held by inbox decision focus.yaml at 2026-11-17 10:00:00\n")
    _touch(os.path.join(d["inbox"], "state", "inbox.log"),
           "2026-11-17 09:00:00 accepted go.yaml: release=[factory-53b-notify] order=listed\n")
    assert _audit(d, set(), mode="off")["stale_holds"] == {}


# --- ordering -------------------------------------------------------------------------------------

def test_proposed_order_in_flight_first_then_topological_stable():
    graph = {"a": ["b"], "b": [], "c": ["x"], "x": ["d"], "d": [], "r": []}
    order = da.proposed_order(["a", "b", "c", "d", "r"], graph, in_flight={"r"})
    assert order == ["r", "b", "a", "d", "c"]  # c reaches d through x (not queued)


def test_proposed_order_cycle_keeps_queue_order():
    assert da.proposed_order(["a", "b"], {"a": ["b"], "b": ["a"]}, set()) == ["a", "b"]


def test_resequence_applied_to_queue_file(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-90-base")
    _card(d["tasks"], "factory-91-top", "Depends on: factory-90-base")
    _queue(d["inbox"], "factory-91-top", "factory-90-base")

    off = _audit(d, set(), mode="off")
    assert off["proposed_order"] == ["factory-90-base", "factory-91-top"]
    assert [e["card"] for e in load_queue(d["inbox"])] == ["factory-91-top", "factory-90-base"]

    res = _audit(d, set(), judge=Judge())
    assert [a["action"] for a in res["applied"]] == ["resequence"]
    assert [e["card"] for e in load_queue(d["inbox"])] == ["factory-90-base", "factory-91-top"]
    assert not os.path.exists(d["lessons"])  # a re-sequence alone is not a lesson


# --- helpers ---------------------------------------------------------------------------------------

def test_parse_verdict():
    assert da.parse_verdict("VERDICT: NOT_NEEDED\nREASON: prose") == (False, "prose")
    assert da.parse_verdict("blah\nVERDICT: NEEDED\nREASON: imports x") == (True, "imports x")
    assert da.parse_verdict("**VERDICT:** not needed\nREASON: x") == (False, "x")
    assert da.parse_verdict("") == (None, "")
    assert da.parse_verdict("I think so") == (None, "")


def test_drop_dep_token_keeps_other_tokens_and_body(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-95-x", "Depends on: factory-72-a, factory-53b-notify, factory-75-b",
          body="Body mentions factory-53b-notify and stays.")
    res = da.drop_dep_token("factory-95-x", "factory-53b-notify", d["tasks"], d["backups"])
    assert res and _deps(d, "factory-95-x") == ["factory-72-a", "factory-75-b"]
    text = open(os.path.join(d["tasks"], "factory-95-x.md")).read()
    assert "Depends on: factory-72-a, factory-75-b" in text
    assert "Body mentions factory-53b-notify and stays." in text


def test_drop_dep_token_refuses_unknown_token(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-95-x", "Depends on: factory-72-a")
    assert da.drop_dep_token("factory-95-x", "factory-99", d["tasks"], d["backups"]) is None
    assert not os.path.exists(d["backups"])


def test_audit_mode_flag(tmp_path):
    p = tmp_path / "f.yaml"
    p.write_text("kanban_orchestrator: on\n")
    assert da.audit_mode(str(p)) == "off"
    p.write_text("dep_auditor: shadow\n")
    assert da.audit_mode(str(p)) == "shadow"
    p.write_text("dep_auditor: bogus\n")
    assert da.audit_mode(str(p)) == "off"


def test_committed_flag_is_off():
    assert da.audit_mode() == "off"


# --- tick wiring ------------------------------------------------------------------------------------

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


def _tick(d, reports, merged, judge=None):
    return tick(
        tasks_dir=d["tasks"], jobs_dir=d["jobs"], scripts_dir=d["scripts"], flags_path=d["flags"],
        state_dir=d["learn"], inbox_dir=d["inbox"], runner=_fake_runner,
        report_runner=lambda cmd: reports.append(cmd), merged_cards_override=merged,
        dep_judge_fn=judge,
    )


def test_tick_runs_auditor_read_only_when_flag_off(tmp_path):
    d = _env(tmp_path, mode="off")
    _setup_55a(d)
    reports = []
    res = _tick(d, reports, {"factory-69-done"}, judge=Judge())
    assert res["status"] == "idle" and res["queue_blocked"]  # factory-72 signal unchanged
    audit = json.load(open(os.path.join(d["jobs"], da.AUDIT_FILE)))
    assert audit["mode"] == "off" and audit["findings"][0]["kind"] == "held"
    assert _deps(d, "factory-55a-next") == ["factory-53b-notify"]


def test_tick_on_drops_unneeded_token_and_card_becomes_eligible_same_tick(tmp_path, monkeypatch):
    import factory.kanban.orchestrator as orch

    d = _env(tmp_path, mode="on")
    _setup_55a(d)
    started = []
    monkeypatch.setattr(orch, "start_round", lambda card, *a, **k: started.append(card) or True)
    monkeypatch.setattr(da, "default_backups_dir", lambda: d["backups"])
    monkeypatch.setattr(da, "default_lessons_path", lambda: d["lessons"])
    reports = []

    res = _tick(d, reports, {"factory-69-done"}, judge=Judge("NOT_NEEDED"))

    assert _deps(d, "factory-55a-next") == []
    assert not res.get("queue_blocked")
    assert res["status"] == "started" and res["card"] == "factory-55a-next"
    assert started == ["factory-55a-next"]
    assert [r for r in reports if r[1:3] == ["factory-dep-auditor", "dep-audit"]]


def test_tick_survives_auditor_crash(tmp_path, monkeypatch):
    d = _env(tmp_path, mode="on")
    _setup_55a(d)

    def boom(*a, **k):
        raise RuntimeError("bad")

    monkeypatch.setattr(da, "run_audit", boom)
    res = _tick(d, [], {"factory-69-done"})
    assert res["status"] == "idle" and res["queue_blocked"]


# --- round-3 review fixes: data class / engine allowlist / approvals / board-held / gates ---------

def test_class_p_card_is_never_sent_to_the_judge_and_raises_blocker(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-53b-notify")
    _touch(os.path.join(d["tasks"], "factory-53b-notify.hold"),
           "held by inbox decision focus.yaml at 2026-11-17 07:00:00\n")
    _card(d["tasks"], "factory-55a-next", "Data class: P\nDepends on: factory-53b-notify")
    _queue(d["inbox"], "factory-55a-next")
    judge, reports = Judge("NOT_NEEDED"), []

    res = _audit(d, set(), judge=judge, reports=reports)

    assert judge.prompts == []
    assert _deps(d, "factory-55a-next") == ["factory-53b-notify"]
    assert not [a for a in res["applied"] if a["action"] in ("drop_token", "release")]
    (b,) = [r for r in reports if r[2] == "needs-action"]
    assert "Data class P" in b[3]


def test_class_p_dependency_text_is_never_sent_to_the_judge(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    _card(d["tasks"], "factory-53b-notify", "Data class: P")
    judge = Judge("NEEDED")
    _audit(d, set(), judge=judge)
    assert judge.prompts == []


def test_class_p_with_cloud_override_is_judged(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    _card(d["tasks"], "factory-55a-next",
          "Data class: P\nCloud coding override: the maintainer 2026-11-20 (test)\nDepends on: factory-53b-notify")
    judge = Judge("NOT_NEEDED")
    _audit(d, set(), judge=judge)
    assert len(judge.prompts) == 1


def test_fix_round_engine_follows_dep_allowlist(tmp_path):
    d = _env(tmp_path)
    _stuck_dep(d)
    _card(d["tasks"], "factory-70-dep", "Round cap: 3\nEngine allowlist: strands")
    res = _audit(d, set(), judge=Judge("NEEDED"))
    (fx,) = [a for a in res["applied"] if a["action"] == "fix_round"]
    assert fx["engine"] == "strands"
    with open(fx["request"], encoding="utf-8") as fh:
        req_body = fh.read()
    assert "engine: strands" in req_body


@pytest.mark.parametrize("header,needle", [
    ("Round cap: 3\nData class: P\nEngine allowlist: strands", "Data class P"),
    ("Round cap: 3\nEngine allowlist: agy", "neither claude nor strands"),
])
def test_fix_round_refused_for_class_p_or_no_allowed_engine(tmp_path, header, needle):
    d = _env(tmp_path)
    _stuck_dep(d)
    _card(d["tasks"], "factory-70-dep", header)
    reports = []
    # class P dep: the judge is skipped too, so the blocker comes from the privacy guard
    res = _audit(d, set(), judge=Judge("NEEDED"), reports=reports)
    assert not [a for a in res["applied"] if a["action"] == "fix_round"]
    assert not _files(os.path.join(d["handoffs"], "requests"))
    assert needle in [r for r in reports if r[2] == "needs-action"][0][3]


def test_fix_round_engine_helper(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "a", "Engine allowlist: claude, strands")
    _card(d["tasks"], "b")
    _card(d["tasks"], "c", "Data class: P\nCloud coding override: the maintainer 2026-11-20\nEngine allowlist: strands")
    _card(d["tasks"], "p", "Data class: P\nEngine allowlist: strands")
    assert da.fix_round_engine("a", d["tasks"]) == ("claude", "")
    assert da.fix_round_engine("b", d["tasks"]) == ("claude", "")
    assert da.fix_round_engine("c", d["tasks"]) == ("strands", "")
    assert da.fix_round_engine("p", d["tasks"])[0] is None
    with pytest.raises(ValueError):
        da.request_fix_round("a", 2, d["handoffs"], "x", engine="agy")


@pytest.mark.parametrize("text,ok", [
    ("approved_by: the maintainer -- all tests green, spend fine\n", False),
    ("approved_by: the maintainer\nnote: all good, security too\n", False),
    ("approved_by: the maintainer\ncategories: [security]\n", True),
    ("approved_by: the maintainer\napproves: all\n", True),
    ("categories: [security]\n", False),
    ("approved_by: the maintainer\ncategories: [spend]\n", False),
])
def test_has_approval_needs_structured_categories(tmp_path, text, ok):
    d = _env(tmp_path)
    _touch(os.path.join(d["handoffs"], "approvals", "factory-53b-notify.yaml"), text)
    assert da.has_approval("factory-53b-notify", ["security"], d["handoffs"]) is ok


def test_board_held_dep_raises_blocker(tmp_path):
    d = _env(tmp_path)
    _card(d["tasks"], "factory-70-dep")
    _touch(os.path.join(d["jobs"], "factory-70-dep.r1.status"), "held board-hold\n")
    _card(d["tasks"], "factory-71-user", "Depends on: factory-70-dep")
    _queue(d["inbox"], "factory-71-user")
    reports = []
    # the tick counts board-held as in flight (ACTIVE_CARD_STATES)
    res = _audit(d, set(), judge=Judge("NEEDED"), in_flight={"factory-70-dep"}, reports=reports)
    assert res["findings"][0]["dep_state"] == "board-held"
    assert not [a for a in res["applied"] if a["action"] == "fix_round"]
    assert "move it back to Ready" in [r for r in reports if r[2] == "needs-action"][0][3]


def test_default_judge_skipped_when_killed_or_breaker_open(tmp_path, monkeypatch):
    d = _env(tmp_path)
    _setup_55a(d)
    called = []
    monkeypatch.setattr(da, "claude_judge", lambda p: called.append(p) or "VERDICT: NOT_NEEDED\n")
    monkeypatch.setattr(da, "cloud_judge_blocked", lambda *a, **k: "kill switch on")
    res = _audit(d, set(), judge=None)
    assert called == []
    (p,) = [a for a in res["actions"] if a["action"] == "pending_judgment"]
    assert "kill switch on" in p["reason"]
    assert _deps(d, "factory-55a-next") == ["factory-53b-notify"]

    monkeypatch.setattr(da, "cloud_judge_blocked", lambda *a, **k: "")
    _audit(d, set(), judge=None)
    assert len(called) == 1  # gate open: judged (nothing was cached while blocked)


def test_cloud_judge_blocked_by_kill_switch(tmp_path, monkeypatch):
    flags = tmp_path / "flags.yaml"
    flags.write_text("kill_switch: on\n")
    assert da.cloud_judge_blocked(str(flags)) == "kill switch on"
    from factory.runner import escalation_route
    from factory.s0 import killswitch
    monkeypatch.setattr(killswitch, "is_killed", lambda **k: False)
    monkeypatch.setattr(escalation_route, "_claude_breaker_open", lambda h: True)
    assert da.cloud_judge_blocked(str(flags)) == "claude breaker open"


def test_protected_note_found_when_processed_file_was_renamed(tmp_path):
    d = _env(tmp_path)
    _setup_55a(d)
    _touch(os.path.join(d["inbox"], "processed", "focus.yaml"), "release: [other]\n")
    _touch(os.path.join(d["inbox"], "processed", "focus.yaml.1"),
           "hold: [factory-53b-notify]\nnote: held for security review\n")
    info = da.hold_info("factory-53b-notify", d["tasks"], d["inbox"])
    assert info["protected"] == ["security"]
    res = _audit(d, set(), judge=Judge("NEEDED"))
    assert not [a for a in res["applied"] if a["action"] == "release"]
