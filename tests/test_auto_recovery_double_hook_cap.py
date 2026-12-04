"""Tests: a second hook call after a launch must not trip the retry cap."""
import os
from pathlib import Path
from unittest.mock import patch

from factory.runner.auto_recovery import _auto_recover


def test_double_hook_after_one_prior_retry_is_not_stuck(tmp_path):
    jobs = tmp_path / "jobs"; scripts = tmp_path / "scripts"
    tasks = tmp_path / "tasks"; state = tmp_path / "learn"
    for d in (jobs, scripts, tasks, state):
        d.mkdir()
    flags = tmp_path / "factory-flags.yaml"
    flags.write_text("auto_stall_recovery: on\nlearning_log: on\nengine: strands\n")
    card = "card-dh-cap"
    # One earlier auto retry already happened (round 2).
    Path(jobs, f"{card}.r2.note").write_text("# Auto-recovery note\nprior")
    args = [
        "--card", card, "--round", "2", "--engine", "hermes",
        "--status", "aborted stalled",
        "--jobs-dir", str(jobs), "--scripts-dir", str(scripts),
        "--tasks-dir", str(tasks), "--state-dir", str(state),
        "--flags-path", str(flags),
    ]
    captured = []
    with patch("factory.runner.auto_recovery._is_local_agent_running", return_value=False):
        rc1 = _auto_recover(args, runner=lambda c: captured.append(c))
        rc2 = _auto_recover(args, runner=lambda c: captured.append(c))
    assert rc1 == 0 and rc2 == 0
    assert not os.path.exists(tasks / f"{card}.failed")
    launches = [c for c in captured if "cron" in " ".join(map(str, c))]
    assert len(launches) == 1
