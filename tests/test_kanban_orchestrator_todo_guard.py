"""Tests: Todo parked guard and fail-closed cron protections."""
import os
from pathlib import Path

from factory.kanban.orchestrator import tick


def _setup_env(tmp_path: Path):
    tasks_dir = str(tmp_path / "tasks")
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    flags_path = str(tmp_path / "flags.yaml")
    state_dir = str(tmp_path / "learn")
    for d in (tasks_dir, jobs_dir, scripts_dir, state_dir):
        os.makedirs(d, exist_ok=True)
    with open(flags_path, "w") as f:
        f.write("kanban_orchestrator: true\n")
    return tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir


def test_todo_card_preserved_and_not_started(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_env(tmp_path)
    card = "factory-05"
    with open(os.path.join(tasks_dir, f"{card}.md"), "w") as f:
        f.write(f"#{card}\nOrder: 1\n")

    board_tasks = [{"id": "t_05", "title": card, "status": "todo"}]
    cmds_run = []

    def fake_runner(cmd):
        cmds_run.append(cmd)
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "list" in cmd:
            import json
            return type("P", (), {"stdout": json.dumps(board_tasks), "returncode": 0})()
        if "cron" in cmd and "list" in cmd:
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

    # Card parked in Todo must NOT be started or promoted
    assert res.get("status") == "idle"
    assert not any("promote" in cmd for cmd in cmds_run)
    assert not os.path.exists(os.path.join(scripts_dir, f"fj-{card}-strands-r1.sh"))


def test_pending_cron_from_other_card_defers_start(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_env(tmp_path)
    with open(os.path.join(tasks_dir, "factory-05.md"), "w") as f:
        f.write("# factory-05\nOrder: 5\n")

    # Another card's cron is pending
    cron_output = "  abc [active]\n    Name: fj-factory-99-r2\n"

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "cron" in cmd and "list" in cmd:
            return type("P", (), {"stdout": cron_output, "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": "[]", "returncode": 0})()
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

    assert res.get("action") == "deferred"
    assert "local agent" in res.get("reason", "")


def test_cron_list_failure_fails_closed(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_env(tmp_path)
    with open(os.path.join(tasks_dir, "factory-05.md"), "w") as f:
        f.write("# factory-05\nOrder: 5\n")

    def broken_runner(cmd):
        if "cron" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "error", "returncode": 2})()
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        return type("P", (), {"stdout": "[]", "returncode": 0})()

    res = tick(
        tasks_dir=tasks_dir,
        jobs_dir=jobs_dir,
        scripts_dir=scripts_dir,
        flags_path=flags_path,
        state_dir=state_dir,
        runner=broken_runner,
    )

    assert res.get("status") == "error"
    assert res.get("action") == "deferred"


def test_non_fj_crons_do_not_defer_start(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_env(tmp_path)
    with open(os.path.join(tasks_dir, "factory-05.md"), "w") as f:
        f.write("# factory-05\nOrder: 5\n")
    cron_output = "Name: factory-kanban-orchestrator\nName: daily-backup\n"

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "cron" in cmd and "list" in cmd:
            return type("P", (), {"stdout": cron_output, "returncode": 0})()
        if "cron" in cmd and "create" in cmd:
            return type("P", (), {"stdout": "", "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": "[]", "returncode": 0})()
        if "pgrep" in cmd:
            return type("P", (), {"stdout": "", "returncode": 1})()
        return type("P", (), {"stdout": "ok", "returncode": 0})()

    res = tick(
        tasks_dir=tasks_dir, jobs_dir=jobs_dir, scripts_dir=scripts_dir,
        flags_path=flags_path, state_dir=state_dir, runner=fake_runner,
        merged_cards_override=set(),
    )
    assert res.get("status") == "started"
    assert res.get("card") == "factory-05"
