"""Tests: launch() with an injected runner."""
import os
from pathlib import Path

from factory.runner.auto_recovery import (
    RecoveryPlan,
    launch,
)


def _make_jobs_dir(tmp_path: Path) -> str:
    jobs_dir = str(tmp_path / "jobs")
    os.makedirs(jobs_dir, exist_ok=True)
    return jobs_dir


def test_launch_writes_script_to_scripts_dir(tmp_path):
    """launch() writes wrapper to scripts_dir, not ~/.hermes/scripts."""
    jobs_dir = _make_jobs_dir(tmp_path)
    scripts_dir = str(tmp_path / "scripts")
    state_dir = str(tmp_path / "learn")
    os.makedirs(scripts_dir, exist_ok=True)

    plan = RecoveryPlan(
        card="card-060", prev_round=2, next_round=3,
        engine="strands", stall_status="aborted",
    )

    captured = []
    def runner(cmd):
        captured.append(cmd)

    launch(plan, jobs_dir, scripts_dir, runner=runner, state_dir=state_dir)
    assert len(captured) == 1
    cmd = captured[0]
    expected_wrapper = "fj-card-060-strands-r3.sh"
    assert cmd == [
        "hermes", "cron", "create", "1m",
        "--name", "fj-card-060-r3",
        "--no-agent",
        "--script", expected_wrapper,
        "--repeat", "1",
        "--deliver", "local",
    ]
    wrapper_path = os.path.join(scripts_dir, expected_wrapper)
    assert os.path.exists(wrapper_path)


def test_launch_script_calls_factory_job_sh(tmp_path):
    """The wrapper script detaches factory-run-round.sh -> factory-job.sh <card> strands <N> (factory-63)."""
    jobs_dir = _make_jobs_dir(tmp_path)
    scripts_dir = str(tmp_path / "scripts")
    state_dir = str(tmp_path / "learn")
    os.makedirs(scripts_dir, exist_ok=True)

    plan = RecoveryPlan(
        card="card-061", prev_round=2, next_round=3,
        engine="strands", stall_status="aborted",
    )

    captured = []
    launch(plan, jobs_dir, scripts_dir, runner=lambda cmd: captured.append(cmd), state_dir=state_dir)
    wrapper_path = os.path.join(scripts_dir, "fj-card-061-strands-r3.sh")
    with open(wrapper_path) as f:
        content = f.read()

    assert ('exec "$HOME/.hermes/bin/factory-detach.sh" fj-card-061-strands-r3 /bin/bash '
            '"$HOME/.hermes/bin/factory-run-round.sh" card-061 strands 3\n') in content
    assert os.access(wrapper_path, os.X_OK)


def test_launch_cron_name_no_double_prefix(tmp_path):
    """Cron name does not double to fj-fj-."""
    jobs_dir = _make_jobs_dir(tmp_path)
    scripts_dir = str(tmp_path / "scripts")
    state_dir = str(tmp_path / "learn")
    os.makedirs(scripts_dir, exist_ok=True)

    plan = RecoveryPlan(
        card="card-062", prev_round=1, next_round=2,
        engine="strands", stall_status="aborted",
    )

    captured = []
    launch(plan, jobs_dir, scripts_dir, runner=lambda cmd: captured.append(cmd), state_dir=state_dir)
    cmd = captured[0]
    name_idx = cmd.index("--name")
    assert cmd[name_idx + 1] == "fj-card-062-r2"
    assert not cmd[name_idx + 1].startswith("fj-fj-")
