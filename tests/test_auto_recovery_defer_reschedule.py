"""Tests: deferral reschedule invokes auto-recover (Finding 1)."""
import os
import shlex
from pathlib import Path
from unittest.mock import patch

from factory.flags import REPO_ROOT
from factory.runner.auto_recovery import (
    RecoveryPlan,
    _auto_recover,
    _reschedule_deferral,
)


def _write_flags_on(tmp_path: Path) -> str:
    p = tmp_path / "factory-flags.yaml"
    p.write_text("auto_stall_recovery: on\nlearning_log: on\nengine: strands\n")
    return str(p)


def test_reschedule_deferral_creates_recover_wrapper(tmp_path):
    """_reschedule_deferral writes fj-<card>-recover-r<N>.sh running auto-recover."""
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    os.makedirs(jobs_dir, exist_ok=True)
    os.makedirs(scripts_dir, exist_ok=True)

    plan = RecoveryPlan(
        card="card-def-resched",
        prev_round=1,
        next_round=2,
        engine="strands",
        stall_status="aborted stalled",
    )
    captured = []
    _reschedule_deferral(
        plan, jobs_dir, scripts_dir, runner=lambda c: captured.append(c),
    )

    assert len(captured) == 1
    cron_cmd = captured[0]
    assert "2m" in cron_cmd
    assert "fj-card-def-resched-recover-r2.sh" in cron_cmd

    wrapper_path = os.path.join(scripts_dir, "fj-card-def-resched-recover-r2.sh")
    assert os.path.exists(wrapper_path)
    with open(wrapper_path) as f:
        content = f.read()

    assert "auto-recover" in content
    assert "card-def-resched" in content
    assert 'rm -f "$0"' in content
    # Does NOT call factory-job.sh directly:
    assert "factory-job.sh" not in content


def test_deferral_then_execution_writes_note_and_launches(tmp_path):
    """When deferred recovery runs without active agent, it writes note and launches."""
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    tasks_dir = str(tmp_path / "tasks")
    state_dir = str(tmp_path / "learn")
    flags_path = _write_flags_on(tmp_path)
    os.makedirs(jobs_dir, exist_ok=True)
    os.makedirs(scripts_dir, exist_ok=True)
    os.makedirs(tasks_dir, exist_ok=True)

    args = [
        "--card", "card-def-flow",
        "--round", "1",
        "--engine", "hermes",
        "--status", "aborted stalled",
        "--jobs-dir", jobs_dir,
        "--scripts-dir", scripts_dir,
        "--tasks-dir", tasks_dir,
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ]

    captured = []
    # Step 1: Agent running -> defers
    with patch("factory.runner.auto_recovery._is_local_agent_running", return_value=True):
        rc = _auto_recover(args, runner=lambda c: captured.append(c))
        assert rc == 0
        assert len(captured) == 1
        assert "2m" in captured[0]
        # Note not written yet!
        note_path = os.path.join(jobs_dir, "card-def-flow.r2.note")
        assert not os.path.exists(note_path)

    # Step 2: 2 minutes later, cron runs and removes recover wrapper
    recover_wrapper = os.path.join(scripts_dir, "fj-card-def-flow-recover-r2.sh")
    assert os.path.exists(recover_wrapper)
    os.unlink(recover_wrapper)  # Simulates rm -f "$0"

    # Step 3: Agent now free -> launches round 2
    captured.clear()
    with patch("factory.runner.auto_recovery._is_local_agent_running", return_value=False):
        rc = _auto_recover(args, runner=lambda c: captured.append(c))
        assert rc == 0
        assert len(captured) == 1
        assert "1m" in captured[0]
        assert "fj-card-def-flow-strands-r2.sh" in captured[0]
        # Note is now written!
        assert os.path.exists(note_path)


def test_reschedule_deferral_cds_sets_pythonpath_and_quotes_args(tmp_path):
    """Deferral wrapper cds to REPO_ROOT, sets PYTHONPATH, and shlex.quotes all args."""
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    os.makedirs(jobs_dir, exist_ok=True)
    os.makedirs(scripts_dir, exist_ok=True)

    status_with_specials = 'aborted rc=1 (error: "unexpected token" & bad $VAR)'
    plan = RecoveryPlan(
        card="card-quote",
        prev_round=1,
        next_round=2,
        engine="strands",
        stall_status=status_with_specials,
    )
    _reschedule_deferral(
        plan, jobs_dir, scripts_dir, tasks_dir=str(tmp_path / "tasks"),
        runner=lambda c: None,
    )

    wrapper_path = os.path.join(scripts_dir, "fj-card-quote-recover-r2.sh")
    assert os.path.exists(wrapper_path)
    with open(wrapper_path) as f:
        content = f.read()

    assert f"cd {shlex.quote(REPO_ROOT)}" in content
    assert f'export PYTHONPATH="{shlex.quote(REPO_ROOT)}:${{PYTHONPATH:-}}"' in content
    assert shlex.quote(status_with_specials) in content
    assert "auto-recover" in content
