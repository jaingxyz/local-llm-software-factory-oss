"""Tests: Merge on APPROVE, recovery delegation, and decision log."""
import json
import os
from pathlib import Path

from factory.kanban.orchestrator import tick
from factory.learn.decisions import DecisionStore


def _setup_action_env(tmp_path: Path):
    tasks_dir = str(tmp_path / "tasks")
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    flags_path = str(tmp_path / "flags.yaml")
    state_dir = str(tmp_path / "learn")
    for d in (tasks_dir, jobs_dir, scripts_dir, state_dir):
        os.makedirs(d, exist_ok=True)
    with open(flags_path, "w") as f:
        f.write("kanban_orchestrator: true\nauto_stall_recovery: false\nlearning_log: on\n")
    return tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir


def test_merge_on_approve(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_action_env(tmp_path)
    card = "factory-08"

    with open(os.path.join(tasks_dir, f"{card}.md"), "w") as f:
        f.write(f"# {card}\n")
    with open(os.path.join(jobs_dir, f"{card}.r1.status"), "w") as f:
        f.write("done engine=strands tests=0 verdict=APPROVE\n")

    merge_calls = []
    report_calls = []

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "create" in cmd:
            return type("P", (), {"stdout": '{"id": "t_01"}', "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": "[]", "returncode": 0})()
        if "cron" in cmd:
            return type("P", (), {"stdout": "", "returncode": 0})()
        if "pgrep" in cmd:
            return type("P", (), {"stdout": "", "returncode": 1})()
        if "log" in cmd:
            return type("P", (), {"stdout": f"Merge pull request #12 from user/card/{card}\n", "returncode": 0})()
        return type("P", (), {"stdout": "ok", "returncode": 0})()

    def fake_merge(cmd):
        merge_calls.append(cmd)
        return type("P", (), {"returncode": 0})()

    def fake_report(cmd):
        report_calls.append(cmd)

    tick(
        tasks_dir=tasks_dir,
        jobs_dir=jobs_dir,
        scripts_dir=scripts_dir,
        flags_path=flags_path,
        state_dir=state_dir,
        runner=fake_runner,
        merge_runner=fake_merge,
        report_runner=fake_report,
        merged_cards_override=set(),
    )

    assert len(merge_calls) == 1
    assert merge_calls[0][-1] == card
    # factory-merge-pr.sh sends the done report, orchestrator does NOT duplicate it
    assert not any("done" in cmd for cmd in report_calls)

    # Check decision log for merge entry
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows = store.read_all()
    merge_rows = [r for r in rows if r.get("action") == "merge"]
    assert len(merge_rows) >= 1
    assert merge_rows[0]["card"] == card
    assert merge_rows[0]["from_to"] == "review->done"


def test_blocked_on_stuck_with_auto_recovery_off(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_action_env(tmp_path)
    card = "factory-09"

    with open(os.path.join(tasks_dir, f"{card}.md"), "w") as f:
        f.write(f"# {card}\n")
    with open(os.path.join(jobs_dir, f"{card}.r1.status"), "w") as f:
        f.write("aborted stalled\n")

    report_calls = []

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "create" in cmd:
            return type("P", (), {"stdout": '{"id": "t_01"}', "returncode": 0})()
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

    assert any("needs-action" in cmd for cmd in report_calls)
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows = store.read_all()
    esc_rows = [r for r in rows if r.get("action") == "escalation"]
    assert len(esc_rows) >= 1
    assert esc_rows[0]["card"] == card
    assert esc_rows[0]["to"] == "blocked"
