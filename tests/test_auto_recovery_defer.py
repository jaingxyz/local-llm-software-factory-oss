"""Tests: deferral when agent is running."""
import json
import os
from pathlib import Path
from unittest.mock import patch

from factory.runner.auto_recovery import _auto_recover


def _write_flags_on(tmp_path: Path) -> str:
    p = tmp_path / "factory-flags.yaml"
    p.write_text("auto_stall_recovery: on\nlearning_log: on\nengine: strands\n")
    return str(p)


def test_auto_recover_deferral_when_agent_running(tmp_path):
    """When a local agent is running, recovery logs deferral, reschedules, and exits 0."""
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    tasks_dir = str(tmp_path / "tasks")
    state_dir = str(tmp_path / "learn")
    os.makedirs(jobs_dir, exist_ok=True)
    os.makedirs(scripts_dir, exist_ok=True)
    os.makedirs(tasks_dir, exist_ok=True)

    flags_path = _write_flags_on(tmp_path)
    captured = []

    with patch("factory.runner.auto_recovery._is_local_agent_running", return_value=True):
        rc = _auto_recover(
            [
                "--card", "card-defer-e2e",
                "--round", "2",
                "--engine", "hermes",
                "--status", "aborted watchdog-timeout",
                "--jobs-dir", jobs_dir,
                "--scripts-dir", scripts_dir,
                "--tasks-dir", tasks_dir,
                "--state-dir", state_dir,
                "--flags-path", flags_path,
            ],
            runner=lambda cmd: captured.append(cmd),
        )

    assert rc == 0
    # Rescheduled cron call was made with delay "2m"
    assert len(captured) == 1
    cron_cmd = captured[0]
    assert "2m" in cron_cmd
    assert "fj-card-defer-e2e-r3" in cron_cmd

    # Deferral wrapper reschedules auto-recover itself (Finding 1)
    defer_wrapper = os.path.join(scripts_dir, "fj-card-defer-e2e-recover-r3.sh")
    assert os.path.exists(defer_wrapper)
    with open(defer_wrapper) as f:
        wrapper_content = f.read()
    assert "auto-recover" in wrapper_content
    assert "factory-job.sh" not in wrapper_content

    # Deferral logged in decision log
    log_path = os.path.join(state_dir, "decisions.jsonl")
    assert os.path.exists(log_path)
    with open(log_path) as f:
        rows = [json.loads(line) for line in f if line.strip()]
    assert len(rows) == 1
    assert rows[0]["row_type"] == "auto_deferral"
    assert rows[0]["card"] == "card-defer-e2e"
    assert rows[0]["round"] == 3

