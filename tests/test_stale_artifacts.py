"""Stale installed-artifact check (factory/stale_artifacts.py): fresh, stale -> rebuild with
backup, rebuild failure -> hold with reason. Fake runner and temp paths only."""
import os
import types
from pathlib import Path

from factory.inbox.processor import load_queue, save_queue
from factory.stale_artifacts import BINARY_NAME, check, read_stamp, write_stamp

CTL = "c" * 40


class FakeRunner:
    """Answers git log with CTL; `worktree add` creates the worktree; cargo writes a binary."""

    def __init__(self, cargo_rc=0, ctl=CTL):
        self.calls, self.cargo_rc, self.ctl = [], cargo_rc, ctl

    def __call__(self, cmd, cwd=None):
        self.calls.append((cmd, cwd))
        out = ""
        if "log" in cmd:
            out = self.ctl + "\n"
        elif cmd[3:5] == ["worktree", "add"]:
            (Path(cmd[-2]) / "controller").mkdir(parents=True)
        elif cmd[0] == "cargo" and self.cargo_rc == 0:
            b = Path(cwd) / "target" / "release" / BINARY_NAME
            b.parent.mkdir(parents=True)
            b.write_text("new-binary")
        return types.SimpleNamespace(returncode=self.cargo_rc if cmd[0] == "cargo" else 0, stdout=out)


def _paths(tmp_path):
    binary = tmp_path / "bin" / BINARY_NAME
    binary.parent.mkdir()
    binary.write_text("old-binary")
    tasks, inbox = tmp_path / "tasks", tmp_path / "inbox"
    tasks.mkdir(); (inbox / "state").mkdir(parents=True)
    save_queue(str(inbox), [{"card": "factory-a", "after": None, "order": "listed"},
                            {"card": "factory-b", "after": None, "order": "listed"}])
    return dict(binary=str(binary), tasks_dir=str(tasks), inbox_dir=str(inbox),
                backup_dir=str(tmp_path / "backups"), workdir=str(tmp_path / "w"))


def test_fresh_binary_is_left_alone(tmp_path):
    p = _paths(tmp_path)
    write_stamp(p["binary"], CTL)
    r = FakeRunner()
    res = check("/repo", "factory-a", runner=r, **p)
    assert res["status"] == "fresh"
    assert [c for c, _ in r.calls] == [["git", "-C", "/repo", "log", "-1", "--format=%H",
                                         "origin/main", "--", "controller/"]]


def test_stale_binary_is_rebuilt_from_origin_main_with_backup(tmp_path):
    p = _paths(tmp_path)
    write_stamp(p["binary"], "0" * 40)
    r = FakeRunner()
    res = check("/repo", "factory-a", runner=r, **p)
    assert res["status"] == "rebuilt", res
    assert Path(p["binary"]).read_text() == "new-binary"
    assert Path(res["backup"]).read_text() == "old-binary"
    assert read_stamp(p["binary"]) == CTL
    wt = os.path.join(p["workdir"], "wt")
    cmds = [c for c, _ in r.calls]
    assert ["git", "-C", "/repo", "worktree", "add", "-q", "--detach", wt, "origin/main"] in cmds
    assert (["cargo", "build", "--release"], os.path.join(wt, "controller")) in r.calls
    assert cmds[-1] == ["git", "-C", "/repo", "worktree", "remove", "--force", wt]
    assert not list(Path(p["tasks_dir"]).glob("*.hold"))


def test_missing_stamp_counts_as_stale(tmp_path):
    p = _paths(tmp_path)
    res = check("/repo", "factory-a", runner=FakeRunner(), check_only=True, **p)
    assert res["status"] == "stale"


def test_rebuild_failure_holds_card_with_reason(tmp_path):
    p = _paths(tmp_path)
    write_stamp(p["binary"], "0" * 40)
    res = check("/repo", "factory-a", runner=FakeRunner(cargo_rc=101), **p)
    assert res["status"] == "rebuild-failed"
    hold = Path(p["tasks_dir"], "factory-a.hold").read_text()
    assert "reason:" in hold and "cargo build failed" in hold
    assert Path(p["binary"]).read_text() == "old-binary"
    assert [e["card"] for e in load_queue(p["inbox_dir"])] == ["factory-b"]


def test_unresolved_origin_main_is_an_error_without_hold(tmp_path):
    p = _paths(tmp_path)
    res = check("/repo", "factory-a", runner=FakeRunner(ctl=""), **p)
    assert res["status"] == "error"
    assert not list(Path(p["tasks_dir"]).glob("*.hold"))
