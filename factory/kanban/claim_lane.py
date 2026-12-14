"""factory-61: Hermes Kanban as the factory control plane (control-plane pull lane).

Hermes Kanban owns the card lifecycle; ``factory-job.sh`` stays the execution
plane.  The factory *pulls* work itself — nothing here spawns a Hermes chat
worker:

* Cards are assigned to ``factory-worker``, a non-profile name.  The gateway
  dispatcher records ``skipped_nonspawnable`` for it and never spawns
  ``kanban_worker_client``.  No ``~/.hermes/profiles/factory-worker/`` exists.
* ``ready -> running`` only through ``hermes kanban claim <task_id> --ttl``
  (atomic CAS, >= 3600s TTL), then ``worker_pid`` is registered and the stall
  watchdog heartbeats.  ``running`` is never written any other way.
* A finished round goes to ``review`` (``request-review --force``); a stalled,
  failed or aborted round is ``block``-ed with a real reason; a merged PR is
  ``complete``-d with the PR link and round.
* A human hold (a card a human moved to Blocked/Scheduled, or parked in
  Todo/Triage) is never clobbered: only holds the factory itself made (recorded
  in ``jobs/kanban-lane.json``) are released by the factory.
* Hermes routes a repeated block of the same kind (after an unblock) to Triage
  (``BLOCK_RECURRENCE_LIMIT``; only ``complete`` resets the counter).  A factory
  block that lands in Triage is recorded as a factory hold (``parked``) and the
  factory releases it through Hermes's own ``specify_triage_task`` (no LLM;
  ``triage -> todo -> ready``), so two failed rounds never strand a card.
* Hermes only blocks ``running``/``ready`` tasks: a factory block of a card in
  Review first reopens it (``reopen-review``), then blocks with the reason.

Gated by the ``kanban_claim_lane`` flag (off = legacy behaviour, no board
writes from here).  See docs/kanban-control-plane.md.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from factory.flags import get_flag
from factory.kanban.board import KanbanBoard

FLAG_NAME = "kanban_claim_lane"
BOARD = "software-factory"
ASSIGNEE = "factory-worker"
LEGACY_ASSIGNEES = ("factory-mirror",)
BOARD_NAME = "Software factory"
BOARD_DESCRIPTION = (
    "Software Factory control board, driven by a factory-worker pull lane; "
    "not a Hermes chat dispatcher"
)
# A factory round runs up to ~58 min (JOB_LIMIT 3480s); the Hermes default TTL is 900s.
MIN_CLAIM_TTL_S = 3600
STATE_FILE = "kanban-lane.json"

HOLD_STATUSES = ("blocked", "scheduled")
PARKED_STATUSES = ("todo", "triage")

# begin_round return codes (factory-job.sh acts on them)
RC_OK = 0
RC_HOLD = 10      # human hold / parked card: do not start the round
RC_DONE = 11      # board task is done: never reopen
RC_DOUBLE = 12    # another live run of this same round already holds the claim: double start refused
RC_STALE = 13     # a live claim of an earlier round still holds the card: this round is not started

Runner = Callable[[List[str]], Any]

# Run with the Hermes venv python: publish the factory-job.sh PID as the run's worker_pid
# through Hermes's own worker-side API (adopt_worker_pid). Read/write via Hermes code only;
# no Hermes source is modified.
_REGISTER_PID_SNIPPET = r"""
import sys
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as kd
board, tid, pid = sys.argv[1], sys.argv[2], int(sys.argv[3])
with kbc.connect_closing(board=board) as conn:
    t = kb.get_task(conn, tid)
    if t is None or t.status != "running" or t.current_run_id is None:
        sys.exit(2)
    sys.exit(0 if kd.adopt_worker_pid(conn, tid, int(t.current_run_id), pid) else 3)
"""

# Release a factory-made Triage park (Hermes block-loop breaker) with Hermes's own non-LLM
# ``specify_triage_task`` (triage -> todo, then recompute_ready -> ready when no parent is open).
_RELEASE_TRIAGE_SNIPPET = r"""
import sys
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
board, tid, author = sys.argv[1], sys.argv[2], sys.argv[3]
with kbc.connect_closing(board=board) as conn:
    sys.exit(0 if kb.specify_triage_task(conn, tid, author=author) else 2)
