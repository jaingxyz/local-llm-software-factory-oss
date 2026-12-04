"""Fixture-only tests for factory/s0/intake_plan_apply.py (factory-135-a)."""
from __future__ import annotations

import json
import os
import re

import pytest

from factory.inbox import processor
from factory.s0 import intake_plan_apply as ipa

PARENT = "factory-900-demo"
ENGINE_LINE = "Engine: hermes (fallback: claude)."
PARENT_TEXT = f"""# {PARENT} — Demo parent
Repo: local-llm-software-factory. Data class: O. Round cap: 3.
Never force-push. Leave held cards held.
{ENGINE_LINE}
Depends: none.

## Scope
- lots of work
"""


def _child(cid: str, order: int, extra: str = "", depends: str = "none") -> str:
    return (
        f"### {cid}\n"
        f"Title: Child {cid}\n"
        f"Order: {order}\n"
        f"Depends on: {depends}\n"
        f"Scope:\n- small change {order}\n"
        f"Tests:\n- one test {order}\n"
        f"{extra}"
    )


def _decision(n: int = 2, **kw) -> dict:
    plan = "\n".join(_child(f"{PARENT}-{chr(ord('a') + i)}", i + 1) for i in range(n))
    return {"verdict": "SPLIT", "split_plan": plan, "skipped": False, "skip_reason": "", **kw}


@pytest.fixture
def env(tmp_path):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / f"{PARENT}.md").write_text(PARENT_TEXT, encoding="utf-8")
    inbox = tmp_path / "inbox"
    state = tmp_path / "state"
    # Parent already queued.
    processor.save_queue(str(inbox), [{"card": PARENT, "after": None, "order": "listed",
                                       "rebase_to": "main", "source": "seed", "ts": "x"}])
    return {"tasks": str(tasks), "inbox": str(inbox), "state": str(state)}


def _run(env, decision, flag="on", **kw):
    return ipa.apply_split(PARENT, decision, flag, tasks_dir=env["tasks"],
                           inbox_dir=env["inbox"], state_dir=env["state"], **kw)


def _queue_bytes(env) -> bytes:
    with open(os.path.join(env["inbox"], "state", "queue.json"), "rb") as f:
        return f.read()


def _log_lines(env):
    path = os.path.join(env["state"], ipa.LOG_NAME)
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def _assert_refused(env, before, line, pattern):
    assert line["action"] == "refused"
    assert re.search(pattern, line["reason"]), line["reason"]
    assert _queue_bytes(env) == before
    assert not os.path.exists(os.path.join(env["tasks"], f"{PARENT}.hold"))
    assert [p for p in os.listdir(env["tasks"]) if p.startswith(PARENT + "-")] == []
    assert _log_lines(env)[-1]["action"] == "refused"


# --- on ---------------------------------------------------------------------

def test_on_valid_split_queues_children_in_order_and_holds_parent(env):
    line = _run(env, _decision(3))
    assert line["action"] == "applied"
    q = processor.load_queue(env["inbox"])
    assert [e["card"] for e in q] == [f"{PARENT}-a", f"{PARENT}-b", f"{PARENT}-c"]
    assert [e["after"] for e in q] == [None, f"{PARENT}-a", f"{PARENT}-b"]
    assert all(e["order"] == "sequential" for e in q)
    assert os.path.exists(os.path.join(env["tasks"], f"{PARENT}.hold"))
    for c in "abc":
        assert os.path.exists(os.path.join(env["tasks"], f"{PARENT}-{c}.md"))
    assert _log_lines(env)[-1]["action"] == "applied"


def test_single_child_is_listed(env):
    line = _run(env, _decision(1))
    assert line["action"] == "applied" and line["order"] == "listed"
    assert [e["card"] for e in processor.load_queue(env["inbox"])] == [f"{PARENT}-a"]


def test_children_carry_engine_line_and_constraints_verbatim(env):
    _run(env, _decision(2))
    for c in "ab":
        text = open(os.path.join(env["tasks"], f"{PARENT}-{c}.md"), encoding="utf-8").read()
        assert ENGINE_LINE in text.splitlines()
        assert "Repo: local-llm-software-factory. Data class: O. Round cap: 3." in text
        assert "Never force-push. Leave held cards held." in text
        assert "Depends: none." in text
        assert "Depends: none.\nDepends" not in text


def test_children_inherit_parent_hold_marker_verbatim(env):
    hold_text = "held by the maintainer: wait for host change\nconstraint: no live edits\n"
    with open(os.path.join(env["tasks"], f"{PARENT}.hold"), "w", encoding="utf-8") as f:
        f.write(hold_text)
    line = _run(env, _decision(2))
    assert line["action"] == "applied"
    assert line["inherited_holds"] == [f"{PARENT}-a", f"{PARENT}-b"]
    for c in "ab":
        with open(os.path.join(env["tasks"], f"{PARENT}-{c}.hold"), encoding="utf-8") as f:
            assert f.read() == hold_text
    # Parent stays held with its original marker.
    with open(os.path.join(env["tasks"], f"{PARENT}.hold"), encoding="utf-8") as f:
        assert f.read() == hold_text


# --- refusals ---------------------------------------------------------------

def test_six_children_refused(env):
    before = _queue_bytes(env)
    line = _run(env, _decision(6))
    _assert_refused(env, before, line, r"6 children > 5")


def test_five_children_allowed(env):
    assert _run(env, _decision(5))["action"] == "applied"


