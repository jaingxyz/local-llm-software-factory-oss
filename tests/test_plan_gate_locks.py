"""Plan gate: locked decisions are authoritative, open decisions become one
needs-locks outcome, and a task-file line can skip the gate deterministically."""
from __future__ import annotations

import json
import os

from factory.s0 import card_intake_plan as cip
from factory.s0 import intake_plan_apply as ipa

CARD = "factory-901-locks"
BODY = """## Design decisions
- Use the ordered table; first match wins.
- Never merge the hub PR.

## Scope
- do the work
"""


def _card(tmp_path, header_extra="", body=BODY):
    tasks = tmp_path / "tasks"
    tasks.mkdir(exist_ok=True)
    text = (f"# {CARD} — demo\nRepo: r. Data class: O. Round cap: 3.\n"
            f"Engine: hermes (fallback: claude).\n{header_extra}\n{body}")
    (tasks / f"{CARD}.md").write_text(text, encoding="utf-8")
    return str(tasks), str(tmp_path / "state")


def _run(tmp_path, grill, plan=None, **kw):
    tasks, state = _card(tmp_path, **kw)
    plan_calls = []

    def writer(prompt):
        plan_calls.append(prompt)
        return "Plan: do it\n"

    out = ipa.plan_gate([CARD], tasks_dir=tasks, state_dir=state, flag="on",
                        plan_fn=plan or writer, grill_fn=grill)
    return out[0], plan_calls, state


def _log(state):
    with open(os.path.join(state, ipa.LOG_NAME), encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def test_grill_prompt_carries_locked_decisions_as_authoritative(tmp_path):
    seen = []

    def grill(prompt):
        seen.append(prompt)
        return "VERDICT: APPROVE\n- fine\n"

    st, _, _ = _run(tmp_path, grill)
    assert st["approved"] is True
    assert "LOCKED DECISIONS (authoritative; do not re-open)" in seen[0]
    assert "Never merge the hub PR." in seen[0].split("LOCKED DECISIONS")[1]
    assert "Do not re-open" in seen[0]


def test_no_design_section_adds_no_locked_block(tmp_path):
    seen = []

    def grill(prompt):
        seen.append(prompt)
        return "VERDICT: APPROVE\n"

    _run(tmp_path, grill, body="## Scope\n- x\n")
    assert "LOCKED DECISIONS (authoritative" not in seen[0]


def test_locked_decisions_extracts_only_that_section():
    t = "# c\n## Design decisions\n- a\n- b\n## Scope\n- c\n"
    assert cip.locked_decisions(t) == "- a\n- b"
    assert cip.locked_decisions("# c\n## Scope\n- c\n") == ""


def test_needs_locks_verdict_is_one_outcome_in_one_round(tmp_path):
    calls = []

    def grill(prompt):
        calls.append(prompt)
        return ("VERDICT: NEEDS-LOCKS\n- minor wording\nNEEDS-LOCKS:\n"
                "- Decide where the hub checkout lives.\n- Decide who merges the hub PR.\n")

    st, plans, state = _run(tmp_path, grill)
    assert st["action"] == "needs-locks" and st["approved"] is False
    assert st["execution_allowed"] is False
    assert st["rounds"] == 1 and len(calls) == 1 and len(plans) == 1
    assert st["locks"] == ["Decide where the hub checkout lives.", "Decide who merges the hub PR."]
    assert st["reason"] == "needs-locks: 2 open question(s)"
    row = _log(state)[-1]
    assert row["action"] == "plan_needs-locks" and row["locks"] == st["locks"]


def test_changes_requested_strips_locks_from_the_writer_feedback(tmp_path):
    replies = iter([
        "VERDICT: CHANGES REQUESTED\n- fix the test\nNEEDS-LOCKS:\n- Decide the tie-break.\n",
        "VERDICT: APPROVE\n- ok\n",
    ])
    st, plans, _ = _run(tmp_path, lambda p: next(replies))
    assert st["approved"] is True and st["rounds"] == 2
    assert "fix the test" in plans[1]
    assert "Decide the tie-break." not in plans[1]
    assert st["locks"] == ["Decide the tie-break."]  # recorded as advisory


def test_only_locks_in_changes_requested_stops_without_burning_rounds(tmp_path):
    st, plans, _ = _run(
        tmp_path, lambda p: "VERDICT: CHANGES REQUESTED\nNEEDS-LOCKS:\n- Decide X.\n")
    assert st["action"] == "needs-locks" and st["rounds"] == 1 and len(plans) == 1


def test_locks_still_open_at_the_cap_report_needs_locks(tmp_path):
    st, plans, _ = _run(
        tmp_path, lambda p: "VERDICT: CHANGES REQUESTED\n- still wrong\nNEEDS-LOCKS:\n- Decide Y.\n")
    assert st["rounds"] == 6 and st["action"] == "needs-locks"  # plan round cap default
    assert st["locks"] == ["Decide Y."] and st["reason"] == "needs-locks: 1 open question(s)"


def test_plain_changes_requested_at_cap_is_still_held(tmp_path):
    st, _, _ = _run(tmp_path, lambda p: "VERDICT: CHANGES REQUESTED\n- nope\n")
    assert st["action"] == "held" and st["reason"] == "round cap (6) reached; not approved"


def test_parse_grill_accepts_needs_locks_only_as_first_line():
    assert cip.parse_grill("VERDICT: NEEDS-LOCKS\n- a\n")[0] == "NEEDS-LOCKS"
    assert cip.parse_grill("blah\nVERDICT: NEEDS-LOCKS\n")[0] is None


def test_skip_line_goes_straight_to_build_with_no_calls(tmp_path):
    def boom(prompt):
        raise AssertionError("no plan or grill call may happen")

    st, _, state = _run(tmp_path, boom, plan=boom,
                        header_extra="Plan gate: skip (decisions locked by Taskfree)")
    assert st["approved"] is True and st["action"] == "approved"
    assert st["execution_allowed"] is True and st["rounds"] == 0
    assert "skipped by task file" in st["reason"]
    assert _log(state)[-1]["action"] == "plan_skipped_by_task"


def test_skip_line_only_counts_in_the_header(tmp_path):
    calls = []

    def grill(prompt):
        calls.append(prompt)
        return "VERDICT: CHANGES REQUESTED\n- no\n"

    body = "## Scope\nExample: `Plan gate: skip (x)` is how to skip.\nPlan gate: skip (in prose)\n"
    st, _, _ = _run(tmp_path, grill, body=body)
    assert st["action"] == "held" and len(calls) == 6
    assert ipa.plan_gate_skip_line("# c\nPlan gate: skip (ok)\n## S\n") == "Plan gate: skip (ok)"
    assert ipa.plan_gate_skip_line("# c\n## S\nPlan gate: skip (ok)\n") is None
    assert ipa.plan_gate_skip_line("# c\nPlan gate: run (ok)\n") is None


def test_skip_line_in_shadow_mode_never_gates(tmp_path):
    tasks, state = _card(tmp_path, header_extra="Plan gate: skip (decisions locked by Taskfree)")
    out = ipa.plan_gate([CARD], tasks_dir=tasks, state_dir=state, flag="shadow")
    assert out[0]["execution_allowed"] is None and out[0]["gate"] is False
