"""Quota-aware routing with circuit-breaker awareness (plan v3 §5.9).

Two decisions:
- route()        : who REVIEWS a card. Claude available -> Claude (today).
                   Claude unavailable -> Grok interim review, ONLY if the
                   grok_interim_review flag is on and Grok is available.
                   Otherwise nobody: the card waits (never merge unreviewed).
                   Class-P cards: reviewed by Claude via the local Claude CLI
                   (the maintainer decision 2026-10-24 17:43 PDT); never Grok, never
                   local Qwen; if Claude is unavailable the card waits.
                   "Available" = breaker closed, or open past its probe time
                   (this call then takes the single half-open probe, mode=on only).
- route_coding() : who CODES a card. Preferred engine closed -> preferred.
                   Otherwise local Qwen, then Grok, restricted to the engines
                   allowed for the repo. Class-P (personal data) repos are
                   local-only and wait if local Qwen is unavailable.

Modes: off -> today's fixed routing, breaker state not read.
       shadow -> compute breaker-aware decision, log it to
                 state/shadow-decisions.jsonl, but `applied_engine` stays fixed.
       on -> breaker-aware decision is applied.
"""
import datetime
import json
import os
from typing import Optional, List, Dict, Any

from .breaker import CircuitBreaker, BreakerState
from .flags import get_circuit_breaker_mode, get_flag
from .matchers import parse_iso
from factory.s0 import killswitch
from factory.flags import REPO_ROOT

CLASS_P = "class-P"
LOCAL_ENGINE = "qwen_local"
DEFAULT_ENGINES = ["claude", "grok", "qwen_local"]
FIXED_REVIEWER = "claude"
FIXED_CODER = "qwen_local"          # today: Hermes/Strands on local Qwen
# The qwen_local URL is not chosen here: engines resolve it from the model
# registry (factory.model.registry.resolve_for_engine; flag model_registry,
# off => DIRECT endpoint).
CODING_FALLBACK_ORDER = ["qwen_local", "grok"]
_LEARNING_FLAG = "learning_log"
_LEARNING_OFF = "off"


def _is_local(engine: str) -> bool:
    return engine == LOCAL_ENGINE or "local" in engine or "qwen" in engine


