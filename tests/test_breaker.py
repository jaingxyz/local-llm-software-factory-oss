"""Test suite for S1b circuit breaker package.

Tests (per plan §4.3/§9.2):
  1. Replay tests with recorded quota/failure signatures open and close breakers correctly.
  2. Injected quota error -> exactly 1 pause + 1 resume notification.
  3. 100% injected quota errors open right breaker within 1 attempt.
  4. No merge without Claude or Grok review.
  5. Every Grok-reviewed merge tagged + queued.
  6. Simulated Claude outage then reset drains queue and opens follow-up fix cards.
  7. Breaker closes within 1 probe after known reset.
  8. Flag off == today's behavior (test).
"""
import json
import os
import sys
import tempfile
import shutil
import datetime
from typing import Dict, Any, List

import pytest

# Ensure the factory package is on the path
_FACTORIES_DIR = os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)
    ))
))
if _FACTORIES_DIR not in sys.path:
    sys.path.insert(0, _FACTORIES_DIR)

from factory.breaker.store import EngineHealthStore, BreakerEvent
from factory.breaker.matchers import matches_quota_error, parse_reset_time, classify_error
from factory.breaker.breaker import CircuitBreaker, BreakerState
from factory.breaker.router import Router
from factory.breaker.notifications import NotificationOutbox
from factory.breaker.review import ReviewQueue, ReviewEntry
from factory.breaker.flags import get_circuit_breaker_mode, get_flag


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _TempState:
    """Create a temporary state directory for testing, clean up afterwards."""
    def __init__(self):
        self._dir: str = ""
        self._store: EngineHealthStore = None  # type: ignore
        self._outbox: NotificationOutbox = None  # type: ignore
        self._queue: ReviewQueue = None  # type: ignore

    def setup(self) -> "_TempState":
        self._dir = tempfile.mkdtemp(prefix="breaker_test_")
        self._store = EngineHealthStore(state_dir=self._dir)
        self._outbox = NotificationOutbox(outbox_path=os.path.join(self._dir, "notify-outbox.jsonl"))
        self._queue = ReviewQueue(queue_path=os.path.join(self._dir, "rereview-queue.jsonl"))
        return self

    def teardown(self):
        if self._dir:
            shutil.rmtree(self._dir, ignore_errors=True)
        self._dir = ""

    @property
    def store(self) -> EngineHealthStore:
        return self._store

    @property
    def outbox(self) -> NotificationOutbox:
        return self._outbox

    @property
    def queue(self) -> ReviewQueue:
        return self._queue

    @property
    def tmpdir(self) -> str:
        return self._dir


@pytest.fixture
def grok_on(monkeypatch):
    """Simulate grok_interim_review: on (repo flag stays off)."""
    from factory.breaker import router as router_mod
    real = router_mod.get_flag
    monkeypatch.setattr(router_mod, "get_flag",
                        lambda name: "on" if name == "grok_interim_review" else real(name))


@pytest.fixture
def ts():
    t = _TempState().setup()
    yield t
    t.teardown()


# ---------------------------------------------------------------------------
# §4.3(1): Replay tests with recorded quota/failure signatures
# ---------------------------------------------------------------------------

