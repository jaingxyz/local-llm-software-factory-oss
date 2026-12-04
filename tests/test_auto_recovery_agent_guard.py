"""Tests: single-local-agent guard."""
import os
from unittest.mock import patch

from factory.runner.auto_recovery import (
    _is_local_agent_running,
    refuse_if_agent_running,
)


def test_refuse_if_agent_running_false_when_none():
    """No processes running => returns False (not refused)."""
    with patch("factory.runner.auto_recovery.subprocess.run") as mock_run:
        mock_run.return_value = type("Result", (), {"returncode": 1, "stdout": ""})()
        assert not refuse_if_agent_running()


def test_refuse_if_agent_running_true_when_other_running():
    """Another process running => returns True (refused)."""
    with patch("factory.runner.auto_recovery.subprocess.run") as mock_run:
        # 99999 is definitely not our PID or parent PID
        mock_run.return_value = type("Result", (), {"returncode": 0, "stdout": "99999\n"})()
        assert refuse_if_agent_running()


def test_is_local_agent_running_excludes_self():
    """When matching PID is our own calling PID, it is excluded => returns False."""
    with patch("factory.runner.auto_recovery.subprocess.run") as mock_run:
        my_pid = os.getpid()
        mock_run.return_value = type("Result", (), {"returncode": 0, "stdout": f"{my_pid}\n"})()
        assert not _is_local_agent_running()


def test_is_local_agent_running_exception_returns_true():
    """Exception during check => returns True (fail closed, Finding 7)."""
    with patch("factory.runner.auto_recovery.subprocess.run",
               side_effect=RuntimeError("fail")):
        assert _is_local_agent_running()