"""


def is_claim_lane_enabled(flags_path: Optional[str] = None) -> bool:
    """True only when the kanban_claim_lane flag is explicitly 'on'."""
    return get_flag(FLAG_NAME, "off", flags_path, ("off", "on")) == "on"


def claim_ttl() -> int:
    """Claim TTL in seconds: FACTORY_KANBAN_CLAIM_TTL, never below MIN_CLAIM_TTL_S."""
    try:
        ttl = int(os.environ.get("FACTORY_KANBAN_CLAIM_TTL", MIN_CLAIM_TTL_S))
    except ValueError:
        ttl = MIN_CLAIM_TTL_S
    return max(ttl, MIN_CLAIM_TTL_S)


def default_jobs_dir() -> str:
    return os.path.join(os.path.expanduser("~/.hermes"), "handoffs", "jobs")


def hermes_python() -> str:
    return os.environ.get("FACTORY_HERMES_PYTHON") or os.path.expanduser(
        "~/.hermes/hermes-agent/venv/bin/python")


# --- lane state: which holds the factory made, last PR/round per card -------------------

class LaneState:
    """``jobs/kanban-lane.json``: {card: {tid, factory_hold, round, engine, pr}}.

    ``factory_hold`` is the reason string of a block/schedule the factory itself
    wrote.  A blocked/scheduled card without it is a human hold.
    """

    def __init__(self, jobs_dir: Optional[str] = None) -> None:
        self.path = os.path.join(jobs_dir or default_jobs_dir(), STATE_FILE)
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            self.data: Dict[str, Dict[str, Any]] = data if isinstance(data, dict) else {}
        except Exception:
            self.data = {}

    def get(self, card: str) -> Dict[str, Any]:
        return self.data.get(card) or {}

    def update(self, card: str, **fields: Any) -> None:
        cur = dict(self.get(card))
        cur.update(fields)
        self.data[card] = cur
        self.save()

    def is_factory_hold(self, card: str) -> bool:
        return bool(self.get(card).get("factory_hold"))

    def factory_parked(self, card: str) -> Optional[str]:
        """Todo/Triage column a factory block landed in (Hermes loop breaker), else None."""
        s = self.get(card)
        return s.get("parked") if s.get("factory_hold") else None

    def save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = f"{self.path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1, sort_keys=True)
            os.replace(tmp, self.path)
        except Exception as e:
            print(f"kanban lane: state write failed: {e}", file=sys.stderr)


def is_factory_park(card: str, status: Optional[str], state: LaneState) -> bool:
    """A Todo/Triage card that got there from a factory block (Hermes block-loop breaker)."""
    return status in PARKED_STATUSES and state.factory_parked(card) == status


def is_human_hold(card: str, status: Optional[str], state: LaneState) -> bool:
    """A Blocked/Scheduled card the factory did not block, or a Todo/Triage card the factory
    did not park there."""
    if status in PARKED_STATUSES:
        return not is_factory_park(card, status, state)
    return status in HOLD_STATUSES and not state.is_factory_hold(card)


# --- board order ------------------------------------------------------------------------

def _priority(task: Dict[str, Any]) -> int:
    try:
        return int(task.get("priority") or 0)
    except (TypeError, ValueError):
        return 0


def ready_order(
    candidates: Sequence[str],
    tasks_by_title: Dict[str, Dict[str, Any]],
    priorities: Optional[Dict[str, int]] = None,
) -> List[str]:
    """Candidates on the board's Ready column, in board order.

    Hermes orders a queue column by priority DESC (raised by a drag / the
    priority field on /kanban).  Equal priorities keep the factory order the
    caller passed in (inbox queue, then card Order:), so a board where nobody
    has set a priority picks exactly what the factory picked before.
    ``priorities`` (factory-230): each card's priority on its home board (its target
    repo's board), which wins over the factory board's copy.
    """
    ready = [c for c in candidates if (tasks_by_title.get(c) or {}).get("status") == "ready"]
    idx = {c: i for i, c in enumerate(ready)}
    pri = priorities or {}
    return sorted(ready, key=lambda c: (-int(pri.get(c, _priority(tasks_by_title[c]))), idx[c]))


# --- board helpers ----------------------------------------------------------------------

def find_task(board: KanbanBoard, card: str) -> Optional[Dict[str, Any]]:
    try:
        return board.get_tasks_by_title().get(card)
    except Exception:
        return None


def task_body(card: str, line: str, tasks_dir: str | None = None) -> str:
    """Readable card body used when the claim lane updates a live task."""
    from factory.kanban.card_text import (
        card_body, heading_and_summary, plain_status, pr_url, repo_url_from_task,
    )
    md = ""
    path = os.path.join(
        tasks_dir or os.path.expanduser("~/.hermes/handoffs/tasks"),
        f"{card}.md",
    )
    try:
        with open(path, errors="ignore") as fh:
            md = fh.read()
    except OSError:
        pass
    _, summary = heading_and_summary(md)
    low = (line or "").lower()
    if low.startswith("review"):
        key = "in-review"
    elif low.startswith("blocked"):
        key = "blocked"
    elif "merged" in low:
        key = "merged"
    elif low.startswith("held"):
        key = "held"
    else:
        key = "building"
    return card_body(
        card,
        status_line=plain_status(key, line),
        summary=summary,
        pr=pr_url(repo_url_from_task(md), desc=line),
    )


def _run_hermes_snippet(snippet: str, args: Sequence[str], runner: Optional[Runner] = None) -> bool:
    cmd = [hermes_python(), "-c", snippet, *args]
    try:
        if runner is not None:
            res = runner(cmd)
        else:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        return getattr(res, "returncode", 1) == 0
    except Exception:
        return False


def register_worker_pid(
    task_id: str, pid: int, board: str = BOARD, runner: Optional[Runner] = None,
) -> bool:
    """Record ``pid`` as the claimed run's worker_pid (Hermes adopt_worker_pid)."""
    return _run_hermes_snippet(_REGISTER_PID_SNIPPET, [board, task_id, str(int(pid))], runner)


