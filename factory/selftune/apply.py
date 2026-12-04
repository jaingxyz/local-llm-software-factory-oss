"""Self-tuning apply path: apply learned token caps behind ``self_tuning: on`` (factory-49).

With ``self_tuning: on`` the per-round ``python -m factory.selftune`` call (see
``shadow.run_selftune_shadow``) also runs ``run_selftune_apply()``:

  1. ``tuner.learn()`` recommendations are checked by ``validate_recommendations()``.
     Only *learned* caps for engines that actually enforce a prompt-token cap
     (today: strands, ``STRANDS_TOKEN_CAP``) are applicable.  A cap is safe when
     it is an int within ``[MIN_CAP, baseline]``: the tuner may tighten the
     static cap (more headroom), never raise it, and never below the floor.
     A learned cap in ``[MIN_CAP, cap_floor(baseline))`` is clamped *up* to
     ``cap_floor`` = max(MIN_CAP, MIN_FRACTION * baseline), so a tuned cap is
     never below half the static cap (a looser cap is the safe direction).
     No ratchet: once a tuned cap is in force, ``TokenCapHook`` trims prompts to
     it, so later telemetry peaks are censored at the cap and would learn
     ~0.9x of it every cycle.  A new learned cap *below* the cap in force is
     therefore not applied (the current cap is held); it may only rise back
     toward the static cap.
  2. Any unsafe value refuses the **whole** batch: the applied state is removed
     (rollback to the static caps, i.e. shadow behaviour) and the refusal is
     audited.
  3. Safe caps are written atomically to
     ``$HERMES_HOME/state/self-tuning-applied.json``; every apply / refusal /
     rollback appends one line to ``$HERMES_HOME/state/self-tuning-apply-audit.jsonl``.

The engine side reads the state through ``effective_caps()`` (CLI:
``python -m factory.selftune caps --engine E --flags-path F``), which returns
``{}`` unless the flag is ``on`` *right now* and re-validates every stored cap
against the current baseline.  ``factory-job.sh`` exports the printed value as
``STRANDS_TOKEN_CAP`` for that round only.

Instant rollback: set ``self_tuning: shadow`` (or ``off``).  The next round's
``caps`` prints nothing, so the engines use their static caps again; nothing
else to undo.  This is the lasting rollback.  ``python -m factory.selftune
rollback`` only removes the applied state (audited): while the flag is still
``on`` the next round re-applies the learned caps, so it lasts one round.

The committed flag is **not** flipped by this card: ``on`` needs the maintainer's
explicit approval after a shadow soak.

Public API:
  - ``validate_recommendations(recommendations, baseline=None, min_cap=MIN_CAP)``
  - ``apply_recommendations(recommendations, baseline=None, *, card, engine, state_dir=None)``
  - ``rollback_to_shadow(card, engine, *, reason, state_dir=None)``
  - ``effective_caps(flags_path=None, state_dir=None)``
  - ``effective_mode(flags_path=None, state_dir=None)`` / ``is_disabled(state_dir=None)``
    (factory-68 durable rollback marker ``$HERMES_HOME/state/self-tuning.disabled``)
  - ``run_selftune_apply(card, engine, *, flags_path=None, state_dir=None)``
"""
from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from factory.flags import self_tuning_mode
from factory.selftune.digest import engine_static_caps
from factory.selftune.paths import hermes_home
from factory.selftune.telemetry import read_rows
from factory.selftune.tuner import EngineRecommendation, learn

MIN_CAP = 1024  # same floor as tuner._compute_learned_cap
MIN_FRACTION = 0.5  # a tuned cap may never go below this fraction of the static cap
MAX_CAP = 131072  # model context length; no cap may exceed it
APPLIED_FILE = "self-tuning-applied.json"
AUDIT_FILE = "self-tuning-apply-audit.jsonl"
DISABLED_FILE = "self-tuning.disabled"  # factory-68 durable rollback marker
# Engines whose prompt-token cap is actually enforced, and the env var it is read from.
CAP_ENV = {"strands": "STRANDS_TOKEN_CAP"}


class UnsafeRecommendation(ValueError):
    """At least one recommendation is outside the safe bounds."""


@dataclass
class ApplyResult:
    mode: str  # flag value seen: off | shadow | on
    applied: bool = False
    caps: Dict[str, int] = field(default_factory=dict)  # caps now in force from the tuner
    rolled_back: bool = False
    error: Optional[str] = None
    refused: bool = False  # error is an unsafe-value refusal (not a write/runtime error)


def _state(state_dir: Optional[str]) -> Path:
    return Path(state_dir) if state_dir else hermes_home() / "state"


def applied_path(state_dir: Optional[str] = None) -> Path:
    return _state(state_dir) / APPLIED_FILE


