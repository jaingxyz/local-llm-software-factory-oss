"""Notification outbox: local file only (no outgoing messages)."""
import json
import os
import datetime
from typing import Optional, List, Dict, Any

from .locking import locked

_OUTBOX_PATH = os.path.join(
    os.environ.get("FACTORY_DATA_ROOT")  # factory-64: data root override (docs/engine-scope.md)
    or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "state", "notify-outbox.jsonl"
)


class NotificationOutbox:
    """Write notification messages to a local JSONL outbox file.

    Never sends anything externally. Pipeline scripts can check
    state/notify-outbox.jsonl for pending notifications.
    """

    def __init__(self, outbox_path: Optional[str] = None):
        self._path = outbox_path or _OUTBOX_PATH
        os.makedirs(os.path.dirname(self._path), exist_ok=True)

    def enqueue(self, message_type: str, engine: str = "",
                card: str = "", subject: str = "",
                detail: str = "", status: str = "pending") -> Dict[str, Any]:
        """Add a notification entry to the outbox."""
        entry = {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "type": message_type,  # "pause" or "resume"
            "engine": engine,
            "card": card,
            "subject": subject,
            "detail": detail,
            "status": status,  # "pending" (not yet processed)
        }
        with locked(self._path), open(self._path, "a") as f:
            f.write(json.dumps(entry) + "\n")
        return entry

    def enqueue_pause(self, engine: str, card: str = "",
                      reason: str = "", status: str = "pending") -> Dict[str, Any]:
        """Write exactly one 'pause' notification for a breaker opening."""
        subject = f"Circuit breaker OPEN: {engine}"
        detail = f"Engine {engine} circuit breaker opened. Reason: {reason or 'unspecified'}."
        return self.enqueue(
            message_type="pause",
            engine=engine,
            card=card,
            subject=subject,
            detail=detail,
            status=status
        )

    def enqueue_resume(self, engine: str, card: str = "",
                       status_detail: str = "", status: str = "pending") -> Dict[str, Any]:
        """Write exactly one 'resume' notification for a breaker closing."""
        subject = f"Circuit breaker CLOSED: {engine}"
        detail = f"Engine {engine} circuit breaker closed. Status: {status_detail or 'recovered'}."
        return self.enqueue(
            message_type="resume",
            engine=engine,
            card=card,
            subject=subject,
            detail=detail,
            status=status
        )

    def list_pending(self) -> List[Dict[str, Any]]:
        """List all pending (unprocessed) notifications."""
        entries = []
        try:
            with open(self._path) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            entry = json.loads(line)
                            if entry.get("status") == "pending":
                                entries.append(entry)
                        except json.JSONDecodeError:
                            continue
        except FileNotFoundError:
            pass
        return entries

    def mark_processed(self, index: int) -> None:
        """Mark notification at index as processed."""
        with locked(self._path):
            entries = self.read_all()
            if 0 <= index < len(entries):
                entries[index]["status"] = "processed"
                entries[index]["processed_at"] = datetime.datetime.now(
                    datetime.timezone.utc
                ).isoformat()
                tmp = self._path + ".tmp.%d" % os.getpid()
                with open(tmp, "w") as f:
                    for entry in entries:
                        f.write(json.dumps(entry) + "\n")
                os.replace(tmp, self._path)

    def read_all(self) -> List[Dict[str, Any]]:
        """Read all notification entries."""
        entries = []
        try:
            with open(self._path) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            entries.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        except FileNotFoundError:
            pass
        return entries

    def clear(self) -> None:
        """Clear all notifications (for testing)."""
        with open(self._path, "w") as f:
            pass

    def pause_count(self) -> int:
        """Count pending pause notifications."""
        return sum(1 for e in self.list_pending() if e.get("type") == "pause")

    def resume_count(self) -> int:
        """Count pending resume notifications."""
        return sum(1 for e in self.list_pending() if e.get("type") == "resume")
