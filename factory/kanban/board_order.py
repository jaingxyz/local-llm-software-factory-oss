"""Board-driven order: every factory board steers the one global run line.

With ``kanban_claim_lane: on`` the orchestrator tick calls :func:`sync_tick` right after the
inbox is processed, and :func:`publish_order` once the eligible cards are ordered.

* **One line, all boards.** Every non-lineage board that maps to a target repo (the factory
  board for the default target, otherwise the board whose slug is the target name) is read.
  A card's *home* task is the one on its target repo's board, else the one on the factory
  board.  Order: home-board priority highest first, ties keep ``queue.json`` order; inbox
  ``after:``/sequential waits still apply (the tick's existing ordering does that).
* **Two-way sync, one tick.** ``jobs/board-sync.json`` remembers, per card, whether it was held
  on its home board and whether it had a ``tasks/<card>.hold`` marker.  A human hold on the
  board (Blocked/Scheduled/Todo/Triage) writes the marker; a drag back to Ready removes it and
  puts the card in ``queue.json``.  An inbox hold blocks the home task; an inbox release
  moves it back to Ready.  Board priority is copied into each ``queue.json`` entry.  When both
  sides changed in the same tick and disagree, the board wins and the conflict is logged.
  The first time a card is seen only its state is recorded (no writes).
* **Factory holds stay the factory's.**  A Blocked card the factory blocked for a failure
  (``jobs/kanban-lane.json``) is not a human hold, so it never writes a marker.
* **Real order on the board.** Each queued card's home task gets a ``Line:`` line under its
  ``Status:`` line ("#2 of 6 in the run line", plus why it waits); the running card shows its
  engine and round.  The same rows go to ``inbox/state/run-order.json`` for ``status``.
* **Hand-made cards.** A task with a title and description and no factory card id, on a board
  with a target repo, becomes ``tasks/<card>.md`` with the standard defaults and waits held
  (Todo/Triage) until it is dragged to Ready.  No description: left alone, reported once.
* **Board down.** Any read failure means no board writes this tick; the tick falls back to
  ``queue.json`` order and this is logged at most once an hour.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from factory.inbox import processor as inbox
from factory.kanban import claim_lane
from factory.kanban.board import KanbanBoard
from factory.kanban.card_text import card_id_from_task, engine_label, is_lineage_board

SYNC_STATE = "board-sync.json"
DOWN_STATE = "board-down.json"
ORDER_FILE = "run-order.json"
DOWN_LOG_EVERY_S = 3600
HOLD_COLUMNS = claim_lane.HOLD_STATUSES + claim_lane.PARKED_STATUSES
SKIP_STATUSES = ("done", "archived")
BOARD_HOLD_TEXT = "held on the board"
INBOX_HOLD_REASON = "factory: held by inbox decision"
LINE_PREFIX = "Line: "
# Active states that are not a running round: say what the card waits for instead.
ACTIVE_LABELS = {
    "in-review": "in review",
    "changes-requested": "review asked for changes — next round queued",
    "approved": "approved, waiting to merge",
}
MAX_TITLE = 200
MAX_DESCRIPTION = 8000
_CARD_ID = re.compile(r"factory-[a-z0-9]+(?:-[a-z0-9]+)*")
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_REPO = re.compile(r"(?im)^\s*Repo:\s*([\w./-]+)")

BoardFactory = Callable[[str], KanbanBoard]


# --- small state files -------------------------------------------------------------------

def _load_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_json(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


# --- boards and targets -------------------------------------------------------------------

def load_targets() -> Tuple[Dict[str, Any], Optional[str]]:
    """``(targets, default)`` from config/targets.yaml ({} on any error)."""
    try:
        from factory import targets as _targets
        cfg = _targets._load(_targets.CONFIG_PATH)
        return dict(cfg.get("targets") or {}), cfg.get("default")
    except Exception:
        return {}, None


def target_for_board(slug: str, targets: Dict[str, Any], default: Optional[str]) -> Optional[str]:
    """Target repo name a board builds for, or None (no target: never imported from)."""
    if slug == claim_lane.BOARD:
        return default
    for name in targets:
        if name != default and str(name).lower() == slug:
            return name
    return None


def board_for_card(md: str, targets: Dict[str, Any], default: Optional[str]) -> str:
    """Board slug of a card's target repo (the factory board for the default target)."""
    m = _REPO.search(md or "")
    if not m:
        return claim_lane.BOARD
    name = m.group(1).rstrip(".").rpartition("/")[2]
    name = name[:-4] if name.endswith(".git") else name
    if not name or name == default or name not in targets:
        return claim_lane.BOARD
    return name.lower()


