"""Tests: single-local-agent guard process-tree walking (Finding 2)."""
import os
from unittest.mock import patch

from factory.runner.auto_recovery import (
    _is_local_agent_running,
    refuse_if_agent_running,
)


def test_guard_excludes_calling_pid_descendants():
    """Descendants of calling_pid (watchdog, hermes chat) are excluded."""
    # Process table:
    # 100: factory-job.sh card-1 hermes 1 (calling_pid)
    # 101: watchdog subshell (child of 100)
    # 102: hermes chat (child of 100)
    mock_table = {
        100: (1, "bash factory-job.sh card-1 hermes 1"),
        101: (100, "bash factory-job.sh card-1 hermes 1"),
        102: (100, "hermes chat --query-file prompt.txt"),
    }
    with patch("factory.runner.auto_recovery.subprocess.run") as mock_run:
        # pgrep returns 100, 101, 102
        mock_run.return_value = type("Result", (), {"returncode": 0, "stdout": "100\n101\n102\n"})()
        with patch("factory.runner.auto_recovery._get_process_table", return_value=mock_table):
            # With calling_pid=100 and card='card-1', all processes belong to this card's tree
            assert not refuse_if_agent_running(calling_pid=100, card="card-1")


def test_guard_refuses_when_other_card_running():
    """When another card is running, the guard returns True (defers)."""
    # 100: this card (calling_pid)
    # 200: another card's factory-job.sh
    mock_table = {
        100: (1, "bash factory-job.sh card-1 hermes 1"),
        200: (1, "bash factory-job.sh other-card hermes 1"),
    }
    with patch("factory.runner.auto_recovery.subprocess.run") as mock_run:
        mock_run.return_value = type("Result", (), {"returncode": 0, "stdout": "100\n200\n"})()
        with patch("factory.runner.auto_recovery._get_process_table", return_value=mock_table):
            assert refuse_if_agent_running(calling_pid=100, card="card-1")


def test_guard_excludes_processes_matching_card_name():
    """Any process whose command contains this card is excluded even without calling_pid."""
    mock_table = {
        105: (1, "hermes chat --query-file /tmp/card-match.r1.prompt"),
    }
    with patch("factory.runner.auto_recovery.subprocess.run") as mock_run:
        mock_run.return_value = type("Result", (), {"returncode": 0, "stdout": "105\n"})()
        with patch("factory.runner.auto_recovery._get_process_table", return_value=mock_table):
            assert not refuse_if_agent_running(calling_pid=None, card="card-match")


def test_guard_counts_other_card_sharing_non_1_parent():
    """When this card and another card share a non-1 parent, other card's agent is counted."""
    # 50: hermes daemon (parent of both cards, non-1)
    # 100: factory-job.sh card-1 hermes 1 (calling_pid, child of 50)
    # 101: watchdog subshell for card-1 (child of 100)
    # 200: factory-job.sh other-card hermes 1 (child of 50)
    # 201: strands_session.py for other-card (child of 200)
    mock_table = {
        50: (1, "hermes daemon"),
        100: (50, "bash factory-job.sh card-1 hermes 1"),
        101: (100, "bash factory-job.sh card-1 hermes 1"),
        200: (50, "bash factory-job.sh other-card hermes 1"),
        201: (200, "python strands_session.py /tmp/wt prompt.txt"),
    }
    with patch("factory.runner.auto_recovery.subprocess.run") as mock_run:
        # pgrep returns all 4 processes
        mock_run.return_value = type("Result", (), {"returncode": 0, "stdout": "100\n101\n200\n201\n"})()
        with patch("factory.runner.auto_recovery._get_process_table", return_value=mock_table):
            # Guard must NOT exclude 200 or 201; other card's agent is running => return True (refuse/defer)
            assert refuse_if_agent_running(calling_pid=100, card="card-1")
