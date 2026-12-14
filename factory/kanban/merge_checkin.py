"""Merge check-in: one short check-in ping each time a card merges, on any board.

The merge gate (``ops/hermes/factory-review-merge-gate.sh``) runs ``ping`` right after it writes
``jobs/<card>.merged``; the status reaper (``ops/hermes/factory-status-reaper.sh``) runs ``sweep``
every tick to retry a card whose earlier ping failed.

* Sender: ``factory.kanban.idle_watchdog.send_idle_checkin`` (reads the webhook env file at
  runtime, never logs its values). No env file: skip quietly, no attempt counted.
* Board: the card's board (``board_order.board_for_card``, the rule the kanban mirror uses).
* Once only: ``jobs/<card>.merged.pinged`` is written only after HTTP 2xx.
* Bounded retry: ``jobs/<card>.merged.ping-attempts`` counts attempts; after 3 failures
  "giving up" is logged once and nothing more is sent.
* Never blocks a merge: the POST has a hard outer time limit and every error is swallowed;
  ``main`` always exits 0.  Log: ``jobs/merge-checkin.log`` (no secrets, no payload bodies).

    python -m factory.kanban.merge_checkin ping --card C --jobs-dir J --tasks-dir T
    python -m factory.kanban.merge_checkin sweep --jobs-dir J --tasks-dir T
"""
from __future__ import annotations

import argparse
import fcntl
import glob
import os
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

STATUS = "merged"
MAX_ATTEMPTS = 3
SUMMARY_MAX = 500
TITLE_MAX = 200
INNER_TIMEOUT_S = 5.0
OUTER_TIMEOUT_S = 8.0
LOG_NAME = "merge-checkin.log"
_CARD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_ROUND_RE = re.compile(r"\.r(\d+)\.status$")

Sender = Callable[[str, str, str, str, float], bool]