def parse_board_slugs(stdout: str) -> List[str]:
    """Slugs from ``hermes kanban boards list`` (JSON or the plain table)."""
    try:
        data = json.loads(stdout or "null")
    except ValueError:
        data = None
    slugs: List[str] = []
    items = data if isinstance(data, list) else (data or {}).get("boards") if isinstance(data, dict) else None
    if isinstance(items, list):
        for item in items:
            s = item if isinstance(item, str) else (
                item.get("slug") or item.get("id") or item.get("name") if isinstance(item, dict) else None)
            if isinstance(s, str):
                slugs.append(s)
    else:
        for line in (stdout or "").splitlines():
            raw = line.strip().lstrip("●*").strip()
            if not raw or raw.upper().startswith(("SLUG", "NAME")) or raw.lower().startswith(("current board", "switch ")):
                continue
            slugs.append(raw.split()[0])
    return [s for s in dict.fromkeys(slugs) if _SLUG.fullmatch(s)]


def read_boards(runner: Optional[Callable[[List[str]], Any]], board_factory: BoardFactory,
                ) -> Optional[Dict[str, List[Dict[str, Any]]]]:
    """``{slug: tasks}`` for every factory board, or None when any board cannot be read."""
    run = runner or KanbanBoard._default_runner
    try:
        res = run(["hermes", "kanban", "boards", "list"])
    except Exception:
        return None
    if getattr(res, "returncode", 1) != 0:
        return None
    slugs = [s for s in parse_board_slugs(getattr(res, "stdout", "") or "")
             if s != "default" and not is_lineage_board(s)]
    if claim_lane.BOARD not in slugs:
        return None
    out: Dict[str, List[Dict[str, Any]]] = {}
    for slug in slugs:
        tasks = board_factory(slug).list_tasks_checked()
        if tasks is None:
            return None
        out[slug] = [t for t in tasks if t.get("status") != "archived"]
    return out


def home_tasks(boards: Dict[str, List[Dict[str, Any]]], tasks_dir: str,
               targets: Dict[str, Any], default: Optional[str]) -> Dict[str, Tuple[str, Dict[str, Any]]]:
    """card -> (board slug, task) of its home task: the target board's, else the factory board's."""
    found: Dict[str, Dict[str, Tuple[str, Dict[str, Any]]]] = {}
    for slug, tasks in boards.items():
        for t in tasks:
            cid = card_id_from_task(t)
            if cid and t.get("id"):
                found.setdefault(cid, {}).setdefault(slug, (slug, t))
    out: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    for cid, by_board in found.items():
        want = board_for_card(_read(os.path.join(tasks_dir, f"{cid}.md")), targets, default)
        out[cid] = by_board.get(want) or by_board.get(claim_lane.BOARD) or next(iter(by_board.values()))
    return out


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""


def _priority(task: Dict[str, Any]) -> int:
    try:
        return int(task.get("priority") or 0)
    except (TypeError, ValueError):
        return 0


def _log(inbox_dir: str, line: str) -> None:
    os.makedirs(os.path.join(inbox_dir, "state"), exist_ok=True)
    inbox._log(inbox_dir, line)


# --- board down ---------------------------------------------------------------------------

def note_board_down(jobs_dir: str, inbox_dir: str, now: Optional[float] = None) -> bool:
    """Log the fallback at most once an hour; True when a line was written."""
    now = time.time() if now is None else now
    path = os.path.join(jobs_dir, DOWN_STATE)
    last = _load_json(path).get("logged_at") or 0
    if isinstance(last, (int, float)) and now - last < DOWN_LOG_EVERY_S:
        return False
    msg = "kanban board unreachable: using queue.json order (board writes skipped)"
    print(msg, file=sys.stderr)
    _log(inbox_dir, msg)
    try:
        _save_json(path, {"logged_at": now})
    except OSError:
        pass
    return True


