"""Review queue for Grok-interim-review and Claude re-review."""
import json
import os
import datetime
from typing import Optional, List, Dict, Any

from .locking import locked

_QUEUE_PATH = os.path.join(
    os.environ.get("FACTORY_DATA_ROOT")  # factory-64: data root override (docs/engine-scope.md)
    or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "state", "rereview-queue.jsonl"
)


class ReviewEntry:
    """One entry in the re-review queue."""
    def __init__(self, pr: str, merge_commit: str, card: str,
                 engine: str, grok_verdict: str,
                 merge_time: Optional[str] = None,
                 status: str = "pending",
                 rereviewed: bool = False):
        self.pr = pr
        self.merge_commit = merge_commit
        self.card = card
        self.engine = engine
        self.grok_verdict = grok_verdict  # "approved" or "changes_requested"
        self.merge_time = merge_time or datetime.datetime.now(
            datetime.timezone.utc
        ).isoformat()
        self.status = status  # "pending", "passed", "changes_requested", "reverted"
        self.rereviewed = rereviewed

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pr": self.pr,
            "merge_commit": self.merge_commit,
            "card": self.card,
            "engine": self.engine,
            "grok_verdict": self.grok_verdict,
            "merge_time": self.merge_time,
            "status": self.status,
            "rereviewed": self.rereviewed,
        }


