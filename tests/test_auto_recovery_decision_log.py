"""Tests: decision-log integration."""
import json
import os
from pathlib import Path

from factory.runner.auto_recovery import (
    RecoveryPlan,
    EscalationPlan,
    _log_auto_retry,
    _log_escalation,
    _log_deferral,
)


def _make_jobs_dir(tmp_path: Path) -> str:
    jobs_dir = str(tmp_path / "jobs")
    os.makedirs(jobs_dir, exist_ok=True)
    return jobs_dir


def test_log_auto_retry_writes_to_decision_log(tmp_path):
    """_log_auto_retry appends a row with card, round, reason, engine."""
    plan = RecoveryPlan(
        card="card-040", prev_round=1, next_round=2,
        engine="strands", stall_status="aborted stalled",
    )
    _log_auto_retry(plan, state_dir=str(tmp_path / "learn"))
    log_path = os.path.join(str(tmp_path / "learn"), "decisions.jsonl")
    assert os.path.exists(log_path)
    with open(log_path) as f:
        lines = [l.strip() for l in f if l.strip()]
    row = json.loads(lines[-1])
    assert row.get("row_type") == "auto_retry"
    assert row.get("card") == "card-040"
    assert row.get("round") == 2
    assert row.get("engine") == "strands"
    assert row.get("reason") == "aborted stalled"


def test_log_escalation_writes_to_decision_log(tmp_path):
    """_log_escalation appends a row with card, round, reason, engine."""
    plan = EscalationPlan(
        card="card-041", round=3, engine="hermes",
        reason="retry cap exceeded", retries_so_far=2,
    )
    _log_escalation(plan, state_dir=str(tmp_path / "learn"))
    log_path = os.path.join(str(tmp_path / "learn"), "decisions.jsonl")
    with open(log_path) as f:
        lines = [l.strip() for l in f if l.strip()]
    row = json.loads(lines[-1])
    assert row.get("row_type") == "auto_escalation"
    assert row.get("card") == "card-041"
    assert row.get("round") == 3
    assert row.get("engine") == "hermes"
    assert row.get("reason") == "retry cap exceeded"


def test_log_deferral_writes_to_decision_log(tmp_path):
    """_log_deferral appends a row with card, round, reason, engine."""
    plan = RecoveryPlan(
        card="card-043", prev_round=2, next_round=3,
        engine="strands", stall_status="stalled",
    )
    _log_deferral(plan, state_dir=str(tmp_path / "learn"))
    log_path = os.path.join(str(tmp_path / "learn"), "decisions.jsonl")
    with open(log_path) as f:
        lines = [l.strip() for l in f if l.strip()]
    row = json.loads(lines[-1])
    assert row.get("row_type") == "auto_deferral"
    assert row.get("card") == "card-043"
    assert row.get("round") == 3
    assert row.get("engine") == "strands"
    assert row.get("reason") == "local agent running"