# --- two-way sync -------------------------------------------------------------------------

def _hold_path(tasks_dir: str, card: str) -> str:
    return os.path.join(tasks_dir, f"{card}.hold")


def board_held(card: str, status: Optional[str], marker: bool, lane: claim_lane.LaneState,
               we_blocked: bool) -> bool:
    """The home task sits in a hold column as a hold (not a factory failure block)."""
    if status not in HOLD_COLUMNS:
        return False
    return marker or we_blocked or claim_lane.is_human_hold(card, status, lane)


def _release_on_board(board: KanbanBoard, tid: str, status: Optional[str], runner: Any) -> bool:
    if status == "triage":
        return claim_lane.release_triage(tid, board=board.board, runner=runner)
    if status in ("blocked", "scheduled"):
        return board.unblock(tid, "factory: released by inbox decision")
    if status == "todo":
        return board.move_task(tid, "ready", "released by inbox decision") == "ready"
    return False


def _ensure_queued(queue: List[Dict[str, Any]], card: str, source: str) -> bool:
    if any(e["card"] == card for e in queue):
        return False
    queue.append({"card": card, "after": None, "order": "listed", "rebase_to": "main",
                  "source": source, "ts": time.strftime("%F %T")})
    return True


def sync_cards(
    homes: Dict[str, Tuple[str, Dict[str, Any]]],
    tasks_dir: str,
    jobs_dir: str,
    inbox_dir: str,
    board_factory: BoardFactory,
    runner: Any = None,
) -> Dict[str, Any]:
    """Apply one tick of board <-> inbox sync for every card with a task file and a home task."""
    lane = claim_lane.LaneState(jobs_dir)
    state_path = os.path.join(jobs_dir, SYNC_STATE)
    state = _load_json(state_path)
    cards_state: Dict[str, Any] = dict(state.get("cards") or {})
    queue = inbox.load_queue(inbox_dir)
    queue_changed = False
    out: Dict[str, List[str]] = {"held": [], "released": [], "board_held": [], "board_released": [],
                                 "conflicts": []}
    for card, (slug, task) in sorted(homes.items()):
        if not os.path.isfile(os.path.join(tasks_dir, f"{card}.md")):
            continue
        status = task.get("status")
        if status in SKIP_STATUSES:
            cards_state.pop(card, None)
            continue
        tid = str(task["id"])
        prev = cards_state.get(card)
        prev = prev if isinstance(prev, dict) and prev.get("tid") == tid else None
        we_blocked = bool(prev and prev.get("we_blocked"))
        marker = os.path.exists(_hold_path(tasks_dir, card))
        held_now = board_held(card, status, marker, lane, we_blocked)
        if prev is not None:
            board_changed = held_now != bool(prev.get("board_hold"))
            inbox_changed = marker != bool(prev.get("marker"))
            if board_changed and inbox_changed and held_now != marker:
                out["conflicts"].append(card)
                _log(inbox_dir, f"board/inbox conflict on {card}: board "
                                f"{'hold' if held_now else 'release'} wins over inbox "
                                f"{'hold' if marker else 'release'}")
            if board_changed:  # a human move on the board wins (also on a conflict)
                if held_now and not marker:
                    if inbox.place_hold(card, tasks_dir, f"{BOARD_HOLD_TEXT} {slug} ({status})"):
                        marker = True
                        out["held"].append(card)
                elif not held_now:
                    if marker and inbox.release_hold(card, tasks_dir):
                        out["released"].append(card)
                    marker = os.path.exists(_hold_path(tasks_dir, card))
                    if not inbox_changed:  # a drag to Ready releases into the line
                        queue_changed |= _ensure_queued(queue, card, f"board {slug}")
                    we_blocked = False
            elif inbox_changed and not board_changed and held_now != marker:
                board = board_factory(slug)
                if marker and status == "ready":
                    if board.block(tid, INBOX_HOLD_REASON):
                        status, we_blocked, held_now = "blocked", True, True
                        out["board_held"].append(card)
                elif not marker and status in HOLD_COLUMNS:
                    if _release_on_board(board, tid, status, runner):
                        status, we_blocked, held_now = "ready", False, False
                        out["board_released"].append(card)
        if status not in HOLD_COLUMNS:
            we_blocked = False
        cards_state[card] = {"tid": tid, "board": slug, "board_hold": held_now, "marker": marker,
                             "we_blocked": we_blocked}
    for e in queue:
        home = homes.get(e["card"])
        if home is not None:
            p = _priority(home[1])
            if e.get("priority") != p:
                e["priority"] = p
                queue_changed = True
    if queue_changed:
        inbox.save_queue(inbox_dir, queue)
    state["cards"] = cards_state
    _save_json(state_path, state)
    return out


