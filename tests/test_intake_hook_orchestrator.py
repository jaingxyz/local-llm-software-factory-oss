"""Fixture-only tests for the factory-135-c intake hook in the orchestrator."""
import os
from pathlib import Path
import textwrap
import pytest

from factory.kanban.orchestrator import tick
from factory.s0 import intake_plan_apply as ipa

CARD = "factory-77"


def _setup_env(tmp_path: Path):
    tasks = tmp_path / "tasks"
    jobs = tmp_path / "jobs"
    scripts = tmp_path / "scripts"
    state = tmp_path / "state"
    for d in (tasks, jobs, scripts, state):
        d.mkdir(parents=True, exist_ok=True)
    flags = tmp_path / "flags.yaml"
    return {
        "tasks_dir": str(tasks), "jobs_dir": str(jobs), "scripts_dir": str(scripts),
        "flags_path": str(flags), "state_dir": str(state), "tasks": tasks,
    }


def _write_flags(path, content):
    Path(path).write_text(content)


def _write_card(tasks, card, body):
    (tasks / f"{card}.md").write_text(body)


def _fake_runner(cmd):
    class P:
        def __init__(self, out="[]", rc=0):
            self.stdout = out
            self.returncode = rc
    if "boards" in cmd and "list" in cmd:
        return P("software-factory\n")
    if "list" in cmd:
        return P("[]")
    if "pgrep" in cmd:
        return P("", 1)
    return P("ok")


CARD_TEXT = f"""# {CARD} — Demo
Repo: local-llm-software-factory. Data class: O. Round cap: 3.
Engine: hermes (fallback: claude).

## Scope
- do the thing
"""


def _base_kwargs(env):
    return dict(
        tasks_dir=env["tasks_dir"], jobs_dir=env["jobs_dir"], scripts_dir=env["scripts_dir"],
        flags_path=env["flags_path"], state_dir=env["state_dir"],
        runner=_fake_runner, merged_cards_override={"factory-22"},
    )


def test_intake_before_gate_and_execution(tmp_path, monkeypatch):
    """Intake runs before the sizing gate; execution starts after approval."""
    env = _setup_env(tmp_path)
    _write_flags(env["flags_path"], "kanban_orchestrator: true\ncard_intake_plan: on\ncard_sizing_review: on\n")
    _write_card(env["tasks"], CARD, CARD_TEXT)
    calls = []

    def fake_plan_gate(card_ids, **kwargs):
        calls.append("intake")
        return [{"card": CARD, "flag": "on", "action": "approved", "approved": True,
                 "execution_allowed": True, "gate": True, "reason": "", "plan": "p",
                 "challenges": "", "rounds": 1}]

    def fake_review(card, *a, **k):
        calls.append("sizing")
        return True

    def fake_start_round(card, engine, round_num, scripts_dir, jobs_dir, runner=None, tasks_dir=None):
        calls.append("launch")
        return True

    monkeypatch.setattr(ipa, "plan_gate", fake_plan_gate)
    monkeypatch.setattr("factory.kanban.orchestrator._run_card_sizing_review", fake_review)
    monkeypatch.setattr("factory.kanban.orchestrator.start_round", fake_start_round)

    res = tick(**_base_kwargs(env), claude_fn=lambda p: "VERDICT: APPROVE\n- ok\n")
    # on: sizing gate skipped, intake ran before launch; execution proceeded (not held)
    assert calls == ["intake", "launch"]
    assert res.get("status") == "started"


def test_shadow_skips_sizing_gate(tmp_path, monkeypatch):
    env = _setup_env(tmp_path)
    _write_flags(env["flags_path"], "kanban_orchestrator: true\ncard_intake_plan: shadow\ncard_sizing_review: on\n")
    _write_card(env["tasks"], CARD, CARD_TEXT)
    calls = []

    def fake_plan_gate(card_ids, **kwargs):
        calls.append("intake")
        return [{"card": CARD, "flag": "shadow", "action": "approved", "approved": True,
                 "execution_allowed": None, "gate": False, "reason": "", "plan": "p",
                 "challenges": "", "rounds": 1}]

    def fake_review(card, *a, **k):
        calls.append("sizing")
        return True

    monkeypatch.setattr(ipa, "plan_gate", fake_plan_gate)
    monkeypatch.setattr("factory.kanban.orchestrator._run_card_sizing_review", fake_review)

    res = tick(**_base_kwargs(env), claude_fn=lambda p: "VERDICT: APPROVE\n- ok\n")
    assert calls == ["intake"]
    assert res.get("status") == "started"


def test_off_calls_sizing_gate_not_intake(tmp_path, monkeypatch):
    env = _setup_env(tmp_path)
    _write_flags(env["flags_path"], "kanban_orchestrator: true\ncard_intake_plan: off\ncard_sizing_review: on\n")
    _write_card(env["tasks"], CARD, CARD_TEXT)
    calls = []

    def fake_plan_gate(card_ids, **kwargs):
        calls.append("intake")
        return None

    def fake_review(card, *a, **k):
        calls.append("sizing")
        return True

    monkeypatch.setattr(ipa, "plan_gate", fake_plan_gate)
    monkeypatch.setattr("factory.kanban.orchestrator._run_card_sizing_review", fake_review)

    res = tick(**_base_kwargs(env), claude_fn=lambda p: "VERDICT: APPROVE\n- ok\n")
    assert calls == ["sizing"]
    assert res.get("status") == "started"


