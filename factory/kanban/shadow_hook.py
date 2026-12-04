"""S7 dispatcher slot-decision shadow hook.

Gated on ``controller == rust-shadow`` (factory-flags.yaml).  When active,
every ``tick()`` call appends one JSONL row to ``state/controller/shadow.jsonl``
recording the dispatcher's slot-decision inputs and outcome.  **No behaviour
change** — the dispatcher still makes the same decisions; this is a read-only
mirror for the Rust controller to audit.

Schema (one JSON object per line)::

    {
      "tick_id": <int>,
      "slots_total": <int>,
      "slots_used": <int>,
      "slots_free": <int>,
      "next_card": "<card id or null>",
      "status": "<decision status string>",
      "reason": "<decision reason string>",
      "inputs_hash": "<sha256 of canonical input snapshot>",
      "breaker_states": {"<engine>": "<breaker state>"}
    }

The full slot-decision input inventory (with file:line refs into
``factory/kanban/orchestrator.py``) lives in ``docs/cell-controller.md``.

Known limitation: ``tick_id`` is the log's line count + 1.  It re-reads the
file each tick, is not safe under concurrent writers, and restarts at 1 if the
log is rotated.  Fine for a single launchd-driven dispatcher in shadow mode.
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Dict, List, Optional, Set, Tuple

from factory.flags import REPO_ROOT, get_controller_mode


def _canonical_input_snapshot(
    flags_path: Optional[str],
    active_crons: Optional[Set[str]],
    merged_cards: Set[str],
    card_ids: List[str],
    card_states: Dict[str, Tuple[str, str, int, str]],
    eligible_cards: List[str],
    next_card: Optional[str],
    status: str,
    reason: str,
    agent_running: bool = False,
) -> str:
    """Build a deterministic hash of the dispatcher's inputs for this tick."""
    from factory.flags import load_flags

    # Load flags canonically
    if flags_path:
        flags = load_flags(flags_path)
    else:
        flags = load_flags()

    snapshot = {
        "flags": flags,
        "controller": get_controller_mode(flags_path),
        "active_crons": sorted(active_crons) if active_crons else [],
        "merged_cards": sorted(merged_cards),
        "card_ids": card_ids,
        "card_states": {c: list(card_states[c]) for c in sorted(card_states)},
        "eligible_cards": eligible_cards,
        "next_card": next_card,
        "status": status,
        "reason": reason,
        "agent_running": agent_running,
    }
    raw = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def read_breaker_states() -> Dict[str, str]:
    """Return engine -> breaker state from ``state/engine_health.json``.

    Same rules as the Rust ``parse_engine_health``, so the two rows compare:
    missing/empty/invalid is ``{}``, a record with no ``state`` is ``closed``
    and any other bad record is skipped.  Read-only, unlike ``EngineHealthStore``,
    which creates its files.
    """
    path = os.path.join(REPO_ROOT, "state", "engine_health.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            records = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(records, dict):
        return {}
    states: Dict[str, str] = {}
    for engine, record in records.items():
        if isinstance(record, dict):
            state = record.get("state", "closed")
            if isinstance(state, str):
                states[engine] = state
    return states


def _read_tick_counter(shadow_path: str) -> int:
    """Read the current tick counter from the shadow file (number of lines)."""
    try:
        with open(shadow_path, "r", encoding="utf-8") as f:
            return sum(1 for _ in f)
    except (FileNotFoundError, OSError):
        return 0


def compute_slots(
    active_crons: Optional[Set[str]],
    next_card: Optional[str],
    agent_running: bool = False,
) -> Tuple[int, int, int]:
    """Pure slot math: ``(slots_total, slots_used, slots_free)``.

    Matches the dispatcher's slot test (docs/cell-controller.md, "Slot
    Counting"): `is_local_agent_running() or has_other_cron`, where only fj-
    round jobs other than the next card's own cron count.  Mirrored by the
    Rust core's ``count_slots_used``; the parity tests compare the two.
    """
    slots_total = 1
    fj_round_jobs = {c for c in (active_crons or ()) if c.startswith("fj-")}
    if next_card:
        # Exclude the next card's own cron (matching dispatcher logic)
        fj_round_jobs = {
            c for c in fj_round_jobs if not c.startswith(f"fj-{next_card}-")
        }
    slots_used = len(fj_round_jobs)
    if agent_running:
        # A running local agent occupies the slot even with no fj- cron
        # (it is usually that cron's own process, so don't double count).
        slots_used = max(slots_used, 1)
    return slots_total, slots_used, slots_total - slots_used


def write_shadow_record(
    status: str,
    reason: str,
    next_card: Optional[str],
    active_crons: Optional[Set[str]],
    merged_cards: Set[str],
    card_ids: List[str],
    card_states: Dict[str, Tuple[str, str, int, str]],
    eligible_cards: List[str],
    flags_path: Optional[str] = None,
    agent_running: bool = False,
) -> None:
    """Write one shadow record to state/controller/shadow.jsonl.

    Gated on ``get_controller_mode()`` being ``"rust-shadow"`` or ``"rust"``
    (the legacy values ``shadow`` and ``on`` map to these respectively, and so
    also write).  For ``launchd``/``off``/missing this is a no-op.
    Never raises: any error is swallowed so ``tick()`` is unaffected.

    Args:
        status: The tick status string (e.g. "started", "idle", "held").
        reason: The reason string for the decision.
        next_card: The selected next card ID, or None.
        active_crons: Set of active cron job names (from ``get_active_cron_names``).
        merged_cards: Set of merged card IDs (from ``get_merged_cards_from_git``).
        card_ids: List of all card IDs discovered on this tick.
        card_states: Dict mapping card ID → (state_key, desc, round_num, engine).
        eligible_cards: List of cards that passed eligibility checks.
        flags_path: Optional path to factory-flags.yaml.
        agent_running: ``is_local_agent_running()`` result, when the
            dispatcher evaluated it (only the slot test does); counts as a
            used slot.
    """
    try:
        # Gate: only write when controller is rust-shadow or rust
        cm = get_controller_mode(flags_path)
        if cm not in ("rust-shadow", "rust"):
            return

        # Shadow file path is independent of the learning-log state_dir (finding 42b#4)
        shadow_dir = os.path.join(REPO_ROOT, "state", "controller")
        shadow_path = os.path.join(shadow_dir, "shadow.jsonl")

        # Compute inputs hash
        inputs_hash = _canonical_input_snapshot(
            flags_path=flags_path,
            active_crons=active_crons,
            merged_cards=merged_cards,
            card_ids=card_ids,
            card_states=card_states,
            eligible_cards=eligible_cards,
            next_card=next_card,
            status=status,
            reason=reason,
            agent_running=agent_running,
        )

        slots_total, slots_used, slots_free = compute_slots(
            active_crons, next_card, agent_running
        )

        # Read current tick counter (monotonic int, finding 42b#9)
        tick_id = _read_tick_counter(shadow_path) + 1

        record = {
            "tick_id": tick_id,
            "slots_total": slots_total,
            "slots_used": slots_used,
            "slots_free": slots_free,
            "next_card": next_card,
            "status": status,
            "reason": reason,
            "inputs_hash": inputs_hash,
            "breaker_states": read_breaker_states(),
        }

        os.makedirs(shadow_dir, exist_ok=True)
        with open(shadow_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, sort_keys=True) + "\n")
    except Exception:
        # Shadow hook must never change dispatcher outcome (finding 42b#7)
        pass