# --- hand-made board cards ----------------------------------------------------------------

def _clean(text: str, limit: int) -> str:
    text = "".join(ch for ch in str(text or "") if ch in "\n\t" or ch >= " ")
    return text.strip()[:limit]


def new_card_id(title: str, tid: str, tasks_dir: str) -> str:
    words = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    base = "factory-" + (words[:40].strip("-") or "board-card")
    card = base
    if os.path.exists(os.path.join(tasks_dir, f"{card}.md")):
        card = f"{base}-{re.sub(r'[^a-z0-9]', '', tid.lower())[-8:] or 'x'}"
    return card if _CARD_ID.fullmatch(card) else "factory-board-card"


def card_markdown(card: str, title: str, description: str, gh: str, slug: str, tid: str) -> str:
    return (
        f"# {card} — {title}\n\n"
        f"Repo: {gh}. Base: main. No branch name contains a slash. Engine: hermes (fallback: claude). "
        f"Round cap: 3.\n"
        "$0 beyond existing subscriptions. Never force-push. Never push to main directly or use "
        "--no-verify. Never print secrets. Do not restart or touch the MLX servers or any VM.\n\n"
        f"## Goal\n\n{description}\n\n"
        f"Imported from board {slug} (task {tid}); it waits held until it is moved to Ready.\n"
    )


def import_hand_made(
    boards: Dict[str, List[Dict[str, Any]]],
    tasks_dir: str,
    jobs_dir: str,
    inbox_dir: str,
    board_factory: BoardFactory,
    targets: Dict[str, Any],
    default: Optional[str],
    report: Callable[[str], None],
) -> Dict[str, List[str]]:
    """Import board tasks that are not factory cards yet; report empty Triage cards once."""
    state_path = os.path.join(jobs_dir, SYNC_STATE)
    state = _load_json(state_path)
    imported: Dict[str, str] = dict(state.get("imported") or {})
    reported: List[str] = list(state.get("reported") or [])
    out: Dict[str, List[str]] = {"imported": [], "reported": []}
    queue: Optional[List[Dict[str, Any]]] = None
    if "imported" not in state:
        # First run: tasks already on the boards are not hand-made cards for the factory (plan
        # holders, notes); only tasks created from now on are imported.
        imported = {f"{slug}/{t.get('id')}": "" for slug, tasks in boards.items() for t in tasks
                    if t.get("id") and not card_id_from_task(t)}
    for slug, tasks in sorted(boards.items()):
        target = target_for_board(slug, targets, default)
        entry = targets.get(target) if target else None
        if not isinstance(entry, dict) or not entry.get("gh"):
            continue
        for t in tasks:
            tid = str(t.get("id") or "")
            key = f"{slug}/{tid}"
            if (not tid or key in imported or card_id_from_task(t) or t.get("idempotency_key")
                    or t.get("status") in SKIP_STATUSES + ("running",)):
                continue
            title = _clean(t.get("title"), MAX_TITLE).replace("\n", " ")
            body = _clean(t.get("body"), MAX_DESCRIPTION)
            if not title:
                continue
            if not body:
                if t.get("status") == "triage" and key not in reported:
                    reported.append(key)
                    out["reported"].append(key)
                    report(f"board {slug}: card '{title}' has no description; left in Triage, not imported")
                continue
            card = new_card_id(title, tid, tasks_dir)
            path = os.path.join(tasks_dir, f"{card}.md")
            if os.path.exists(path):
                continue
            os.makedirs(tasks_dir, exist_ok=True)
            with open(path, "x", encoding="utf-8") as f:
                f.write(card_markdown(card, title, body, str(entry["gh"]), slug, tid))
            released = t.get("status") == "ready"
            if released:
                queue = inbox.load_queue(inbox_dir) if queue is None else queue
                _ensure_queued(queue, card, f"board {slug}")
            else:
                inbox.place_hold(card, tasks_dir, f"{BOARD_HOLD_TEXT} {slug} (new card, move to Ready to start)")
            board_factory(slug).edit_task(tid, f"{body}\n\nCard: {card}")
            imported[key] = card
            out["imported"].append(card)
            state.setdefault("cards", {})[card] = {
                "tid": tid, "board": slug, "board_hold": not released, "marker": not released,
                "we_blocked": False}
            _log(inbox_dir, f"imported board card {key} as {card} ({'released' if released else 'held'})")
    if queue is not None:
        inbox.save_queue(inbox_dir, queue)
    state["imported"], state["reported"] = imported, reported[-500:]
    _save_json(state_path, state)
    return out


