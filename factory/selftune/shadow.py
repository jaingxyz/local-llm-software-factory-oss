"""Self-tuning shadow: compare/record per-engine cap recommendations (factory-43h4).

``ops/hermes/factory-job.sh`` runs ``python -m factory.selftune`` once per build
round, right after the 43f decider shadow line and with the same never-fail
pattern (``|| echo "SELFTUNE SHADOW rc=..."``); ``main()`` also catches every
exception and exits 0.  The real engine and caps are **never** changed: this
module only appends to ``$HERMES_HOME/state/self-tuning-shadow.jsonl`` and
rewrites the digest section (see ``factory/selftune/digest.py``).  State never
goes to the worktree: ``--flags-path`` only selects the flag file.

Public API:
  - ``compare(recommendations, applied_engine, rows, applied_caps)``: the row's
    per-engine entries and top-level comparison fields.
  - ``record_shadow_row(card, engine, recommendations, rows=(), state_dir=None)``
  - ``run_selftune_shadow(card, engine, flags_path=None, state_dir=None)``
    Returns the list of ``EngineRecommendation`` (``[]`` when self_tuning is
    off; telemetry and the tuner are then never touched).
  - ``main(argv)``: CLI (shadow record, or ``digest``).
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from factory.selftune import apply as _apply
from factory.selftune import digest as _digest
from factory.selftune.paths import shadow_path
from factory.selftune.telemetry import read_rows
from factory.selftune.tuner import EngineRecommendation, learn


def _shadow_file(state_dir: Optional[str]) -> Path:
    return Path(state_dir) / "self-tuning-shadow.jsonl" if state_dir else shadow_path()


def compare(
    recommendations: List[EngineRecommendation],
    applied_engine: str,
    rows: Sequence[Dict[str, Any]] = (),
    applied_caps: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """Compare the recommendations with what the round actually uses.

    Returns ``{"recommended_engine", "engine_matches", "recommendations"}``.
    ``recommended_engine`` is the top learned engine (None while no engine has
    enough samples).  Each recommendation carries ``applied_cap`` (cap in
    force, None = no cap), ``cap_delta`` (recommended - applied, None when
    either is missing) and ``would_change``.
    """
    applied = _digest.engine_static_caps() if applied_caps is None else applied_caps
    rates = _digest.engine_rates(rows)
    learned = [r.engine for r in recommendations if r.cap_source == "learned"]
    top = learned[0] if learned else None
    out: List[Dict[str, Any]] = []
    for r in recommendations:
        st = rates.get(r.engine, {})
        cur = applied.get(r.engine)
        delta = r.cap - cur if (r.cap is not None and cur is not None) else None
        out.append({
            "engine": r.engine,
            "cap": r.cap,
            "cap_source": r.cap_source,
            "applied_cap": cur,
            "cap_delta": delta,
            "would_change": r.cap_source == "learned" and r.cap != cur,
            "n": r.n,
            "total": st.get("total", 0),
            "approve_rate": st.get("approve_rate"),
            "oom_rate": st.get("oom_rate"),
            "why": r.why,
        })
    return {
        "recommended_engine": top,
        "engine_matches": None if top is None else top == applied_engine,
        "recommendations": out,
    }


def record_shadow_row(
    card: str,
    engine: str,
    recommendations: List[EngineRecommendation],
    rows: Sequence[Dict[str, Any]] = (),
    *,
    state_dir: Optional[str] = None,
    applied_caps: Optional[Dict[str, int]] = None,
    mode: str = "shadow",
    tuned_caps: Optional[Dict[str, int]] = None,
) -> Optional[Path]:
    """Append one shadow row; return its path, or None on a write error (never raises).

    With ``mode="on"`` the row also carries ``tuned_caps``: the caps the apply
    path put in force (``{}`` = static caps, e.g. after a refusal).
    """
    try:
        path = _shadow_file(state_dir)
        row: Dict[str, Any] = {
            "ts": time.time(),
            "card": card,
            "applied_engine": engine,
            "mode": mode,
            **({"tuned_caps": tuned_caps or {}} if mode == "on" else {}),
            **compare(recommendations, engine, rows, applied_caps),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        return path
    except (OSError, TypeError, ValueError):
        return None  # never crash the runner on a log failure


def run_selftune_shadow(
    card: str,
    engine: str,
    *,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
) -> List[EngineRecommendation]:
    """Read telemetry, compute recommendations, record the row and the digest.

    Off (default): returns ``[]`` before reading telemetry or calling the tuner.
    On (factory-49): same as shadow, plus ``apply.run_selftune_apply()`` puts
    the safe learned caps in force (or rolls back to the static caps).
    """
    mode = _apply.effective_mode(flags_path, state_dir)  # on + factory-68 marker => shadow
    if mode not in ("shadow", "on"):
        return []
    rows = read_rows()
    caps = _digest.engine_static_caps()
    recommendations = learn(rows, caps)
    tuned: Optional[Dict[str, int]] = None
    if mode == "on":
        res = _apply.run_selftune_apply(card, engine, flags_path=flags_path, state_dir=state_dir,
                                        recommendations=recommendations, baseline=caps)
        tuned = res.caps
        if res.error:
            what = "refused" if res.refused else "error"
            print(f"SELFTUNE APPLY {what} ({res.error}); static caps in force", file=sys.stderr)
    record_shadow_row(card, engine, recommendations, rows, state_dir=state_dir, applied_caps=caps,
                      mode=mode, tuned_caps=tuned)
    _digest.write_digest_section(recommendations, rows, state_dir=state_dir, applied_caps=caps,
                                 tuned_caps=tuned)
    return recommendations


def run_digest(state_dir: Optional[str] = None) -> Optional[Path]:
    """Manual digest: write the section from all telemetry, whatever the flag."""
    rows = read_rows()
    caps = _digest.engine_static_caps()
    return _digest.write_digest_section(learn(rows, caps), rows, state_dir=state_dir,
                                        applied_caps=caps)


def main(argv: Optional[List[str]] = None) -> int:
    """CLI. Shadow record: exit 0 always (2 = usage error from argparse, 1 = missing args).

    Usage:
        python -m factory.selftune --card C --engine E [--flags-path F] [--state-dir D]
        python -m factory.selftune digest [--state-dir D]
        python -m factory.selftune caps --engine E [--flags-path F] [--state-dir D]
        python -m factory.selftune rollback [--card C] [--engine E] [--state-dir D]

    ``caps`` prints ``ENV=VALUE`` for the engine's tuned cap, or nothing when
    the static cap applies (always nothing unless ``self_tuning: on``).
    ``rollback`` removes the applied caps (factory-49) and audits it.
    """
    import argparse

    ap = argparse.ArgumentParser(
        prog="python -m factory.selftune",
        description="43h4 self-tuning shadow: record recommendations / write the digest",
    )
    ap.add_argument("command", nargs="?", default=None, choices=[None, "digest", "caps", "rollback"],
                    help="'digest' writes the digest section only (ignores the flag); 'caps' prints "
                         "the tuned cap for --engine; 'rollback' drops the applied caps")
    ap.add_argument("--card", default=None)
    ap.add_argument("--engine", default=None, help="engine the job will actually run")
    ap.add_argument("--flags-path", default=None, help="factory-flags.yaml (flag only)")
    ap.add_argument("--state-dir", default=None, help="default $HERMES_HOME/state")
    a = ap.parse_args(argv)

    if a.command == "digest":
        path = run_digest(a.state_dir)
        if path is None:
            print("selftune digest: write failed", file=sys.stderr)
            return 1
        print(f"selftune digest: wrote {path}")
        return 0

    if a.command == "caps":
        try:
            caps = _apply.effective_caps(flags_path=a.flags_path, state_dir=a.state_dir)
        except Exception as exc:  # static caps on any error
            print(f"SELFTUNE CAPS error ({type(exc).__name__}: {exc}); static caps", file=sys.stderr)
            return 0
        env = _apply.CAP_ENV.get(a.engine or "")
        if env and a.engine in caps:
            print(f"{env}={caps[a.engine]}")
        return 0

    if a.command == "rollback":
        removed = _apply.rollback_to_shadow(a.card or "-", a.engine or "-", reason="manual",
                                            state_dir=a.state_dir)
        print(f"selftune rollback: {'removed applied caps' if removed else 'no applied caps'}; "
              f"static caps in force")
        return 0

    if not a.card or not a.engine:
        print("selftune: --card and --engine are required for shadow mode", file=sys.stderr)
        return 1
    try:
        recs = run_selftune_shadow(a.card, a.engine, flags_path=a.flags_path,
                                   state_dir=a.state_dir)
    except Exception as exc:  # never fail the round
        print(f"SELFTUNE SHADOW error ({type(exc).__name__}: {exc}); routing unchanged",
              file=sys.stderr)
        return 0
    if recs:
        print(f"SELFTUNE SHADOW card={a.card} engine={a.engine} recs={len(recs)} "
              f"(routing unchanged)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
