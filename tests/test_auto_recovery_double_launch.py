"""Tests: double launch prevention for round N+1."""
import json
import os
from pathlib import Path
from unittest.mock import patch

from factory.runner.auto_recovery import (
    _auto_recover,
    is_already_launched,
)


def _write_flags_on(tmp_path: Path) -> str:
    p = tmp_path / "factory-flags.yaml"
    p.write_text("auto_stall_recovery: on\nlearning_log: on\nengine: strands\n")
    return str(p)


def test_is_already_launched_status_file(tmp_path):
    """Status file for round N+1 signals already launched."""
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    os.makedirs(jobs_dir, exist_ok=True)
    os.makedirs(scripts_dir, exist_ok=True)

    assert not is_already_launched("card-dl-1", 2, jobs_dir, scripts_dir)
    with open(os.path.join(jobs_dir, "card-dl-1.r2.status"), "w") as f:
        f.write("running\n")
    assert is_already_launched("card-dl-1", 2, jobs_dir, scripts_dir)


def test_is_already_launched_note_or_wrapper(tmp_path):
    """Note file or wrapper script signals already launched."""
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    os.makedirs(jobs_dir, exist_ok=True)
    os.makedirs(scripts_dir, exist_ok=True)

    with open(os.path.join(jobs_dir, "card-dl-2.r2.note"), "w") as f:
        f.write("note\n")
    assert is_already_launched("card-dl-2", 2, jobs_dir, scripts_dir)

    os.remove(os.path.join(jobs_dir, "card-dl-2.r2.note"))
    assert not is_already_launched("card-dl-2", 2, jobs_dir, scripts_dir)

    with open(os.path.join(scripts_dir, "fj-card-dl-2-strands-r2.sh"), "w") as f:
        f.write("#!/bin/bash\n")
    assert is_already_launched("card-dl-2", 2, jobs_dir, scripts_dir)


def test_is_already_launched_decision_log(tmp_path):
    """auto_retry row in decision log signals already launched."""
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    state_dir = str(tmp_path / "learn")
    os.makedirs(jobs_dir, exist_ok=True)
    os.makedirs(scripts_dir, exist_ok=True)
    os.makedirs(state_dir, exist_ok=True)

    log_path = os.path.join(state_dir, "decisions.jsonl")
    with open(log_path, "w") as f:
        f.write(json.dumps({"row_type": "auto_retry", "card": "card-dl-3", "round": 2}) + "\n")

    assert is_already_launched("card-dl-3", 2, jobs_dir, scripts_dir, state_dir=state_dir)
    assert not is_already_launched("card-dl-3", 3, jobs_dir, scripts_dir, state_dir=state_dir)


def test_watchdog_and_fin_hooks_do_not_double_launch(tmp_path):
    """Consecutive calls from watchdog and fin hooks launch only once."""
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    tasks_dir = str(tmp_path / "tasks")
    state_dir = str(tmp_path / "learn")
    os.makedirs(jobs_dir, exist_ok=True)
    os.makedirs(scripts_dir, exist_ok=True)
    os.makedirs(tasks_dir, exist_ok=True)

    flags_path = _write_flags_on(tmp_path)
    captured = []

    args = [
        "--card", "card-double-hook", "--round", "1",
        "--engine", "hermes", "--status", "aborted stalled",
        "--jobs-dir", jobs_dir, "--scripts-dir", scripts_dir,
        "--tasks-dir", tasks_dir, "--state-dir", state_dir,
        "--flags-path", flags_path,
    ]

    with patch("factory.runner.auto_recovery._is_local_agent_running", return_value=False):
        # Call 1 (from watchdog)
        rc1 = _auto_recover(args, runner=lambda cmd: captured.append(cmd))
        assert rc1 == 0
        assert len(captured) == 1

        # Call 2 (from fin trap right after watchdog)
        rc2 = _auto_recover(args, runner=lambda cmd: captured.append(cmd))
        assert rc2 == 0
        # No second cron command was scheduled
        assert len(captured) == 1
