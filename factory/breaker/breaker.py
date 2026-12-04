"""Circuit breaker logic: closed / open / half_open transitions (plan v3 §5.9).

Rules:
- A quota/rate-limit error opens the engine's breaker immediately (1 attempt).
- A local model out-of-memory crash ("oom", factory-43b; LOCAL_ENGINES only) also opens it at once,
  with a cooldown of OOM_COOLDOWN_MINUTES (env FACTORY_OOM_COOLDOWN_MIN, or the
  cooldown_minutes argument) before the half-open probe.
- Every open writes the engine as unhealthy in engine_health.json (healthy=false,
  unhealthy_at, failure_class, cooldown_minutes, cooldown_until); closing marks it
  healthy again and drops those fields.
- Infra failures (non-quota errors from the engine itself) open it after
  N=3 consecutive failures on *different* cards.
- Card-level failures ("engine bad at this card": test fail, reviewer reject,
  stall) never trip the breaker; the caller reroutes only that card.
- Open: retry at the known reset time if one was parsed, else half-open probe
  after a 30 min backoff that doubles on each failed probe, capped at the
  engine's max window.
- Open -> half_open happens in the real routing path: refresh()/try_acquire_probe()
  move an engine to half_open once next_probe_at has passed (one caller wins the
  probe, under a file lock). A probe that never settles within
  PROBE_TIMEOUT_MINUTES counts as a failed probe (reopen, doubled backoff).
- Half-open: exactly one probe; success closes, any failure reopens.
- Only infra-level errors (engine stderr / exit status / HTTP status) are
  classified for quota patterns. Card-level failures are never classified and
  never trip; during a probe they settle it as success (the engine answered).
- Exactly one pause notification per outage (closed -> open) and one resume
  (-> closed). A failed probe (half_open -> open) does not send a new pause.
"""
import datetime
import os
from typing import Optional, Dict, Any

from .store import EngineHealthStore
from .matchers import classify_error, parse_reset_time, minutes_until, parse_iso

DEFAULT_BACKOFF_MINUTES = 30
DEFAULT_OOM_COOLDOWN_MINUTES = 30
HEALTH_FIELDS = ["healthy", "unhealthy_at", "failure_class", "cooldown_minutes", "cooldown_until"]
PROBE_TIMEOUT_MINUTES = int(os.environ.get("FACTORY_BREAKER_PROBE_TIMEOUT_MIN", "30"))
MAX_CONSECUTIVE_FAILURES = 3  # infra failures on distinct cards
# Max open window per engine (minutes) — backoff doubling is capped here.
ENGINE_MAX_WINDOW_MINUTES = {
    "claude": 300,        # Claude Code 5-hour usage window
    "antigravity": 300,
    "grok": 240,
    "qwen_local": 60,     # local server: probe at least hourly
}
FALLBACK_MAX_WINDOW_MINUTES = 240

# Engines that run on local memory: only these can fail with "oom". A remote engine (claude,
# agy, grok) whose text mentions an OOM is quoting one, so it counts as a plain infra failure.
LOCAL_ENGINES = ("qwen_local", "hermes", "strands", "local")

FAILURE_INFRA = "infra"
FAILURE_CARD = "card"


class BreakerState:
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def max_window(engine: str) -> int:
    return ENGINE_MAX_WINDOW_MINUTES.get(engine, FALLBACK_MAX_WINDOW_MINUTES)


def oom_cooldown_minutes(override: Optional[int] = None) -> int:
    """OOM cooldown: explicit override, else FACTORY_OOM_COOLDOWN_MIN, else 30 (min 1)."""
    if override is not None:
        return max(1, int(override))
    try:
        return max(1, int(os.environ.get("FACTORY_OOM_COOLDOWN_MIN", DEFAULT_OOM_COOLDOWN_MINUTES)))
    except ValueError:
        return DEFAULT_OOM_COOLDOWN_MINUTES