# --- the run line -------------------------------------------------------------------------

def _hold_reason(tasks_dir: str, card: str) -> Optional[str]:
    text = _read(_hold_path(tasks_dir, card)).strip()
    if not text and not os.path.exists(_hold_path(tasks_dir, card)):
        return None
    if text.startswith("intake plan gate: needs-locks"):
        return "needs-locks"
    if text.startswith("intake plan gate"):
        return "plan check"
    return "held"


def run_order(
    queue: List[Dict[str, Any]],
    priorities: Dict[str, int],
    card_states: Dict[str, Tuple[str, str, int, str]],
    active_states: Iterable[str],
    titles: Dict[str, str],
    tasks_dir: str,
    done: Callable[[str], bool],
    eligible: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """Rows of the single global line: active cards first, then the queue by priority.

    ``eligible`` (the tick's ordered eligible cards) adds cards that will run but are not in
    ``queue.json``; they follow the queued ones, as ``order_eligible`` runs them.
    """
    active = set(active_states)
    rows: List[Dict[str, Any]] = []
    for card, (key, _, rn, eng) in sorted(card_states.items()):
        if key in active and key != "board-held":
            if key in ACTIVE_LABELS:
                text = ACTIVE_LABELS[key]
            else:
                who = engine_label(eng)
                text = "running now" + (f" — {who}" if who else "") + (f" round {rn}" if rn else "")
            rows.append({"card": card, "position": 0, "text": text})
    running = {r["card"] for r in rows}
    queued = {e["card"] for e in queue}
    extra = [{"card": c} for c in (eligible or ()) if c not in queued]
    live = [e for e in list(queue) + extra if not done(e["card"]) and e["card"] not in running]
    idx = {e["card"]: i for i, e in enumerate(live)}
    line = sorted(live, key=lambda e: (-int(priorities.get(e["card"], e.get("priority") or 0) or 0),
                                       idx[e["card"]]))
    total = len(line)
    for i, e in enumerate(line, 1):
        card, after = e["card"], e.get("after")
        why = _hold_reason(tasks_dir, card)
        if why is None and os.path.exists(os.path.join(tasks_dir, f"{card}.failed")):
            why = "held (failed, needs a look)"
        if why is None and after and not done(after):
            why = f"waiting on {titles.get(after) or after}"
        text = f"#{i} of {total} in the run line" + (f" — {why}" if why else "")
        rows.append({"card": card, "position": i, "total": total, "text": text})
    return rows


def with_line(body: str, line: Optional[str]) -> str:
    """Body with its ``Line:`` line replaced (placed after Status:/PR:), or removed when None."""
    lines = [l for l in (body or "").split("\n") if not l.startswith(LINE_PREFIX)]
    if line is None:
        return "\n".join(lines)
    at = 0
    for i, l in enumerate(lines):
        if l.startswith(("Status: ", "PR: ")):
            at = i + 1
        elif i >= at:
            break
    lines.insert(at, LINE_PREFIX + line)
    return "\n".join(lines)


def publish_order(
    rows: List[Dict[str, Any]],
    boards: Optional[Dict[str, List[Dict[str, Any]]]],
    inbox_dir: str,
    board_factory: BoardFactory,
) -> int:
    """Write the line to ``run-order.json`` and, when the boards are up, onto every card face.

    Only bodies whose ``Line:`` actually changes are edited.  Returns the number of edits.
    """
    try:
        _save_json(os.path.join(inbox_dir, "state", ORDER_FILE),
                   {"updated": time.strftime("%F %T"), "board_up": boards is not None, "rows": rows})
    except OSError:
        pass
    if boards is None:
        return 0
    want = {r["card"]: r["text"] for r in rows}
    edits = 0
    for slug, tasks in boards.items():
        for t in tasks:
            cid = card_id_from_task(t)
            if not cid or not t.get("id") or t.get("status") in SKIP_STATUSES:
                continue
            body = str(t.get("body") or "")
            new = with_line(body, want.get(cid))
            if new != body:
                board_factory(slug).edit_task(str(t["id"]), new)
                t["body"] = new
                edits += 1
    return edits


def read_order(inbox_dir: str) -> Dict[str, Any]:
    return _load_json(os.path.join(inbox_dir, "state", ORDER_FILE))


def status_lines(inbox_dir: str) -> List[str]:
    """Plain lines for ``status``: the run line as the tick last published it."""
    order = read_order(inbox_dir)
    if not order.get("rows"):
        return []
    src = "boards" if order.get("board_up") else "queue.json (board unreachable)"
    out = [f"run line (from {src}, {order.get('updated', '?')}):"]
    out += [f"  {r.get('card')}: {r.get('text')}" for r in order["rows"]]
    return out


def main(argv: Optional[List[str]] = None) -> int:
    """``python -m factory.kanban.board_order status`` (used by scripts/factory-status.sh)."""
    import argparse
    from factory.inbox.__main__ import HANDOFFS  # same default tasks dir as factory-inbox.sh
    p = argparse.ArgumentParser(prog="python -m factory.kanban.board_order")
    p.add_argument("--tasks-dir", default=os.path.join(HANDOFFS, "tasks"))
    p.add_argument("--inbox-dir", default=None)
    p.add_argument("cmd", choices=["status"])
    a = p.parse_args(argv)
    lines = status_lines(a.inbox_dir or inbox.default_inbox_dir(a.tasks_dir))
    print("\n".join(lines) if lines else "run line: (not published yet)")
    return 0


# --- tick entry points --------------------------------------------------------------------

def make_board_factory(main: KanbanBoard, runner: Any = None) -> BoardFactory:
    cache: Dict[str, KanbanBoard] = {getattr(main, "board", claim_lane.BOARD): main}

    def get(slug: str) -> KanbanBoard:
        if slug not in cache:
            cache[slug] = KanbanBoard(board=slug, runner=runner)
        return cache[slug]
    return get


def sync_tick(
    tasks_dir: str,
    jobs_dir: str,
    inbox_dir: str,
    board_factory: BoardFactory,
    runner: Any = None,
    report: Optional[Callable[[str], None]] = None,
    targets: Optional[Tuple[Dict[str, Any], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Read every board, import hand-made cards, sync holds and priority.

    Returns ``{"board_up", "boards", "priorities", ...}``; ``boards`` is None when down.
    """
    boards = read_boards(runner, board_factory)
    if boards is None:
        note_board_down(jobs_dir, inbox_dir)
        return {"board_up": False, "boards": None, "priorities": {}}
    tg, default = targets if targets is not None else load_targets()
    rep = report or (lambda msg: inbox.send_ack(msg))
    imp = import_hand_made(boards, tasks_dir, jobs_dir, inbox_dir, board_factory, tg, default, rep)
    if imp["imported"]:
        boards = read_boards(runner, board_factory) or boards
    homes = home_tasks(boards, tasks_dir, tg, default)
    res = sync_cards(homes, tasks_dir, jobs_dir, inbox_dir, board_factory, runner=runner)
    try:
        os.remove(os.path.join(jobs_dir, DOWN_STATE))  # next outage logs again right away
    except OSError:
        pass
    return {"board_up": True, "boards": boards, "homes": homes,
            "priorities": {c: _priority(t) for c, (_, t) in homes.items()}, **imp, **res}


if __name__ == "__main__":
    sys.exit(main())
