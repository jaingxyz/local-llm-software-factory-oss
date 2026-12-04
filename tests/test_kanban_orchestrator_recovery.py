"""Tests: Auto-recovery delegation when auto_stall_recovery is enabled."""
import os
from pathlib import Path

from factory.kanban.orchestrator import tick
from factory.learn.decisions import DecisionStore


def test_auto_recovery_delegation_when_flag_on(tmp_path: Path):
    tasks_dir = str(tmp_path / "tasks")
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    flags_path = str(tmp_path / "flags.yaml")
    state_dir = str(tmp_path / "learn")
    for d in (tasks_dir, jobs_dir, scripts_dir, state_dir):
        os.makedirs(d, exist_ok=True)

    with open(flags_path, "w") as f:
        f.write("kanban_orchestrator: true\nauto_stall_recovery: true\nlearning_log: on\nengine: strands\n")

    card = "factory-30"
    with open(os.path.join(tasks_dir, f"{card}.md"), "w") as f:
        f.write(f"# {card}\n")
    # Stall in round 1 on hermes
    with open(os.path.join(jobs_dir, f"{card}.r1.status"), "w") as f:
        f.write("aborted stalled engine=hermes\n")

    cron_calls = []

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "create" in cmd:
            return type("P", (), {"stdout": '{"id": "t_30"}', "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": "[]", "returncode": 0})()
        if "cron" in cmd and "create" in cmd:
            cron_calls.append(cmd)
            return type("P", (), {"stdout": "", "returncode": 0})()
        if "cron" in cmd:
            return type("P", (), {"stdout": "", "returncode": 0})()
        if "pgrep" in cmd:
            return type("P", (), {"stdout": "", "returncode": 1})()
        return type("P", (), {"stdout": "ok", "returncode": 0})()

    res = tick(
        tasks_dir=tasks_dir,
        jobs_dir=jobs_dir,
        scripts_dir=scripts_dir,
        flags_path=flags_path,
        state_dir=state_dir,
        runner=fake_runner,
        merged_cards_override=set(),
    )

    # Note written for r2
    note_path = os.path.join(jobs_dir, f"{card}.r2.note")
    assert os.path.exists(note_path)

    # Script wrapper written for r2
    wrapper = os.path.join(scripts_dir, f"fj-{card}-strands-r2.sh")
    assert os.path.exists(wrapper)


def test_retry_cap_no_duplicate_report(tmp_path: Path):
    tasks_dir = str(tmp_path / "tasks")
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    flags_path = str(tmp_path / "flags.yaml")
    state_dir = str(tmp_path / "learn")
    for d in (tasks_dir, jobs_dir, scripts_dir, state_dir):
        os.makedirs(d, exist_ok=True)

    with open(flags_path, "w") as f:
        f.write("kanban_orchestrator: true\nauto_stall_recovery: true\nlearning_log: on\nengine: strands\n")

    card = "factory-31"
    with open(os.path.join(tasks_dir, f"{card}.md"), "w") as f:
        f.write(f"#{card}\n")
    # Simulate 2 prior auto-recovery notes => retry cap reached
    with open(os.path.join(jobs_dir, f"{card}.r1.note"), "w") as f:
        f.write("# Auto-recovery note\n")
    with open(os.path.join(jobs_dir, f"{card}.r2.note"), "w") as f:
        f.write("# Auto-recovery note\n")
    with open(os.path.join(jobs_dir, f"{card}.r2.status"), "w") as f:
        f.write("aborted stalled engine=hermes\n")

    report_calls = []

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "create" in cmd:
            return type("P", (), {"stdout": '{"id": "t_31"}', "returncode": 0})()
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

    # auto_recovery._escalate_stuck sends needs-action; orchestrator does NOT send duplicate
    needs_action_calls = [cmd for cmd in report_calls if len(cmd) > 2 and cmd[2] == "needs-action"]
    assert len(needs_action_calls) == 1
