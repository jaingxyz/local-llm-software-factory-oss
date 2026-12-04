"""Pre-start card sizing review gate (factory-43g).

Before round 1 of any newly released card, the orchestrator runs a read-only
review of the card file with the local Claude CLI ($0): is it one focused
change (~1-3 rounds)?  If VERDICT: SPLIT, hold the card (hold marker) and
write the proposed split (sub-card drafts + order/dependencies) to a proposal
file for the maintainer/grok-bot to apply.  Never auto-releases.

Flag: ``card_sizing_review: off|on`` (shipped default **off**; turning on
needs the maintainer approval).
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from factory.flags import get_flag
from factory.s0 import cardsize

FLAG_NAME = "card_sizing_review"
CLAUDE_TIMEOUT_S = 120

_VERDICT_RE = re.compile(r"^\s*VERDICT:\s*(OK|SPLIT)\s*$", re.M)

_PROMPT = """\
You are a card-size reviewer for a local software factory.
Read the card text below and decide whether it is a single focused change
(about 1-3 rounds, well under a 45-minute cap per round).

Rules:
- Your response MUST start with exactly one line: VERDICT: OK or VERDICT: SPLIT
- If VERDICT: SPLIT, follow the verdict line with the proposed split as
  markdown. For each sub-card give:
    ### <parent card id from its header>-a   (then -b, -c, ... in order)
    Title: <one line>
    Order: <1, 2, 3, ...>
    Depends on: <sub-card ids, or none>
    Scope: <bullet list of what this sub-card changes>
    Tests: <bullet list>
  Keep the parent card's constraints (data class, engines, cost cap, etc.).
- If VERDICT: OK, add at most one sentence of reasoning.

Card text:
---
"""


def _read_card_text(card: str, tasks_dir: str) -> Optional[str]:
    """Return the full text of a card file, or None."""
    path = os.path.join(tasks_dir, f"{card}.md")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except Exception:
        return None


def parse_review(output: Optional[str]) -> Tuple[Optional[str], str]:
    """Return ``(verdict, split_plan)`` from Claude's raw output.

    *verdict* is "OK"/"SPLIT" from a ``VERDICT: X`` line (or a bare
    ``OK``/``SPLIT`` reply), else None.  *split_plan* is everything after the
    VERDICT line: Claude's proposed sub-cards.
    """
    text = output or ""
    m = _VERDICT_RE.search(text)
    if m:
        return m.group(1), text[m.end():].strip()
    bare = text.strip()
    return (bare if bare in ("OK", "SPLIT") else None), ""


def _claude_review_card(card_text: str) -> Optional[str]:
    """Run the local Claude CLI over the card text and return its raw output.

    ``--tools ""`` disables every built-in tool, so the review is read-only:
    Claude sees only the card text in the prompt.  Returns None on error,
    timeout or missing CLI (the caller treats that as "review unavailable").
    """
    try:
        proc = subprocess.run(
            ["claude", "-p", "--tools", ""],
            input=_PROMPT + card_text,
            capture_output=True,
            text=True,
            timeout=CLAUDE_TIMEOUT_S,
            check=False,
        )
        return proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        return None


def _write_proposal(
    card: str,
    tasks_dir: str,
    plan: str,
    advisory: List[str],
) -> Optional[str]:
    """Write the split proposal and the ``<card>.hold`` marker.

    Returns the proposal path, or None if either write failed.  The hold
    marker matches ``cards.py``'s ``is_card_eligible``/``derive_card_state``.
    """
    proposal_dir = os.path.join(tasks_dir, "..", "splits")
    fpath = os.path.join(proposal_dir, f"{card}.split-proposal.md")
    hold_path = os.path.join(tasks_dir, f"{card}.hold")
    lines: List[str] = [
        f"# Split proposal for {card}",
        f"Generated: {time.strftime('%F %T')} by card_sizing_review (Claude VERDICT: SPLIT)",
        "",
        f"The parent card is held (`{hold_path}`). It is never auto-released:",
        "apply the split (write the sub-card files) and remove or keep the hold by hand.",
        "",
        "## Proposed sub-cards (Claude)",
        "",
        plan or "_Claude gave no split plan; draft the sub-cards by hand._",
        "",
        "## Heuristic estimate (advisory only)",
    ]
    lines.extend(f"- {a}" for a in advisory)

    try:
        os.makedirs(proposal_dir, exist_ok=True)
        with open(fpath, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        with open(hold_path, "w", encoding="utf-8") as f:
            f.write(f"held: card_sizing_review SPLIT at {time.strftime('%F %T')}\n")
        return fpath
    except Exception:
        return None


def review_card(
    card: str,
    tasks_dir: str,
    flags_path: Optional[str] = None,
    claude_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Review a single card for sizing.

    ``claude_fn(card_text)`` returns Claude's raw output or None (mocked in tests).

    Returns a dict with keys:
        - "status": "ok" | "split" | "skipped" | "error"
        - "card": card name
        - "reviewed": False when Claude was unavailable/unparseable (fail-open)
        - "reason": short human-readable reason
        - "proposal_path", "held": set when status is "split"
    """
    if get_flag(FLAG_NAME, "off", flags_path, ("off", "on")) != "on":
        return {"status": "skipped", "card": card, "reason": "flag off"}

    card_text = _read_card_text(card, tasks_dir)
    if card_text is None:
        return {"status": "error", "card": card, "reason": "card file not found"}

    verdict, plan = parse_review((claude_fn or _claude_review_card)(card_text))

    if verdict is None:
        return {"status": "ok", "card": card, "reviewed": False,
                "reason": "review unavailable (no parseable Claude verdict)"}
    if verdict == "OK":
        return {"status": "ok", "card": card, "reviewed": True,
                "reason": "Claude VERDICT: OK"}

    # Only Claude's VERDICT: SPLIT holds; the heuristic is advisory context.
    est = cardsize.estimate(card_text)
    advisory = [f"estimate {est.minutes:.0f} min, concerns: {', '.join(est.concerns) or 'none'}"]
    advisory.extend(est.reasons)
    proposal_path = _write_proposal(card, tasks_dir, plan, advisory)
    return {
        "status": "split",
        "card": card,
        "reviewed": True,
        "reason": "Claude VERDICT: SPLIT",
        "proposal_path": proposal_path,
        "held": proposal_path is not None,
    }