def disabled_marker_path(state_dir: Optional[str] = None) -> Path:
    """Durable auto-rollback marker (factory-68).

    Written by ``factory.selftune.flip`` on a manual or automatic rollback.  While
    it exists the apply path behaves as ``shadow`` whatever the flags file says:
    the flag lives in each job worktree (checked out from main), so a rollback
    cannot wait for a flags commit to reach every worktree.  Cleared only by a
    deliberate ``python -m factory.selftune.flip flip --clear-marker``.
    """
    return _state(state_dir) / DISABLED_FILE


def is_disabled(state_dir: Optional[str] = None) -> bool:
    return disabled_marker_path(state_dir).exists()


def effective_mode(flags_path: Optional[str] = None, state_dir: Optional[str] = None) -> str:
    """The flag value, except ``on`` reads as ``shadow`` while the rollback marker exists."""
    mode = self_tuning_mode(path=flags_path)
    if mode == "on" and is_disabled(state_dir):
        return "shadow"
    return mode


def audit_path(state_dir: Optional[str] = None) -> Path:
    return _state(state_dir) / AUDIT_FILE


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def cap_floor(base: int, min_cap: int = MIN_CAP) -> int:
    """Lowest cap that may be in force for static cap *base*."""
    return max(min_cap, int(math.ceil(base * MIN_FRACTION)))


def check_cap(engine: str, cap: Any, baseline: Dict[str, int], min_cap: int = MIN_CAP) -> Optional[str]:
    """Return why *cap* is unsafe for *engine*, or None when it is safe."""
    if engine not in CAP_ENV:
        return f"{engine}: no enforced prompt-token cap to apply to"
    base = baseline.get(engine)
    if base is None:
        return f"{engine}: static cap disabled, refusing to impose one"
    if isinstance(cap, bool) or not isinstance(cap, int):
        return f"{engine}: cap {cap!r} is not an int"
    hi = min(base, MAX_CAP)
    lo = cap_floor(base, min_cap)
    if cap < lo:
        return (f"{engine}: cap {cap} < floor {lo} "
                f"(max of {min_cap}, {MIN_FRACTION:g} x static cap {base})")
    if cap > hi:
        return f"{engine}: cap {cap} > {hi} (static cap {base}; apply may only tighten)"
    return None


def validate_recommendations(
    recommendations: Sequence[EngineRecommendation],
    baseline: Optional[Dict[str, int]] = None,
    min_cap: int = MIN_CAP,
) -> Dict[str, int]:
    """Return the caps to apply (``{engine: cap}``) or raise ``UnsafeRecommendation``.

    Only ``cap_source == "learned"`` recommendations for engines in ``CAP_ENV``
    are applicable; static / none / uncapped engines are left alone.  One unsafe
    value refuses the whole batch.
    """
    base = engine_static_caps() if baseline is None else baseline
    caps: Dict[str, int] = {}
    unsafe: List[str] = []
    for r in recommendations:
        if r.cap_source != "learned" or r.engine not in CAP_ENV or r.engine not in base:
            continue
        cap = r.cap
        if (isinstance(cap, int) and not isinstance(cap, bool)
                and min_cap <= cap < cap_floor(base[r.engine], min_cap) <= min(base[r.engine], MAX_CAP)):
            cap = cap_floor(base[r.engine], min_cap)  # clamp up: never below half the static cap
        why = check_cap(r.engine, cap, base, min_cap)
        if why:
            unsafe.append(why)
        else:
            caps[r.engine] = cap
    if unsafe:
        raise UnsafeRecommendation("; ".join(unsafe))
    return caps


# ---------------------------------------------------------------------------
# Audit + state
# ---------------------------------------------------------------------------

