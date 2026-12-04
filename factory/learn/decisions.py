"""Append-only decision + outcome learning log for L0.

Plan v3 §12, L0.  Produces two row kinds into a single
state/learn/decisions.jsonl:

  - routing_decision — every routing decision (card, data_class,
    engine chosen, alternatives, confidence, breaker_states,
    flags_snapshot).
  - outcome        — the later outcome row (tests_rc, claude_verdict
    with provisional=True when Grok-only, rounds, wall_time, tokens,
    cost).

When learning_log flag is off (default): all entry points are no-ops.
Class-P rows store IDs only — no prompt, code, or message content.
"""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from factory.breaker.locking import locked
from factory.flags import get_flag, REPO_ROOT

FLAG_NAME = "learning_log"
OFF = "off"
_DEFAULT_STATE_DIR = os.path.join(REPO_ROOT, "state", "learn")
_OUTCOMES_FILE = "outcomes.json"


# ── data classes ──────────────────────────────────────────────────────

@dataclass
class RoutingDecision:
    """One row in decisions.jsonl — row_type='routing_decision'."""
    row_type: str = "routing_decision"
    id: str = ""
    ts: str = ""
    card: str = ""
    data_class: str = ""
    engine: str = ""
    alternatives: List[str] | None = None
    confidence: float = 0.0
    breaker_states: Dict[str, str] | None = None
    flags_snapshot: Dict[str, str] | None = None

    def __post_init__(self) -> None:
        if self.alternatives is None:
            self.alternatives = []
        if self.breaker_states is None:
            self.breaker_states = {}
        if self.flags_snapshot is None:
            self.flags_snapshot = {}
        if not self.id:
            self.id = uuid.uuid4().hex
        if not self.ts:
            self.ts = _now_iso()

    def to_row(self) -> Dict[str, Any]:
        """Return a flat dict; for class-P strip to IDs only."""
        d = asdict(self)
        if self.data_class in ("class-P", "P"):
            return {k: v for k, v in d.items()
                    if k in ("row_type", "id", "ts", "card", "data_class")}
        return d


@dataclass
class OutcomeRecord:
    """One row in decisions.jsonl — row_type='outcome'."""
    row_type: str = "outcome"
    id: str = ""
    decision_id: str = ""
    ts: str = ""
    card: str = ""
    data_class: str = ""
    tests_rc: int = 0
    claude_verdict: str = "NONE"
    provisional: bool = False
    rounds: int = 0
    wall_time_s: float = 0.0
    tokens: int = 0
    cost_usd: float = 0.0

    def __post_init__(self) -> None:
        if not self.id:
            self.id = uuid.uuid4().hex
        if not self.ts:
            self.ts = _now_iso()

    def to_row(self) -> Dict[str, Any]:
        """Return a flat dict.

        For class-P, outcome rows are kept intact because all fields
        are numeric or enum (no prompt, code, or message content).
        The routing_decision class-P redaction (above) strips non-ID fields.
        """
        return asdict(self)


# ── join helper ───────────────────────────────────────────────────────

