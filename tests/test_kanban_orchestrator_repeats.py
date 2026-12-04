"""Tests: No repeat actions, merge failure backoff, and strands failure handling."""
import os
from pathlib import Path

from factory.kanban.orchestrator import tick
from factory.learn.decisions import DecisionStore


def _setup_env(tmp_path: Path):
    tasks_dir = str(tmp_path / "tasks")
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    flags_path = str(tmp_path / "flags.yaml")
    state_dir = str(tmp_path / "learn")
    for d in (tasks_dir, jobs_dir, scripts_dir, state_dir):
        os.makedirs(d, exist_ok=True)
    with open(flags_path, "w") as f:
        f.write("kanban_orchestrator: true\nauto_stall_recovery: true\nlearning_log: on\n")
    return tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir


def test_no_repeat_escalation_when_already_blocked(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_env(tmp_path)
    card = "factory-09"
    with open(os.path.join(tasks_dir, f"{card}.md"), "w") as f:
        f.write(f"#{card}\n")
    with open(os.path.join(jobs_dir, f"{card}.r1.status"), "w") as f:
        f.write("aborted stalled engine=hermes\n")
    # Marker already present
    with open(os.path.join(tasks_dir, f"{card}.failed"), "w") as f:
        f.write("stuck\n")

    report_calls = []

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "create" in cmd:
            return type("P", (), {"stdout": '{"id": "t_09"}', "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": '[{"id": "t_09", "title": "factory-09", "status": "blocked"}]', "returncode": 0})()
        if "cron" in cmd:
            return type("P", (), {"stdout": "", "returncode": 0})()
        if "pgrep" in cmd:
            return type("P", (), {"stdout": "", "returncode": 1})()
        return type("P", (), {"stdout": "ok", "returncode": 0})()

    tick(
        tasks_dir=tasks_dir,
        jobs_dir=jobs_dir,
        scripts_dir=scripts_dir,
        flags_path=flags_path,
        state_dir=state_dir,
        runner=fake_runner,
        report_runner=lambda cmd: report_calls.append(cmd),
        merged_cards_override=set(),
    )

    # Should NOT send duplicate report or write duplicate escalation row
    needs_action_reports = [cmd for cmd in report_calls if len(cmd) > 2 and cmd[2] == "needs-action"]
    assert len(needs_action_reports) == 0
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    esc_rows = [r for r in store.read_all() if r.get("action") == "escalation"]
    assert len(esc_rows) == 0


def test_strands_failure_with_auto_recovery_on_moves_to_blocked(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_env(tmp_path)
    card = "factory-10"
    with open(os.path.join(tasks_dir, f"{card}.md"), "w") as f:
        f.write(f"#{card}\n")
    with open(os.path.join(jobs_dir, f"{card}.r1.status"), "w") as f:
        f.write("failed empty round engine=strands rc=0\n")

    report_calls = []

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "create" in cmd:
            return type("P", (), {"stdout": '{"id": "t_10"}', "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": "[]", "returncode": 0})()
        if "cron" in cmd:
            return type("P", (), {"stdout": "", "returncode": 0})()
        if "pgrep" in cmd:
            return type("P", (), {"stdout": "", "returncode": 1})()
        return type("P", (), {"stdout": "ok", "returncode": 0})()

    tick(
        tasks_dir=tasks_dir,
        jobs_dir=jobs_dir,
        scripts_dir=scripts_dir,
        flags_path=flags_path,
        state_dir=state_dir,
        runner=fake_runner,
        report_runner=lambda cmd: report_calls.append(cmd),
        merged_cards_override=set(),
    )

    # Strands failure must not be ignored: moves to blocked and sends report
    assert any("needs-action" in cmd for cmd in report_calls)
    assert os.path.exists(os.path.join(tasks_dir, f"{card}.failed"))


def test_round_4_done_no_duplicate_needs_action_report(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_env(tmp_path)
    card = "factory-15"
    with open(os.path.join(tasks_dir, f"{card}.md"), "w") as f:
        f.write(f"#{card}\n")
    # Round 4 done with changes requested (factory-job.sh already sent needs-action at exit)
    with open(os.path.join(jobs_dir, f"{card}.r4.status"), "w") as f:
        f.write("done engine=strands tests=1 verdict=CHANGES REQUESTED\n")

    report_calls = []

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "create" in cmd:
            return type("P", (), {"stdout": '{"id": "t_15"}', "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": "[]", "returncode": 0})()
        if "cron" in cmd:
            return type("P", (), {"stdout": "", "returncode": 0})()
        if "pgrep" in cmd:
            return type("P", (), {"stdout": "", "returncode": 1})()
        return type("P", (), {"stdout": "ok", "returncode": 0})()

    tick(
        tasks_dir=tasks_dir, jobs_dir=jobs_dir, scripts_dir=scripts_dir,
        flags_path=flags_path, state_dir=state_dir, runner=fake_runner,
        report_runner=lambda cmd: report_calls.append(cmd),
        merged_cards_override=set(),
    )

    # Must NOT send duplicate needs-action report
    assert not any("needs-action" in cmd for cmd in report_calls)
    # Card is correctly moved to blocked and marker written
    assert os.path.exists(os.path.join(tasks_dir, f"{card}.failed"))



