"""Hermes inbox processor (Card 29).

Grok Bot drops decision files into ~/.hermes/handoffs/inbox/. Each orchestrator tick
(factory.kanban.orchestrator.tick, every 5 min) calls process_inbox():

- valid file   -> apply (release holds, hold cards, queue order) -> inbox/processed/
- invalid file -> inbox/rejected/ with <name>.reason next to it
- either way   -> factory-report.sh factory-inbox inbox "<accepted list | reason>"

Files are only ever moved, never deleted; released .hold markers are moved to
tasks/hold-backup/. Nothing here launches a round: the tick's existing path starts at
most one card per tick and only when no local agent is running. The queue only orders
and (for order: sequential) gates cards via order_eligible().
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from factory.inbox.schema import Decision, InboxError, load_decision

Runner = Callable[[List[str]], Any]

REPORT_CARD = "factory-inbox"
REPORT_EVENT = "inbox"
DONE_STATES = ("merged", "superseded")
# a sequential card waiting on one of these will not move without a human/Grok Bot decision
STALLED_STATES = ("held", "blocked", "stuck", "failed_empty_round")


class PartiallyApplied(Exception):
    """apply_decision failed after it had already changed holds (queue already saved)."""


def default_inbox_dir(tasks_dir: str) -> str:
    """Inbox is a sibling of tasks/ (~/.hermes/handoffs/inbox for the real tasks dir)."""
    return os.path.join(os.path.dirname(os.path.abspath(tasks_dir)), "inbox")


def _queue_path(inbox_dir: str) -> str:
    return os.path.join(inbox_dir, "state", "queue.json")


def load_queue(inbox_dir: str) -> List[Dict[str, Any]]:
    """Return queue entries [{card, after, order, rebase_to, source, ts}] (empty on any error)."""
    try:
        with open(_queue_path(inbox_dir), encoding="utf-8") as f:
            data = json.load(f)
        entries = data.get("cards", []) if isinstance(data, dict) else []
        return [e for e in entries if isinstance(e, dict) and isinstance(e.get("card"), str)]
    except Exception:
        return []


def save_queue(inbox_dir: str, entries: List[Dict[str, Any]]) -> None:
    path = _queue_path(inbox_dir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"cards": entries, "updated": time.strftime("%F %T")}, f, indent=1)
        f.write("\n")
    os.replace(tmp, path)


def _unique_dest(directory: str, name: str) -> str:
    os.makedirs(directory, exist_ok=True)
    dest = os.path.join(directory, name)
    n = 1
    while os.path.lexists(dest):
        dest = os.path.join(directory, f"{name}.{n}")
        n += 1
    return dest


def _log(inbox_dir: str, line: str) -> None:
    try:
        with open(os.path.join(inbox_dir, "state", "inbox.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%F %T')} {line}\n")
    except Exception:
        pass


def send_ack(summary: str, runner: Optional[Runner] = None) -> None:
    """Acknowledge to Grok Bot via factory-report.sh (args only; never a shell string)."""
    report_bin = os.path.expanduser("~/.hermes/bin/factory-report.sh")
    if not os.path.exists(report_bin):
        report_bin = "factory-report.sh"
    cmd = [report_bin, REPORT_CARD, REPORT_EVENT, summary[:900]]
    try:
        if runner is not None:
            runner(cmd)
        else:
            subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
    except Exception:
        pass


def release_hold(card: str, tasks_dir: str) -> Optional[str]:
    """Move tasks/<card>.hold to tasks/hold-backup/<card>.hold.<ts>; return the backup path."""
    hold = os.path.join(tasks_dir, f"{card}.hold")
    if not os.path.isfile(hold):
        return None
    dest = _unique_dest(os.path.join(tasks_dir, "hold-backup"), f"{card}.hold.{time.strftime('%Y%m%d-%H%M%S')}")
    os.rename(hold, dest)
    return dest


def place_hold(card: str, tasks_dir: str, source: str) -> bool:
    """Write tasks/<card>.hold if absent; return True when written."""
    hold = os.path.join(tasks_dir, f"{card}.hold")
    if os.path.exists(hold):
        return False
    with open(hold, "w", encoding="utf-8") as f:
        f.write(f"held by inbox decision {source} at {time.strftime('%F %T')}\n")
    return True


def apply_decision(
    d: Decision,
    source: str,
    tasks_dir: str,
    inbox_dir: str,
    board: Any = None,
    replaces: Optional[str] = None,
) -> Dict[str, Any]:
    """Apply a validated decision. Idempotent: re-applying gives the same queue and holds.

    ``replaces`` (used by the Hermes timeout split, never by an inbox file) names a parent
    card that is being held and replaced by the released sub-cards. The sub-cards then take
    the parent's place in the queue: at the parent's old slot, or else right before the first
    card that waits on the parent, and those waiting cards are re-pointed to run after the
    last sub-card. Without it the sub-cards land at the end of the queue behind cards that
    wait on the held parent, and the factory goes idle.

    The queue is saved first, then holds are written/moved. If a hold step fails after
    something has already changed, PartiallyApplied lists what was done.
    """
    queue = load_queue(inbox_dir)
    parent_slot: Optional[int] = None
    if replaces:
        # The parent's slot, or (on a re-apply, when the parent is already gone) the slot of the
        # first sub-card already queued, so applying the same split twice gives the same queue.
        names = [replaces] + list(d.release)
        found = next((i for i, e in enumerate(queue) if e["card"] in names), None)
        if found is not None:
            # slot among the entries that survive the hold/release filtering below
            gone = set(d.hold) | set(d.release)
            parent_slot = sum(1 for e in queue[:found] if e["card"] not in gone)
    if d.hold:
        queue = [e for e in queue if e["card"] not in d.hold]
    if d.release:
        queue = [e for e in queue if e["card"] not in d.release]
        prev: Optional[str] = None
        new_entries: List[Dict[str, Any]] = []
        for card in d.release:
            new_entries.append({
                "card": card,
                "after": prev if d.order == "sequential" else None,
                "order": d.order,
                "rebase_to": d.rebase_to,
                "source": source,
                "ts": time.strftime("%F %T"),
            })
            prev = card
        if replaces:
            slot = parent_slot
            if slot is None:
                slot = next((i for i, e in enumerate(queue) if e.get("after") == replaces), len(queue))
            tail = d.release[-1]
            queue = [dict(e, after=tail) if e.get("after") == replaces else e for e in queue]
            queue = queue[:slot] + new_entries + queue[slot:]
        else:
            queue.extend(new_entries)
    if d.priority:
        by_card = {e["card"]: e for e in queue}
        head = [by_card.get(c) or {"card": c, "after": None, "order": "listed", "rebase_to": "main",
                                   "source": source, "ts": time.strftime("%F %T")} for c in d.priority]
        queue = head + [e for e in queue if e["card"] not in d.priority]
    save_queue(inbox_dir, queue)

    released: List[str] = []
    held: List[str] = []
    try:
        for card in d.hold:
            if place_hold(card, tasks_dir, source):
                held.append(card)
        for card in d.release:
            if release_hold(card, tasks_dir):
                released.append(card)
    except Exception as e:
        done = [f"queue saved ({', '.join(x['card'] for x in queue) or 'empty'})"]
        if held:
            done.append(f"held {', '.join(held)}")
        if released:
            done.append(f"holds released {', '.join(released)}")
        raise PartiallyApplied(f"{'; '.join(done)}; then {type(e).__name__}: {e}") from e
    if d.release:
        _unpark_on_board(d.release, board)

    still_held = [c for c in d.priority if os.path.exists(os.path.join(tasks_dir, f"{c}.hold"))]
    held_dependents: Dict[str, List[str]] = {}
    if d.hold:
        # factory-72: queued / waiting cards that now cannot start until the hold is released
        try:
            from factory.kanban.held_dep_eligibility import hold_dependents  # lazy: avoids import cycle
            held_dependents = hold_dependents(d.hold, queue, load_waiting(inbox_dir), tasks_dir)
        except Exception:
            held_dependents = {}
    return {"released_holds": released, "new_holds": held, "still_held": still_held,
            "held_dependents": held_dependents, "queue": [e["card"] for e in queue]}


def _unpark_on_board(cards: List[str], board: Any) -> None:
    """A released card parked in Todo moves to Ready (the tick keeps Todo cards parked otherwise)."""
    if board is None:
        return
    try:
        tasks = board.get_tasks_by_title()
        for card in cards:
            t = tasks.get(card) or {}
            if t.get("id") and t.get("status") == "todo":
                board.move_task(t["id"], "ready", "released by inbox decision")
    except Exception:
        pass


def _candidates(inbox_dir: str) -> List[str]:
    """Top-level entries waiting in the inbox (dotfiles = in-progress writes, skipped)."""
    out = []
    for name in os.listdir(inbox_dir):
        path = os.path.join(inbox_dir, name)
        if name.startswith("."):
            continue
        if os.path.isdir(path) and not os.path.islink(path):
            continue
        out.append(path)
    return sorted(out, key=lambda p: (os.lstat(p).st_mtime, os.path.basename(p)))


def process_inbox(
    inbox_dir: str,
    tasks_dir: str,
    board: Any = None,
    report_runner: Optional[Runner] = None,
) -> List[Dict[str, Any]]:
    """Process every waiting decision file once; return one result dict per file."""
    if not os.path.isdir(inbox_dir):
        return []
    os.makedirs(os.path.join(inbox_dir, "state"), exist_ok=True)
    results: List[Dict[str, Any]] = []
    with open(os.path.join(inbox_dir, "state", ".lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return []  # another processor (tick or factory-inbox.sh) is running
        for path in _candidates(inbox_dir):
            name = os.path.basename(path)
            try:
                decision = load_decision(path, tasks_dir)
                outcome = apply_decision(decision, name, tasks_dir, inbox_dir, board=board)
            except InboxError as e:
                results.append(_reject(path, name, str(e), inbox_dir, report_runner))
                continue
            except PartiallyApplied as e:  # some holds changed: say so, don't claim a clean reject
                results.append(_reject(path, name, str(e), inbox_dir, report_runner, verb="partially applied"))
                continue
            except Exception as e:  # unexpected I/O error: reject, never leave it looping
                results.append(_reject(path, name, f"processing error: {type(e).__name__}: {e}", inbox_dir, report_runner))
                continue
            dest = _unique_dest(os.path.join(inbox_dir, "processed"), name)
            os.rename(path, dest)
            summary = f"accepted {name}: {decision.summary()}; queue: {', '.join(outcome['queue']) or '(empty)'}"
            if outcome["released_holds"]:
                summary += f"; holds released: {', '.join(outcome['released_holds'])}"
            if outcome["still_held"]:
                summary += f"; still held (priority does not release): {', '.join(outcome['still_held'])}"
            if outcome["held_dependents"]:
                summary += "; held dependents (will not start until released): " + "; ".join(
                    f"{', '.join(deps)} depend on {h}" for h, deps in outcome["held_dependents"].items())
            _log(inbox_dir, summary)
            send_ack(summary, runner=report_runner)
            results.append({"file": name, "status": "processed", "dest": dest, "summary": summary, **outcome})
    return results


def _reject(path: str, name: str, reason: str, inbox_dir: str, report_runner: Optional[Runner],
            verb: str = "rejected") -> Dict[str, Any]:
    dest = _unique_dest(os.path.join(inbox_dir, "rejected"), name)
    os.rename(path, dest)
    with open(f"{dest}.reason", "w", encoding="utf-8") as f:
        f.write(reason + "\n")
    summary = f"{verb} {name}: {reason} (moved to inbox/rejected/)"
    _log(inbox_dir, summary)
    send_ack(summary, runner=report_runner)
    status = "partial" if verb == "partially applied" else "rejected"
    return {"file": name, "status": status, "dest": dest, "reason": reason, "summary": summary}


def order_eligible(
    eligible: List[str],
    card_states: Dict[str, str],
    merged_cards: Set[str],
    inbox_dir: str,
    report_runner: Optional[Runner] = None,
    pass_through: Optional[Callable[[str, str], bool]] = None,
) -> List[str]:
    """Reorder the tick's (already sorted) eligible list by the inbox queue.

    Queued cards come first in queue order; others keep their order after them.
    A sequential card is dropped until the card before it is merged/superseded.
    Finished cards are pruned from the queue file. Waiting cards are written to
    state/waiting.json (shown by `status`); a card newly stuck behind a held/failed/
    stuck predecessor is acked once so it never waits silently.

    ``pass_through(card, after)`` (optional): True when ``card`` may skip past ``after``
    (the intake gate's stall guard: ``after`` waits on locks and ``card`` does not depend
    on it). The card then waits on ``after``'s own predecessor instead.
    """
    queue = load_queue(inbox_dir)
    if not queue:
        return eligible

    ordered, live, waiting = order_by_queue(eligible, card_states, merged_cards, queue)
    if pass_through is not None and waiting:
        after_of = {e["card"]: e.get("after") for e in live}
        rewired = []
        for e in live:
            a, seen = e.get("after"), set()
            while a and a not in seen and e["card"] in waiting and pass_through(e["card"], a):
                seen.add(a)
                a = after_of.get(a)
            rewired.append(dict(e, after=a) if a != e.get("after") else e)
        ordered, _, waiting = order_by_queue(eligible, card_states, merged_cards, rewired)
    if len(live) != len(queue):
        try:
            save_queue(inbox_dir, live)
        except Exception:
            pass
    _note_waiting(waiting, card_states, inbox_dir, report_runner)
    return ordered


def order_by_queue(
    eligible: List[str],
    card_states: Dict[str, str],
    merged_cards: Set[str],
    queue: List[Dict[str, Any]],
) -> Tuple[List[str], List[Dict[str, Any]], Dict[str, str]]:
    """Side-effect-free core of :func:`order_eligible`: ``(ordered, live, waiting)``.

    ``live`` is the queue minus finished (merged / superseded) cards;
    ``waiting`` maps each live card whose ``after`` is not finished to that
    ``after``.  An ``after`` that is held, failed, in flight, or not a known card
    at all (a typo or stale token) is not finished, so its card waits.
    ``controller/src/slot_math.rs::order_by_queue`` is the Rust twin.
    """
    from factory.kanban.cards import is_dep_merged

    if not queue:
        return list(eligible), [], {}

    def done(card: str) -> bool:
        return card_states.get(card) in DONE_STATES or is_dep_merged(card, merged_cards)

    live = [e for e in queue if not done(e["card"])]
    waiting = {e["card"]: e["after"] for e in live if e.get("after") and not done(e["after"])}
    pos = {e["card"]: i for i, e in enumerate(live)}
    kept = [c for c in eligible if c not in waiting]
    ordered = sorted(kept, key=lambda c: (0, pos[c]) if c in pos else (1, kept.index(c)))
    return ordered, live, waiting


def load_waiting(inbox_dir: str) -> Dict[str, Dict[str, str]]:
    """Return {card: {"after": card, "after_state": state}} from the last tick (empty on error)."""
    try:
        with open(os.path.join(inbox_dir, "state", "waiting.json"), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _note_waiting(
    waiting: Dict[str, str],
    card_states: Dict[str, str],
    inbox_dir: str,
    report_runner: Optional[Runner],
) -> None:
    now = {c: {"after": a, "after_state": card_states.get(a, "unknown")} for c, a in waiting.items()}
    before = load_waiting(inbox_dir)
    if now == before:
        return
    stalled = [f"{c} waiting on {w['after']} ({w['after_state']})" for c, w in now.items()
               if w["after_state"] in STALLED_STATES and before.get(c) != w]
    try:
        path = os.path.join(inbox_dir, "state", "waiting.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(f"{path}.tmp", "w", encoding="utf-8") as f:
            json.dump(now, f, indent=1)
        os.replace(f"{path}.tmp", path)
    except Exception:
        return  # can't remember what was acked: stay quiet rather than ack every tick
    if stalled:
        summary = "queue stalled: " + "; ".join(stalled) + " (send release/hold/priority to unblock)"
        _log(inbox_dir, summary)
        send_ack(summary, runner=report_runner)