def _log(jobs_dir: str, line: str) -> None:
    try:
        with open(os.path.join(jobs_dir, LOG_NAME), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%F %T %Z')} {line}\n")
    except OSError:
        pass


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _title(md: str, card: str) -> str:
    for line in md.splitlines():
        if line.startswith("# "):
            return line[2:].strip()[:TITLE_MAX] or card
    return card


def _merged_fields(text: str) -> Tuple[str, str]:
    vals: Dict[str, str] = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if sep and k in ("PR", "when") and v.strip():
            vals[k] = v.strip()
    return vals.get("PR", "unknown"), vals.get("when", "unknown")


def _rounds(jobs_dir: str, card: str) -> str:
    nums = []
    for p in glob.glob(os.path.join(glob.escape(jobs_dir), glob.escape(card) + ".r*.status")):
        m = _ROUND_RE.search(os.path.basename(p))
        if m and os.path.basename(p) == f"{card}.r{m.group(1)}.status":
            nums.append(int(m.group(1)))
    return str(max(nums)) if nums else "unknown"


def _queue_left(card: str, jobs_dir: str, tasks_dir: str, inbox_dir: str) -> List[str]:
    """Live queued cards in queue order: not this card, not merged/done, not held."""
    from factory.inbox.processor import load_queue
    left: List[str] = []
    for e in load_queue(inbox_dir):
        c = e["card"]
        if c == card or c in left or not _CARD_RE.match(c):
            continue
        if os.path.exists(os.path.join(jobs_dir, f"{c}.merged")) \
                or os.path.exists(os.path.join(tasks_dir, f"{c}.done")) \
                or os.path.exists(os.path.join(tasks_dir, f"{c}.hold")):
            continue
        left.append(c)
    return left


def build_message(card: str, jobs_dir: str, tasks_dir: str, inbox_dir: str,
                  targets: Optional[Tuple[Dict[str, Any], Optional[str]]] = None) -> Tuple[str, str]:
    """``(board, summary)`` for the merged card; summary is at most 500 characters."""
    from factory.kanban import board_order
    md = _read(os.path.join(tasks_dir, f"{card}.md"))
    tg, default = targets if targets is not None else board_order.load_targets()
    board = board_order.board_for_card(md, tg, default)
    pr, when = _merged_fields(_read(os.path.join(jobs_dir, f"{card}.merged")))
    left = _queue_left(card, jobs_dir, tasks_dir, inbox_dir)
    summary = (f"{_title(md, card)} | PR: {pr} | merged: {when} | rounds: {_rounds(jobs_dir, card)}"
               f" | cards left: {len(left)} | next: {left[0] if left else 'none'}")
    return board, summary[:SUMMARY_MAX]


def _send_bounded(sender: Sender, args: Tuple[Any, ...], outer_timeout: float) -> bool:
    """Run the sender with a hard outer time limit; a hang or an error is a failed attempt."""
    result: Dict[str, Any] = {}

    def run() -> None:
        try:
            result["ok"] = bool(sender(*args))
        except Exception as exc:  # noqa: BLE001 - a failed POST must never escape
            result["err"] = type(exc).__name__

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(outer_timeout)
    if th.is_alive():
        result["err"] = "timed out"
    return bool(result.get("ok")) and "err" not in result


def _attempts(path: str) -> int:
    try:
        return max(0, int(_read(path).strip() or "0"))
    except ValueError:
        return 0


def ping_merged(card: str, jobs_dir: str, tasks_dir: str, inbox_dir: Optional[str] = None,
                sender: Optional[Sender] = None, creds_available: Optional[Callable[[], bool]] = None,
                env_file: Optional[str] = None,
                targets: Optional[Tuple[Dict[str, Any], Optional[str]]] = None,
                outer_timeout: float = OUTER_TIMEOUT_S) -> str:
    """Send the merge check-in for ``card`` at most once; return what happened."""
    if not _CARD_RE.match(card or ""):
        return "bad-card"
    merged = os.path.join(jobs_dir, f"{card}.merged")
    pinged, attempts_f = merged + ".pinged", merged + ".ping-attempts"
    if not os.path.isfile(merged):
        return "not-merged"
    if os.path.exists(pinged):
        return "already-pinged"
    if inbox_dir is None:
        from factory.inbox.processor import default_inbox_dir
        inbox_dir = default_inbox_dir(tasks_dir)
    from factory.kanban import idle_watchdog
    if creds_available is None:
        creds_available = lambda: idle_watchdog._load_webhook_env(env_file) is not None  # noqa: E731
    if sender is None:
        def sender(summary: str, status: str, board: str, feature: str, timeout: float) -> bool:
            return idle_watchdog.send_idle_checkin(summary, status=status, env_file=env_file,
                                                   board=board, feature=feature, timeout=timeout)
    with open(merged + ".ping-lock", "a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return "locked"
        try:
            if os.path.exists(pinged):
                return "already-pinged"
            n = _attempts(attempts_f)
            if n >= MAX_ATTEMPTS:
                return "gave-up"
            if not creds_available():
                _log(jobs_dir, f"{card} skipped: no webhook env file")
                return "skipped"
            board, summary = build_message(card, jobs_dir, tasks_dir, inbox_dir, targets)
            n += 1
            with open(attempts_f, "w", encoding="utf-8") as f:
                f.write(f"{n}\n")
            if _send_bounded(sender, (summary, STATUS, board, card, INNER_TIMEOUT_S), outer_timeout):
                with open(pinged, "w", encoding="utf-8") as f:
                    f.write(f"pinged {time.strftime('%F %T %Z')} board={board} attempt={n}\n")
                _log(jobs_dir, f"{card} pinged board={board} attempt={n}")
                return "pinged"
            _log(jobs_dir, f"{card} ping failed attempt={n}/{MAX_ATTEMPTS}")
            if n >= MAX_ATTEMPTS:
                _log(jobs_dir, f"{card} giving up after {n} failed attempts")
                return "gave-up"
            return "failed"
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def sweep(jobs_dir: str, tasks_dir: str, **kw: Any) -> Dict[str, str]:
    """Retry merged cards with an earlier failed attempt (never pings old, untried merges)."""
    out: Dict[str, str] = {}
    pattern = os.path.join(glob.escape(jobs_dir), "*.merged.ping-attempts")
    for p in sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True):
        card = os.path.basename(p)[: -len(".merged.ping-attempts")]
        if os.path.exists(os.path.join(jobs_dir, f"{card}.merged.pinged")):
            continue
        out[card] = ping_merged(card, jobs_dir, tasks_dir, **kw)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m factory.kanban.merge_checkin")
    ap.add_argument("cmd", choices=("ping", "sweep"))
    ap.add_argument("--card", default="")
    ap.add_argument("--jobs-dir", required=True)
    ap.add_argument("--tasks-dir", required=True)
    ap.add_argument("--inbox-dir", default=None)
    ap.add_argument("--env-file", default=None)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "ping":
            ping_merged(a.card, a.jobs_dir, a.tasks_dir, inbox_dir=a.inbox_dir, env_file=a.env_file)
        else:
            sweep(a.jobs_dir, a.tasks_dir, inbox_dir=a.inbox_dir, env_file=a.env_file)
    except Exception as exc:  # noqa: BLE001 - never fail or delay the merge
        _log(a.jobs_dir, f"{a.card or 'sweep'} error: {type(exc).__name__}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