def test_nested_split_refused(env):
    before = _queue_bytes(env)
    d = _decision(1)
    d["split_plan"] += "\n" + _child(f"{PARENT}-b", 2, extra="VERDICT: SPLIT\n#### x\n")
    line = _run(env, d)
    _assert_refused(env, before, line, r"VERDICT: SPLIT")


def test_nested_child_id_refused(env):
    before = _queue_bytes(env)
    d = _decision(1)
    d["split_plan"] += "\n" + _child(f"{PARENT}-a-x", 2)
    _assert_refused(env, before, _run(env, d), r"nested split id")


def test_parent_already_split_child_refused(env):
    with open(os.path.join(env["tasks"], f"{PARENT}.md"), "a", encoding="utf-8") as f:
        f.write("\n## Context\nSplit from `factory-899` after a timeout.\n")
    before = _queue_bytes(env)
    _assert_refused(env, before, _run(env, _decision(2)), r"already a split child")


def test_one_oversize_child_refuses_whole_split(env):
    before = _queue_bytes(env)
    big = "".join(f"- extra bullet {i} in factory/mod{i}.py\n" for i in range(10))
    d = _decision(2)
    d["split_plan"] += "\n" + _child(f"{PARENT}-c", 3).replace("Tests:\n", "Tests:\n" + big)
    line = _run(env, d)
    _assert_refused(env, before, line, rf"{PARENT}-c fails the size check")
    assert f"{PARENT}-a" not in line["reason"]


def test_unsafe_or_existing_child_refused(env):
    open(os.path.join(env["tasks"], f"{PARENT}-a.md"), "w").close()
    before = _queue_bytes(env)
    line = _run(env, _decision(2))
    assert line["action"] == "refused" and "already exists" in line["reason"]
    assert _queue_bytes(env) == before
    assert not os.path.exists(os.path.join(env["tasks"], f"{PARENT}.hold"))


def test_skipped_or_ok_decision_is_not_applied(env):
    before = _queue_bytes(env)
    for d in ({"verdict": None, "skipped": True, "skip_reason": "kill switch on"},
              {"verdict": "OK", "split_plan": "", "skipped": False}, None):
        line = _run(env, d)
        assert line["action"] == "no_split"
    assert _queue_bytes(env) == before
    assert _log_lines(env)[0]["reason"] == "kill switch on"


# --- shadow / off -----------------------------------------------------------

def test_shadow_logs_and_leaves_queue_unchanged(env):
    before = _queue_bytes(env)
    line = _run(env, _decision(2), flag="shadow")
    assert line["action"] == "shadow"
    assert line["children"] == [f"{PARENT}-a", f"{PARENT}-b"]
    assert _queue_bytes(env) == before
    assert sorted(os.listdir(env["tasks"])) == [f"{PARENT}.md"]
    assert _log_lines(env)[-1]["action"] == "shadow"


def test_shadow_logs_refusal_too(env):
    line = _run(env, _decision(6), flag="shadow")
    assert line["action"] == "refused"
    assert _log_lines(env)[-1]["action"] == "refused"


def test_off_does_nothing(env):
    before = _queue_bytes(env)
    assert _run(env, _decision(2), flag="off") is None
    assert _queue_bytes(env) == before
    assert _log_lines(env) == []
    assert sorted(os.listdir(env["tasks"])) == [f"{PARENT}.md"]


def test_flag_read_from_flags_file_when_not_passed(env, tmp_path):
    flags = tmp_path / "flags.yaml"
    flags.write_text("card_intake_plan: off\n", encoding="utf-8")
    assert ipa.apply_split(PARENT, _decision(2), None, tasks_dir=env["tasks"],
                           inbox_dir=env["inbox"], state_dir=env["state"],
                           flags_path=str(flags)) is None


# --- queue writes only through the inbox helper -----------------------------

def test_inbox_helper_is_the_only_queue_writer(env, monkeypatch):
    calls = []
    real_save = processor.save_queue

    def spy_save(inbox_dir, entries):
        import traceback
        stack = [f.name for f in traceback.extract_stack()]
        calls.append(stack)
        return real_save(inbox_dir, entries)

    monkeypatch.setattr(processor, "save_queue", spy_save)
    applied = []
    real_apply = processor.apply_decision

    def spy_apply(*a, **kw):
        applied.append(a[0])
        return real_apply(*a, **kw)

    monkeypatch.setattr(processor, "apply_decision", spy_apply)
    assert _run(env, _decision(2))["action"] == "applied"
    assert len(applied) == 1
    assert applied[0].release == [f"{PARENT}-a", f"{PARENT}-b"] and applied[0].hold == [PARENT]
    assert len(calls) == 1 and "apply_decision" in calls[0]

    # A stub inbox helper that writes nothing => queue untouched by the module itself.
    before = _queue_bytes(env)
    for c in "ab":
        os.remove(os.path.join(env["tasks"], f"{PARENT}-{c}.md"))
    os.remove(os.path.join(env["tasks"], f"{PARENT}.hold"))
    stub_calls = []
    line = _run(env, _decision(2), apply_fn=lambda d, **kw: stub_calls.append(d) or {"queue": []})
    assert line["action"] == "applied" and len(stub_calls) == 1
    assert _queue_bytes(env) == before


def test_module_source_never_touches_queue_file_directly():
    src = open(ipa.__file__, encoding="utf-8").read()
    assert "save_queue" not in src
    assert "queue.json" not in src
    assert "_queue_path" not in src
