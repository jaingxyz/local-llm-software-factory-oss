"""Engine health store: JSON state file + append-only JSONL log."""
import json
import os
import time
import datetime
from typing import Optional, Dict, Any, List

from .locking import locked

_STATE_DIR = os.path.join(
    os.environ.get("FACTORY_DATA_ROOT")  # factory-64: data root override (docs/engine-scope.md)
    or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "state"
)
ENGINE_HEALTH_PATH = os.path.join(_STATE_DIR, "engine_health.json")
BREAKER_EVENTS_PATH = os.path.join(_STATE_DIR, "breaker-events.jsonl")


def _langfuse_event(event: Dict[str, Any]) -> None:
    """Best-effort: mirror a breaker transition to the LOCAL Langfuse as an event.

    Keys from LANGFUSE_* env vars or ~/.hermes/secrets/langfuse.env,
    host LANGFUSE_HOST or http://localhost:3000.
    Skipped silently when Langfuse is down/unconfigured, when
    FACTORY_BREAKER_NO_LANGFUSE is set, or under pytest. Never raises.
    """
    if os.environ.get("FACTORY_BREAKER_NO_LANGFUSE") or "PYTEST_CURRENT_TEST" in os.environ:
        return
    try:
        import base64, urllib.request, uuid
        pk = os.environ.get("LANGFUSE_PUBLIC_KEY")
        sk = os.environ.get("LANGFUSE_SECRET_KEY")
        host = os.environ.get("LANGFUSE_HOST", "http://localhost:3000")
        if not (pk and sk):
            env_file = os.path.expanduser("~/.hermes/secrets/langfuse.env")
            if os.path.exists(env_file):
                with open(env_file) as f:
                    for line in f:
                        if "=" in line and not line.strip().startswith("#"):
                            k, v = line.strip().split("=", 1)
                            k, v = k.strip(), v.strip()
                            if k == "LANGFUSE_PUBLIC_KEY" and not pk:
                                pk = v
                            elif k == "LANGFUSE_SECRET_KEY" and not sk:
                                sk = v
                            elif k == "LANGFUSE_HOST" and "LANGFUSE_HOST" not in os.environ:
                                host = v
                            elif k == "LANGFUSE_INIT_PROJECT_PUBLIC_KEY" and not pk:
                                pk = v
                            elif k == "LANGFUSE_INIT_PROJECT_SECRET_KEY" and not sk:
                                sk = v
        if not (pk and sk):
            return
        now = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        body = {"batch": [{
            "id": str(uuid.uuid4()), "type": "event-create", "timestamp": now,
            "body": {"id": str(uuid.uuid4()), "traceId": str(uuid.uuid4()),
                     "name": f"breaker:{event.get('engine')}:{event.get('from_state')}->{event.get('to_state')}",
                     "startTime": now, "metadata": event},
        }]}
        req = urllib.request.Request(
            host.rstrip("/") + "/api/public/ingestion", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": "Basic " + base64.b64encode(f"{pk}:{sk}".encode()).decode()})
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL comes from local config or env, not request input
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:
        return


class BreakerEvent:
    """Represents one circuit-breaker state transition."""
    def __init__(self, engine: str, event_type: str,
                 from_state: str, to_state: str,
                 reason: str = "", card: str = "",
                 ts: Optional[str] = None, **extra: Any):
        self.engine = engine
        self.event_type = event_type
        self.from_state = from_state
        self.to_state = to_state
        self.reason = reason
        self.card = card
        self.ts = ts or datetime.datetime.now(datetime.timezone.utc).isoformat()
        self.extra = extra

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "engine": self.engine,
            "event_type": self.event_type,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "reason": self.reason,
            "card": self.card,
            "ts": self.ts,
        }
        d.update(self.extra)
        return d


