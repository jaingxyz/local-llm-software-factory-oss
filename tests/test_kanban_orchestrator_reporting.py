"""Tests: Grok Bot reporting policy."""
import os
from pathlib import Path

from factory.kanban.orchestrator import tick


def _setup_reporting_env(tmp_path: Path):
    tasks_dir = str(tmp_path / "tasks")
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    flags_path = str(tmp_path / "flags.yaml")
    state_dir = str(tmp_path / "learn")
    for d in (tasks_dir, jobs_dir, scripts_dir, state_dir):
        os.makedirs(d, exist_ok=True)
    with open(flags_path, "w") as f:
        f.write("kanban_orchestrator: true\nauto_stall_recovery: false\n")
    return tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir


def test_batch_finished_report(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_reporting_env(tmp_path)
    # All existing cards are merged
    with open(os.path.join(tasks_dir, "factory-01.md"), "w") as f:
        f.write("# factory-01\n")

    report_events = []

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": "[]", "returncode": 0})()
        if "cron" in cmd:
            return type("P", (), {"stdout": "", "returncode": 0})()
        if "pgrep" in cmd:
            return type("P", (), {"stdout": "", "returncode": 1})()
        return type("P", (), {"stdout": "ok", "returncode": 0})()

    def fake_report(cmd):
        # cmd format: [report_bin, card, event, summary]
        report_events.append(cmd[2])

    res = tick(
        tasks_dir=tasks_dir,
        jobs_dir=jobs_dir,
        scripts_dir=scripts_dir,
        flags_path=flags_path,
        state_dir=state_dir,
        runner=fake_runner,
        report_runner=fake_report,
        merged_cards_override={"factory-01"},
    )

    assert res.get("status") == "idle"
    assert "batch-finished" in report_events


def test_batch_finished_when_cards_blocked(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_reporting_env(tmp_path)
    # One card merged, one card blocked (.failed marker) => batch finished
    with open(os.path.join(tasks_dir, "factory-01.md"), "w") as f:
        f.write("# factory-01\n")
    with open(os.path.join(tasks_dir, "factory-02.md"), "w") as f:
        f.write("# factory-02\n")
    with open(os.path.join(tasks_dir, "factory-02.failed"), "w") as f:
        f.write("failed\n")

    report_events = []

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": "[]", "returncode": 0})()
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
        report_runner=lambda cmd: report_events.append(cmd[2]),
        merged_cards_override={"factory-01"},
    )

    assert res.get("status") == "idle"
    assert "batch-finished" in report_events
    flag_file = os.path.join(jobs_dir, "kanban-batch-finished.flag")
    assert os.path.exists(flag_file)


def test_batch_finished_does_not_fire_when_changes_requested(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _setup_reporting_env(tmp_path)
    with open(os.path.join(tasks_dir, "factory-01.md"), "w") as f:
        f.write("# factory-01\n")
    # factory-01 is in changes-requested (fix round pending)
    with open(os.path.join(jobs_dir, "factory-01.r1.status"), "w") as f:
        f.write("done engine=strands tests=1 verdict=none\n")

    report_events = []

    def fake_runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": "[]", "returncode": 0})()
        if "cron" in cmd:
            return type("P", (), {"stdout": "", "returncode": 0})()
        if "pgrep" in cmd:
            return type("P", (), {"stdout": "", "returncode": 1})()
        return type("P", (), {"stdout": "ok", "returncode": 0})()

    res = tick(
        tasks_dir=tasks_dir, jobs_dir=jobs_dir, scripts_dir=scripts_dir,
        flags_path=flags_path, state_dir=state_dir, runner=fake_runner,
        report_runner=lambda cmd: report_events.append(cmd[2]),
        merged_cards_override=set(),
    )

    assert "batch-finished" not in report_events
    flag_file = os.path.join(jobs_dir, "kanban-batch-finished.flag")
    assert not os.path.exists(flag_file)
