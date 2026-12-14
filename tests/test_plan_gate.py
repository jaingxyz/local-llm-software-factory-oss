"""Fixture-only tests for the Hermes plan / Claude grill gate (factory-135-b)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from factory.s0 import intake_plan_apply as ipa

REPO = Path(__file__).resolve().parents[1]

PARENT = "factory-900-gate"
PARENT_TEXT = f"""# {PARENT} — Demo gate
Repo: local-llm-software-factory. Data class: O. Round cap: 3.
{"Engine: hermes (fallback: claude)."}

## Scope
- lots of work
"""


@pytest.fixture
def env(tmp_path):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / f"{PARENT}.md").write_text(PARENT_TEXT, encoding="utf-8")
    state = tmp_path / "state"
    return {"tasks": str(tasks), "state": str(state)}


def _log_lines(env):
    path = os.path.join(env["state"], ipa.LOG_NAME)
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def _plan_writer(prompt):
    return "Plan: do the thing.\n- step 1\n"


def _approve(prompt):
    return "VERDICT: APPROVE\n- looks fine\n"


def _changes(prompt):
    return "VERDICT: CHANGES REQUESTED\n- fix the assumption\n"


def test_plan_written_and_blocked_until_approved(env):
    calls = []

    def grill(prompt):
        calls.append(prompt)
        return "VERDICT: CHANGES REQUESTED\n- tighten scope\n"

    out = ipa.plan_gate([PARENT], tasks_dir=env["tasks"], state_dir=env["state"],
                        flag="on", plan_fn=_plan_writer, grill_fn=grill)
    assert out[0]["approved"] is False
    assert out[0]["action"] == "held"
    assert out[0]["gate"] is True
    assert out[0]["execution_allowed"] is False
    assert out[0]["rounds"] == 6  # plan round cap default; build "Round cap: 3" is ignored
    assert out[0]["plan"].startswith("Plan:")
    assert len(calls) == 6
    # Shadow logs only; no files written, queue untouched (nothing to write).
    assert os.listdir(env["tasks"]) == [f"{PARENT}.md"]
    assert _log_lines(env)[-1]["action"] == "plan_held"


def test_approval_on_revision_2(env):
    state_calls = []

    def grill(prompt):
        state_calls.append(prompt)
        if len(state_calls) == 1:
            return "VERDICT: CHANGES REQUESTED\n- fix assumption\n"
        return "VERDICT: APPROVE\n- ok\n"

    out = ipa.plan_gate([PARENT], tasks_dir=env["tasks"], state_dir=env["state"],
                        flag="on", plan_fn=_plan_writer, grill_fn=grill)
    assert out[0]["approved"] is True
    assert out[0]["action"] == "approved"
    assert out[0]["rounds"] == 2
    assert len(state_calls) == 2
    assert _log_lines(env)[-1]["action"] == "plan_approved"


def test_round_cap_keeps_card_held_and_logs(env):
    out = ipa.plan_gate([PARENT], tasks_dir=env["tasks"], state_dir=env["state"],
                        flag="on", plan_fn=_plan_writer, grill_fn=_changes, round_cap=2)
    assert out[0]["action"] == "held"
    assert out[0]["rounds"] == 2
    lines = _log_lines(env)
    assert lines[-1]["action"] == "plan_held"
    assert "round cap" in lines[-1]["reason"]


def test_claude_skipped_nothing_executes(env):
    out = ipa.plan_gate([PARENT], tasks_dir=env["tasks"], state_dir=env["state"],
                        flag="on", plan_fn=_plan_writer, grill_fn=lambda p: None)
    assert out[0]["approved"] is False
    assert out[0]["action"] == "skipped"
    assert _log_lines(env)[-1]["action"] == "plan_skipped"


def test_shadow_never_gates_and_never_executes(env):
    out = ipa.plan_gate([PARENT], tasks_dir=env["tasks"], state_dir=env["state"],
                        flag="shadow", plan_fn=_plan_writer, grill_fn=_approve)
    assert out[0]["approved"] is True
    assert out[0]["gate"] is False
    assert out[0]["execution_allowed"] is None
    assert os.listdir(env["tasks"]) == [f"{PARENT}.md"]
    # shadow is logged, nothing executed
    assert _log_lines(env)[-1]["action"] == "plan_approved"


def test_shadow_never_blocks_on_changes_or_skip(env):
    out = ipa.plan_gate([PARENT], tasks_dir=env["tasks"], state_dir=env["state"],
                        flag="shadow", plan_fn=_plan_writer, grill_fn=_changes, round_cap=1)
    assert out[0]["approved"] is False
    assert out[0]["gate"] is False
    assert out[0]["execution_allowed"] is None
    out2 = ipa.plan_gate([PARENT], tasks_dir=env["tasks"], state_dir=env["state"],
                         flag="shadow", plan_fn=_plan_writer, grill_fn=lambda p: None)
    assert out2[0]["gate"] is False
    assert out2[0]["execution_allowed"] is None


def test_flag_off_returns_none(env):
    assert ipa.plan_gate([PARENT], tasks_dir=env["tasks"], state_dir=env["state"],
                         flag="off", plan_fn=_plan_writer, grill_fn=_approve) is None
    assert _log_lines(env) == []


def test_plan_writer_unavailable_keeps_card_held(env):
    out = ipa.plan_gate([PARENT], tasks_dir=env["tasks"], state_dir=env["state"],
                        flag="on", plan_fn=lambda p: None, grill_fn=_approve)
    assert out[0]["action"] == "skipped"
    assert out[0]["approved"] is False


def test_missing_card_text_skipped(env):
    out = ipa.plan_gate(["factory-900-nonexistent"], tasks_dir=env["tasks"], state_dir=env["state"],
                        flag="on", plan_fn=_plan_writer, grill_fn=_approve)
    assert out[0]["action"] == "skipped"
    assert out[0]["reason"] == "card text missing"
    assert out[0]["rounds"] == 0


def test_parent_with_split_children_plans_each(env):
    # parent + one child card file
    child = "factory-900-gate-a"
    tmp_child = os.path.join(env["tasks"], f"{child}.md")
    with open(tmp_child, "w", encoding="utf-8") as f:
        f.write("# factory-900-gate-a — Child\nRound cap: 2.\n")
    out = ipa.plan_gate([PARENT, child], tasks_dir=env["tasks"], state_dir=env["state"],
                        flag="on", plan_fn=_plan_writer, grill_fn=_approve)
    assert len(out) == 2
    assert all(o["approved"] for o in out)
    assert out[1]["rounds"] == 1


def test_plan_writer_error_is_named_in_the_skip_reason(env):
    def boom(_prompt):
        return None
    boom.last_error = {"error": "HTTPError: HTTP Error 404: Not Found"}
    out = ipa.plan_gate([PARENT], tasks_dir=env["tasks"], state_dir=env["state"],
                        flag="on", plan_fn=boom, grill_fn=_approve)
    assert out[0]["action"] == "skipped"
    assert out[0]["reason"] == (
        "local plan writer returned nothing (HTTPError: HTTP Error 404: Not Found)"
    )
    assert _log_lines(env)[-1]["reason"] == out[0]["reason"]


def test_default_plan_fn_chats_with_the_served_loopback_model(monkeypatch):
    seen = {}

    class FakeEP:
        base_url = "http://127.0.0.1:8000/v1"
        model = "qwen3.6-35b-4bit"

    class FakeClient:
        endpoint = FakeEP()

        def chat(self, messages, model=None, **_k):
            seen["model"] = model
            seen["messages"] = messages
            return {"choices": [{"message": {"content": "Plan: document the intake step.\n"}}]}

    class FakeServed:
        model_id = "mlx-community/Inkling-2-Mini-4bit"
        source = "server"

    import factory.model.registry as registry
    import factory.model.served as served
    monkeypatch.setattr(registry, "get_client", lambda timeout=120.0: FakeClient())
    monkeypatch.setattr(served, "resolve_served_model", lambda base, **k: FakeServed())
    fn = ipa._default_plan_fn()
    assert fn("write a plan") == "Plan: document the intake step."
    assert seen["model"] == "mlx-community/Inkling-2-Mini-4bit"


def test_default_plan_fn_records_http_404_without_raising(monkeypatch):
    import urllib.error

    class FakeEP:
        base_url = "http://127.0.0.1:8000/v1"
        model = "qwen3.6-35b-4bit"

    class FakeClient:
        endpoint = FakeEP()

        def chat(self, *a, **k):
            raise urllib.error.HTTPError(
                "http://127.0.0.1:8000/v1/chat/completions", 404, "Not Found",
                hdrs=None, fp=None,
            )

    import factory.model.registry as registry
    import factory.model.served as served
    monkeypatch.setattr(registry, "get_client", lambda timeout=120.0: FakeClient())
    monkeypatch.setattr(served, "resolve_served_model", lambda base, **k: None)
    fn = ipa._default_plan_fn()
    assert fn("write a plan") is None
    assert "HTTPError" in fn.last_error["error"]
    assert "404" in fn.last_error["error"]


def test_default_plan_fn_uses_a_long_timeout(monkeypatch):
    seen = {}

    class FakeEP:
        base_url = "http://127.0.0.1:8000/v1"
        model = "qwen3.6-35b-4bit"

    class FakeClient:
        endpoint = FakeEP()

        def chat(self, *a, **k):
            return {"choices": [{"message": {"content": "Plan: ok.\n"}}]}

    def fake_get_client(timeout=None):
        seen["timeout"] = timeout
        return FakeClient()

    import factory.model.registry as registry
    import factory.model.served as served
    monkeypatch.setattr(registry, "get_client", fake_get_client)
    monkeypatch.setattr(served, "resolve_served_model", lambda base, **k: None)
    fn = ipa._default_plan_fn()
    assert fn("write a plan") == "Plan: ok."
    assert seen["timeout"] == ipa.PLAN_WRITER_TIMEOUT_S
    assert ipa.PLAN_WRITER_TIMEOUT_S >= 300


def test_orchestrator_lock_outlasts_plan_writer_budget():
    text = (REPO / "scripts" / "factory-kanban-orchestrator.sh").read_text(encoding="utf-8")
    m = re.search(r"mmin \+(\d+)", text)
    assert m, "stale-lock mmin window missing from orchestrator script"
    assert int(m.group(1)) * 60 >= 3 * ipa.PLAN_WRITER_TIMEOUT_S


# --- plan-gate round cap (separate from the build round cap) -----------------------------


def _held_rounds(env, text, **kw):
    path = os.path.join(env["tasks"], f"{PARENT}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    out = ipa.plan_gate([PARENT], tasks_dir=env["tasks"], state_dir=env["state"],
                        flag="on", plan_fn=_plan_writer, grill_fn=_changes, **kw)
    return out[0]


def test_plan_cap_default_is_six_and_ignores_build_round_cap(env):
    assert ipa.DEFAULT_PLAN_ROUND_CAP == 6
    st = _held_rounds(env, PARENT_TEXT)  # header says "Round cap: 3"
    assert st["action"] == "held"
    assert st["rounds"] == 6
    assert st["reason"] == "round cap (6) reached; not approved"


def test_plan_round_cap_line_overrides_default(env):
    text = PARENT_TEXT.replace("Round cap: 3.", "Round cap: 3. Plan round cap: 2.")
    st = _held_rounds(env, text)
    assert st["rounds"] == 2
    assert st["reason"] == "round cap (2) reached; not approved"


def test_plan_round_cap_only_counts_in_header(env):
    text = PARENT_TEXT + "\n## Notes\nPlan round cap: 2\n"
    assert _held_rounds(env, text)["rounds"] == 6


def test_explicit_round_cap_argument_still_wins(env):
    text = PARENT_TEXT.replace("Round cap: 3.", "Round cap: 3.\nPlan round cap: 5")
    assert _held_rounds(env, text, round_cap=1)["rounds"] == 1


def test_orchestrator_stale_lock_covers_six_plan_rounds():
    src = (REPO / "scripts" / "factory-kanban-orchestrator.sh").read_text(encoding="utf-8")
    m = re.search(r'find "\$LOCK\.d" -maxdepth 0 -mmin \+(\d+)', src)
    assert m, "stale-lock find line not found"
    window_s = int(m.group(1)) * 60
    from factory.s0.card_intake_plan import CLAUDE_TIMEOUT_S
    need = ipa.DEFAULT_PLAN_ROUND_CAP * (ipa.PLAN_WRITER_TIMEOUT_S + CLAUDE_TIMEOUT_S)
    assert window_s >= need