class ReviewQueue:
    """Queue for Grok-interim reviews that need Claude re-review."""

    def __init__(self, queue_path: Optional[str] = None):
        self._path = queue_path or _QUEUE_PATH
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        if not os.path.exists(self._path):
            open(self._path, "w").close()

    def enqueue(self, pr: str, merge_commit: str, card: str,
                engine: str, grok_verdict: str = "approved") -> Dict[str, Any]:
        """Add a Grok-interim-reviewed PR/merge to the re-review queue."""
        entry = ReviewEntry(
            pr=pr,
            merge_commit=merge_commit,
            card=card,
            engine=engine,
            grok_verdict=grok_verdict,
        )
        with locked(self._path), open(self._path, "a") as f:
            f.write(json.dumps(entry.to_dict()) + "\n")
        return entry.to_dict()

    def peek_next(self) -> Optional[Dict[str, Any]]:
        """Get the oldest (next) unprocessed queue entry (FIFO)."""
        entries = self.read_all()
        for entry in entries:
            if entry.get("status") in ("pending",):
                return entry
        return None

    def _write_all(self, entries: List[Dict[str, Any]]) -> None:
        with locked(self._path):
            tmp = self._path + ".tmp.%d" % os.getpid()
            with open(tmp, "w") as f:
                for e in entries:
                    f.write(json.dumps(e) + "\n")
            os.replace(tmp, self._path)

    def _claude_closed(self) -> bool:
        """Claude breaker state, read from the store co-located with this queue."""
        path = os.path.join(os.path.dirname(self._path), "engine_health.json")
        try:
            with open(path) as f:
                state = (json.load(f).get("claude") or {}).get("state")
        except (OSError, ValueError):
            state = None
        return state in (None, "closed")

    def _mark_as_rereviewed_unlocked(self, pr: str) -> bool:
        """Mark a specific PR's queue entry as rereviewed with claude-rereviewed."""
        entries = self.read_all()
        for entry in entries:
            if entry.get("pr") == pr and entry.get("status") == "pending":
                entry["status"] = "passed"
                entry["rereviewed"] = True
                entry["label"] = "claude-rereviewed"
                entry["claude_rereviewed_at"] = datetime.datetime.now(
                    datetime.timezone.utc
                ).isoformat()
                self._write_all(entries)
                return True
        return False

    def _mark_as_changes_requested_unlocked(self, pr: str, new_card: str) -> Optional[Dict[str, Any]]:
        """Mark a PR as changes_requested and return the entry."""
        entries = self.read_all()
        for i, entry in enumerate(entries):
            if entry.get("pr") == pr and entry.get("status") == "pending":
                entries[i]["status"] = "changes_requested"
                entries[i]["follow_up_card"] = new_card
                self._write_all(entries)
                self._add_fix_card(entries[i], "changes_requested")
                return entries[i]
        return None

    def _mark_as_reverted_unlocked(self, pr: str, revert_pr: str) -> Optional[Dict[str, Any]]:
        """Serious issue: record the revert PR (git revert, never history rewrite) + fix card."""
        entries = self.read_all()
        for entry in entries:
            if entry.get("pr") == pr and entry.get("status") == "pending":
                entry["status"] = "reverted"
                entry["revert_pr"] = revert_pr
                entry["follow_up_card"] = f"fix-{entry['card']}-revert"
                self._write_all(entries)
                self._add_fix_card(entry, "revert")
                return entry
        return None

    def mark_as_rereviewed(self, pr: str) -> bool:
        with locked(self._path):
            return self._mark_as_rereviewed_unlocked(pr)

    def mark_as_changes_requested(self, pr: str, new_card: str) -> Optional[Dict[str, Any]]:
        with locked(self._path):
            return self._mark_as_changes_requested_unlocked(pr, new_card)

    def mark_as_reverted(self, pr: str, revert_pr: str) -> Optional[Dict[str, Any]]:
        with locked(self._path):
            return self._mark_as_reverted_unlocked(pr, revert_pr)

    def _add_fix_card(self, entry: Dict[str, Any], why: str) -> None:
        path = os.path.join(os.path.dirname(self._path), "fix-cards.jsonl")
        with locked(path), open(path, "a") as f:
            f.write(json.dumps({
                "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "card": entry.get("follow_up_card"), "source_card": entry.get("card"),
                "pr": entry.get("pr"), "merge_commit": entry.get("merge_commit"),
                "why": why, "revert_pr": entry.get("revert_pr"),
            }) + "\n")

    def drain(self, process_func=None, max_items: Optional[int] = None,
              require_claude_closed: bool = True) -> List[Dict[str, Any]]:
        """Claude re-review drain, oldest first. Entries are updated in place, never removed.

        Does nothing while the Claude breaker is not closed. max_items is the
        rate limit per drain call. process_func(entry) returns a verdict dict:
          {"verdict": "pass"}                         -> passed + claude-rereviewed
          {"verdict": "changes", "fix_card": "..."}   -> changes_requested + fix card
          {"verdict": "serious", "revert_pr": "..."}  -> reverted (via revert PR) + fix card
        Without process_func every pending entry is marked passed (test helper).
        """
        if require_claude_closed and not self._claude_closed():
            return []
        with locked(self._path + ".drain"):
            return self._drain_unlocked(process_func, max_items)

    def _drain_unlocked(self, process_func, max_items) -> List[Dict[str, Any]]:
        processed: List[Dict[str, Any]] = []
        pending = [e for e in self.read_all() if e.get("status") == "pending"]
        if max_items is not None:
            pending = pending[:max_items]
        for entry in pending:
            pr = entry.get("pr", "")
            result = process_func(entry) if process_func else {"verdict": "pass"}
            verdict = (result or {}).get("verdict", "pass")
            if verdict == "pass":
                self.mark_as_rereviewed(pr)
            elif verdict == "changes":
                self.mark_as_changes_requested(pr, result.get("fix_card") or f"fix-{entry.get('card')}")
            elif verdict == "serious":
                self.mark_as_reverted(pr, result.get("revert_pr") or f"revert-{pr}")
            else:
                continue  # unknown verdict: leave pending
            updated = next((e for e in self.read_all() if e.get("pr") == pr), entry)
            processed.append(updated)
        return processed

    def read_all(self) -> List[Dict[str, Any]]:
        """Read all queue entries."""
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
        """Clear the entire queue (for testing)."""
        with open(self._path, "w") as f:
            pass

    def count_pending(self) -> int:
        """Count pending (unprocessed) queue entries."""
        return sum(1 for e in self.read_all() if e.get("status") == "pending")

    def add_grok_reviewed_trailer(self, pr: str, merge_commit: str,
                                   card: str) -> Dict[str, str]:
        """Generate the grok-reviewed label/trailer string for a PR."""
        return {
            "pr": pr,
            "label": "grok-reviewed",
            "trailer": f"Grok-reviewed: {pr} {merge_commit} (card: {card}; pending Claude re-review)",
            "pr_label": f"[grok-reviewed] {pr}",
        }


def may_merge(reviewer: str, verdict: str, ci_passed: bool) -> bool:
    """Merge gate: only a PASS from Claude or Grok (interim) plus green CI may merge."""
    return (reviewer in ("claude", "grok")
            and str(verdict).lower() in ("pass", "approved", "approve")
            and bool(ci_passed))


def record_grok_merge(queue: "ReviewQueue", pr: str, merge_commit: str, card: str,
                      engine: str, grok_verdict: str, ci_passed: bool) -> Dict[str, Any]:
    """Grok-interim-reviewed merge: refuse unless the gate passes; else tag + queue for Claude."""
    if not may_merge("grok", grok_verdict, ci_passed):
        return {"merge_allowed": False, "reason": "Grok verdict not PASS or CI not green"}
    entry = queue.enqueue(pr, merge_commit, card, engine, grok_verdict)
    tag = queue.add_grok_reviewed_trailer(pr, merge_commit, card)
    return {"merge_allowed": True, "queued": entry, **tag}
