"""S5 Decider Skeleton: pure engine/route recommendation.

Pure function, no I/O, no network.
Rules v0:
  1. class-P => hermes always (hard rule, cannot be overridden).
  2. kill_switch on => hermes.
  3. antigravity off => never agy.
  4. open breaker excludes that engine.
  5. else default from flags.engine.
  6. history (L0 labeled rows from factory/learn/decisions.py) accepted but
     only used for confidence.

When the decider flag is off, callers must not use it:
  should_use_decider(flags) -> bool returns False unless decider == on.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

__all__ = ["Decision", "decide", "should_use_decider", "is_decider_shadow"]


@dataclass(frozen=True)
class Decision:
    """Represents a pure routing decision produced by the S5 decider."""

    engine: str
    reason: str
    confidence: float
    alternatives: Tuple[str, ...] = field(default_factory=tuple)

    def __iter__(self):
        """Allow tuple unpacking: engine, reason, confidence, alts = decide(...)."""
        return iter((self.engine, self.reason, self.confidence, self.alternatives))


def should_use_decider(flags: Any = None) -> bool:
    """Return False unless decider flag is 'on'.

    When decider flag is off (default), callers must not use the decider.
    """
    if flags is None:
        return False
    val = _flag_val(flags, "decider")
    if val is None:
        return False
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() == "on"


def is_decider_shadow(flags: Any = None) -> bool:
    """Return True when decider flag is 'shadow'.

    In shadow mode the decider computes decisions and logs them,
    but routing is identical to the off mode (decider never changes
    the applied engine).  This is the only mode permitted for 43f;
    'on' is always refused.
    """
    if flags is None:
        return False
    val = _flag_val(flags, "decider")
    if val is None:
        return False
    if isinstance(val, bool):
        return False  # bool True maps to "on" which is refused
    return str(val).strip().lower() == "shadow"


def _flag_val(flags: Any, name: str, default: Any = None) -> Any:
    """Retrieve a flag value from a dict or object."""
    if flags is None:
        return default
    if isinstance(flags, dict):
        return flags.get(name, default)
    return getattr(flags, name, default)


def _is_class_p(card_meta: Any) -> bool:
    """Determine whether card_meta designates a class-P (personal data) task.

    Fail-closed: any data_class that is NOT a known class-O spelling (including
    empty or missing) is class-P.  Accepts a bare string, a dict, or an object
    with class_p/is_p/data_class attributes; None means "no card" (not class-P).
    """
    if card_meta is None:
        return False
    if isinstance(card_meta, str):
        s = card_meta.strip().lower()
        if s in ("o", "class-o", "class_o"):
            return False
        # fail-closed: any non-empty string not explicitly class-O is class-P
        return bool(s)
    if isinstance(card_meta, dict):
        if card_meta.get("class_p") is True or card_meta.get("is_p") is True:
            return True
        dc_val = card_meta.get("data_class")
        if dc_val is not None:
            dc_str = str(dc_val).strip().lower()
            # Known O values (explicitly safe)
            if dc_str in ("o", "class-o", "class_o"):
                return False
            # Fail-closed: any value (including empty) not explicitly class-O is class-P
            return True
        # No data_class key: fail-closed => class-P
        return True
    # Object attribute check (e.g. Card instance)
    if getattr(card_meta, "is_p", None) is True:
        return True
    if getattr(card_meta, "class_p", None) is True:
        return True
    dc_val = getattr(card_meta, "data_class", None)
    if dc_val is not None:
        dc_str = str(dc_val).strip().lower()
        if dc_str in ("o", "class-o", "class_o"):
            return False
        # Fail-closed: any value (including empty) not explicitly class-O is class-P
        return True
    # No data_class: fail-closed => class-P
    return True


_LOCAL_ENGINES = ("hermes", "strands")


def _headroom_insufficient(headroom: Any) -> bool:
    """True only when a headroom result explicitly reports ok=False."""
    if headroom is None:
        return False
    ok = headroom.get("ok") if isinstance(headroom, dict) else getattr(headroom, "ok", None)
    return ok is False


def _is_kill_switch_on(flags: Any) -> bool:
    """Check if kill_switch is active in flags."""
    val = _flag_val(flags, "kill_switch")
    if val is None:
        return False
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("on", "true", "1")


def _is_antigravity_enabled(flags: Any) -> bool:
    """Check if antigravity flag is active ('on' or 'trial')."""
    val = _flag_val(flags, "antigravity")
    if val is None:
        return False
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("on", "trial")


def _is_agy_engine(engine: str) -> bool:
    """Check if engine is Antigravity (agy / antigravity)."""
    return engine.strip().lower() in ("agy", "antigravity")


def _is_breaker_open(engine: str, breaker_states: Any) -> bool:
    """Check if the circuit breaker for engine is open."""
    if not breaker_states:
        return False
    if isinstance(breaker_states, dict):
        state = breaker_states.get(engine)
        if state == "open":
            return True
        if _is_agy_engine(engine):
            other = "antigravity" if engine.strip().lower() == "agy" else "agy"
            if breaker_states.get(other) == "open":
                return True
        return False
    state = getattr(breaker_states, engine, None)
    return state == "open"


def _is_breaker_half_open(engine: str, breaker_states: Any) -> bool:
    """Check if the circuit breaker for engine is half-open."""
    if not breaker_states:
        return False
    if isinstance(breaker_states, dict):
        state = breaker_states.get(engine)
        if state == "half_open":
            return True
        if _is_agy_engine(engine):
            other = "antigravity" if engine.strip().lower() == "agy" else "agy"
            if breaker_states.get(other) == "half_open":
                return True
        return False
    state = getattr(breaker_states, engine, None)
    return state == "half_open"


def _is_success(row: Any) -> bool:
    """Evaluate whether an L0 history row represents a success."""
    if isinstance(row, dict):
        rc = row.get("tests_rc")
        verdict = row.get("claude_verdict")
    else:
        rc = getattr(row, "tests_rc", None)
        verdict = getattr(row, "claude_verdict", None)

    if rc is not None and rc != 0:
        return False
    if verdict is not None:
        v_upper = str(verdict).upper()
        if v_upper in ("CHANGES_REQUESTED", "REJECT", "REJECTED", "FAIL", "FAILED"):
            return False
        if v_upper in ("APPROVE", "APPROVED", "MERGE", "PASS", "OK"):
            return True
    return rc == 0


def _compute_confidence(
    engine: str,
    breaker_states: Any,
    history: Optional[List[Any]],
) -> float:
    """Compute confidence from history and breaker states.

    History (L0 labeled rows) is only used for confidence.
    """
    if history:
        matching = []
        for r in history:
            e = r.get("engine") if isinstance(r, dict) else getattr(r, "engine", None)
            if e:
                e_str = str(e).strip().lower()
                eng_str = engine.strip().lower()
                if e_str == eng_str or (_is_agy_engine(e_str) and _is_agy_engine(eng_str)):
                    matching.append(r)
        if matching:
            successes = sum(1 for r in matching if _is_success(r))
            rate = successes / len(matching)
            if _is_breaker_open(engine, breaker_states):
                return 0.0
            if _is_breaker_half_open(engine, breaker_states):
                return round(min(rate, 0.5), 2)
            return round(rate, 2)

    # Default confidence derived from breaker health
    if _is_breaker_open(engine, breaker_states):
        return 0.0
    if _is_breaker_half_open(engine, breaker_states):
        return 0.5
    return 1.0


def decide(
    card_meta: Any,
    *,
    breaker_states: Optional[Dict[str, str]] = None,
    flags: Optional[Dict[str, Any]] = None,
    history: Optional[List[Any]] = None,
    headroom: Any = None,
) -> Decision:
    """Recommend an engine route based on pure rules.

    Pure function: no I/O, no network.

    Rules v0:
      1. class-P => hermes always (hard rule, cannot be overridden).
      2. kill_switch on => hermes.
      3. antigravity off => never agy.
      4. open breaker excludes that engine.
      5. else default from flags.engine.
      6. history accepted but only used for confidence.
      7. headroom (43f) with ok=False excludes the local coders (hermes, strands:
         same :8000 server) and adds claude as the next candidate, mirroring
         CODER_FALLBACK_CHAIN. Rules 1-2 still win (class-P / kill switch => hermes).

    Args:
      card_meta: Task metadata (e.g. Card instance, dict, or class string).
      breaker_states: Mapping of engine names to breaker state ("closed", "open", "half_open").
      flags: Feature flags mapping.
      history: Optional list of L0 labeled rows from factory.learn.decisions.
      headroom: Optional HeadroomResult (or dict with "ok") from
        factory.runner.preflight_headroom; None means "not probed" (no effect).

    Returns:
      Decision(engine, reason, confidence, alternatives).
    """
    b_states = breaker_states or {}
    fl = flags or {}

    # Rule 1: class-P => hermes always (hard rule, cannot be overridden)
    if _is_class_p(card_meta):
        conf = _compute_confidence("hermes", b_states, history)
        return Decision(
            engine="hermes",
            reason="class-P hard rule: routed to hermes",
            confidence=conf,
            alternatives=tuple(),
        )

    # Rule 2: kill_switch on => hermes
    if _is_kill_switch_on(fl):
        conf = _compute_confidence("hermes", b_states, history)
        return Decision(
            engine="hermes",
            reason="kill_switch on: routed to hermes",
            confidence=conf,
            alternatives=tuple(),
        )

    # Candidates pool
    flag_val = _flag_val(fl, "engine")
    # Default from config: strands (matching config/factory-flags.yaml)
    preferred = flag_val if flag_val else "strands"
    preferred_str = str(preferred).strip().lower()

    standard_candidates = ["hermes", "strands", "antigravity"]
    candidates = [preferred_str]
    for eng in standard_candidates:
        if eng not in candidates and not (_is_agy_engine(eng) and any(_is_agy_engine(c) for c in candidates)):
            candidates.append(eng)
    low_headroom = _headroom_insufficient(headroom)
    if low_headroom and "claude" not in candidates:
        candidates.append("claude")

    def is_engine_allowed(eng: str) -> tuple[bool, str]:
        # Rule 7: insufficient local headroom excludes the local coders
        if low_headroom and eng in _LOCAL_ENGINES:
            return False, f"local headroom insufficient for {eng}"
        # Rule 3: antigravity off => never agy
        if _is_agy_engine(eng):
            if not _is_antigravity_enabled(fl):
                return False, "antigravity flag is off"
        # Rule 4: open breaker excludes that engine
        if _is_breaker_open(eng, b_states):
            return False, f"open breaker for {eng}"
        return True, "ok"

    pref_allowed, pref_disallow_reason = is_engine_allowed(preferred_str)
    reason = ""

    if pref_allowed:
        # Rule 5: default from flags.engine
        chosen = preferred_str
        reason = f"default from flags.engine: {chosen}"
    else:
        chosen = None
        for eng in candidates[1:]:
            allowed, _ = is_engine_allowed(eng)
            if allowed:
                chosen = eng
                reason = f"{pref_disallow_reason}; fell back to {chosen}"
                break
        if chosen is None:
            chosen = "hermes"
            reason = f"all candidate engines excluded ({pref_disallow_reason}); fell back to hermes"

    # Compute alternatives: other allowed engines
    alternatives = []
    for eng in candidates:
        if eng == chosen or (_is_agy_engine(eng) and _is_agy_engine(chosen)):
            continue
        allowed, _ = is_engine_allowed(eng)
        if allowed:
            alternatives.append(eng)

    conf = _compute_confidence(chosen, b_states, history)

    return Decision(
        engine=chosen,
        reason=reason,
        confidence=conf,
        alternatives=tuple(alternatives),
    )