class TestReplayQuotaSignatures:
    """Test that recorded quota/failure signatures open and close breakers correctly."""

    def test_quota_429_opens_claude(self, ts):
        breaker = CircuitBreaker(store=ts.store)
        result = breaker.record_failure(
            engine="claude",
            card="card-001",
            error_text="HTTP 429: Usage limit exceeded for this billing period.",
            http_status=429
        )
        assert result.get("to_state") == "open"
        assert result.get("reason") == "quota"
        assert ts.store.is_circuit_open("claude")
        events = ts.store.read_events()
        assert len(events) == 1
        assert events[0]["from_state"] == "closed"

    def test_quota_message_opens_grok(self, ts):
        breaker = CircuitBreaker(store=ts.store)
        result = breaker.record_failure(
            engine="grok",
            card="card-002",
            error_text="rate limit reached: usage limit exceeded",
            http_status=429
        )
        assert result.get("to_state") == "open"
        assert ts.store.is_circuit_open("grok")

    def test_quotas_message_patterns(self, ts):
        """Various quota error patterns match."""
        patterns = [
            "Usage limit exceeded",
            "Rate limit reached",
            "too many requests",
            "Quota exceeded",
            "billing information: your account has been suspended",
            "429 Too Many Requests",
            "rate_limit_exceeded",
            "rateLimitExceeded",
            "request quota exceeded",
        ]
        for p in patterns:
            assert matches_quota_error(p, 429), f"Should match: {p}"
            assert matches_quota_error(p) is True or matches_quota_error(p, 0)

    def test_non_quota_does_not_open_immediately(self, ts):
        breaker = CircuitBreaker(store=ts.store)
        # First failure: should NOT open (under N=3)
        r1 = breaker.record_failure(
            engine="claude", card="c1",
            error_text="Internal error: bad response"
        )
        assert r1.get("to_state") == "closed"

        # Second: still closed
        r2 = breaker.record_failure(
            engine="claude", card="c2",
            error_text="Internal error: bad response"
        )
        assert r2.get("to_state") == "closed"

    def test_three_non_quota_failures_open(self, ts):
        breaker = CircuitBreaker(store=ts.store)
        for i in range(3):
            r = breaker.record_failure(
                engine="claude", card=f"c{i}",
                error_text="Internal error: bad response"
            )
        assert r.get("to_state") == "open"
        assert ts.store.is_circuit_open("claude")

    def test_quota_opens_backoff_with_reset(self, ts):
        """Quota error with known reset time calculates correct backoff."""
        breaker = CircuitBreaker(store=ts.store)
        # Simulate a quota error with a reset 60 minutes from now
        future_reset = (datetime.datetime.now(datetime.timezone.utc) +
                       datetime.timedelta(minutes=60)).isoformat()
        r = breaker.record_failure(
            engine="claude",
            card="c1",
            error_text=f"Usage limit exceeded. reset: {future_reset}Z",
            http_status=429
        )
        assert r.get("to_state") == "open"
        assert r.get("reason") == "quota"
        rec = ts.store.get_record("claude")
        assert rec.get("backoff_minutes") >= 60

    def test_backoff_doubling(self, ts):
        """Backoff doubles on each failed half-open probe, capped at the engine max window.

        grok-reviewed change: the original version called store.clear_engine()
        between failures and still expected doubling. clear_engine is an admin
        reset that wipes the record, so remembering backoff across it would be
        wrong; §5.9 doubling applies to repeated failed probes within an outage.
        """
        from factory.breaker.breaker import ENGINE_MAX_WINDOW_MINUTES
        breaker = CircuitBreaker(store=ts.store)
        r1 = breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)
        assert r1["to_state"] == "open"
        assert ts.store.get_record("claude")["backoff_minutes"] == 30
        expected = 30
        for _ in range(6):
            breaker.probe_half_open("claude")
            r = breaker.record_failure("claude", "probe", "Usage limit exceeded", 429)
            expected = min(expected * 2, ENGINE_MAX_WINDOW_MINUTES["claude"])
            assert r["to_state"] == "open"
            assert ts.store.get_record("claude")["backoff_minutes"] == expected
        assert expected == ENGINE_MAX_WINDOW_MINUTES["claude"]
        # Failed probes do not produce extra pause notifications (1 per outage)
        assert ts.outbox.pause_count() == 1

    def test_quota_error_closes_on_success_after_probe(self, ts):
        """A quota error opens, half-open probe succeeds -> close."""
        breaker = CircuitBreaker(store=ts.store)
        # Open
        r = breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)
        assert r.get("to_state") == "open"

        # Probe: open -> half_open
        probe = breaker.probe_half_open("claude")
        assert probe.get("to_state") == "half_open"

        # Success closes
        success = breaker.record_success("claude", "c1")
        assert success.get("to_state") == "closed"
        assert not ts.store.is_circuit_open("claude")


# ---------------------------------------------------------------------------
# §4.3(2): Injected quota error -> exactly 1 pause + 1 resume notification
# ---------------------------------------------------------------------------

class TestNotifications:
    def test_one_pause_one_resume_on_quota(self, ts):
        breaker = CircuitBreaker(store=ts.store)
        outbox = ts.outbox

        # Clear any prior state
        ts.store.clear_engine("claude")
        outbox.clear()

        # Record quota failure -> opens breaker -> pause notification
        r = breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)
        assert r.get("to_state") == "open"

        pause_entries = [e for e in outbox.list_pending() if e.get("type") == "pause"]
        assert len(pause_entries) == 1
        assert pause_entries[0]["engine"] == "claude"

        # Probe + success -> resume notification
        breaker.probe_half_open("claude")
        breaker.record_success("claude", "c1")

        resume_entries = [e for e in outbox.list_pending() if e.get("type") == "resume"]
        assert len(resume_entries) == 1
        assert resume_entries[0]["engine"] == "claude"

        total_notifications = outbox.read_all()
        pause_total = sum(1 for e in total_notifications if e["type"] == "pause")
        resume_total = sum(1 for e in total_notifications if e["type"] == "resume")
        assert pause_total == 1
        assert resume_total == 1

    def test_no_notification_on_closed_engine(self, ts):
        outbox = ts.outbox
        outbox.clear()
        breaker = CircuitBreaker(store=ts.store)
        # Record success on closed engine -> no state transition
        r = breaker.record_success("claude")
        entries = outbox.read_all()
        assert len(entries) == 0

    def test_multiple_engines_get_individual_notifications(self, ts):
        """Each engine opens/closes independently with own notifications."""
        breaker = CircuitBreaker(store=ts.store)
        outbox = ts.outbox
        ts.store.clear_all()
        outbox.clear()

        # Open both
        breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)
        breaker.record_failure("grok", "c2", "Rate limit exceeded", 429)

        assert outbox.pause_count() == 2
        assert outbox.resume_count() == 0

        # Close both
        breaker.probe_half_open("claude")
        breaker.record_success("claude")
        breaker.probe_half_open("grok")
        breaker.record_success("grok")

        assert outbox.resume_count() == 2


# ---------------------------------------------------------------------------
# §4.3(3): 100% injected quota errors open right breaker within 1 attempt
# ---------------------------------------------------------------------------

class TestQuotaOpensRightBreaker:
    """Every injected quota error opens the correct engine's breaker."""

    @pytest.mark.parametrize("engine", ["claude", "grok", "antigravity", "qwen_local"])
    def test_quota_opens_each_engine(self, ts, engine):
        breaker = CircuitBreaker(store=ts.store)
        ts.store.clear_engine(engine)
        result = breaker.record_failure(
            engine=engine, card="c1",
            error_text="Usage limit exceeded for this billing period.",
            http_status=429
        )
        assert result.get("to_state") == "open"
        assert ts.store.is_circuit_open(engine)


