"""Read-only contract for factory-58's collector (factory-59).

58 should import only from here (or read the JSON files directly).  Every
reader returns ``None`` when its file is absent or unreadable, never raises,
and never contacts the network.

Files (``<state>`` = ``$FACTORY_METRICS_STATE_DIR`` or ``<repo>/state``):

* ``<state>/engine-token-ledger.jsonl``        raw rows (append-only)
* ``<state>/metrics/token-summary.json``       kind ``factory.token_summary``
* ``<state>/metrics/authorship-survival.json`` kind ``factory.authorship_survival``
* ``<state>/metrics/langfuse-check.json``      Langfuse finding (optional)

Each JSON carries ``schema`` (currently 1).  Additive changes keep the
number; renames or removals bump it.  See docs/token-ledger.md.
"""

from __future__ import annotations

import json
import os
from typing import Any

from factory.metrics import token_ledger as _tl

SCHEMA_VERSION = 1


def paths() -> dict[str, str]:
    m = _tl.metrics_dir()
    return {
        "ledger": _tl.default_ledger_path(),
        "token_summary": os.path.join(m, _tl.SUMMARY_FILENAME),
        "authorship_survival": os.path.join(m, "authorship-survival.json"),
        "langfuse_check": os.path.join(m, "langfuse-check.json"),
    }


def _read(path: str) -> dict[str, Any] | None:
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def token_summary(refresh: bool = False) -> dict[str, Any] | None:
    """Per-engine / per-card / per-(engine,card,round) totals plus gaps.

    ``refresh=True`` replays the JSONL first (cheap; local file only).
    """
    p = paths()
    if refresh and os.path.exists(p["ledger"]):
        try:
            return _tl.rebuild_summary(p["ledger"], p["token_summary"])
        except OSError:
            return None
    return _read(p["token_summary"])


def engine_totals() -> dict[str, dict[str, Any]]:
    return (token_summary() or {}).get("by_engine", {})


def card_totals() -> dict[str, dict[str, Any]]:
    return (token_summary() or {}).get("by_card", {})


def authorship_survival() -> dict[str, Any] | None:
    """Full document: ``summary``, ``cards`` (per card), ``latest`` card id."""
    return _read(paths()["authorship_survival"])


def authorship_summary() -> dict[str, Any] | None:
    d = authorship_survival()
    return d.get("summary") if d else None


def langfuse_check() -> dict[str, Any] | None:
    return _read(paths()["langfuse_check"])
