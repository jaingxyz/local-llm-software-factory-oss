#!/usr/bin/env python3
"""Per-card runtime round-cap entry gate (factory-63; ported from the host ~/.hermes/bin copy).

Usage: factory-runtime-cap.py <tasks/card.md> <round>  -> exit 0 = round allowed, 2 = refused.

Read-only, stdlib only, fail closed. The policy is the operator-authored header of the task file
(everything before the first "## " section or code fence):
- exactly one "Round cap: N." => round <= N;
- no "Round cap" at all => the repo default cap DEFAULT_CAP (same as factory-job.sh, coder_fallback
  and escalation_route: fix rounds stop after round 4);
- several "Round cap" mentions, a malformed value, an unreadable/missing/oversized task file or a
  non-positive round => refused. Never infers or raises a cap.
"""
import re
import sys
from pathlib import Path

DEFAULT_CAP = 4
MAX_TASK_BYTES = 65536


def cap_for(task):
    """The card's round cap, or None when the policy is unreadable/ambiguous/malformed."""
    try:
        p = Path(task)
        if p.stat().st_size > MAX_TASK_BYTES:
            return None
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError):
        return None
    header = re.split(r"(?m)^## |^```|^~~~", text, maxsplit=1)[0]
    mentions = len(re.findall(r"(?<!plan )Round cap\s*:", header, re.IGNORECASE))
    if mentions == 0:
        return DEFAULT_CAP
    if mentions != 1:
        return None
    matches = re.findall(r"(?<!plan )Round cap: ([1-9][0-9]{0,8})\.(?=\s|$)", header)
    return int(matches[0]) if len(matches) == 1 else None


def allowed(task, round_text):
    if not re.fullmatch(r"[1-9][0-9]{0,8}", round_text or ""):
        return False
    cap = cap_for(task)
    return cap is not None and int(round_text) <= cap


if __name__ == "__main__":
    ok = len(sys.argv) == 3 and allowed(sys.argv[1], sys.argv[2])
    if not ok:
        print("Round refused: missing, malformed, ambiguous or exceeded card cap", file=sys.stderr)
    sys.exit(0 if ok else 2)