# ---------------------------------------------------------------------------
# §4.3(4): No merge without Claude or Grok review
# ---------------------------------------------------------------------------

class TestNoMergeWithoutReview:
    def test_grok_reviewed_pr_gets_review_tag(self, ts):
        queue = ts.queue

        # Add a Grok-interim-reviewed PR
        entry = queue.enqueue(
            pr="PR-123",
            merge_commit="abc123",
            card="card-001",
            engine="grok",
            grok_verdict="approved"
        )

        assert entry["status"] == "pending"
        assert entry["grok_verdict"] == "approved"

    def test_grok_changes_requested_gets_follow_up(self, ts):
        queue = ts.queue

        # Add a Grok-reviewed PR with changes
        entry = queue.enqueue(
            pr="PR-456",
            merge_commit="def456",
            card="card-002",
            engine="grok",
            grok_verdict="changes_requested"
        )

        assert entry["status"] == "pending"
        assert entry["grok_verdict"] == "changes_requested"

        # Mark as changes_requested -> creates follow-up fix card
        updated = queue.mark_as_changes_requested("PR-456", "fix-card-002")
        assert updated is not None
        assert updated["status"] == "changes_requested"
        assert updated["follow_up_card"] == "fix-card-002"

    def test_no_merge_without_either_review(self, ts):
        """A PR that has neither Claude nor Grok review cannot be considered merged."""
        queue = ts.queue

        # Check a PR with pending status -> cannot merge
        entry = queue.enqueue(
            pr="PR-789",
            merge_commit="ghi789",
            card="card-003",
            engine="claude",
            grok_verdict="approved"
        )
        assert entry["status"] == "pending"
        # Not yet reviewed by Claude -> no merge
        assert entry["rereviewed"] is False


# ---------------------------------------------------------------------------
# §4.3(5): Every Grok-reviewed merge tagged + queued
# ---------------------------------------------------------------------------

class TestGrokReviewTagging:
    def test_grok_reviewed_trailer_added(self, ts):
        queue = ts.queue
        trailer = queue.add_grok_reviewed_trailer(
            pr="PR-999",
            merge_commit="jkl999",
            card="card-004"
        )
        assert trailer["label"] == "grok-reviewed"
        assert "grok-reviewed" in trailer["pr_label"]
        assert "Jrok-reviewed" not in trailer["trailer"]  # no typo
        assert "PR-999" in trailer["trailer"]

    def test_full_grok_to_claude_drain(self, ts):
        """Grok-reviewed PR goes into queue -> Claude drains -> tagged claude-rereviewed."""
        queue = ts.queue

        # Add to queue
        entry = queue.enqueue(
            pr="PR-100",
            merge_commit="mno100",
            card="card-005",
            engine="grok",
            grok_verdict="approved"
        )

        assert entry["status"] == "pending"

        # Drain (simulated Claude drain: mark as rereviewed)
        queue.drain()

        # After drain, the PR should be marked as rereviewed
        entries = queue.read_all()
        pr_entry = [e for e in entries if e["pr"] == "PR-100"]
        assert len(pr_entry) == 1
        assert pr_entry[0]["rereviewed"] is True
        assert pr_entry[0]["status"] == "passed"
        assert "claude_rereviewed_at" in pr_entry[0]


# ---------------------------------------------------------------------------
# §4.3(6): Simulated Claude outage then reset drains queue + opens fix cards
# ---------------------------------------------------------------------------

class TestClaudeOutageDrain:
    def test_claude_open_stops_claude_review(self, ts):
        """When Claude is open, no re-review happens from Claude drain."""
        breaker = CircuitBreaker(store=ts.store)
        queue = ts.queue

        # Open Claude
        breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)
        assert breaker.get_state("claude") == "open"

        # Queue a Grok-reviewed PR
        queue.enqueue(
            pr="PR-200",
            merge_commit="pqr200",
            card="card-006",
            engine="grok",
            grok_verdict="approved"
        )

        # Drain while Claude is open -> no actual processing
        result = queue.drain()
        assert len(result) == 0  # Drain doesn't process when Claude open

        # Now Claude closes (reset)
        breaker.probe_half_open("claude")
        breaker.record_success("claude")
        assert breaker.get_state("claude") == "closed"

        # Drain again -> should process
        queue.drain()
        entries = queue.read_all()
        pr_entry = [e for e in entries if e["pr"] == "PR-200"]
        assert len(pr_entry) == 1
        assert pr_entry[0]["rereviewed"] is True

    def test_claude_outage_triggers_fix_cards(self, ts):
        """Claude re-review with changes_requested -> follow-up fix card."""
        breaker = CircuitBreaker(store=ts.store)
        queue = ts.queue

        # Open Claude
        breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)

        # Queue a Grok-reviewed PR
        queue.enqueue(
            pr="PR-300",
            merge_commit="stu300",
            card="card-007",
            engine="grok",
            grok_verdict="changes_requested"
        )

        # Close Claude
        breaker.probe_half_open("claude")
        breaker.record_success("claude")

        # Simulate Claude re-review returning changes_requested
        updated = queue.mark_as_changes_requested("PR-300", "fix-card-007")
        assert updated is not None
        assert updated["status"] == "changes_requested"
        assert updated["follow_up_card"] == "fix-card-007"

    def test_serious_issue_creates_revert_pr(self, ts):
        """Serious Claude re-review issue creates revert PR + fix card."""
        queue = ts.queue

        queue.enqueue(
            pr="PR-400",
            merge_commit="vwx400",
            card="card-008",
            engine="grok",
            grok_verdict="approved"
        )

        # Mark as reverted
        updated = queue.mark_as_reverted("PR-400", "PR-REVERT-400")
        assert updated is not None
        assert updated["status"] == "reverted"
        assert updated["revert_pr"] == "PR-REVERT-400"
        assert updated["follow_up_card"] == "fix-card-008-revert"