def write_audit(action: str, *, card: str, engine: str, state_dir: Optional[str] = None,
                **fields: Any) -> Optional[Path]:
    """Append one audit line; return its path, or None on a write error (never raises)."""
    try:
        path = audit_path(state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": time.time(), "action": action, "card": card, "engine": engine, **fields}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        return path
    except (OSError, TypeError, ValueError):
        return None


def read_applied(state_dir: Optional[str] = None) -> Dict[str, Any]:
    """The applied state (``{}`` when absent or unreadable)."""
    try:
        data = json.loads(applied_path(state_dir).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_applied(state: Dict[str, Any], state_dir: Optional[str]) -> None:
    path = applied_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def apply_recommendations(
    recommendations: Sequence[EngineRecommendation],
    baseline: Optional[Dict[str, int]] = None,
    *,
    card: str,
    engine: str,
    state_dir: Optional[str] = None,
    min_cap: int = MIN_CAP,
) -> ApplyResult:
    """Validate and persist the caps; on refusal roll back to shadow (static caps).

    Never raises: an unsafe batch or a write error both roll back.
    """
    base = engine_static_caps() if baseline is None else baseline
    try:
        caps = validate_recommendations(recommendations, base, min_cap)
    except UnsafeRecommendation as exc:
        rollback_to_shadow(card, engine, reason=f"refused: {exc}", state_dir=state_dir)
        return ApplyResult(mode="on", rolled_back=True, error=str(exc), refused=True)
    previous = read_applied(state_dir).get("caps")
    previous = previous if isinstance(previous, dict) else {}
    # No ratchet: data gathered under a tuned cap is censored at it, so a lower
    # learned cap is not trusted; hold the (still valid) cap in force instead.
    held: Dict[str, int] = {}
    for e, c in list(caps.items()):
        p = previous.get(e)
        if (isinstance(p, int) and not isinstance(p, bool) and c < p
                and check_cap(e, p, base, min_cap) is None):
            held[e] = c
            caps[e] = p
    if not caps:
        # Nothing learned for a capped engine: static caps stay (drop stale state).
        if applied_path(state_dir).exists():
            rollback_to_shadow(card, engine, reason="no learned caps", state_dir=state_dir)
            return ApplyResult(mode="on", rolled_back=True)
        return ApplyResult(mode="on")
    try:
        _write_applied({"v": 1, "ts": time.time(), "card": card, "engine": engine,
                        "caps": caps, "baseline": {e: base[e] for e in caps}}, state_dir)
    except OSError as exc:
        rollback_to_shadow(card, engine, reason=f"write failed: {exc}", state_dir=state_dir)
        return ApplyResult(mode="on", rolled_back=True, error=str(exc))
    if caps != previous:  # unchanged caps: no audit line every round
        write_audit("apply", card=card, engine=engine, state_dir=state_dir,
                    caps=caps, previous=previous, baseline={e: base[e] for e in caps},
                    why={r.engine: r.why for r in recommendations if r.engine in caps},
                    held=held)
    return ApplyResult(mode="on", applied=True, caps=caps)


def rollback_to_shadow(card: str = "-", engine: str = "-", *, reason: str = "manual",
                       state_dir: Optional[str] = None) -> bool:
    """Remove the applied state (engines fall back to static caps) and audit it.

    Returns True when there was applied state to remove.  Never raises.
    """
    path = applied_path(state_dir)
    previous = read_applied(state_dir).get("caps") or {}
    removed = False
    try:
        path.unlink()
        removed = True
    except FileNotFoundError:
        pass
    except OSError as exc:
        reason = f"{reason}; unlink failed: {exc}"
    write_audit("rollback", card=card, engine=engine, state_dir=state_dir,
                reason=reason, removed=removed, previous=previous)
    return removed


# ---------------------------------------------------------------------------
# Engine side
# ---------------------------------------------------------------------------

def effective_caps(flags_path: Optional[str] = None, state_dir: Optional[str] = None,
                   baseline: Optional[Dict[str, int]] = None) -> Dict[str, int]:
    """Caps the engines should use instead of their static ones (``{}`` = static).

    Empty unless the flag is ``on`` now (and no factory-68 rollback marker
    exists), so flipping it back to ``shadow`` is an
    instant rollback.  Every stored cap is re-checked against the current
    baseline; an invalid one is dropped (never applied).
    """
    if effective_mode(flags_path, state_dir) != "on":
        return {}
    base = engine_static_caps() if baseline is None else baseline
    caps = read_applied(state_dir).get("caps")
    if not isinstance(caps, dict):
        return {}
    return {e: c for e, c in caps.items() if check_cap(e, c, base) is None}


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def run_selftune_apply(
    card: str,
    engine: str,
    *,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    recommendations: Optional[Sequence[EngineRecommendation]] = None,
    baseline: Optional[Dict[str, int]] = None,
) -> ApplyResult:
    """Apply the tuner's caps when ``self_tuning`` is ``on``; otherwise a no-op.

    ``off`` / ``shadow``: nothing is read or written (shadow behaviour is
    unchanged).  *recommendations* / *baseline* default to ``learn(read_rows())``
    / ``engine_static_caps()``.  Never raises: any error rolls back.
    """
    mode = effective_mode(flags_path, state_dir)
    if mode != "on":
        return ApplyResult(mode=mode)
    try:
        base = engine_static_caps() if baseline is None else baseline
        recs = learn(read_rows(), base) if recommendations is None else recommendations
        return apply_recommendations(recs, base, card=card, engine=engine, state_dir=state_dir)
    except Exception as exc:  # never fail the round
        rollback_to_shadow(card, engine, reason=f"error: {type(exc).__name__}: {exc}",
                           state_dir=state_dir)
        return ApplyResult(mode="on", rolled_back=True, error=str(exc))