def release_triage(
    task_id: str, board: str = BOARD, runner: Optional[Runner] = None,
) -> bool:
    """Move a factory-parked Triage task back (triage -> todo -> ready) via Hermes's own API."""
    return _run_hermes_snippet(_RELEASE_TRIAGE_SNIPPET, [board, task_id, ASSIGNEE], runner)


def factory_block(
    board: KanbanBoard, state: LaneState, card: str, task_id: str, reason: str,
    kind: str = "block",
) -> bool:
    """Block (or schedule) as the factory, recording the hold so the factory may release it.

    A card in Review is reopened first (Hermes only blocks running/ready).  When Hermes's
    block-loop breaker routes the block to Triage/Todo, that column is recorded as the
    factory's own park so the lane can release it later instead of treating it as a human hold.
    """
    reason = reason if reason.startswith("factory") else f"factory: {reason}"
    if board.get_task_status(task_id) == "review":
        if not board.reopen_review(task_id, f"{reason} (reopened to block)"):
            return False
    ok = board.schedule(task_id, reason) if kind == "schedule" else board.block(task_id, reason)
    if ok:
        landed = board.get_task_status(task_id)
        state.update(card, tid=task_id, factory_hold=reason,
                     parked=landed if landed in PARKED_STATUSES else None)
    return ok


def release_factory_hold(
    board: KanbanBoard, state: LaneState, card: str, task_id: str, reason: str,
    runner: Optional[Runner] = None,
) -> bool:
    """Release a hold the factory made (unblock, or triage release); refuses (False) for a human hold."""
    if not state.is_factory_hold(card):
        return False
    st = board.get_task_status(task_id)
    if st in PARKED_STATUSES:
        if not is_factory_park(card, st, state):
            return False
        if st == "triage" and not release_triage(task_id, board=board.board, runner=runner):
            return False
        # todo: Hermes promotes it to ready once its parents are done (or a human promotes it)
        ok = board.get_task_status(task_id) == "ready"
    else:
        ok = board.unblock(task_id, f"factory: {reason}")
    if ok:
        state.update(card, tid=task_id, factory_hold=None, parked=None)
    return ok


# --- execution-plane hooks (factory-job.sh) ---------------------------------------------