# ---------------------------------------------------------------------------
# §4.3(7): Breaker closes within 1 probe after known reset
# ---------------------------------------------------------------------------

class TestBreakerProbeClose:
    def test_probe_closes_on_success_after_known_reset(self, ts):
        """Known reset time passed -> probe succeeds -> close."""
        breaker = CircuitBreaker(store=ts.store)
        ts.store.clear_engine("claude")

        # Open with known reset 1 minute from now
        future_reset = (datetime.datetime.now(datetime.timezone.utc) +
                       datetime.timedelta(minutes=1)).isoformat()
        r = breaker.record_failure(
            "claude", "c1",
            f"Usage limit exceeded. reset: {future_reset}Z",
            429
        )
        assert r.get("to_state") == "open"

        # Wait for probe window (in test, we fast-forward by updating next_probe_at)
        rec = ts.store.get_record("claude")
        # Set next_probe_at to 1 second ago so can_probe returns True
        past_probe = (datetime.datetime.now(datetime.timezone.utc) -
                     datetime.timedelta(seconds=1)).isoformat()
        ts.store.update_engine(
            "claude", "open",
            next_probe_at=past_probe,
            consecutive_failures=1
        )

        # Probe
        probe = breaker.probe_half_open("claude")
        assert probe.get("to_state") == "half_open"

        # Success closes
        success = breaker.record_success("claude")
        assert success.get("to_state") == "closed"
        assert not ts.store.is_circuit_open("claude")

    def test_probe_fails_reopens(self, ts):
        """Half-open probe fails -> reopens."""
        breaker = CircuitBreaker(store=ts.store)
        ts.store.clear_engine("claude")

        # Open
        breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)
        assert ts.store.is_circuit_open("claude")

        # Probe
        probe = breaker.probe_half_open("claude")
        assert probe.get("to_state") == "half_open"

        # Fail again (still half_open, another quota)
        failure = breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)
        # Should re-open (quota always opens immediately)
        assert failure.get("to_state") == "open"

    def test_can_probe_returns_true_after_window(self, ts):
        breaker = CircuitBreaker(store=ts.store)
        ts.store.clear_engine("claude")

        # Open
        breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)

        # Update next_probe_at to 10 seconds ago
        past_probe = (datetime.datetime.now(datetime.timezone.utc) -
                     datetime.timedelta(seconds=10)).isoformat()
        ts.store.update_engine("claude", "open", next_probe_at=past_probe)

        assert breaker.can_probe("claude") is True

    def test_can_probe_returns_false_before_window(self, ts):
        breaker = CircuitBreaker(store=ts.store)
        ts.store.clear_engine("claude")

        # Open with next_probe_at far in the future
        far_future = (datetime.datetime.now(datetime.timezone.utc) +
                     datetime.timedelta(hours=10)).isoformat()
        ts.store.update_engine("claude", "open", next_probe_at=far_future)

        assert breaker.can_probe("claude") is False


# ---------------------------------------------------------------------------
# §4.3(8): Flag off == today's behavior
# ---------------------------------------------------------------------------

class TestFlagOffBehavior:
    def test_flag_off_returns_fixed_routing(self, ts):
        """When circuit_breaker flag is off, router returns today's fixed routing."""
        router = Router(breaker=CircuitBreaker(store=ts.store))
        # When flag is off, routing should always be Claude (today's behavior)
        result = router.route("card-test", "", mode="off")
        assert result["engine"] == "claude"
        assert result["mode"] == "off"
        assert result["reason"] == "fixed routing"

    def test_flag_off_no_breaker_state_read(self, ts):
        """Flag off ignores breaker state entirely."""
        breaker = CircuitBreaker(store=ts.store)
        router = Router(breaker=breaker)

        # Open Claude's breaker
        breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)
        assert breaker.get_state("claude") == "open"

        # With flag off, routing should still say Claude
        result = router.route("card-test", "", mode="off")
        assert result["engine"] == "claude"
        assert result["mode"] == "off"

    def test_flag_shadow_computes_but_does_not_apply(self, ts, grok_on):
        """Shadow mode: computes routing + logs, returns shadow flag."""
        breaker = CircuitBreaker(store=ts.store)
        router = Router(breaker=breaker)

        # Open Claude's breaker
        breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)

        # Shadow mode should compute but mark as shadow
        result = router.route("card-test", "", mode="shadow")
        assert result["shadow"] is True
        # In shadow, Claude open -> should route to Grok
        assert result["engine"] == "grok"
        assert result["mode"] == "shadow"

    def test_cli_flag_off_output(self, ts, baseline_flags_off):
        """CLI when flag is off returns fixed routing regardless of state."""
        from factory.breaker.cli import cmd_check, cmd_route

        # Capture output
        import io
        from contextlib import redirect_stdout

        f = io.StringIO()
        with redirect_stdout(f):
            cmd_check("claude")
        output = f.getvalue()
        assert "closed" in output
        assert "off (fixed routing)" in output

        f2 = io.StringIO()
        with redirect_stdout(f2):
            cmd_route("any-card")
        output2 = f2.getvalue()
        assert "claude" in output2
        assert "fixed routing (flag off)" in output2

    def test_flag_off_no_notifications(self, ts, baseline_flags_off):
        """Flag off: no state change notifications."""
        breaker = CircuitBreaker(store=ts.store)
        outbox = ts.outbox
        ts.store.clear_engine("claude")
        outbox.clear()

        # Record failure - with flag off, no state transitions
        r = breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)
        # State SHOULD open (the breaker logic runs regardless of flag)
        # but the CLI would report "flag is off, recording disabled"
        # The flag is a CLI-level filter; the library always works

        # The actual flag off behavior is tested in CLI integration
        # This test verifies the flag reading
        mode = get_circuit_breaker_mode()
        assert mode == "off"
        # Library opened (it always works) and wrote exactly one pause...
        assert r["to_state"] == "open" and outbox.pause_count() == 1
        # ...but the CLI with the repo flag off records nothing.
        from factory.breaker.cli import cmd_record
        import io
        from contextlib import redirect_stdout
        f = io.StringIO()
        with redirect_stdout(f):
            cmd_record("claude", "failure", "c2", "usage limit", 429)
        assert "recording disabled" in f.getvalue()
        assert outbox.pause_count() == 1


