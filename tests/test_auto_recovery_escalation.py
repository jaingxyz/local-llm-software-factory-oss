"""Tests: escalation (webhook+kanban) and retry cap."""
import os
from pathlib import Path
from unittest.mock import patch

from factory.runner.auto_recovery import (
    _count_auto_retries,
    check_retry_cap,
    EscalationPlan,
    _escalate_stuck,
)


def _make_jobs_dir(tmp_path: Path) -> str:
    jobs_dir = str(tmp_path / "jobs")
    os.makedirs(jobs_dir, exist_ok=True)
    return jobs_dir


def test_escalate_stuck_calls_factory_report_and_kanban(tmp_path):
    """Escalation calls factory-report.sh <card> needs-action stuck; the retired kanban sync is not run (factory-61)."""
    tasks_dir = str(tmp_path / "tasks")
    captured = []
    _escalate_stuck(
        card="card-070",
        reason="retry cap exceeded (2 retries)",
        retries=2,
        tasks_dir=tasks_dir,
        runner=lambda cmd: captured.append(cmd),
    )

    # Check that <card>.failed marker was created
    failed_marker = os.path.join(tasks_dir, "card-070.failed")
    assert os.path.exists(failed_marker)
    with open(failed_marker) as f:
        assert "blocked/stuck" in f.read()

    # Check commands
    assert len(captured) == 1
    # First call: factory-report.sh <card> needs-action <msg>
    report_cmd = captured[0]
    assert report_cmd[1] == "card-070"
    assert report_cmd[2] == "needs-action"
    assert "stuck: retry cap exceeded" in report_cmd[3]

    # factory-61: no factory-kanban-sync.sh call (retired mirror would clobber a live claim)
    assert not any("factory-kanban-sync" in c[0] for c in captured)


def test_check_retry_cap_at_cap_calls_escalation(tmp_path):
    """2 retries => EscalationPlan + escalation happens."""
    jobs_dir = _make_jobs_dir(tmp_path)
    tasks_dir = str(tmp_path / "tasks")
    state_dir = str(tmp_path / "learn")

    # Create 2 auto-recovery notes (2 retries)
    Path(jobs_dir, "card-071.r1.note").write_text("# Auto-recovery note\nnote1")
    Path(jobs_dir, "card-071.r2.note").write_text("# Auto-recovery note\nnote2")

    captured = []
    esc = check_retry_cap(
        "card-071",
        jobs_dir=jobs_dir,
        tasks_dir=tasks_dir,
        state_dir=state_dir,
        runner=lambda cmd: captured.append(cmd),
    )
    assert isinstance(esc, EscalationPlan)
    assert esc.card == "card-071"
    assert esc.retries_so_far == 2
    assert len(captured) == 1


def test_check_retry_cap_under_limit_no_escalation(tmp_path):
    """1 retry => no EscalationPlan, no escalation."""
    jobs_dir = _make_jobs_dir(tmp_path)
    tasks_dir = str(tmp_path / "tasks")
    state_dir = str(tmp_path / "learn")
    Path(jobs_dir, "card-072.r1.note").write_text("# Auto-recovery note\nnote1")

    captured = []
    esc = check_retry_cap(
        "card-072",
        jobs_dir=jobs_dir,
        tasks_dir=tasks_dir,
        state_dir=state_dir,
        runner=lambda cmd: captured.append(cmd),
    )
    assert esc is None
    assert len(captured) == 0


def test_check_retry_cap_already_escalated_no_duplicate(tmp_path):
    """Already escalated card does not re-send reports."""
    jobs_dir = _make_jobs_dir(tmp_path)
    tasks_dir = str(tmp_path / "tasks")
    state_dir = str(tmp_path / "learn")
    os.makedirs(tasks_dir, exist_ok=True)
    Path(tasks_dir, "card-073.failed").write_text("blocked/stuck\n")
    Path(jobs_dir, "card-073.r1.note").write_text("# Auto-recovery note\nnote1")
    Path(jobs_dir, "card-073.r2.note").write_text("# Auto-recovery note\nnote2")

    captured = []
    esc = check_retry_cap(
        "card-073",
        jobs_dir=jobs_dir,
        tasks_dir=tasks_dir,
        state_dir=state_dir,
        runner=lambda cmd: captured.append(cmd),
    )
    assert isinstance(esc, EscalationPlan)
    assert len(captured) == 0
