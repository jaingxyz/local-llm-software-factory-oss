"""Tests: a stale tasks/<card>.failed never freezes a card in Blocked."""
import os
import time
from pathlib import Path

from factory.kanban.cards import derive_card_state, is_failed_marker_stale
from factory.kanban.orchestrator import tick
from factory.learn.decisions import DecisionStore

CARD = "factory-30"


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
    return tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir


def _write(path, text, age_s):
    with open(path, "w") as f:
        f.write(text)
    t = time.time() - age_s
    os.utime(path, (t, t))


def _blocked_card(tasks_dir, jobs_dir, marker_text="stuck: aborted\n"):
    """r1 failed long ago, then a .failed marker was written."""
    _write(os.path.join(jobs_dir, f"{CARD}.r1.status"), "aborted stalled\n", 300)
    _write(os.path.join(tasks_dir, f"{CARD}.failed"), marker_text, 200)


def _run(tmp_path, env, git_log="", merge_lands=False):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir = env
    board = _FakeBoard("blocked")
    merges, log = [], [git_log]

    def runner(cmd):
        if cmd[:1] == ["git"]:
            return type("P", (), {"stdout": log[0], "returncode": 0})()
        return type("P", (), {"stdout": "", "returncode": 1 if "pgrep" in cmd else 0})()

    def merge(cmd):
        merges.append(cmd)
        if merge_lands:
            log[0] = f"Merge branch 'card/{CARD}'\n"
        return type("P", (), {"returncode": 0})()

    tick(tasks_dir=tasks_dir, jobs_dir=jobs_dir, scripts_dir=scripts_dir,
         flags_path=flags_path, state_dir=state_dir, runner=runner, board=board,
         merge_runner=merge, report_runner=lambda c: None)
    return board.task["status"], merges


def test_current_marker_keeps_card_blocked(tmp_path: Path):
    env = _env(tmp_path)
    _blocked_card(env[0], env[1])
    status, merges = _run(tmp_path, env)
    assert status == "blocked"
    assert os.path.exists(os.path.join(env[0], f"{CARD}.failed"))


def test_newer_round_running_moves_to_running(tmp_path: Path):
    env = _env(tmp_path)
    tasks_dir, jobs_dir = env[0], env[1]
    _blocked_card(tasks_dir, jobs_dir)
    _write(os.path.join(jobs_dir, f"{CARD}.r2.status"), "running engine=hermes\n", 10)
    assert is_failed_marker_stale(CARD, tasks_dir, jobs_dir, set())
    status, _ = _run(tmp_path, env)
    assert status == "running"
    assert not os.path.exists(os.path.join(tasks_dir, f"{CARD}.failed"))
    rows = DecisionStore(flags_path=env[3], state_dir=env[4]).read_all()
    assert any(r["action"] == "clear-failed" and r["card"] == CARD for r in rows)


def test_later_approved_round_is_merged(tmp_path: Path):
    env = _env(tmp_path)
    tasks_dir, jobs_dir = env[0], env[1]
    _blocked_card(tasks_dir, jobs_dir, "merge failed for factory-30\n")
    _write(os.path.join(jobs_dir, f"{CARD}.r2.status"),
           "done engine=hermes tests=0 verdict=APPROVE\n", 10)
    st, *_ = derive_card_state(CARD, tasks_dir, jobs_dir, set())
    assert st == "approved"
    status, merges = _run(tmp_path, env, merge_lands=True)
    assert len(merges) == 1
    assert status == "done"


def test_manual_merge_moves_blocked_to_done(tmp_path: Path):
    env = _env(tmp_path)
    tasks_dir, jobs_dir = env[0], env[1]
    _blocked_card(tasks_dir, jobs_dir, "merge failed for factory-30\n")
    status, merges = _run(tmp_path, env, git_log=f"Merge pull request #9 from u/card/{CARD}\n")
    assert status == "done"
    assert merges == []
    assert not os.path.exists(os.path.join(tasks_dir, f"{CARD}.failed"))


def test_merge_failed_marker_newer_than_approval_blocks_merge(tmp_path: Path):
    env = _env(tmp_path)
    tasks_dir, jobs_dir = env[0], env[1]
    _write(os.path.join(jobs_dir, f"{CARD}.r1.status"),
           "done engine=hermes tests=0 verdict=APPROVE\n", 300)
    _write(os.path.join(tasks_dir, f"{CARD}.failed"), "merge failed for factory-30\n", 200)
    status, merges = _run(tmp_path, env)
    assert status == "blocked"
    assert merges == []
