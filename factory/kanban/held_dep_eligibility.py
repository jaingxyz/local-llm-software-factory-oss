"""Held / unmet dependency eligibility signal (factory-72).

RCA 17 Nov 2026: 55a was the inbox queue head but its ``Depends:`` named a held
card (53b).  The tick found no eligible card and wrote ``kanban-batch-finished.flag``
("no eligible cards remaining"), then stayed silent for hours.

Two helpers close that gap:

* :func:`queue_blockers` -- for every live inbox-queued card that is not running,
  the concrete reason it cannot start (held / unmet / phantom dependency, stale
  ``fj-`` wrapper or ``.started``, ``.failed``, ``.hold``, sequential predecessor,
  ...).  The tick reports these instead of a silent batch-finished.  Reasons come
  from :func:`factory.kanban.idle_watchdog.card_idle_reason` so the tick and the
  factory-74 watchdog always say the same thing.
* :func:`hold_dependents` -- when an inbox decision holds a card, the queued and
  ``waiting.json`` cards that depend on it (``Depends:`` token or sequential
  ``after``), so the inbox ack names them.
* :func:`classify_dep` (factory-76) -- the same per-token signal as a structured
  :class:`DepIssue` (``kind`` + resolved card), which the dependency auditor
  (``factory/queue/dep_audit.py``) acts on.

Read-only: nothing here starts, holds, releases or edits a card, and markdown
``Depends:`` stays authoritative (queue.json is never an override).
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from factory.kanban.cards import derive_card_state, is_dep_merged, is_failed_marker_active, load_card_metadata

BLOCKED_FILE = "kanban-queue-blocked.json"
BLOCKED_PREFIX = "queue blocked"
MAX_LISTED = 4  # head + 3
ELIGIBLE_REASON = "eligible to start but not started"  # idle_watchdog.card_idle_reason


def queue_blockers(
    queue: List[Dict[str, Any]],
    tasks_dir: str,
    jobs_dir: str,
    scripts_dir: str,
    merged_cards: Set[str],
    skip: Iterable[str] = (),
    board_status: Optional[Dict[str, Optional[str]]] = None,
    require_ready: bool = False,
) -> List[Tuple[str, str]]:
    """[(card, reason)] for live inbox-queued cards, in queue order.

    Cards in ``skip`` (already running / active) and cards with no reason
    (merged, superseded, no spec) are left out.  ``board_status`` lets the tick
    explain a card that is otherwise eligible but parked on the board
    (``todo``/``blocked``, or not ``ready`` when ``require_ready``: claim lane on).
    """
    from factory.kanban.idle_watchdog import card_idle_reason  # lazy: idle_watchdog imports orchestrator

    skip_set = set(skip)
    out: List[Tuple[str, str]] = []
    for entry in queue:
        card = entry.get("card")
        if not isinstance(card, str) or card in skip_set:
            continue
        try:
            reason = card_idle_reason(card, tasks_dir, jobs_dir, scripts_dir, merged_cards, entry.get("after"))
        except Exception as exc:  # one bad card must not hide the rest
            reason = f"state unreadable ({type(exc).__name__})"
        if reason == ELIGIBLE_REASON and board_status is not None:
            st = (board_status.get(card) or "").lower()
            if st in ("todo", "blocked") or (require_ready and st != "ready"):
                reason = f"board status {st or 'missing'} (move the card to Ready to start)"
        if reason:
            out.append((card, reason))
    return out


def build_blocked_summary(blockers: List[Tuple[str, str]]) -> str:
    """'queue blocked (no eligible card): queue head <card>: <reason>; <card>: <reason>; ...'."""
    head, head_reason = blockers[0]
    parts = [f"{BLOCKED_PREFIX} (no eligible card): queue head {head}: {head_reason}"]
    for card, reason in blockers[1:MAX_LISTED]:
        parts.append(f"{card}: {reason}")
    if len(blockers) > MAX_LISTED:
        parts.append(f"+{len(blockers) - MAX_LISTED} more queued")
    return "; ".join(parts)


def _blocked_path(jobs_dir: str) -> str:
    return os.path.join(jobs_dir, BLOCKED_FILE)


def load_blocked(jobs_dir: str) -> Optional[Dict[str, Any]]:
    try:
        with open(_blocked_path(jobs_dir), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def record_blocked(jobs_dir: str, summary: str) -> bool:
    """Remember the last reported summary.  True when it changed (caller reports)."""
    prev = load_blocked(jobs_dir)
    if prev and prev.get("summary") == summary:
        return False
    try:
        os.makedirs(jobs_dir, exist_ok=True)
        path = _blocked_path(jobs_dir)
        with open(f"{path}.tmp", "w", encoding="utf-8") as f:
            json.dump({"summary": summary, "ts": time.strftime("%F %T")}, f)
        os.replace(f"{path}.tmp", path)
    except Exception:
        return False  # can't dedupe: stay quiet rather than report every tick
    return True


def clear_blocked(jobs_dir: str) -> None:
    try:
        os.remove(_blocked_path(jobs_dir))
    except OSError:
        pass


def _depends_on(card: str, target: str, tasks_dir: str) -> bool:
    meta = load_card_metadata(card, tasks_dir)
    return bool(meta) and any(is_dep_merged(tok, {target}) for tok in meta.depends)


def hold_dependents(
    held: List[str],
    queue: List[Dict[str, Any]],
    waiting: Dict[str, Dict[str, Any]],
    tasks_dir: str,
) -> Dict[str, List[str]]:
    """{held card: [queued / waiting cards that depend on it]} (only non-empty entries).

    A card depends on a held card when its ``Depends:`` names it (exact or
    prefix, like ``is_card_eligible``) or its sequential ``after`` is it.
    """
    candidates: Dict[str, Optional[str]] = {}
    for e in queue:
        if isinstance(e.get("card"), str):
            candidates.setdefault(e["card"], e.get("after"))
    for c, w in (waiting or {}).items():
        if isinstance(c, str):
            after = w.get("after") if isinstance(w, dict) else None
            if candidates.get(c) is None:
                candidates[c] = after
    out: Dict[str, List[str]] = {}
    for h in held:
        deps = [c for c, after in candidates.items()
                if c != h and (after == h or _depends_on(c, h, tasks_dir))]
        if deps:
            out[h] = deps
    return out


# --- factory-76: structured per-token signal ---------------------------------------------------

# Dependency kinds.  ``waiting`` is normal (the dep is queued or in flight); every other kind
# is a problem the auditor looks at.
DEP_KINDS = ("waiting", "orphan", "held", "failed", "stalled", "phantom", "alias_merged",
             "superseded", "merged_unrecognized")
STALLED_DEP_STATES = ("blocked", "stuck", "failed_empty_round", "board-held")
_ALIAS_RE = re.compile(r"^card-(\d+[a-z]?)((?:-[A-Za-z0-9_]+)*)$")


@dataclass
class DepIssue:
    """Why one ``Depends:`` token of a card is unmet."""
    token: str
    kind: str
    dep_card: Optional[str]
    detail: str
    dep_state: str = ""


def _alias_card(token: str, tasks_dir: str) -> Optional[str]:
    """``card-64`` prose shorthand -> the real ``factory-64-*`` card spec, if exactly one exists."""
    from factory.kanban.idle_watchdog import _resolve_card  # lazy: idle_watchdog imports orchestrator

    m = _ALIAS_RE.match(token)
    return _resolve_card(f"factory-{m.group(1)}{m.group(2)}", tasks_dir) if m else None


def classify_dep(
    token: str,
    tasks_dir: str,
    jobs_dir: str,
    merged_cards: Set[str],
    queued: Iterable[str] = (),
    card_states: Optional[Dict[str, str]] = None,
) -> Optional[DepIssue]:
    """Structured form of the factory-72 dependency reason (None when the token is merged).

    ``queued`` are cards someone will build (inbox queue, waiting list, in flight); an
    unmerged dependency outside it, not held and not stalled, is an ``orphan`` that
    nothing will ever advance.
    """
    from factory.kanban.idle_watchdog import _dep_reason, _resolve_card  # lazy (import cycle)

    if is_dep_merged(token, merged_cards):
        return None
    dep_card = _resolve_card(token, tasks_dir)
    if dep_card is None:
        alias = _alias_card(token, tasks_dir)
        if alias and is_dep_merged(alias, merged_cards):
            return DepIssue(token, "alias_merged", alias,
                            f"prose token {token} is not a card id; it names {alias}, already merged")
        detail = f"phantom dependency token {token} (no tasks/{token}.md and not merged)"
        if alias:
            detail += f"; did you mean {alias}?"
        return DepIssue(token, "phantom", alias, detail)
    if is_dep_merged(dep_card, merged_cards):
        return None
    detail = _dep_reason(token, tasks_dir, jobs_dir, merged_cards) or f"unmet dependency {dep_card}"
    state = (card_states or {}).get(dep_card) or ""
    if not state:
        try:
            state = derive_card_state(dep_card, tasks_dir, jobs_dir, merged_cards)[0]
        except Exception:
            state = "unknown"
    if os.path.exists(os.path.join(tasks_dir, f"{dep_card}.hold")):
        return DepIssue(token, "held", dep_card, detail, state)
    if state == "superseded":
        return DepIssue(token, "superseded", dep_card, detail, state)
    if state == "merged" or os.path.exists(os.path.join(tasks_dir, f"{dep_card}.done")):
        # merged per a jobs/*.merged or tasks/*.done marker, but absent from the merged set the
        # caller passed (factory-96: the tick's set includes the markers, so only a git-only set
        # can get here)
        return DepIssue(token, "merged_unrecognized", dep_card,
                        f"dependency {dep_card} has a .merged/.done marker but no merge commit "
                        f"naming it on main (the merged set in use has no markers)", state)
    if is_failed_marker_active(dep_card, tasks_dir, jobs_dir, merged_cards):
        return DepIssue(token, "failed", dep_card, detail, state)
    if state in STALLED_DEP_STATES:
        return DepIssue(token, "stalled", dep_card, detail, state)
    if dep_card not in set(queued) and state == "queued":
        return DepIssue(token, "orphan", dep_card,
                        f"unmet dependency {dep_card} is not queued or running (nothing will build it)", state)
    return DepIssue(token, "waiting", dep_card, detail, state)
