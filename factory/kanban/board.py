"""Board adapter over `hermes kanban --board software-factory`.

Provides structured access to Hermes kanban tasks via an injectable runner,
ensuring offline hermetic testing without running external Hermes processes.
"""
from __future__ import annotations

import json
import re
import subprocess
from typing import Any, Callable, Dict, List, Optional


class KanbanBoard:
    """Adapter for interacting with a Hermes kanban board."""

    def __init__(
        self,
        board: str = "software-factory",
        runner: Optional[Callable[[List[str]], Any]] = None,
    ) -> None:
        self.board = board
        self._runner = runner or self._default_runner

    @staticmethod
    def _default_runner(cmd: List[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def _hk(self, *args: str) -> Any:
        cmd = ["hermes", "kanban", "--board", self.board, *args]
        return self._runner(cmd)

    def ensure_board_exists(
        self,
        name: str = "Software factory",
        description: str = "Board for local-llm-software-factory cards",
    ) -> bool:
        """Ensure the board exists, creating it if absent."""
        res = self._runner(["hermes", "kanban", "boards", "list"])
        stdout = getattr(res, "stdout", "") or ""
        if self.board not in stdout:
            create_res = self._runner([
                "hermes", "kanban", "boards", "create", self.board,
                "--name", name,
                "--description", description,
            ])
            return getattr(create_res, "returncode", 0) == 0
        return True

    def list_tasks(self, include_archived: bool = True) -> List[Dict[str, Any]]:
        """List tasks on the board as raw dictionaries."""
        args = ["list", "--json"]
        if include_archived:
            args = ["list", "--archived", "--json"]
        res = self._hk(*args)
        stdout = getattr(res, "stdout", "") or ""
        try:
            data = json.loads(stdout)
            if isinstance(data, list):
                return [t for t in data if isinstance(t, dict)]
        except Exception:
            pass
        return []

    def list_tasks_checked(self) -> Optional[List[Dict[str, Any]]]:
        """Like ``list_tasks`` (archived included), but None when the board cannot be read."""
        try:
            res = self._hk("list", "--archived", "--json")
            if getattr(res, "returncode", 1) != 0:
                return None
            data = json.loads(getattr(res, "stdout", "") or "")
        except Exception:
            return None
        if not isinstance(data, list):
            return None
        return [t for t in data if isinstance(t, dict)]

    def get_tasks_by_title(self) -> Dict[str, Dict[str, Any]]:
        """Return a mapping of title -> task dict for non-archived tasks."""
        tasks = self.list_tasks(include_archived=True)
        by_title: Dict[str, Dict[str, Any]] = {}
        for t in tasks:
            if t.get("status") != "archived" and "title" in t:
                by_title[t["title"]] = t
        return by_title

    def get_tasks_by_card_id(self) -> Dict[str, Dict[str, Any]]:
        """Return a mapping of factory card id -> task for non-archived tasks."""
        from factory.kanban.card_text import index_by_card_id
        return index_by_card_id(self.list_tasks() if hasattr(self, "list_tasks") else self.get_tasks_by_title().values())

    def show_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Show full task data by ID."""
        res = self._hk("show", task_id, "--json")
        stdout = getattr(res, "stdout", "") or ""
        try:
            data = json.loads(stdout)
            if isinstance(data, dict):
                return data.get("task", data)
        except Exception:
            pass
        return None

    def get_task_status(self, task_id: str) -> Optional[str]:
        """Fetch current status of a task."""
        task = self.show_task(task_id)
        if task and isinstance(task, dict):
            return task.get("status")
        return None

    def create_task(
        self,
        title: str,
        body: str,
        assignee: str = "factory-mirror",
        initial_status: str = "blocked",
        card_id: Optional[str] = None,
    ) -> Optional[str]:
        """Create a task on the board and return its ID.

        ``card_id`` is the factory card slug used in the idempotency key, so a
        plain-language title can change without creating a duplicate.
        """
        res = self._hk(
            "create",
            title,
            "--body", body,
            "--assignee", assignee,
            "--initial-status", initial_status,
            "--idempotency-key", f"factory-card:{card_id or title}",
            "--created-by", "factory-kanban-orchestrator",
            "--json",
        )
        stdout = getattr(res, "stdout", "") or ""
        try:
            data = json.loads(stdout)
            if isinstance(data, dict) and "id" in data:
                return str(data["id"])
        except Exception:
            pass
        m = re.search(r"\bt_[0-9a-f]+\b", stdout)
        if m:
            return m.group(0)
        return None

    def edit_task(self, task_id: str, body: str, title: Optional[str] = None) -> None:
        """Update task body, and the title when one is given."""
        args = ["edit", task_id, "--body", body]
        if title:
            args.extend(["--title", title])
        self._hk(*args)

    def comment(self, task_id: str, comment: str) -> None:
        """Add a comment to task."""
        self._hk("comment", task_id, comment)

    def move_task(self, task_id: str, target: str, desc: str = "") -> Optional[str]:
        """Move task toward target status, routing through ready if needed."""
        target = target.lower()
        for _ in range(5):
            st = self.get_task_status(task_id)
            if st == target or st is None:
                return st
            if st == "done":
                # Never reopen finished cards
                return st
            if st != "ready":
                if st in ("blocked", "scheduled"):
                    self._hk("unblock", task_id, "--reason", f"sync -> {target}")
                elif st == "todo":
                    self._hk("promote", task_id, f"sync -> {target}")
                elif st == "review":
                    self._hk("reopen-review", task_id, "--reason", f"sync -> {target}")
                elif st == "running":
                    self._hk("reclaim", task_id, "--reason", f"sync -> {target}")
                else:
                    return st
                continue

            # Currently at 'ready':
            if target == "done":
                self._hk("complete", task_id, "--result", desc, "--force")
            elif target == "blocked":
                self._hk("block", task_id, f"status -> {desc}")
            elif target == "scheduled":
                self._hk("schedule", task_id, f"status -> {desc}")
            elif target == "review":
                self._hk("request-review", task_id, "--summary", f"status -> {desc}", "--force")
            elif target == "running":
                self._hk("claim", task_id)
        return self.get_task_status(task_id)

    # --- factory-61: control-plane pull lane verbs (docs/kanban-control-plane.md) ---
    # Each returns True only when the Hermes CLI exited 0.  None of them ever writes
    # `running` directly: `claim` is the only ready -> running path.

    def _ok(self, *args: str) -> bool:
        try:
            return getattr(self._hk(*args), "returncode", 1) == 0
        except Exception:
            return False

    def claim(self, task_id: str, ttl_seconds: int) -> bool:
        """Atomic ready -> running (CAS); False when another claimer won or the task is not ready."""
        return self._ok("claim", task_id, "--ttl", str(int(ttl_seconds)))

    def heartbeat(self, task_id: str, note: str = "") -> bool:
        args = ["heartbeat", task_id]
        if note:
            args += ["--note", note]
        return self._ok(*args)

    def request_review(self, task_id: str, summary: str) -> bool:
        return self._ok("request-review", task_id, "--summary", summary, "--force")

    def block(self, task_id: str, reason: str) -> bool:
        return self._ok("block", task_id, reason)

    def schedule(self, task_id: str, reason: str) -> bool:
        return self._ok("schedule", task_id, reason)

    def complete(self, task_id: str, result: str) -> bool:
        return self._ok("complete", task_id, "--result", result, "--force")

    def unblock(self, task_id: str, reason: str) -> bool:
        return self._ok("unblock", task_id, "--reason", reason)

    def reopen_review(self, task_id: str, reason: str) -> bool:
        return self._ok("reopen-review", task_id, "--reason", reason)

    def reclaim(self, task_id: str, reason: str) -> bool:
        return self._ok("reclaim", task_id, "--reason", reason)

    def assign(self, task_id: str, assignee: str) -> bool:
        return self._ok("assign", task_id, assignee)
