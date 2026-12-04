"""Tests: end-to-end flow and auto-recovery cycle."""
import json
import os
from pathlib import Path
from unittest.mock import patch

from factory.runner.auto_recovery import (
    _auto_recover,
    decide,
    write_note,
    RecoveryPlan,
)


def _write_flags_on(tmp_path: Path) -> str:
    p = tmp_path / "factory-flags.yaml"
    p.write_text("auto_stall_recovery: on\nlearning_log: on\nengine: strands\n")
    return str(p)


def test_auto_recover_e2e_flag_on_success(tmp_path):
    """Full _auto_recover pipeline with flag on: decide -> cap -> guard -> note -> launch."""
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    tasks_dir = str(tmp_path / "tasks")
    state_dir = str(tmp_path / "learn")
    os.makedirs(jobs_dir, exist_ok=True)
    os.makedirs(scripts_dir, exist_ok=True)
    os.makedirs(tasks_dir, exist_ok=True)

    flags_path = _write_flags_on(tmp_path)
    captured = []

    with patch("factory.runner.auto_recovery._is_local_agent_running", return_value=False):
        rc = _auto_recover(
            [
                "--card", "card-full-e2e",
                "--round", "1",
                "--engine", "hermes",
                "--status", "aborted stalled",
                "--jobs-dir", jobs_dir,
                "--scripts-dir", scripts_dir,
                "--tasks-dir", tasks_dir,
                "--state-dir", state_dir,
                "--flags-path", flags_path,
            ],
            runner=lambda cmd: captured.append(cmd),
        )

    assert rc == 0
    note_path = os.path.join(jobs_dir, "card-full-e2e.r2.note")
    assert os.path.exists(note_path)

    assert len(captured) == 1
    cron_cmd = captured[0]
    assert "fj-card-full-e2e-r2" in cron_cmd
    wrapper_path = os.path.join(scripts_dir, "fj-card-full-e2e-strands-r2.sh")
    assert os.path.exists(wrapper_path)

    log_path = os.path.join(state_dir, "decisions.jsonl")
    assert os.path.exists(log_path)
    with open(log_path) as f:
        rows = [json.loads(line) for line in f if line.strip()]
    assert len(rows) == 1
    assert rows[0]["row_type"] == "auto_retry"
    assert rows[0]["card"] == "card-full-e2e"
    assert rows[0]["round"] == 2
    assert rows[0]["engine"] == "strands"
    assert rows[0]["reason"] == "aborted stalled"


def test_auto_recover_escalates_on_third_failure(tmp_path):
    """3rd failure triggers escalation (exit 3, reports sent)."""
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    tasks_dir = str(tmp_path / "tasks")
    state_dir = str(tmp_path / "learn")
    os.makedirs(jobs_dir, exist_ok=True)
    os.makedirs(scripts_dir, exist_ok=True)
    os.makedirs(tasks_dir, exist_ok=True)

    Path(jobs_dir, "card-esc-e2e.r1.note").write_text("# Auto-recovery note\nnote1")
    Path(jobs_dir, "card-esc-e2e.r2.note").write_text("# Auto-recovery note\nnote2")

    flags_path = _write_flags_on(tmp_path)
    captured = []

    rc = _auto_recover(
        [
            "--card", "card-esc-e2e",
            "--round", "2",
            "--engine", "hermes",
            "--status", "aborted stalled",
            "--jobs-dir", jobs_dir,
            "--scripts-dir", scripts_dir,
            "--tasks-dir", tasks_dir,
            "--state-dir", state_dir,
            "--flags-path", flags_path,
        ],
        runner=lambda cmd: captured.append(cmd),
    )

    assert rc == 3
    assert os.path.exists(os.path.join(tasks_dir, "card-esc-e2e.failed"))
    assert len(captured) == 1  # report only; the retired kanban sync is no longer run (factory-61)


def test_e2e_flow_with_review_findings(tmp_path):
    """End-to-end: note includes markdown review findings."""
    jobs_dir = str(tmp_path / "jobs")
    state_dir = str(tmp_path / "learn")
    os.makedirs(jobs_dir, exist_ok=True)
    review_path = os.path.join(jobs_dir, "card-e2e-2.r5.review.md")
    with open(review_path, "w") as f:
        f.write("# Review\n\n1. **BLOCKING:** fix import\n2. **MAJOR:** update config\n3. **MINOR:** rename var\n")

    flags_path = _write_flags_on(tmp_path)
    plan = decide(
        card="card-e2e-2", round=5, engine="hermes",
        status="aborted stalled",
        jobs_dir=jobs_dir,
        tasks_dir=str(tmp_path / "tasks"),
        flags_path=flags_path,
    )
    assert isinstance(plan, RecoveryPlan)
    note_path = write_note(plan, jobs_dir, jobs_dir, state_dir=state_dir)
    with open(note_path) as f:
        content = f.read()
    assert "BLOCKING" in content
    assert "MAJOR" in content
    assert "MINOR" in content