def begin_round(
    board: KanbanBoard,
    state: LaneState,
    card: str,
    round_num: int,
    engine: str,
    pid: int,
    env_task_id: Optional[str] = None,
    pid_runner: Optional[Runner] = None,
) -> Tuple[int, str]:
    """Claim the card's board task for this round (or adopt the tick's claim).

    RC_OK: claimed/adopted, or the board is unavailable (fail open: the board
    must never stop the factory; the claim CAS is a backstop, not the gate).
    RC_HOLD / RC_DONE / RC_DOUBLE: do not start the round.
    """
    task = find_task(board, card)
    if not task or not task.get("id"):
        return RC_OK, "no board task found; round runs unclaimed (fail open)"
    tid = str(task["id"])
    st = board.get_task_status(tid) or task.get("status")
    if st is None:
        return RC_OK, f"{tid}: board status unavailable; round runs unclaimed (fail open)"

    if st == "running":
        if env_task_id and env_task_id == tid:
            adopted = True
        else:
            prev = state.get(card).get("round")
            if isinstance(prev, int) and 0 < prev < round_num:
                return RC_STALE, (f"{tid} still running under the r{prev} claim (not written back yet); "
                                  f"r{round_num} not started")
            return RC_DOUBLE, f"{tid} already running under another claim; double start refused"
    else:
        adopted = False
        if st == "done":
            return RC_DONE, f"{tid} is done on the board; not reopening"
        if is_human_hold(card, st, state):
            return RC_HOLD, f"{tid} is {st} on the board (human hold); round not started"
        if st in HOLD_STATUSES or st in PARKED_STATUSES:
            release_factory_hold(board, state, card, tid, f"r{round_num} starting", runner=pid_runner)
        elif st == "review":
            board.reopen_review(tid, f"factory: fix round r{round_num} starting")
        if not board.claim(tid, claim_ttl()):
            now = board.get_task_status(tid)
            if now == "running":
                return RC_DOUBLE, f"{tid} claimed by another runner first; double start refused"
            return RC_OK, f"{tid}: claim failed (status={now}); round runs unclaimed (fail open)"

    pid_ok = register_worker_pid(tid, pid, board=board.board, runner=pid_runner)
    line = f"running r{round_num} engine={engine} (factory-job.sh pid {pid})"
    board.edit_task(tid, task_body(card, line))
    board.heartbeat(tid, f"r{round_num} engine={engine} started pid={pid}")
    state.update(card, tid=tid, round=round_num, engine=engine, factory_hold=None, parked=None)
    how = "adopted tick claim" if adopted else f"claimed (ttl {claim_ttl()}s)"
    return RC_OK, f"{tid} {how}; worker_pid={'set' if pid_ok else 'NOT set'}"


def heartbeat(board: KanbanBoard, card: str, note: str) -> str:
    task = find_task(board, card)
    if not task or task.get("status") != "running":
        return "no running board task; heartbeat skipped"
    ok = board.heartbeat(str(task["id"]), note)
    return f"heartbeat {'ok' if ok else 'FAILED'} {task['id']}"


def end_round(
    board: KanbanBoard,
    state: LaneState,
    card: str,
    round_num: int,
    engine: str,
    status_line: str,
    pr_url: str = "",
) -> str:
    """Write the round's outcome back: review on a finished round, block otherwise.

    Only a task still ``running`` is touched: a card a human moved while the
    round ran keeps the human's column.
    """
    task = find_task(board, card)
    if not task or not task.get("id"):
        return "no board task; nothing written"
    tid = str(task["id"])
    st = board.get_task_status(tid) or task.get("status")
    if pr_url:
        state.update(card, tid=tid, pr=pr_url, round=round_num, engine=engine)
    if st != "running":
        return f"{tid} is {st} on the board (moved while the round ran); not clobbering"
    pr = pr_url or "none"
    status_line = (status_line or "unknown").strip()
    if status_line.startswith("done"):
        summary = f"r{round_num} engine={engine} PR={pr} {status_line}"
        board.edit_task(tid, task_body(card, f"review r{round_num} engine={engine} PR={pr}"))
        ok = board.request_review(tid, summary)
        return f"{tid} request-review {'ok' if ok else 'FAILED'}: {summary}"
    reason = f"factory r{round_num} engine={engine}: {status_line}" + (f" PR={pr_url}" if pr_url else "")
    board.edit_task(tid, task_body(card, f"blocked r{round_num} engine={engine}: {status_line}"))
    ok = factory_block(board, state, card, tid, reason)
    return f"{tid} block {'ok' if ok else 'FAILED'}: {reason}"


# --- control-plane writes (orchestrator tick) -------------------------------------------

def complete_merged(
    board: KanbanBoard, state: LaneState, card: str, task_id: str, round_num: int, engine: str,
    pr_url: str = "",
) -> bool:
    """Mark a merged card done with its PR link and round."""
    s = state.get(card)
    pr = pr_url or s.get("pr") or "PR link unknown"
    rn = round_num or s.get("round") or 0
    eng = engine or s.get("engine") or "?"
    ok = board.complete(task_id, f"merged into main: {pr} (round r{rn}, engine={eng})")
    if ok:
        state.update(card, tid=task_id, factory_hold=None, parked=None)
    return ok