class Router:
    def __init__(self, breaker: Optional[CircuitBreaker] = None,
                 allowed_engines: Optional[List[str]] = None,
                 flags_path: Optional[str] = None,
                 state_dir: Optional[str] = None,
                 **kill_kw):
        self._breaker = breaker or CircuitBreaker()
        self._allowed_engines = list(allowed_engines or DEFAULT_ENGINES)
        self._kill_kw = dict(kill_kw)
        self._flags_path = flags_path
        self._state_dir = state_dir
        if flags_path is not None and "flags_path" not in self._kill_kw:
            self._kill_kw["flags_path"] = flags_path

    def get_breaker(self) -> CircuitBreaker:
        return self._breaker

    def allowed_engines(self, card_class: str = "") -> List[str]:
        if card_class in (CLASS_P, "P"):
            return [e for e in self._allowed_engines if _is_local(e)]
        return list(self._allowed_engines)

    def _closed(self, engine: str) -> bool:
        return self._breaker.get_state(engine) == BreakerState.CLOSED

    def _available(self, engine: str, mutate: bool) -> Dict[str, Any]:
        """mutate=True (mode on): real routing path, may take the half-open probe.
        mutate=False (shadow): pure read, reports what would happen."""
        if mutate:
            return self._breaker.is_available(engine)
        state = self._breaker.get_state(engine)
        if state == BreakerState.CLOSED:
            return {"available": True, "probe": False}
        if state == BreakerState.OPEN and self._breaker.can_probe(engine):
            return {"available": True, "probe": True}
        return {"available": False, "probe": False}

    def _log_shadow(self, decision: Dict[str, Any]) -> None:
        try:
            path = os.path.join(self._breaker.get_store().state_dir, "shadow-decisions.jsonl")
            with open(path, "a") as f:
                f.write(json.dumps({"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                    **decision}) + "\n")
        except OSError:
            pass

    def _wrap(self, mode: str, fixed: Dict[str, Any], computed_fn) -> Dict[str, Any]:
        if mode == "off":
            return {**fixed, "mode": "off", "applied_engine": fixed["engine"]}
        computed = computed_fn(mode == "on")
        if mode == "shadow":
            out = {**computed, "mode": "shadow", "shadow": True,
                   "applied_engine": fixed["engine"]}
            self._log_shadow(out)
            return out
        return {**computed, "mode": "on", "applied_engine": computed["engine"]}

    def _should_log_to_learning(self) -> bool:
        """Check if the learning_log flag is on (separate from circuit_breaker mode)."""
        try:
            from factory.learn.decisions import is_on_learning_log
            return is_on_learning_log(self._flags_path)
        except Exception:
            return False

    def _get_state_dir(self) -> Optional[str]:
        """Get the state directory for learning log."""
        if self._state_dir:
            return self._state_dir
        from factory.learn import decisions
        return decisions._DEFAULT_STATE_DIR

    def _log_routing_decision(self, result: Dict[str, Any], card: str,
                              card_class: str) -> None:
        """Log a routing decision to the learning log (when flag is on)."""
        try:
            from factory.learn.decisions import (
                record_routing_decision, FLAG_NAME, OFF,
            )
            # Compute alternatives (all engines except the chosen one)
            engine = result.get("applied_engine") or result.get("engine") or "none"
            alternatives = [e for e in self.allowed_engines(card_class)
                           if e != result.get("engine") and e != engine]

            # Compute confidence from breaker state
            confidence = 1.0
            chosen = result.get("engine")
            if chosen:
                state = self._breaker.get_state(chosen)
                if state == BreakerState.HALF_OPEN:
                    confidence = 0.5
                elif state == BreakerState.OPEN:
                    confidence = 0.0

            # Get all breaker states
            breaker_states = self.get_all_states()

            # Get flags snapshot (fallback to repo config when Router
            # built without flags_path, which is the default in production).
            flags_snapshot = {}
            fp = self._flags_path or os.path.join(REPO_ROOT, "config", "factory-flags.yaml")
            try:
                from factory.flags import load_flags
                flags_snapshot = load_flags(fp)
            except Exception:
                pass

            record_routing_decision(
                card=card,
                engine=engine,
                data_class=card_class,
                flags_path=self._flags_path,
                state_dir=self._get_state_dir(),
                alternatives=alternatives,
                confidence=confidence,
                breaker_states=breaker_states,
                flags_snapshot=flags_snapshot if flags_snapshot else None,
            )
        except Exception:
            pass  # learning log failure should not crash routing

    # ---- review routing ------------------------------------------------
    def route(self, card: str = "", card_class: str = "",
              mode: Optional[str] = None, **kill_kw) -> Dict[str, Any]:
        kw = {**self._kill_kw, **kill_kw}
        # Ensure the kill switch gets the flags_path (required for reading
        # the kill_switch flag value).  Only inject it when not already
        # provided by the caller.
        if self._flags_path is not None and "flags_path" not in kw:
            kw["flags_path"] = self._flags_path
        if mode is None:
            mode = get_circuit_breaker_mode()
        base = {"card": card, "card_class": card_class, "kind": "review"}
        reason = ("class-P: Claude review via local CLI (the maintainer 2026-10-24)"
                  if card_class in (CLASS_P, "P") else "fixed routing")
        fixed = {**base, "engine": FIXED_REVIEWER, "reason": reason}
        res = self._wrap(mode, fixed, lambda mutate: self._review_decision(base, mutate, **kw))

        # Wire killswitch.effective_route:
        # Review cannot route to local Qwen (never merge unreviewed). If kill switch diverts
        # a review engine to local (eff != eng), the review is blocked and the card waits.
        for k in ("engine", "applied_engine"):
            eng = res.get(k)
            if eng:
                # Review uses allow_review(): claude stays allowed for review under kill (#33).
                if not killswitch.allow_review(eng, **kw):
                    res[k] = None
                    res["wait"] = True
                    res["reason"] = f"kill switch engaged: {eng} review blocked; card waits"

        # Learning log: record routing decision (no-op when flag off).
        if self._should_log_to_learning():
            try:
                self._log_routing_decision(res, card, card_class)
            except Exception:
                pass  # learning log failure should not crash routing

        return res

    def _review_decision(self, base: Dict[str, Any], mutate: bool, **kill_kw) -> Dict[str, Any]:
        class_p = base.get("card_class") in (CLASS_P, "P")
        a = self._available("claude", mutate)
        if a["available"]:
            return {**base, "engine": "claude", "probe": a["probe"],
                    "reason": ("class-P: " if class_p else "") +
                              ("claude half-open probe" if a["probe"] else "claude breaker closed")}
        if class_p:
            return {**base, "engine": None, "wait": True,
                    "reason": "class-P: Claude unavailable; card waits (no Grok/local review for class-P)"}
        if get_flag("grok_interim_review") != "on":
            return {**base, "engine": None, "wait": True,
                    "reason": "claude unavailable and grok_interim_review flag off; card waits"}
        # Wire killswitch: if Grok review is killed, don't attempt it
        if killswitch.effective_route("grok", fallback=None, **kill_kw) != "grok":
            return {**base, "engine": None, "wait": True,
                    "reason": "claude unavailable and grok review blocked by kill switch; card waits"}
        g = self._available("grok", mutate)
        if g["available"]:
            return {**base, "engine": "grok", "grok_interim": True, "probe": g["probe"],
                    "reason": "claude unavailable, Grok interim review"}
        return {**base, "engine": None, "wait": True,
                "reason": "claude and grok reviewers unavailable; card waits, nothing merges unreviewed"}

    # ---- coding routing ------------------------------------------------
    def route_coding(self, card: str = "", card_class: str = "",
                     preferred: str = FIXED_CODER,
                     mode: Optional[str] = None, **kill_kw) -> Dict[str, Any]:
        kw = {**self._kill_kw, **kill_kw}
        # Inject flags_path so killswitch reads the correct flag file
        # (matching the same logic used in route()).
        if self._flags_path is not None and "flags_path" not in kw:
            kw["flags_path"] = self._flags_path
        if mode is None:
            mode = get_circuit_breaker_mode()
        base = {"card": card, "card_class": card_class, "kind": "coding"}
        allowed = self.allowed_engines(card_class)
        if card_class in (CLASS_P, "P") and not _is_local(preferred):
            preferred = allowed[0] if allowed else LOCAL_ENGINE
        if killswitch.is_killed(**kw):
            allowed = [e for e in allowed if killswitch.allow(e, **kw)]
        fixed = {**base, "engine": preferred, "reason": "fixed routing"}

        def decide(mutate: bool) -> Dict[str, Any]:
            if preferred in allowed and self._available(preferred, mutate)["available"]:
                return {**base, "engine": preferred, "reason": f"{preferred} available"}
            pref_killed = not killswitch.allow(preferred, **kw)
            for e in CODING_FALLBACK_ORDER:
                if e != preferred and e in allowed and self._available(e, mutate)["available"]:
                    reason = (f"kill switch engaged: {preferred} blocked, fallback {e}"
                              if pref_killed else f"{preferred} unavailable; fallback {e}")
                    return {**base, "engine": e, "reason": reason}
            return {**base, "engine": None, "wait": True,
                    "reason": ("kill switch engaged: no allowed engine available; card waits"
                               if killswitch.is_killed(**kw) else "no allowed engine available; card waits")}
        res = self._wrap(mode, fixed, decide)

        # Wire killswitch.effective_route:
        # If kill switch diverts coding to local, enforce LOCAL_ENGINE (qwen_local)
        for k in ("engine", "applied_engine"):
            eng = res.get(k)
            if eng:
                eff = killswitch.effective_route(eng, fallback=LOCAL_ENGINE, **kw)
                if eff != eng:
                    target = LOCAL_ENGINE if eff == "local" else eff
                    res[k] = target
                    res["reason"] = f"kill switch engaged: {eng} blocked, forced to {target}"

        # Learning log: record routing decision (no-op when flag off).
        if self._should_log_to_learning():
            try:
                self._log_routing_decision(res, card, card_class)
            except Exception:
                pass  # learning log failure should not crash routing

        return res

    def check_engine(self, engine: str) -> str:
        return self._breaker.get_state(engine)

    def get_all_states(self) -> Dict[str, str]:
        return {e: self._breaker.get_state(e) for e in self._allowed_engines}