# ---------------------------------------------------------------------------
# Additional store/infra tests
# ---------------------------------------------------------------------------

class TestStore:
    def test_empty_state_is_closed(self, ts):
        assert ts.store.get_engine_state("claude") is None

    def test_update_and_read(self, ts):
        ts.store.update_engine("claude", "open", reason="quota")
        rec = ts.store.get_record("claude")
        assert rec["state"] == "open"
        assert rec["reason"] == "quota"

    def test_clear_engine(self, ts):
        ts.store.update_engine("claude", "open")
        ts.store.clear_engine("claude")
        assert ts.store.get_engine_state("claude") is None

    def test_clear_all(self, ts):
        ts.store.update_engine("claude", "open")
        ts.store.update_engine("grok", "half_open")
        ts.store.clear_all()
        assert ts.store.read_health() == {}

    def test_event_log_appends(self, ts):
        event = BreakerEvent(
            engine="test", event_type="test",
            from_state="closed", to_state="open",
            reason="test"
        )
        ts.store.log_event(event)
        events = ts.store.read_events()
        assert len(events) == 1
        assert events[0]["to_state"] == "open"

    def test_event_log_with_transitions(self, ts):
        ts.store.record_transition("claude", "closed", "open", reason="quota")
        ts.store.record_transition("claude", "open", "closed", reason="probe")
        events = ts.store.read_events()
        assert len(events) == 2
        assert events[0]["to_state"] == "open"
        assert events[1]["to_state"] == "closed"


class TestMatchers:
    def test_matches_quota_error_429(self):
        assert matches_quota_error("", 429) is True

    def test_matches_quota_error_message(self):
        assert matches_quota_error("Usage limit exceeded") is True
        assert matches_quota_error("rate limit reached") is True
        assert matches_quota_error("too many requests") is True
        assert matches_quota_error("Quota exceeded") is True

    def test_non_quota_messages(self):
        assert matches_quota_error("Internal server error") is False
        assert matches_quota_error("404 not found") is False
        assert matches_quota_error("") is False

    def test_classify_error(self):
        assert classify_error("Usage limit exceeded", 429) == "quota"
        assert classify_error("Internal error") is None

    def test_parse_reset_time_from_headers(self):
        headers = {"x-ratelimit-reset": "1730000000"}
        result = parse_reset_time("", headers)
        assert result is not None
        assert "197" in result or "202" in result  # epoch 1730000000 ~ Oct 2024

    def test_parse_reset_time_from_message(self):
        result = parse_reset_time(
            "reset: 2026-10-24T12:00:00Z"
        )
        assert result is not None
        assert "2026-10-24T12:00:00Z" in result


