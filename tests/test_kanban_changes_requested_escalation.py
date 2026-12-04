"""Tests: Changes-requested card escalation when no next round is queued."""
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


def test_changes_requested_with_queued_round_not_escalated(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_env(tmp_path)
    card = "factory-01"
    with open(os.path.join(tasks_dir, f"{card}.md"), "w") as f:
        f.write(f"#{card}\n")
    with open(os.path.join(jobs_dir, f"{card}.r1.status"), "w") as f:
        f.write("done engine=hermes tests=1 verdict=CHANGES_REQUESTED\n")

    # Round 2 wrapper exists
    with open(os.path.join(scripts_dir, f"fj-{card}-hermes-r2.sh"), "w") as f:
        f.write("#!/bin/bash\n")

    reports = []
    fake_runner = lambda cmd: type("P", (), {"stdout": "[]" if "list" in cmd else "", "returncode": 1 if "pgrep" in cmd else 0})()
    fake_report = lambda cmd: reports.append(cmd)

    tick(
        tasks_dir=tasks_dir, jobs_dir=jobs_dir, scripts_dir=scripts_dir,
        flags_path=flags_path, state_dir=state_dir, runner=fake_runner,
        report_runner=fake_report, merged_cards_override=set(),
    )

    assert not os.path.exists(os.path.join(tasks_dir, f"{card}.failed"))
    assert len(reports) == 0


def test_changes_requested_without_queued_round_escalates(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_env(tmp_path)
    card = "factory-02"
    with open(os.path.join(tasks_dir, f"{card}.md"), "w") as f:
        f.write(f"#{card}\n")
    with open(os.path.join(jobs_dir, f"{card}.r1.status"), "w") as f:
        f.write("done engine=hermes tests=1 verdict=CHANGES_REQUESTED\n")

    board_tasks = []

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "create" in cmd:
            board_tasks.append({"id": "t_02", "title": card, "status": "blocked"})
            return type("P", (), {"stdout": '{"id": "t_02"}', "returncode": 0})()
        if "list" in cmd:
            import json
            return type("P", (), {"stdout": json.dumps(board_tasks), "returncode": 0})()
        if "move" in cmd and len(cmd) >= 5:
            for t in board_tasks:
                if t["id"] == cmd[4]:
                    t["status"] = cmd[5]
        return type("P", (), {"stdout": "", "returncode": 1 if "pgrep" in cmd else 0})()

    reports = []
    fake_report = lambda cmd: reports.append(cmd)

    # Tick 1: escalates to blocked
    tick(
        tasks_dir=tasks_dir, jobs_dir=jobs_dir, scripts_dir=scripts_dir,
        flags_path=flags_path, state_dir=state_dir, runner=fake_runner,
        report_runner=fake_report, merged_cards_override=set(),
        changes_requested_timeout_s=0.0,
    )

    assert os.path.exists(os.path.join(tasks_dir, f"{card}.failed"))
    # factory-job.sh already sent needs-action when it queued no round; no duplicate
    card_reports = [r for r in reports if r[1] == card and r[2] == "needs-action"]
    assert card_reports == []
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    esc_rows = [r for r in store.read_all() if r.get("action") == "escalation"]
    assert len(esc_rows) == 1
    assert "no next round queued" in esc_rows[0]["reason"]

    # Tick 2: no repeat escalation or repeat report
    tick(
        tasks_dir=tasks_dir, jobs_dir=jobs_dir, scripts_dir=scripts_dir,
        flags_path=flags_path, state_dir=state_dir, runner=fake_runner,
        report_runner=fake_report, merged_cards_override=set(),
        changes_requested_timeout_s=0.0,
    )

    card_reports_2 = [r for r in reports if r[1] == card and r[2] == "needs-action"]
    assert card_reports_2 == []
    esc_rows_2 = [r for r in store.read_all() if r.get("action") == "escalation"]
    assert len(esc_rows_2) == 1
