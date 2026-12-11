"""Tests: Merge PR failure handling in orchestrator."""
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


def test_merge_failure_moves_card_to_blocked(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_env(tmp_path)
    card = "factory-11"
    with open(os.path.join(tasks_dir, f"{card}.md"), "w") as f:
        f.write(f"#{card}\n")
    with open(os.path.join(jobs_dir, f"{card}.r1.status"), "w") as f:
        f.write("done engine=hermes tests=0 verdict=APPROVE\n")

    current_board_tasks = []

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "create" in cmd:
            current_board_tasks.append({"id": "t_11", "title": card, "status": "blocked"})
            return type("P", (), {"stdout": '{"id": "t_11"}', "returncode": 0})()
        if "list" in cmd:
            import json
            return type("P", (), {"stdout": json.dumps(current_board_tasks), "returncode": 0})()
        if "move" in cmd and len(cmd) >= 5:
            for t in current_board_tasks:
                if t["id"] == cmd[4]:
                    t["status"] = cmd[5]
        return type("P", (), {"stdout": "", "returncode": 1 if "pgrep" in cmd else 0})()

    merge_call_count = 0
    report_calls = []

    def fake_merge(cmd):
        nonlocal merge_call_count
        merge_call_count += 1
        return type("P", (), {"returncode": 1})()

    def fake_report(cmd):
        report_calls.append(cmd)
        return type("P", (), {"returncode": 0})()

    # Tick 1: merge fails, moves to blocked (factory-merge-pr.sh sends needs-action itself)
    tick(
        tasks_dir=tasks_dir, jobs_dir=jobs_dir, scripts_dir=scripts_dir,
        flags_path=flags_path, state_dir=state_dir, runner=fake_runner,
        merge_runner=fake_merge, report_runner=fake_report, merged_cards_override=set(),
    )

    assert merge_call_count == 1
    card_reports = [r for r in report_calls if r[1] == card and r[2] == "needs-action"]
    assert card_reports == []  # no duplicate of factory-merge-pr.sh's own report
    assert os.path.exists(os.path.join(tasks_dir, f"{card}.failed"))
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    esc_rows = [r for r in store.read_all() if r.get("action") == "escalation"]
    assert len(esc_rows) == 1
    assert "merge failed" in esc_rows[0]["reason"]

    # Tick 2: card is already blocked by merge failure; must skip merge and not repeat report
    tick(
        tasks_dir=tasks_dir, jobs_dir=jobs_dir, scripts_dir=scripts_dir,
        flags_path=flags_path, state_dir=state_dir, runner=fake_runner,
        merge_runner=fake_merge, report_runner=fake_report, merged_cards_override=set(),
    )

    assert merge_call_count == 1  # No second merge call
    card_reports_2 = [r for r in report_calls if r[1] == card and r[2] == "needs-action"]
    assert card_reports_2 == []  # No needs-action report from the orchestrator
    esc_rows_2 = [r for r in store.read_all() if r.get("action") == "escalation"]
    assert len(esc_rows_2) == 1  # No repeat escalation decision