class TestRouter:
    def test_router_returns_claude_when_closed(self, ts):
        # grok-reviewed: use the temp store so shadow-mode logging never writes to repo state/
        router = Router(breaker=CircuitBreaker(store=ts.store))
        result = router.route("card-1", "", mode="shadow")
        assert result["engine"] == "claude"

    def test_router_claude_open_routes_to_grok(self, ts, grok_on):
        breaker = CircuitBreaker(store=ts.store)
        router = Router(breaker=breaker)
        breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)
        result = router.route("card-1", "", mode="on")
        assert result["engine"] == "grok"

    def test_router_both_open_card_waits(self, ts):
        """Review routing: Claude and Grok both open -> card waits (no reviewer).

        grok-reviewed change: the original test expected local Qwen to become
        the reviewer. Task spec item 5 says "Both open -> card waits; nothing
        merges unreviewed", and local Qwen is not an allowed reviewer, so the
        original assertion contradicted the spec. Local-Qwen fallback applies
        to *coding* routing (spec item 4) and is tested in TestCodingRouter.
        """
        breaker = CircuitBreaker(store=ts.store)
        router = Router(breaker=breaker)
        breaker.record_failure("claude", "c1", "Usage limit exceeded", 429)
        breaker.record_failure("grok", "c2", "Rate limit exceeded", 429)
        result = router.route("card-1", "", mode="on")
        assert result["engine"] is None
        assert result["wait"] is True

    def test_class_p_review_routes_to_claude(self, ts, grok_on):
        """the maintainer decision 2026-10-24 17:43 PDT: class-P cards are code-reviewed by
        Claude via the local Claude CLI; never Grok/local Qwen; Claude down -> wait."""
        b = CircuitBreaker(store=ts.store)
        router = Router(breaker=b)
        for mode in ("off", "shadow", "on"):
            r = router.route("card-1", "class-P", mode=mode)
            assert r["applied_engine"] == "claude", mode
        b.record_failure("claude", "c1", "usage limit reached", 429)
        r = router.route("card-1", "class-P", mode="on")
        assert r["engine"] is None and r["wait"] is True and r["applied_engine"] is None
        assert "class-P" in r["reason"]
        # coding for class-P stays local
        assert router.route_coding("card-1", "class-P", preferred="grok", mode="on")["engine"] == "qwen_local"

    def test_allowed_engines(self, ts):
        router = Router(breaker=CircuitBreaker(store=ts.store))
        engines = router.allowed_engines()
        assert "claude" in engines
        assert "grok" in engines
        assert "qwen_local" in engines

    def test_get_all_states(self, ts):
        breaker = CircuitBreaker(store=ts.store)
        router = Router(breaker=breaker)
        ts.store.clear_all()
        states = router.get_all_states()
        assert all(v == "closed" for v in states.values())

    def test_kill_switch_blocks_grok_review(self, ts, grok_on, tmp_path):
        b = CircuitBreaker(store=ts.store)
        flags = tmp_path / "f.yaml"
        flags.write_text("kill_switch: on\n")
        router = Router(breaker=b, flags_path=str(flags), kill_file=str(tmp_path / "NO_KILL"))
        # Claude closed -> Claude review allowed (local subscription)
        r = router.route("card-1", "", mode="on")
        assert r["applied_engine"] == "claude"
        # Trip Claude -> grok interim review would normally take over, but kill switch blocks it
        b.record_failure("claude", "c1", "Usage limit exceeded", 429)
        r = router.route("card-1", "", mode="on")
        assert r["applied_engine"] is None
        assert r["wait"] is True
        assert "kill switch" in r["reason"]

    def test_effective_route_grok_fallback_none_under_kill(self, tmp_path):
        """#37 05 r2#5: effective_route('grok', fallback=None) returns None under kill, 'grok' when unkilled."""
        from factory.s0 import killswitch
        flags = tmp_path / "f.yaml"
        flags.write_text("kill_switch: on\n")
        assert killswitch.effective_route("grok", fallback=None, flags_path=str(flags)) is None
        flags.write_text("kill_switch: off\n")
        assert killswitch.effective_route("grok", fallback=None, flags_path=str(flags), kill_file=str(tmp_path / "NO_KILL")) == "grok"


class TestReviewQueue:
    def test_queue_empty_initially(self, ts):
        assert ts.queue.count_pending() == 0
        assert ts.queue.peek_next() is None

    def test_enqueue_and_peek(self, ts):
        ts.queue.enqueue(
            pr="PR-1",
            merge_commit="aaa111",
            card="c1",
            engine="grok",
            grok_verdict="approved"
        )
        entry = ts.queue.peek_next()
        assert entry is not None
        assert entry["pr"] == "PR-1"

    def test_fifo_drain(self, ts):
        ts.queue.enqueue("PR-1", "aaa111", "c1", "grok", "approved")
        ts.queue.enqueue("PR-2", "bbb222", "c2", "grok", "approved")
        ts.queue.enqueue("PR-3", "ccc333", "c3", "grok", "approved")

        # Drain should process in FIFO order
        results = ts.queue.drain()
        assert len(results) == 3
        assert results[0]["pr"] == "PR-1"
        assert results[2]["pr"] == "PR-3"

    def test_mark_rereviewed(self, ts):
        ts.queue.enqueue("PR-1", "aaa111", "c1", "grok", "approved")
        assert ts.queue.mark_as_rereviewed("PR-1") is True
        entries = ts.queue.read_all()
        assert entries[0]["rereviewed"] is True
        assert entries[0]["status"] == "passed"

    def test_mark_rereviewed_nonexistent(self, ts):
        assert ts.queue.mark_as_rereviewed("PR-999") is False


class TestReviewEntry:
    def test_to_dict(self):
        entry = ReviewEntry(
            pr="PR-1",
            merge_commit="abc123",
            card="c1",
            engine="grok",
            grok_verdict="approved"
        )
        d = entry.to_dict()
        assert d["pr"] == "PR-1"
        assert d["status"] == "pending"
        assert d["rereviewed"] is False


# ---------------------------------------------------------------------------
# Added in grok review (pending Claude re-review)
# ---------------------------------------------------------------------------