def test_no_execution_without_approval(tmp_path, monkeypatch):
    env = _setup_env(tmp_path)
    _write_flags(env["flags_path"], "kanban_orchestrator: true\ncard_intake_plan: on\ncard_sizing_review: on\n")
    _write_card(env["tasks"], CARD, CARD_TEXT)
    calls = []

    def fake_plan_gate(card_ids, **kwargs):
        calls.append("intake")
        return [{"card": CARD, "flag": "on", "action": "held", "approved": False,
                 "execution_allowed": False, "gate": True, "reason": "round cap reached",
                 "plan": "p", "challenges": "x", "rounds": 3}]

    def fake_review(card, *a, **k):
        calls.append("sizing")
        return True

    monkeypatch.setattr(ipa, "plan_gate", fake_plan_gate)
    monkeypatch.setattr("factory.kanban.orchestrator._run_card_sizing_review", fake_review)

    res = tick(**_base_kwargs(env), claude_fn=lambda p: "VERDICT: APPROVE\n- ok\n")
    assert calls == ["intake"]
    assert res.get("status") == "held"
    assert os.path.exists(os.path.join(env["tasks_dir"], f"{CARD}.hold"))


def test_breaker_open_defers_not_holds(tmp_path, monkeypatch):
    env = _setup_env(tmp_path)
    _write_flags(env["flags_path"], "kanban_orchestrator: true\ncard_intake_plan: on\ncard_sizing_review: on\n")
    _write_card(env["tasks"], CARD, CARD_TEXT)
    calls = []

    def fake_plan_gate(card_ids, **kwargs):
        calls.append("intake")
        return [{"card": CARD, "flag": "on", "action": "skipped", "approved": False,
                 "execution_allowed": False, "gate": True, "reason": "claude breaker open",
                 "plan": "", "challenges": "", "rounds": 0}]

    monkeypatch.setattr(ipa, "plan_gate", fake_plan_gate)
    res = tick(**_base_kwargs(env), claude_fn=lambda p: "VERDICT: APPROVE\n- ok\n")
    assert calls == ["intake"]
    assert res.get("status") == "deferred"
    assert not os.path.exists(os.path.join(env["tasks_dir"], f"{CARD}.hold"))


def test_plan_gate_exception_defers_not_launches(tmp_path, monkeypatch):
    """A plan_gate crash with the flag on must defer; the card must not launch or be held."""
    env = _setup_env(tmp_path)
    _write_flags(env["flags_path"], "kanban_orchestrator: true\ncard_intake_plan: on\ncard_sizing_review: on\n")
    _write_card(env["tasks"], CARD, CARD_TEXT)
    calls = []

    def fake_plan_gate(card_ids, **kwargs):
        calls.append("intake")
        raise RuntimeError("grill failed")

    def fake_review(card, *a, **k):
        calls.append("sizing")
        return True

    def fake_start_round(card, engine, round_num, scripts_dir, jobs_dir, runner=None, tasks_dir=None):
        calls.append("launch")
        return True

    monkeypatch.setattr(ipa, "plan_gate", fake_plan_gate)
    monkeypatch.setattr("factory.kanban.orchestrator._run_card_sizing_review", fake_review)
    monkeypatch.setattr("factory.kanban.orchestrator.start_round", fake_start_round)

    res = tick(**_base_kwargs(env), claude_fn=lambda p: "VERDICT: APPROVE\n- ok\n")
    assert calls == ["intake"]
    assert res.get("status") == "deferred"
    assert not os.path.exists(os.path.join(env["tasks_dir"], f"{CARD}.hold"))


def test_plan_gate_none_defers_not_launches(tmp_path, monkeypatch):
    """A missing plan_gate result with the flag on must defer, not launch."""
    env = _setup_env(tmp_path)
    _write_flags(env["flags_path"], "kanban_orchestrator: true\ncard_intake_plan: on\ncard_sizing_review: on\n")
    _write_card(env["tasks"], CARD, CARD_TEXT)
    calls = []

    def fake_plan_gate(card_ids, **kwargs):
        calls.append("intake")
        return None

    def fake_start_round(card, engine, round_num, scripts_dir, jobs_dir, runner=None, tasks_dir=None):
        calls.append("launch")
        return True

    monkeypatch.setattr(ipa, "plan_gate", fake_plan_gate)
    monkeypatch.setattr("factory.kanban.orchestrator.start_round", fake_start_round)

    res = tick(**_base_kwargs(env), claude_fn=lambda p: "VERDICT: APPROVE\n- ok\n")
    assert calls == ["intake"]
    assert res.get("status") == "deferred"
    assert not os.path.exists(os.path.join(env["tasks_dir"], f"{CARD}.hold"))


def test_needs_locks_holds_the_card_with_the_list(tmp_path, monkeypatch):
    env = _setup_env(tmp_path)
    _write_flags(env["flags_path"], "kanban_orchestrator: true\ncard_intake_plan: on\n")
    _write_card(env["tasks"], CARD, CARD_TEXT)

    def fake_plan_gate(card_ids, **kwargs):
        return [{"card": CARD, "flag": "on", "action": "needs-locks", "approved": False,
                 "execution_allowed": False, "gate": True,
                 "reason": "needs-locks: Decide A.; Decide B.", "plan": "p",
                 "challenges": "", "rounds": 1, "locks": ["Decide A.", "Decide B."]}]

    monkeypatch.setattr(ipa, "plan_gate", fake_plan_gate)
    res = tick(**_base_kwargs(env))
    assert res.get("status") == "held"
    hold = os.path.join(env["tasks"], f"{CARD}.hold")
    assert open(hold).read().strip() == (
        f"intake plan gate: needs-locks: 2 open question(s); full list in {CARD}.locks-needed.md")
    listing = open(os.path.join(env["tasks"], f"{CARD}.locks-needed.md")).read()
    assert "1. Decide A." in listing and "2. Decide B." in listing