def lane_move(
    board: KanbanBoard,
    state: LaneState,
    card: str,
    task_id: str,
    target: str,
    desc: str,
    round_num: int = 0,
    engine: str = "",
    runner: Optional[Runner] = None,
) -> Optional[str]:
    """Lane-safe replacement for ``KanbanBoard.move_task`` used by the tick.

    * ``running`` is never written (only a claim may do that) -> no-op.
    * A ``running`` task belongs to its round (factory-job.sh writes it back); the tick only
      completes it on a merge.  A dead job's claim is reclaimed by Hermes (expired TTL, dead
      worker_pid) and blocked on a later tick.
    * A human hold (or Todo/Triage park) is never moved.
    * ``done`` completes; ``blocked``/``scheduled`` are factory holds with a reason;
      ``review`` requests review; ``ready`` releases only a factory hold.
    Returns the action taken, or None when nothing was written.
    """
    target = target.lower()
    if target == "running":
        return None
    st = board.get_task_status(task_id)
    if st is None or st == target or st == "done":
        return None
    if target == "done":
        return "complete" if complete_merged(board, state, card, task_id, round_num, engine) else None
    if st == "running":
        return None
    if is_human_hold(card, st, state):
        return None
    factory_held = st in HOLD_STATUSES or st in PARKED_STATUSES  # human holds returned above
    if target in HOLD_STATUSES:
        if factory_held:
            # already a factory hold of the other kind: keep it, just refresh the reason
            state.update(card, tid=task_id, factory_hold=f"factory: {desc}")
            return None
        kind = "schedule" if target == "scheduled" else "block"
        return target if factory_block(board, state, card, task_id, desc, kind=kind) else None
    if target == "review":
        if factory_held and not release_factory_hold(board, state, card, task_id, "-> review", runner=runner):
            return None
        return "review" if board.request_review(task_id, f"factory: {desc}") else None
    if target == "ready":
        if factory_held:
            return "ready" if release_factory_hold(board, state, card, task_id, desc, runner=runner) else None
        if st == "review":
            return "ready" if board.reopen_review(task_id, f"factory: {desc}") else None
        return None
    return None


def adopt_legacy_assignees(
    board: KanbanBoard, tasks_by_title: Dict[str, Dict[str, Any]], cards: Iterable[str],
) -> List[str]:
    """Reassign factory cards still on a legacy mirror assignee to the pull-lane assignee."""
    moved = []
    for c in cards:
        t = tasks_by_title.get(c) or {}
        if (t.get("assignee") in LEGACY_ASSIGNEES and t.get("id")
                and t.get("status") not in ("running", "done", "archived")):
            if board.assign(str(t["id"]), ASSIGNEE):
                t["assignee"] = ASSIGNEE
                moved.append(c)
    return moved


# --- CLI (factory-job.sh) ---------------------------------------------------------------

def _main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="factory.kanban.claim_lane")
    ap.add_argument("action", choices=("begin", "heartbeat", "end"))
    ap.add_argument("--card", required=True)
    ap.add_argument("--round", type=int, default=0)
    ap.add_argument("--engine", default="?")
    ap.add_argument("--pid", type=int, default=0)
    ap.add_argument("--status", default="")
    ap.add_argument("--pr", default="")
    ap.add_argument("--note", default="")
    ap.add_argument("--jobs-dir", default=None)
    ap.add_argument("--flags-path", default=None)
    a = ap.parse_args(argv)
    if not is_claim_lane_enabled(a.flags_path):
        return RC_OK
    board = KanbanBoard(board=BOARD)
    state = LaneState(a.jobs_dir)
    try:
        if a.action == "begin":
            rc, msg = begin_round(board, state, a.card, a.round, a.engine, a.pid or os.getppid(),
                                  env_task_id=os.environ.get("FACTORY_KANBAN_TASK_ID") or None)
            print(f"KANBAN begin rc={rc}: {msg}")
            return rc
        if a.action == "heartbeat":
            print(f"KANBAN {heartbeat(board, a.card, a.note or f'r{a.round} engine={a.engine}')}")
            return RC_OK
        print(f"KANBAN end: {end_round(board, state, a.card, a.round, a.engine, a.status, a.pr)}")
        return RC_OK
    except Exception as e:  # the board must never fail a factory round
        print(f"KANBAN {a.action} error (ignored): {type(e).__name__}: {e}")
        return RC_OK


if __name__ == "__main__":
    sys.exit(_main())