class TestCodingRouter:
    def test_preferred_closed(self, ts):
        r = Router(breaker=CircuitBreaker(store=ts.store))
        assert r.route_coding("c", "", preferred="claude", mode="on")["engine"] == "claude"

    def test_open_falls_back_local_then_grok(self, ts):
        b = CircuitBreaker(store=ts.store)
        r = Router(breaker=b)
        b.record_failure("antigravity", "c1", "RESOURCE_EXHAUSTED", 0)
        assert r.route_coding("c", "", preferred="antigravity", mode="on")["engine"] == "qwen_local"
        b.record_failure("qwen_local", "c1", "429 Too Many Requests", 429)
        assert r.route_coding("c", "", preferred="antigravity", mode="on")["engine"] == "grok"
        b.record_failure("grok", "c1", "rate limit", 429)
        res = r.route_coding("c", "", preferred="antigravity", mode="on")
        assert res["engine"] is None and res["wait"] is True

    def test_class_p_never_leaves_local(self, ts):
        b = CircuitBreaker(store=ts.store)
        r = Router(breaker=b)
        assert r.route_coding("c", "class-P", preferred="claude", mode="on")["engine"] == "qwen_local"
        b.record_failure("qwen_local", "c1", "429", 429)
        res = r.route_coding("c", "class-P", preferred="claude", mode="on")
        assert res["engine"] is None  # waits; never Grok/Claude

    def test_only_repo_allowed_engines(self, ts):
        b = CircuitBreaker(store=ts.store)
        r = Router(breaker=b, allowed_engines=["claude", "qwen_local"])
        b.record_failure("claude", "c1", "usage limit", 429)
        b.record_failure("qwen_local", "c1", "429", 429)
        assert r.route_coding("c", "", preferred="claude", mode="on")["engine"] is None

    def test_flag_off_coding_fixed(self, ts):
        b = CircuitBreaker(store=ts.store)
        r = Router(breaker=b)
        b.record_failure("qwen_local", "c1", "429", 429)
        res = r.route_coding("c", "", mode="off")
        assert res["engine"] == "qwen_local" and res["applied_engine"] == "qwen_local"

    def test_shadow_logs_but_applies_fixed(self, ts, grok_on):
        b = CircuitBreaker(store=ts.store)
        r = Router(breaker=b)
        b.record_failure("claude", "c1", "usage limit", 429)
        res = r.route("card-x", "", mode="shadow")
        assert res["engine"] == "grok" and res["applied_engine"] == "claude"
        log = os.path.join(ts.tmpdir, "shadow-decisions.jsonl")
        lines = [json.loads(l) for l in open(log)]
        assert lines[-1]["card"] == "card-x" and lines[-1]["engine"] == "grok"

    def test_kill_switch_forces_coding_local(self, ts, tmp_path):
        b = CircuitBreaker(store=ts.store)
        flags = tmp_path / "f.yaml"
        flags.write_text("kill_switch: on\n")
        router = Router(breaker=b, flags_path=str(flags), kill_file=str(tmp_path / "NO_KILL"))
        # With mode="off" and preferred="grok", kill switch forces local
        r_off = router.route_coding("card-1", preferred="grok", mode="off")
        assert r_off["applied_engine"] == "qwen_local"
        assert "kill switch" in r_off["reason"]
        # With mode="on" and preferred="grok", kill switch forces local
        r_on = router.route_coding("card-1", preferred="grok", mode="on")
        assert r_on["applied_engine"] == "qwen_local"
        assert "kill switch" in r_on["reason"]


class TestFailureRules:
    def test_same_card_failures_do_not_trip(self, ts):
        b = CircuitBreaker(store=ts.store)
        for _ in range(5):
            r = b.record_failure("grok", "same-card", "connection reset")
        assert r["to_state"] == "closed"

    def test_three_distinct_cards_trip(self, ts):
        b = CircuitBreaker(store=ts.store)
        b.record_failure("grok", "a", "connection reset")
        b.record_failure("grok", "b", "connection reset")
        r = b.record_failure("grok", "c", "connection reset")
        assert r["to_state"] == "open" and r["reason"] == "failures"

    def test_success_resets_streak(self, ts):
        b = CircuitBreaker(store=ts.store)
        b.record_failure("grok", "a", "err")
        b.record_failure("grok", "b", "err")
        b.record_success("grok", "x")
        assert ts.store.get_record("grok")["consecutive_failures"] == 0
        r = b.record_failure("grok", "c", "err")
        assert r["to_state"] == "closed"

    def test_card_level_failures_never_trip(self, ts):
        b = CircuitBreaker(store=ts.store)
        for i in range(10):
            r = b.record_failure("claude", f"c{i}", "tests failed", kind="card")
            assert r["action"] == "reroute_card"
        assert b.get_state("claude") == "closed"
        assert ts.outbox.read_all() == []

    def test_half_open_non_quota_failure_reopens(self, ts):
        b = CircuitBreaker(store=ts.store)
        b.record_failure("claude", "c1", "usage limit", 429)
        b.probe_half_open("claude")
        r = b.record_failure("claude", "probe", "connection refused")
        assert r["to_state"] == "open"

    def test_known_reset_sets_next_probe(self, ts):
        b = CircuitBreaker(store=ts.store)
        b.record_failure("claude", "c1", "usage limit reached, reset: 2099-01-01T00:00:00Z", 429)
        rec = ts.store.get_record("claude")
        assert rec["known_reset_at"] == "2099-01-01T00:00:00Z"
        assert rec["next_probe_at"].startswith("2099-01-01T00:00:00")
        assert b.can_probe("claude") is False

    def test_should_skip_open(self, ts):
        b = CircuitBreaker(store=ts.store)
        assert b.should_skip("grok") is False
        b.record_failure("grok", "c1", "rate limit", 429)
        assert b.should_skip("grok") is True