def is_healthy(record: Optional[Dict[str, Any]], now: Optional[datetime.datetime] = None) -> bool:
    """True unless the record says unhealthy and its cooldown_until is still in the future."""
    if not record or record.get("healthy", True):
        return True
    until = parse_iso(record.get("cooldown_until", ""))
    return until is not None and (now or _now()) >= until


class CircuitBreaker:
    """Per-engine circuit breaker backed by EngineHealthStore.

    Notifications go to a local outbox file only (state/notify-outbox.jsonl
    next to the store's state dir unless an outbox is passed). Nothing is sent.
    """

    def __init__(self, store: Optional[EngineHealthStore] = None, outbox=None,
                 shadow: bool = False):
        self._store = store or EngineHealthStore()
        self._shadow = shadow
        if outbox is None:
            from .notifications import NotificationOutbox
            outbox = NotificationOutbox(
                outbox_path=os.path.join(self._store.state_dir, "notify-outbox.jsonl"))
        self._outbox = outbox

    def _notify(self, kind: str, engine: str, card: str, reason: str) -> None:
        # Shadow mode: still logged, but marked status=shadow so nothing treats it as a real outage.
        status = "shadow" if self._shadow else "pending"
        if kind == "pause":
            self._outbox.enqueue_pause(engine, card, reason, status=status)
        else:
            self._outbox.enqueue_resume(engine, card, reason, status=status)

    def get_store(self) -> EngineHealthStore:
        return self._store

    # ---- reads ---------------------------------------------------------
    def get_state(self, engine: str) -> str:
        rec = self._store.get_record(engine)
        if not rec:
            return BreakerState.CLOSED
        return rec.get("state", BreakerState.CLOSED)

    def check_engine(self, engine: str) -> str:
        """Return the breaker state string for an engine."""
        return self.get_state(engine)

    def get_record(self, engine: str) -> Optional[Dict[str, Any]]:
        return self._store.get_record(engine)

    def should_skip(self, engine: str) -> bool:
        """True if work must not be sent to this engine (open, or half_open with probe in flight)."""
        return self.get_state(engine) != BreakerState.CLOSED

    def can_probe(self, engine: str) -> bool:
        """True if closed, or open and next_probe_at has passed."""
        rec = self._store.get_record(engine)
        if not rec or rec.get("state") != BreakerState.OPEN:
            return rec is None or rec.get("state") == BreakerState.CLOSED
        nxt = parse_iso(rec.get("next_probe_at", ""))
        return nxt is None or _now() >= nxt

    def next_probe_time(self, engine: str) -> Optional[str]:
        rec = self._store.get_record(engine)
        if rec and rec.get("state") == BreakerState.OPEN:
            return rec.get("next_probe_at")
        return None

    # ---- transitions ---------------------------------------------------
    def open_breaker(self, engine: str, reason: str = "quota", card: str = "",
                     consecutive_failures: int = 0,
                     known_reset_at: Optional[str] = None,
                     backoff_minutes: int = DEFAULT_BACKOFF_MINUTES,
                     **extra) -> Dict[str, Any]:
        old_state = self.get_state(engine)
        now = _now()
        backoff = int(backoff_minutes)
        if known_reset_at:
            next_probe = parse_iso(known_reset_at) or now + datetime.timedelta(minutes=backoff)
        else:
            next_probe = now + datetime.timedelta(minutes=backoff)
        event = self._store.record_transition(
            engine=engine, from_state=old_state, to_state=BreakerState.OPEN,
            reason=reason, card=card, opened_at=now.isoformat(),
            consecutive_failures=consecutive_failures,
            next_probe_at=next_probe.isoformat(),
            known_reset_at=known_reset_at,
            backoff_minutes=backoff,
            failure_cards=[],
            clear=["known_reset_at", "probe_started_at", "probe_deadline"],
            healthy=False, unhealthy_at=now.isoformat(), failure_class=reason,
            cooldown_minutes=backoff, cooldown_until=next_probe.isoformat(),
            **extra)
        if old_state == BreakerState.CLOSED:
            self._notify("pause", engine, card, reason)
        rec = event.to_dict()
        rec["old_state"] = old_state
        return rec

    def refresh(self, engine: str) -> str:
        """Apply time-based transitions and return the resulting state.

        - half_open past its probe_deadline -> failed probe (reopen, doubled backoff).
        Does NOT grant a probe; use try_acquire_probe() for that.
        """
        with self._store.lock():
            rec = self._store.get_record(engine) or {}
            if rec.get("state") == BreakerState.HALF_OPEN:
                dl = parse_iso(rec.get("probe_deadline", ""))
                if dl is None or _now() >= dl:
                    self._fail_probe(engine, rec, error_type=None, reason="probe_timeout")
            return self.get_state(engine)

    def try_acquire_probe(self, engine: str) -> bool:
        """Atomically: if open and next_probe_at has passed, move to half_open and
        return True (the caller must send exactly one probe request and record its
        result). Returns False otherwise. Safe across processes (file lock)."""
        with self._store.lock():
            state = self.refresh(engine)
            if state != BreakerState.OPEN:
                return False
            if not self.can_probe(engine):
                return False
            self.probe_half_open(engine)
            return True

    def is_available(self, engine: str) -> Dict[str, Any]:
        """Routing-path check: closed -> available; open past its window -> this
        caller gets the half-open probe; otherwise unavailable."""
        state = self.refresh(engine)
        if state == BreakerState.CLOSED:
            return {"available": True, "probe": False}
        if state == BreakerState.OPEN and self.try_acquire_probe(engine):
            return {"available": True, "probe": True}
        return {"available": False, "probe": False}

    def _fail_probe(self, engine: str, rec: Dict[str, Any], error_type: Optional[str],
                    reason: str, card: str = "", known: Optional[str] = None,
                    min_backoff: int = 0) -> Dict[str, Any]:
        prev = int(rec.get("backoff_minutes", DEFAULT_BACKOFF_MINUTES))
        backoff = max(min(prev * 2, max_window(engine)), min_backoff)
        if known:
            backoff = minutes_until(known) or backoff
        return self.open_breaker(
            engine=engine, reason=reason, card=card,
            consecutive_failures=int(rec.get("consecutive_failures", 0)) + 1,
            known_reset_at=known, backoff_minutes=backoff)

    def probe_half_open(self, engine: str) -> Dict[str, Any]:
        """open -> half_open: allow exactly one probe request."""
        old_state = self.get_state(engine)
        if old_state != BreakerState.OPEN:
            raise ValueError(f"Cannot probe half_open: engine={engine} is {old_state}")
        event = self._store.record_transition(
            engine=engine, from_state=BreakerState.OPEN,
            to_state=BreakerState.HALF_OPEN, reason="probe",
            probe_started_at=_now().isoformat(),
            probe_deadline=(_now() + datetime.timedelta(minutes=PROBE_TIMEOUT_MINUTES)).isoformat())
        rec = event.to_dict()
        rec["old_state"] = old_state
        return rec

    def close_breaker(self, engine: str, card: str = "", reason: str = "probe success",
                      **extra) -> Dict[str, Any]:
        old_state = self.get_state(engine)
        if old_state == BreakerState.CLOSED:
            return {"engine": engine, "from_state": "closed", "to_state": "closed",
                    "note": "already closed"}
        event = self._store.record_transition(
            engine=engine, from_state=old_state, to_state=BreakerState.CLOSED,
            reason=reason, card=card, consecutive_failures=0,
            backoff_minutes=DEFAULT_BACKOFF_MINUTES, failure_cards=[],
            clear=["known_reset_at", "opened_at", "next_probe_at",
                   "probe_started_at", "probe_deadline"] + HEALTH_FIELDS,
            healthy=True, **extra)
        self._notify("resume", engine, card, reason)
        rec = event.to_dict()
        rec["old_state"] = old_state
        return rec

    # ---- recording results --------------------------------------------
    def record_failure(self, engine: str, card: str = "", error_text: str = "",
                       http_status: int = 0, kind: str = FAILURE_INFRA,
                       headers: Optional[Dict[str, str]] = None,
                       cooldown_minutes: Optional[int] = None) -> Dict[str, Any]:
        """Record a failed call. Returns a dict with to_state when a transition happened.

        error_text must be INFRA-level text only (engine stderr / exit message /
        HTTP error body) -- never card output, test logs or review content.
        kind=card failures are not classified at all and never trip.
        cooldown_minutes applies to "oom" only (default oom_cooldown_minutes()).
        """
        with self._store.lock():
            state = self.refresh(engine)
            rec = self._store.get_record(engine) or {}

            if kind == FAILURE_CARD:
                if state == BreakerState.HALF_OPEN:
                    # The engine answered (it was just bad at the card): probe succeeded.
                    self.close_breaker(engine=engine, card=card,
                                       reason="probe answered (card-level failure)")
                return {"engine": engine, "state": state, "to_state": self.get_state(engine),
                        "card": card, "action": "reroute_card",
                        "note": "card-level failure; breaker not tripped"}

            error_type = classify_error(error_text, http_status)
            if error_type == "oom" and engine not in LOCAL_ENGINES:
                error_type = None

            if state == BreakerState.OPEN:
                return {"engine": engine, "state": state, "to_state": state,
                        "note": "breaker already open"}

            if state == BreakerState.HALF_OPEN:
                known = parse_reset_time(error_text, headers) if error_type == "quota" else None
                return self._fail_probe(
                    engine, rec, error_type, reason=error_type or "failures", card=card, known=known,
                    min_backoff=oom_cooldown_minutes(cooldown_minutes) if error_type == "oom" else 0)

            # closed
            if error_type == "oom":
                return self.open_breaker(
                    engine=engine, reason="oom", card=card,
                    consecutive_failures=int(rec.get("consecutive_failures", 0)) + 1,
                    backoff_minutes=oom_cooldown_minutes(cooldown_minutes))
            if error_type == "quota":
                known = parse_reset_time(error_text, headers)
                backoff = DEFAULT_BACKOFF_MINUTES
                if known:
                    backoff = minutes_until(known) or DEFAULT_BACKOFF_MINUTES
                return self.open_breaker(
                    engine=engine, reason="quota", card=card,
                    consecutive_failures=int(rec.get("consecutive_failures", 0)) + 1,
                    known_reset_at=known, backoff_minutes=backoff)

            # Infra failure: count distinct cards; N=3 distinct cards trips.
            cards = list(rec.get("failure_cards", []))
            if card not in cards:
                cards.append(card)
            consecutive = len(cards)
            if consecutive >= MAX_CONSECUTIVE_FAILURES:
                return self.open_breaker(
                    engine=engine, reason="failures", card=card,
                    consecutive_failures=consecutive,
                    backoff_minutes=DEFAULT_BACKOFF_MINUTES)
            self._store.update_engine(engine=engine, state=BreakerState.CLOSED,
                                      consecutive_failures=consecutive,
                                      failure_cards=cards, reason="failures")
            return {"engine": engine, "state": BreakerState.CLOSED,
                    "to_state": BreakerState.CLOSED,
                    "consecutive_failures": consecutive,
                    "note": "tracking, not yet tripped"}

    def record_success(self, engine: str, card: str = "") -> Dict[str, Any]:
        """Success: closes a half_open breaker; resets the failure streak when closed.
        A success reported while open (e.g. a stale in-flight call) does not close it."""
        with self._store.lock():
            state = self.refresh(engine)
            if state == BreakerState.HALF_OPEN:
                return self.close_breaker(engine=engine, card=card, reason="probe success")
            if state == BreakerState.CLOSED and self._store.get_record(engine):
                self._store.update_engine(engine=engine, state=state,
                                          consecutive_failures=0, failure_cards=[])
            return {"engine": engine, "state": state, "to_state": state,
                    "note": "success recorded"}
