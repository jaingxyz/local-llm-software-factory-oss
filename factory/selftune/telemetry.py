"""Round-telemetry: build and append one schema-v1 line per round.

Schema v1 (numbers/labels only, no prompt/response text):
  v, ts, card, round, engine, card_bytes, card_lines,
  prompt_tokens_peak, wired_peak_gib, crash_class, engine_rc,
  tests_rc, status, verdict, duration_s,
  tests_mode, tests_s, tests_count          (factory-81, additive; nullable)
  overlap, overlap_s, overlap_paused_s, overlap_pauses
                                            (factory-84, additive; overlap false / others null
                                             unless the round was an overlap round)

tests_mode is "affected" or "full" (the per-round batched test step), tests_s its
wall seconds and tests_count the tests pytest reported (passed+failed+errors+
skipped+xfailed+xpassed), so the dashboard can show the per-round test saving.

Peak values (prompt_tokens_peak, wired_peak_gib) are nullable (None).
factory-43h2 fills them from the round log / $S.wired.json via
parse_prompt_tokens_peak() and read_wired_peak().
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from factory.selftune.paths import telemetry_path


# ── helpers ───────────────────────────────────────────────────────────

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_dir(path: str) -> None:
    """Create parent directories for *path* (fire-and-forget)."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except Exception:
        pass


# ── public API ────────────────────────────────────────────────────────

def build_row(
    card: str,
    round: int,
    engine: str,
    status: str = "",
    verdict: str = "",
    engine_rc: Optional[int] = None,
    tests_rc: Optional[int] = None,
    duration_s: Optional[float] = None,
    card_bytes: Optional[int] = None,
    card_lines: Optional[int] = None,
    prompt_tokens_peak: Optional[int] = None,
    wired_peak_gib: Optional[float] = None,
    crash_class: Optional[str] = None,
    tests_mode: Optional[str] = None,
    tests_s: Optional[float] = None,
    tests_count: Optional[int] = None,
    overlap: bool = False,
    overlap_s: Optional[float] = None,
    overlap_paused_s: Optional[float] = None,
    overlap_pauses: Optional[int] = None,
) -> Dict[str, Any]:
    """Build a schema-v1 telemetry row dict (no text fields).

    Peaks (prompt_tokens_peak, wired_peak_gib) are nullable.
    factory-84: ``overlap`` marks an overlap round (started during another card's Claude
    review); ``overlap_s`` its running (unpaused) seconds, ``overlap_paused_s`` / ``overlap_pauses``
    how long / how often it was paused. Pause/resume events: $HERMES_HOME/state/overlap-events.jsonl.
    """
    return {
        "v": 1,
        "ts": _now_iso(),
        "card": card,
        "round": round,
        "engine": engine,
        "card_bytes": card_bytes,
        "card_lines": card_lines,
        "prompt_tokens_peak": prompt_tokens_peak,
        "wired_peak_gib": wired_peak_gib,
        "crash_class": crash_class,
        "engine_rc": engine_rc,
        "tests_rc": tests_rc,
        "status": status,
        "verdict": verdict,
        "duration_s": duration_s,
        "tests_mode": tests_mode,
        "tests_s": tests_s,
        "tests_count": tests_count,
        "overlap": bool(overlap),
        "overlap_s": overlap_s,
        "overlap_paused_s": overlap_paused_s,
        "overlap_pauses": overlap_pauses,
    }


def parse_prompt_tokens_peak(log_text: str) -> Optional[int]:
    """``prompt_tokens_peak`` from the LAST ``Session complete: {...}`` line (strands).

    None when there is no such line, the JSON is malformed, or the key is
    missing/not an int (other engines never emit it).
    """
    for line in reversed(log_text.splitlines()):
        _, sep, payload = line.partition("Session complete:")
        if not sep:
            continue
        try:
            v = json.loads(payload.strip()).get("prompt_tokens_peak")
        except (ValueError, AttributeError):
            return None
        return v if isinstance(v, int) and not isinstance(v, bool) else None
    return None


def read_overlap_summary(path: Optional[str]) -> Dict[str, Any]:
    """build_row kwargs from a factory-84 ``<card>.r<N>.overlap.json``; {} if absent/unreadable."""
    if not path:
        return {}
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict) or not d.get("overlap"):
        return {}
    out: Dict[str, Any] = {"overlap": True}
    for k in ("overlap_s", "overlap_paused_s"):
        v = d.get(k)
        out[k] = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    v = d.get("overlap_pauses")
    out["overlap_pauses"] = v if isinstance(v, int) and not isinstance(v, bool) else None
    return out


def read_wired_peak(path: str) -> Optional[float]:
    """``wired_peak_gib`` from the 43h2 sampler file; None if absent/unreadable."""
    try:
        with open(path) as f:
            v = json.load(f).get("wired_peak_gib")
    except (OSError, ValueError, AttributeError):
        return None
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def append_row(row: Dict[str, Any]) -> None:
    """Append one JSON line to the telemetry file (swallow-all-errors).

    Mirrors DecisionStore._append: never raises, never crashes the caller.
    """
    path = str(telemetry_path())
    _ensure_dir(path)
    try:
        with open(path, "a") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass


def read_rows() -> List[Dict[str, Any]]:
    """Read all valid rows from the telemetry file.

    Skips blank lines and malformed JSON (same pattern as
    DecisionStore.read_all).
    """
    path = str(telemetry_path())
    rows: List[Dict[str, Any]] = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
    except FileNotFoundError:
        pass
    return rows
