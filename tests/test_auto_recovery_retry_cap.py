"""Tests: retry cap + escalation."""
import os
from pathlib import Path
from unittest.mock import patch

from factory.runner.auto_recovery import (
    _count_auto_retries,
    check_retry_cap,
    EscalationPlan,
)


def _make_jobs_dir(tmp_path: Path) -> str:
    jobs_dir = str(tmp_path / "jobs")
    os.makedirs(jobs_dir, exist_ok=True)
    return jobs_dir


def test_count_auto_retries_zero(tmp_path):
    """No notes => count is 0."""
    jobs_dir = _make_jobs_dir(tmp_path)
    assert _count_auto_retries("card-030", jobs_dir) == 0


def test_count_auto_retries_counts_auto_notes_only(tmp_path):
    """Existing auto-recovery .note files are counted; manual notes ignored."""
    jobs_dir = _make_jobs_dir(tmp_path)
    # 2 auto notes, 1 manual note
    Path(jobs_dir, "card-031.r1.note").write_text("# Auto-recovery note\nnote1")
    Path(jobs_dir, "card-031.r2.note").write_text("# Auto-recovery note\nnote2")
    Path(jobs_dir, "card-031.r3.note").write_text("Manual hand-written note")
    assert _count_auto_retries("card-031", jobs_dir) == 2


def test_count_auto_retries_ignores_other_cards(tmp_path):
    """Only notes for the target card are counted."""
    jobs_dir = _make_jobs_dir(tmp_path)
    Path(jobs_dir, "other-card.r1.note").write_text("# Auto-recovery note\nnote")
    Path(jobs_dir, "card-032.r1.note").write_text("# Auto-recovery note\nnote")
    assert _count_auto_retries("card-032", jobs_dir) == 1


def test_check_retry_cap_under_limit(tmp_path):
    """1 retry => no escalation."""
    jobs_dir = _make_jobs_dir(tmp_path)
    state_dir = str(tmp_path / "learn")
    Path(jobs_dir, "card-033.r1.note").write_text("# Auto-recovery note\nnote")
    assert check_retry_cap("card-033", jobs_dir, state_dir=state_dir) is None


def test_check_retry_cap_at_cap(tmp_path):
    """2 retries => EscalationPlan returned (mocked subprocess)."""
    jobs_dir = _make_jobs_dir(tmp_path)
    tasks_dir = str(tmp_path / "tasks")
    state_dir = str(tmp_path / "learn")
    Path(jobs_dir, "card-034.r1.note").write_text("# Auto-recovery note\nnote1")
    Path(jobs_dir, "card-034.r2.note").write_text("# Auto-recovery note\nnote2")

    captured = []
    esc = check_retry_cap(
        "card-034",
        jobs_dir=jobs_dir,
        tasks_dir=tasks_dir,
        state_dir=state_dir,
        runner=lambda cmd: captured.append(cmd),
    )
    assert isinstance(esc, EscalationPlan)
    assert esc.card == "card-034"
    assert esc.retries_so_far == 2
    assert len(captured) == 1  # report only; the retired kanban sync is no longer run (factory-61)


def test_check_retry_cap_no_notes(tmp_path):
    """No notes => no escalation."""
    jobs_dir = _make_jobs_dir(tmp_path)
    state_dir = str(tmp_path / "learn")
    assert check_retry_cap("card-035", jobs_dir, state_dir=state_dir) is None


def test_count_auto_retries_from_decision_log(tmp_path):
    """Retries are also counted from auto_retry rows in decision log (Finding 5)."""
    import json
    jobs_dir = _make_jobs_dir(tmp_path)
    state_dir = str(tmp_path / "learn")
    os.makedirs(state_dir, exist_ok=True)
    dec_path = os.path.join(state_dir, "decisions.jsonl")
    with open(dec_path, "w") as f:
        f.write(json.dumps({"row_type": "auto_retry", "card": "card-log-retry", "round": 2}) + "\n")
        f.write(json.dumps({"row_type": "auto_retry", "card": "card-log-retry", "round": 3}) + "\n")
        f.write(json.dumps({"row_type": "auto_retry", "card": "other-card", "round": 2}) + "\n")
    assert _count_auto_retries("card-log-retry", jobs_dir, state_dir=state_dir) == 2

