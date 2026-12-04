"""Tests: Done only once the merge is visible in git log --merges main."""
import os
from pathlib import Path

from factory.kanban.orchestrator import tick
from factory.learn.decisions import DecisionStore

CARD = "factory-12"


def _env(tmp_path: Path):
    dirs = [str(tmp_path / d) for d in ("tasks", "jobs", "scripts", "learn")]
    for d in dirs:
        os.makedirs(d, exist_ok=True)
    flags_path = str(tmp_path / "flags.yaml")
    with open(flags_path, "w") as f:
        f.write("kanban_orchestrator: on\nauto_stall_recovery: off\nlearning_log: on\n")
    tasks_dir, jobs_dir, scripts_dir, state_dir = dirs
    with open(os.path.join(tasks_dir, f"{CARD}.md"), "w") as f:
        f.write(f"# {CARD}\n")
    with open(os.path.join(jobs_dir, f"{CARD}.r1.status"), "w") as f:
        f.write("done engine=hermes tests=0 verdict=APPROVE\n")
    return tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir


class _FakeBoard:
    """Minimal in-memory board: moves land directly on the target column."""

    def __init__(self, status):
        self.task = {"id": "t_1", "title": CARD, "status": status}

    def ensure_board_exists(self):
        return True

    def get_tasks_by_title(self):
        return {CARD: dict(self.task)}

    def create_task(self, **kw):
        return self.task["id"]

    def move_task(self, tid, target, desc=""):
        if self.task["status"] != "done":
            self.task["status"] = target
        return self.task["status"]


def _git_runner(git_log):
    def runner(cmd):
        if cmd[:1] == ["git"]:
            return type("P", (), {"stdout": git_log[0], "returncode": 0})()
        return type("P", (), {"stdout": "", "returncode": 1 if "pgrep" in cmd else 0})()
    return runner


def test_merge_not_done_until_visible_in_git_log(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _env(tmp_path)
    git_log = [""]
    board, runner = _FakeBoard("review"), _git_runner(git_log)
    merge_calls = []

    def fake_merge(cmd):
        merge_calls.append(cmd)
        return type("P", (), {"returncode": 0})()

    kw = dict(tasks_dir=tasks_dir, jobs_dir=jobs_dir, scripts_dir=scripts_dir,
              flags_path=flags_path, state_dir=state_dir, runner=runner, board=board,
              merge_runner=fake_merge, report_runner=lambda c: None)

    # Tick 1: merge script exits 0 but git log does not show the merge yet
    tick(**kw)
    assert len(merge_calls) == 1
    assert not os.path.exists(os.path.join(jobs_dir, f"{CARD}.merged"))
    assert board.task["status"] == "review"
    assert not os.path.exists(os.path.join(tasks_dir, f"{CARD}.failed"))

    # Tick 2: still not visible; merge script must not run again
    tick(**kw)
    assert len(merge_calls) == 1
    assert board.task["status"] == "review"

    # Tick 3: merge visible in git log -> Done
    git_log[0] = f"Merge pull request #21 from user/card/{CARD}\n"
    tick(**kw)
    assert len(merge_calls) == 1
    assert board.task["status"] == "done"
    rows = DecisionStore(flags_path=flags_path, state_dir=state_dir).read_all()
    assert any(r["action"] == "merge-pending" for r in rows)
    assert any(r["action"] == "move" and r["to"] == "done" for r in rows)


def test_merge_visible_immediately_moves_done(tmp_path: Path):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = _env(tmp_path)
    git_log = [""]
    board, runner = _FakeBoard("review"), _git_runner(git_log)

    def fake_merge(cmd):
        git_log[0] = f"Merge pull request #21 from user/card/{CARD}\n"
        return type("P", (), {"returncode": 0})()

    tick(tasks_dir=tasks_dir, jobs_dir=jobs_dir, scripts_dir=scripts_dir,
         flags_path=flags_path, state_dir=state_dir, runner=runner, board=board,
         merge_runner=fake_merge, report_runner=lambda c: None)
    assert board.task["status"] == "done"
    assert os.path.exists(os.path.join(jobs_dir, f"{CARD}.merged"))
    rows = DecisionStore(flags_path=flags_path, state_dir=state_dir).read_all()
    assert [r["from_to"] for r in rows if r["action"] == "merge"] == ["review->done"]
