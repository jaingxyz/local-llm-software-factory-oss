"""Tests: Orchestrator tick lifecycle."""
import os
from pathlib import Path

from factory.kanban.board import KanbanBoard
from factory.kanban.orchestrator import tick


def _setup_tick_env(tmp_path: Path):
    tasks_dir = str(tmp_path / "tasks")
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    flags_path = str(tmp_path / "flags.yaml")
    state_dir = str(tmp_path / "learn")
    for d in (tasks_dir, jobs_dir, scripts_dir, state_dir):
        os.makedirs(d, exist_ok=True)
    with open(flags_path, "w") as f:
        f.write("kanban_orchestrator: true\nengine: strands\n")
    return tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir


def test_flag_off_is_noop(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_tick_env(tmp_path)
    with open(flags_path, "w") as f:
        f.write("kanban_orchestrator: false\n")

    res = tick(
        tasks_dir=tasks_dir,
        jobs_dir=jobs_dir,
        scripts_dir=scripts_dir,
        flags_path=flags_path,
        state_dir=state_dir,
    )
    assert res.get("status") == "disabled"


def test_tick_picks_next_ready_card(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_tick_env(tmp_path)

    # Card 1 (Order 10)
    with open(os.path.join(tasks_dir, "factory-10.md"), "w") as f:
        f.write("# factory-10\nOrder: 10\n")
    # Card 2 (Order 5, lower order => higher priority)
    with open(os.path.join(tasks_dir, "factory-05.md"), "w") as f:
        f.write("# factory-05\nOrder: 5\n")

    executed_cmds = []

    def fake_runner(cmd):
        executed_cmds.append(cmd)
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": "[]", "returncode": 0})()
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
        merged_cards_override={"factory-22"},
    )

    assert res.get("status") == "started"
    assert res.get("card") == "factory-05"
    assert res.get("engine") == "strands"

    # Wrapper script created
    wrapper = os.path.join(scripts_dir, "fj-factory-05-strands-r1.sh")
    assert os.path.exists(wrapper)


def test_no_double_start(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_tick_env(tmp_path)
    with open(os.path.join(tasks_dir, "factory-05.md"), "w") as f:
        f.write("# factory-05\nOrder: 5\n")

    # Already has active cron job
    cron_output = "  abc [active]\n    Name: fj-factory-05-r1\n"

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

    assert res.get("status") == "idle"