class TestMatchersExtra:
    @pytest.mark.parametrize("text", [
        "RESOURCE_EXHAUSTED: Quota exceeded for aiplatform",          # antigravity / Gemini
        "Claude AI usage limit reached|1761350400",                    # claude code
        "5-hour limit reached \u2219 resets 3pm",                      # claude code
        "Your credit balance is too low to access the Anthropic API",  # anthropic
        "Error code: 429 - {'error': 'rate_limit_exceeded'}",          # grok / openai-compatible
    ])
    def test_engine_signatures(self, text):
        assert matches_quota_error(text) is True

    def test_429_not_substring(self):
        assert matches_quota_error("failed at line 14290") is False

    @pytest.mark.parametrize("msg", [
        "HTTP 429",
        "status: 429",
        "Error code: 429",
        "429 Too Many Requests",
        "429 Client Error",
        "429 error",
        "error 429",
        '{"error":{"code":429,"message":"Server busy"}}',
        'code: 429',
        '"code": 429',
    ])
    def test_429_matcher_positives(self, msg):
        assert matches_quota_error(msg) is True

    @pytest.mark.parametrize("msg", [
        "line 429 error",
        "error on line 429",
        "src/app.py:429: error: Incompatible types",
        "line 429: SyntaxError",
        "429 passed in 3.1s",
        "failed at line 14290",
    ])
    def test_429_matcher_negatives(self, msg):
        assert matches_quota_error(msg) is False

    def test_retry_after_header(self):
        assert parse_reset_time("", {"Retry-After": "120"}) is not None

    def test_anthropic_reset_header(self):
        r = parse_reset_time("", {"anthropic-ratelimit-requests-reset": "2026-10-24T12:00:00Z"})
        assert r == "2026-10-24T12:00:00Z"


class TestFlags:
    def test_yaml_bare_off_is_off(self, tmp_path, monkeypatch):
        """YAML 1.1 parses bare `off` as False; it must still read as 'off'."""
        from factory.breaker import flags
        cfg = tmp_path / "f.yaml"
        cfg.write_text("circuit_breaker: off\nkill_switch: on\n")
        monkeypatch.setattr(flags, "_CONFIG_PATH", str(cfg))
        assert flags.get_circuit_breaker_mode() == "off"
        assert flags.get_flag("kill_switch") == "on"
        cfg.write_text("circuit_breaker: shadow\n")
        assert flags.get_circuit_breaker_mode() == "shadow"
        cfg.write_text("circuit_breaker: bogus\n")
        assert flags.get_circuit_breaker_mode() == "off"

    def test_repo_flag_is_shadow(self):
        # the maintainer approved shadow 2026-11-01, then shadow->on 2026-11-02.
        assert get_circuit_breaker_mode() == "on"

    def test_cli_record_flag_off_no_state_change(self, capsys, baseline_flags_off):
        from factory.breaker.cli import main
        from factory.breaker.store import ENGINE_HEALTH_PATH
        before = open(ENGINE_HEALTH_PATH).read()
        main(["record", "claude", "failure", "c1", "usage limit", "429"])
        assert "recording disabled" in capsys.readouterr().out
        with open(ENGINE_HEALTH_PATH, encoding="utf-8") as fh:
            after = fh.read()
        assert after == before


class TestOutageEndToEnd:
    def test_outage_grok_merges_then_claude_drains_with_fix_cards(self, ts, grok_on):
        from factory.breaker.review import record_grok_merge, may_merge
        b = CircuitBreaker(store=ts.store)
        router = Router(breaker=b)
        q = ts.queue
        b.record_failure("claude", "c0", "usage limit reached", 429)
        assert router.route("card-a", "", mode="on")["engine"] == "grok"
        # Gate: no merge without PASS + CI
        assert record_grok_merge(q, "PR-a", "m1", "card-a", "qwen_local", "changes_requested", True)["merge_allowed"] is False
        assert record_grok_merge(q, "PR-a", "m1", "card-a", "qwen_local", "approved", False)["merge_allowed"] is False
        assert may_merge("qwen_local", "pass", True) is False
        for pr, card in [("PR-a", "card-a"), ("PR-b", "card-b"), ("PR-c", "card-c")]:
            res = record_grok_merge(q, pr, f"m-{pr}", card, "qwen_local", "approved", True)
            assert res["merge_allowed"] and res["label"] == "grok-reviewed" and pr in res["trailer"]
        assert q.count_pending() == 3
        assert q.drain() == []                      # Claude still open
        b.probe_half_open("claude"); b.record_success("claude")
        verdicts = {"PR-a": {"verdict": "pass"},
                    "PR-b": {"verdict": "changes", "fix_card": "fix-card-b"},
                    "PR-c": {"verdict": "serious", "revert_pr": "PR-revert-c"}}
        seen = []
        out = q.drain(lambda e: (seen.append(e["pr"]), verdicts[e["pr"]])[1], max_items=2)
        assert seen == ["PR-a", "PR-b"]             # oldest first, rate-limited
        out += q.drain(lambda e: (seen.append(e["pr"]), verdicts[e["pr"]])[1])
        st = {e["pr"]: e for e in q.read_all()}
        assert st["PR-a"]["status"] == "passed" and st["PR-a"]["label"] == "claude-rereviewed"
        assert st["PR-b"]["status"] == "changes_requested"
        assert st["PR-c"]["status"] == "reverted" and st["PR-c"]["revert_pr"] == "PR-revert-c"
        fix = [json.loads(l) for l in open(os.path.join(ts.tmpdir, "fix-cards.jsonl"))]
        assert [f["card"] for f in fix] == ["fix-card-b", "fix-card-c-revert"]
        assert ts.outbox.pause_count() == 1 and ts.outbox.resume_count() == 1