def join_to_labeled(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Join routing_decision + outcome rows → labeled (final) rows.

    Only outcomes where claude_verdict != 'NONE' AND provisional == False
    (i.e. labelled by Claude, not Grok-provisional) appear in the set.
    """
    decisions: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        if r.get("row_type") == "routing_decision":
            decisions[r["id"]] = r

    labeled: List[Dict[str, Any]] = []
    for r in rows:
        if r.get("row_type") != "outcome":
            continue
        dec = decisions.get(r["decision_id"])
        if not dec:
            continue
        # Only Claude labels count; Grok provisional excluded.
        if r.get("claude_verdict") != "NONE" and not r.get("provisional", False):
            labeled.append({
                "card": r.get("card", dec.get("card", "")),
                "data_class": r.get("data_class", dec.get("data_class", "")),
                "engine": dec.get("engine", ""),
                "confidence": dec.get("confidence", 0.0),
                "tests_rc": r.get("tests_rc", 0),
                "claude_verdict": r.get("claude_verdict", "NONE"),
                "rounds": r.get("rounds", 0),
                "wall_time_s": r.get("wall_time_s", 0.0),
                "tokens": r.get("tokens", 0),
                "cost_usd": r.get("cost_usd", 0.0),
            })
    return labeled


# ── DecisionStore (append-only JSONL, no-op when flag off) ─────────────

def _decisions_path(state_dir: Optional[str]) -> str:
    d = state_dir or _DEFAULT_STATE_DIR
    return os.path.join(d, "decisions.jsonl")


def _outcomes_path(state_dir: Optional[str]) -> str:
    d = state_dir or _DEFAULT_STATE_DIR
    return os.path.join(d, _OUTCOMES_FILE)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_on_learning_log(flags_path: Optional[str] = None) -> bool:
    """Check whether learning_log is 'on' (public name)."""
    return get_flag(FLAG_NAME, OFF, flags_path, (OFF, "on")) == "on"


def _read_outcomes(path: str) -> List[Dict[str, Any]]:
    """Read outcomes (single dict or list-of-dicts)."""
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
        return [data] if data else []
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _find_outcome_entry_for_card(outcomes_path: str, card: str) -> Dict[str, Any]:
    """Find the outcome entry for a card from the outcomes file."""
    outcomes = _read_outcomes(outcomes_path)
    for entry in reversed(outcomes):
        if entry.get("card") == card:
            return entry
    return {}


def _find_decision_id_for_card(outcomes_path: str, card: str) -> str:
    """Find the decision_id for a card from the outcomes file.

    Returns card itself when no prior decision found (single-card runs).
    """
    entry = _find_outcome_entry_for_card(outcomes_path, card)
    return entry.get("decision_id", card)


class DecisionStore:
    """Append-only JSONL store for decision learning data.

    When learning_log is off (default): all methods are no-ops.
    When on: appends JSON lines to state/learn/decisions.jsonl and
    uses state/learn/outcomes.json to bridge preflight→postflight.
    """

    def __init__(self, flags_path: Optional[str] = None,
                 state_dir: Optional[str] = None) -> None:
        self._flags_path = flags_path
        self._state_dir = state_dir
        # Don't create directories here; create them lazily in _append.
        self._decisions_path_str = _decisions_path(state_dir)
        self._outcomes_path_str = _outcomes_path(state_dir)

    # ── public API ──────────────────────────────────────────────────

    def record_routing_decision(
        self,
        card: str,
        data_class: str,
        engine: str,
        alternatives: List[str],
        confidence: float,
        breaker_states: Optional[Dict[str, str]] = None,
        flags_snapshot: Optional[Dict[str, str]] = None,
    ) -> Optional[RoutingDecision]:
        """Append a routing_decision row (no-op when flag off)."""
        if not is_on_learning_log(self._flags_path):
            return None
        # Avoid duplicate decision rows if an active decision is pending (#103).
        entry = _find_outcome_entry_for_card(self._outcomes_path_str, card)
        if entry and entry.get("decision_id") and not entry.get("has_outcome", False):
            return RoutingDecision(
                id=entry["decision_id"],
                card=card,
                data_class=data_class or entry.get("data_class", ""),
                engine=engine,
                alternatives=list(alternatives),
                confidence=confidence,
                breaker_states=dict(breaker_states) if breaker_states else {},
                flags_snapshot=dict(flags_snapshot) if flags_snapshot else {},
            )
        dec = RoutingDecision(
            card=card,
            data_class=data_class,
            engine=engine,
            alternatives=list(alternatives),
            confidence=confidence,
            breaker_states=dict(breaker_states) if breaker_states else {},
            flags_snapshot=dict(flags_snapshot) if flags_snapshot else {},
        )
        self._append(dec.to_row())
        # Persist the decision_id and data_class for outcome linking.
        self._save_outcome_entry({
            "card": card,
            "decision_id": dec.id,
            "data_class": data_class,
            "has_outcome": False,
        })
        return dec

    def record_outcome(
        self,
        decision_id: str,
        card: str,
        data_class: str,
        tests_rc: int,
        claude_verdict: str,
        provisional: bool = False,
        rounds: int = 0,
        wall_time_s: float = 0.0,
        tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> Optional[OutcomeRecord]:
        """Append an outcome row (no-op when flag off).

        Looks up the decision_id from the outcomes file by card when
        the caller passes decision_id == card (common for single-card runs).
        Also recovers data_class from the prior routing decision if blank.
        """
        if not is_on_learning_log(self._flags_path):
            return None
        effective_id = decision_id
        effective_data_class = data_class
        entry = _find_outcome_entry_for_card(self._outcomes_path_str, card)
        if effective_id == card:
            effective_id = entry.get("decision_id", card)
        if not effective_data_class:
            effective_data_class = entry.get("data_class", "")
        rec = OutcomeRecord(
            decision_id=effective_id,
            card=card,
            data_class=effective_data_class,
            tests_rc=tests_rc,
            claude_verdict=claude_verdict,
            provisional=provisional,
            rounds=rounds,
            wall_time_s=wall_time_s,
            tokens=tokens,
            cost_usd=cost_usd,
        )
        self._append(rec.to_row())
        self._save_outcome_entry({
            "card": card,
            "decision_id": effective_id,
            "data_class": effective_data_class,
            "has_outcome": True,
        })
        return rec

    # ── internal helpers ────────────────────────────────────────────

    def _append(self, row: Dict[str, Any]) -> None:
        """Append one JSON line (fire-and-forget: never raises)."""
        try:
            from datetime import datetime, timezone
            row = dict(row)
            if "ts" not in row:
                row["ts"] = datetime.now(timezone.utc).isoformat()
            os.makedirs(os.path.dirname(self._decisions_path_str), exist_ok=True)
            with open(self._decisions_path_str, "a") as f:
                f.write(json.dumps(row) + "\n")
        except Exception:
            pass

    def _save_outcome_entry(self, entry: Dict[str, Any]) -> None:
        """Append/update the outcomes.json for decision_id lookups under lock (#106)."""
        try:
            os.makedirs(os.path.dirname(self._outcomes_path_str), exist_ok=True)
            with locked(self._outcomes_path_str):
                entries = _read_outcomes(self._outcomes_path_str)
                found = False
                for e in entries:
                    if e.get("card") == entry.get("card"):
                        if entry.get("decision_id"):
                            e["decision_id"] = entry["decision_id"]
                        e["card"] = entry.get("card", "")
                        if entry.get("data_class"):
                            e["data_class"] = entry["data_class"]
                        if "has_outcome" in entry:
                            e["has_outcome"] = entry["has_outcome"]
                        found = True
                        break
                if not found:
                    entries.append(entry)
                tmp = self._outcomes_path_str + ".tmp.%d" % os.getpid()
                with open(tmp, "w") as f:
                    json.dump(entries, f)
                os.replace(tmp, self._outcomes_path_str)
        except Exception:
            pass

    def read_all(self) -> List[Dict[str, Any]]:
        """Read all rows from decisions.jsonl (for tests / joins)."""
        rows: List[Dict[str, Any]] = []
        try:
            with open(self._decisions_path_str) as f:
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

    def clear(self) -> None:
        """Delete decisions file and outcomes file (for testing)."""
        try:
            os.unlink(self._decisions_path_str)
        except FileNotFoundError:
            pass
        try:
            os.unlink(self._outcomes_path_str)
        except FileNotFoundError:
            pass
        try:
            os.unlink(self._outcomes_path_str + ".lock")
        except FileNotFoundError:
            pass


# ── helpers for hooks.py (called from factory/runner/hooks.py) ───────

def record_routing_decision(
    card: str,
    engine: str,
    data_class: str = "",
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    alternatives: Optional[List[str]] = None,
    confidence: float = 0.0,
    breaker_states: Optional[Dict[str, str]] = None,
    flags_snapshot: Optional[Dict[str, str]] = None,
) -> Optional[RoutingDecision]:
    """Record a routing_decision in the learning log (no-op when flag off).

    Expects state_dir='state/learn' (matches DecisionStore default path).
    The decision_id for the card is stored in state/learn/outcomes.json.
    """
    if not is_on_learning_log(flags_path):
        return None
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    return store.record_routing_decision(
        card=card,
        data_class=data_class,
        engine=engine,
        alternatives=list(alternatives) if alternatives else [],
        confidence=confidence,
        breaker_states=dict(breaker_states) if breaker_states else {},
        flags_snapshot=dict(flags_snapshot) if flags_snapshot else {},
    )


def record_outcome(
    card: str,
    engine: str,
    verdict: str,
    tests_rc: int,
    rounds: int = 0,
    wall_time_s: float = 0.0,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    data_class: str = "",
    provisional: bool = False,
    tokens: int = 0,
    cost_usd: float = 0.0,
) -> None:
    """Record an outcome in the learning log (no-op when flag off).

    Reads the card's decision_id from state/learn/outcomes.json so that
    outcome rows are linked back to the correct routing_decision.
    """
    if not is_on_learning_log(flags_path):
        return
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    store.record_outcome(
        decision_id=card,
        card=card,
        data_class=data_class,
        tests_rc=tests_rc,
        claude_verdict=verdict,
        provisional=provisional,
        rounds=rounds,
        wall_time_s=wall_time_s,
        tokens=tokens,
        cost_usd=cost_usd,
    )
    # Default local-factory skill: record the card for a canary/watch window
    # when that skill is installed. No-op otherwise. Never raises.
    try:
        from factory.learn.local_factory_skill import after_card_finished
        after_card_finished(card, flags_path=flags_path)
    except Exception:
        pass