class EngineHealthStore:
    """Read/write engine health JSON + append-only event log."""

    def __init__(self, state_dir: Optional[str] = None):
        self._state_dir = state_dir or _STATE_DIR
        os.makedirs(self._state_dir, exist_ok=True)
        self._health_path = os.path.join(self._state_dir, "engine_health.json")
        self._events_path = os.path.join(self._state_dir, "breaker-events.jsonl")
        # Ensure files exist
        if not os.path.exists(self._health_path):
            self._write_health({})
        if not os.path.exists(self._events_path):
            open(self._events_path, "w").close()

    @property
    def state_dir(self) -> str:
        return self._state_dir

    def lock(self):
        """Exclusive cross-process lock on engine_health.json (re-entrant in-process)."""
        return locked(self._health_path)

    def _write_health(self, data: Dict[str, Any]) -> None:
        """Write the full engine_health.json (atomic temp + rename, under lock)."""
        with self.lock():
            tmp = self._health_path + ".tmp.%d" % os.getpid()
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, self._health_path)

    def read_health(self) -> Dict[str, Any]:
        """Return the current engine_health state."""
        try:
            with open(self._health_path) as f:
                return json.load(f)
        except (json.JSONDecodeError, FileNotFoundError):
            return {}

    def update_engine(self, engine: str, state: str,
                      opened_at: Optional[str] = None,
                      reason: Optional[str] = None,
                      consecutive_failures: Optional[int] = None,
                      next_probe_at: Optional[str] = None,
                      known_reset_at: Optional[str] = None,
                      backoff_minutes: Optional[int] = None,
                      reject_rate_window: Optional[float] = None,
                      clear: Optional[List[str]] = None,
                      **extra: Any) -> Dict[str, Any]:
        """Update (or create) the health record for an engine.

        Only fields passed explicitly (not None) are written, so callers can
        reset counters to 0. Extra keyword fields (e.g. failure_cards) are
        stored as-is. Returns the new record.
        """
        with self.lock():
            return self._update_engine_locked(engine, state, opened_at, reason,
                                              consecutive_failures, next_probe_at,
                                              known_reset_at, backoff_minutes,
                                              reject_rate_window, clear or [], extra)

    def _update_engine_locked(self, engine, state, opened_at, reason,
                              consecutive_failures, next_probe_at, known_reset_at,
                              backoff_minutes, reject_rate_window, clear, extra):
        health = self.read_health()
        record: Dict[str, Any] = health.get(engine) or {}
        for k in clear:          # explicit clears so stale fields don't survive transitions
            record.pop(k, None)
        record["state"] = state
        if state == "open":
            record["opened_at"] = opened_at or datetime.datetime.now(datetime.timezone.utc).isoformat()
        fields = {"reason": reason, "consecutive_failures": consecutive_failures,
                  "next_probe_at": next_probe_at, "known_reset_at": known_reset_at,
                  "backoff_minutes": backoff_minutes, "reject_rate_window": reject_rate_window}
        fields.update(extra)
        for k, v in fields.items():
            if v is not None:
                record[k] = v
        record["last_updated"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        health[engine] = record
        self._write_health(health)
        return record

    def get_engine_state(self, engine: str) -> Optional[str]:
        """Return just the state string for an engine, or None."""
        health = self.read_health()
        rec = health.get(engine, {})
        return rec.get("state")

    def is_circuit_open(self, engine: str) -> bool:
        """Check if breaker is open for an engine."""
        return self.get_engine_state(engine) == "open"

    def is_half_open(self, engine: str) -> bool:
        """Check if breaker is half_open for an engine."""
        return self.get_engine_state(engine) == "half_open"

    def log_event(self, event: BreakerEvent) -> None:
        """Append a state-transition event to the JSONL log."""
        with locked(self._events_path), open(self._events_path, "a") as f:
            f.write(json.dumps(event.to_dict()) + "\n")

    def read_events(self) -> List[Dict[str, Any]]:
        """Read all events from the JSONL log."""
        events = []
        try:
            with open(self._events_path) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            events.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        except FileNotFoundError:
            pass
        return events

    def get_record(self, engine: str) -> Optional[Dict[str, Any]]:
        """Get the full health record for an engine."""
        health = self.read_health()
        return health.get(engine)

    def record_transition(self, engine: str, from_state: str, to_state: str,
                          reason: str = "", card: str = "",
                          opened_at: Optional[str] = None,
                          clear: Optional[List[str]] = None,
                          **extra: Any) -> BreakerEvent:
        """Helper: create and log a state transition."""
        event = BreakerEvent(
            engine=engine,
            event_type="transition",
            from_state=from_state,
            to_state=to_state,
            reason=reason,
            card=card,
            ts=opened_at,
            **extra
        )
        self.log_event(event)
        self.update_engine(
            engine=engine,
            state=to_state,
            opened_at=opened_at,
            reason=reason or None,
            clear=clear,
            **{k: v for k, v in extra.items()
               if k in ("consecutive_failures", "next_probe_at",
                        "known_reset_at", "backoff_minutes",
                        "reject_rate_window", "failure_cards",
                        "probe_started_at", "probe_deadline",
                        "healthy", "unhealthy_at", "failure_class",
                        "cooldown_minutes", "cooldown_until")}
        )
        _langfuse_event(event.to_dict())
        return event

    def clear_engine(self, engine: str) -> None:
        """Remove an engine's health record (for testing/cleanup)."""
        with self.lock():
            health = self.read_health()
            health.pop(engine, None)
            self._write_health(health)

    def clear_all(self) -> None:
        """Reset all health records (for testing)."""
        self._write_health({})
        # Clear events log
        with open(self._events_path, "w") as f:
            pass
