"""Tests: KanbanBoard adapter with fake runner."""
import json
from factory.kanban.board import KanbanBoard


class FakeBoardRunner:
    def __init__(self):
        self.commands = []
        self.tasks = {}
        self.next_id = 1

    def __call__(self, cmd):
        self.commands.append(cmd)
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "create" in cmd:
            idx = cmd.index("create")
            title = cmd[idx + 1]
            tid = f"t_{self.next_id}"
            self.next_id += 1
            task = {"id": tid, "title": title, "status": "blocked"}
            self.tasks[tid] = task
            return type("P", (), {"stdout": json.dumps({"id": tid}), "returncode": 0})()
        if "show" in cmd:
            idx = cmd.index("show")
            tid = cmd[idx + 1]
            t = self.tasks.get(tid, {})
            return type("P", (), {"stdout": json.dumps({"task": t}), "returncode": 0})()
        if "list" in cmd:
            out = json.dumps(list(self.tasks.values()))
            return type("P", (), {"stdout": out, "returncode": 0})()
        for action in ("unblock", "promote", "reopen-review", "reclaim"):
            if action in cmd:
                idx = cmd.index(action)
                tid = cmd[idx + 1]
                if tid in self.tasks:
                    self.tasks[tid]["status"] = "ready"
                return type("P", (), {"stdout": "ok", "returncode": 0})()
        if "claim" in cmd:
            idx = cmd.index("claim")
            tid = cmd[idx + 1]
            if tid in self.tasks:
                self.tasks[tid]["status"] = "running"
            return type("P", (), {"stdout": "ok", "returncode": 0})()
        if "complete" in cmd:
            idx = cmd.index("complete")
            tid = cmd[idx + 1]
            if tid in self.tasks:
                self.tasks[tid]["status"] = "done"
            return type("P", (), {"stdout": "ok", "returncode": 0})()
        if "block" in cmd:
            idx = cmd.index("block")
            tid = cmd[idx + 1]
            if tid in self.tasks:
                self.tasks[tid]["status"] = "blocked"
            return type("P", (), {"stdout": "ok", "returncode": 0})()
        if "request-review" in cmd:
            idx = cmd.index("request-review")
            tid = cmd[idx + 1]
            if tid in self.tasks:
                self.tasks[tid]["status"] = "review"
            return type("P", (), {"stdout": "ok", "returncode": 0})()
        return type("P", (), {"stdout": "ok", "returncode": 0})()


def test_board_lifecycle_and_transitions():
    fake = FakeBoardRunner()
    board = KanbanBoard(board="software-factory", runner=fake)

    assert board.ensure_board_exists()
    tid = board.create_task("card-01", "spec body")
    assert tid == "t_1"
    assert board.get_task_status(tid) == "blocked"

    # Move blocked -> ready -> running
    new_st = board.move_task(tid, "running", "claim task")
    assert new_st == "running"

    # Move running -> review
    new_st = board.move_task(tid, "review", "verdict in review")
    assert new_st == "review"

    # Move review -> done
    new_st = board.move_task(tid, "done", "merged")
    assert new_st == "done"

    # Never reopen finished cards
    assert board.move_task(tid, "ready", "try reopen") == "done"
