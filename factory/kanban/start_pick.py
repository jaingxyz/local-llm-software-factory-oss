"""The dispatcher's start pick, as one read-only function (factory-96).

``orchestrator.tick`` starts ``eligible_cards(...)`` ordered by the inbox queue,
first entry.  This module holds that selection so the tick, the live parity
check (``controller_parity``) and the hermetic Python/Rust parity tests share one
definition.  ``controller/src/slot_math.rs::select_next_card`` is the Rust twin
and must agree card for card:

1. candidates are ``tasks/factory-*.md`` cards (not ``*.claude-review.md``)
   whose derived state is ``queued`` (not superseded, merged, held, no round
   status, no active ``.failed``);
2. minus cards with an active ``fj-<card>-*`` cron;
3. minus cards ``is_card_eligible`` rejects: ``.hold``, ``.failed``, merged,
   ``jobs/<card>.started`` / ``.state``, a leftover ``fj-<card>-*-r1.sh``
   wrapper, ``# SUPERSEDED``, an unmerged ``Depends`` token (and, in the tick
   only, a ``todo`` / ``blocked`` board column);
4. sorted by ``(Order, card)``;
5. ordered by the inbox queue (``order_by_queue``): queue cards first, a card
   whose ``after`` is not merged / superseded waits.

Nothing here writes: ``order_eligible``'s queue pruning, ``waiting.json`` and
acks stay in the tick.
"""
from __future__ import annotations

import glob
import os
from typing import Dict, Iterable, List, Optional, Set, Tuple

from factory.kanban.cards import CardMetadata, derive_card_state, is_card_eligible, load_card_metadata


def discover_cards(tasks_dir: str) -> List[str]:
    """The dispatcher's cards: ``tasks/factory-*.md`` minus ``*.claude-review.md`` and the
    intake gate's ``*.locks-needed.md`` lists, sorted."""
    return [
        os.path.basename(p)[:-3]
        for p in sorted(glob.glob(os.path.join(tasks_dir, "factory-*.md")))
        if not p.endswith((".claude-review.md", ".locks-needed.md"))
    ]


def eligible_cards(
    cards: Iterable[str],
    card_states: Dict[str, str],
    metadata_map: Dict[str, Optional[CardMetadata]],
    active_crons: Iterable[str],
    tasks_dir: str,
    jobs_dir: Optional[str],
    scripts_dir: Optional[str],
    merged_cards: Set[str],
    board_status: Optional[Dict[str, Optional[str]]] = None,
    require_ready: bool = False,
) -> List[str]:
    """Steps 1-4: eligible cards sorted by ``(order, card)``, before queue ordering.

    ``card_states`` maps card -> derived state key.  ``board_status`` is the
    Hermes board column per card (None: no board, as in the Rust core);
    ``require_ready`` is the claim lane's "only the Ready column" rule.
    """
    crons = list(active_crons or ())
    out: List[str] = []
    for c in cards:
        if card_states.get(c) != "queued":
            continue
        if any(cron.startswith(f"fj-{c}-") for cron in crons):
            continue
        board_st = (board_status or {}).get(c)
        if require_ready and board_st != "ready":
            continue
        if is_card_eligible(c, metadata_map.get(c), tasks_dir, board_st, merged_cards,
                            jobs_dir=jobs_dir, scripts_dir=scripts_dir):
            out.append(c)
    out.sort(key=lambda c: (metadata_map[c].order if metadata_map.get(c) else 999999, c))
    return out


def ready_set(
    tasks_dir: str,
    jobs_dir: str,
    scripts_dir: Optional[str],
    queue: List[Dict],
    merged_cards: Set[str],
    active_crons: Iterable[str] = (),
) -> List[str]:
    """The ordered ready set the tick would compute from these dirs (read-only)."""
    from factory.inbox.processor import order_by_queue

    cards = discover_cards(tasks_dir)
    metadata_map = {c: load_card_metadata(c, tasks_dir) for c in cards}
    card_states = {c: derive_card_state(c, tasks_dir, jobs_dir, merged_cards)[0] for c in cards}
    eligible = eligible_cards(cards, card_states, metadata_map, active_crons, tasks_dir, jobs_dir,
                              scripts_dir, merged_cards)
    ordered, _, _ = order_by_queue(eligible, card_states, merged_cards, queue)
    return ordered


def start_pick(
    tasks_dir: str,
    jobs_dir: str,
    scripts_dir: Optional[str],
    queue: List[Dict],
    merged_cards: Set[str],
    active_crons: Iterable[str] = (),
) -> Tuple[Optional[str], List[str]]:
    """``(card the tick would start, full ready set)``; the card is None when idle."""
    ready = ready_set(tasks_dir, jobs_dir, scripts_dir, queue, merged_cards, active_crons)
    return (ready[0] if ready else None), ready
