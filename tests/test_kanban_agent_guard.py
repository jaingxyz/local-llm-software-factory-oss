"""Tests: One local agent guard."""
from factory.kanban.orchestrator import is_local_agent_running


def test_agent_guard_detects_running_process():
    # Simulated pgrep finding a running factory-job.sh with PID 99999
    def fake_runner(cmd):
        return type("P", (), {"stdout": "99999\n", "returncode": 0})()

    assert is_local_agent_running(runner=fake_runner)


def test_agent_guard_excludes_calling_pid():
    def fake_runner(cmd):
        return type("P", (), {"stdout": "12345\n", "returncode": 0})()

    # Calling PID matches matching process => no other agent running
    assert not is_local_agent_running(calling_pid=12345, runner=fake_runner)


def test_agent_guard_no_matching_process():
    def fake_runner(cmd):
        return type("P", (), {"stdout": "", "returncode": 1})()

    assert not is_local_agent_running(runner=fake_runner)


def test_agent_guard_fails_closed_on_error():
    def broken_runner(cmd):
        raise RuntimeError("ps / pgrep failure")

    # Must fail closed => return True
    assert is_local_agent_running(runner=broken_runner)


def test_agent_guard_fails_closed_on_rc_error():
    def fake_runner(cmd):
        return type("P", (), {"stdout": "pgrep: invalid option\n", "returncode": 2})()

    # pgrep rc=2/3 => fail closed
    assert is_local_agent_running(runner=fake_runner)


def test_agent_guard_uses_injected_runner_for_ps():
    calls = []

    def tracking_runner(cmd):
        calls.append(cmd[0])
        if cmd[0] == "pgrep":
            return type("P", (), {"stdout": "500\n", "returncode": 0})()
        if cmd[0] == "ps":
            return type("P", (), {"stdout": "500 1 factory-job.sh factory-01\n", "returncode": 0})()
        return type("P", (), {"stdout": "", "returncode": 0})()

    # Matches card process -> excluded
    assert not is_local_agent_running(card="factory-01", runner=tracking_runner)
    assert "pgrep" in calls
    assert "ps" in calls
