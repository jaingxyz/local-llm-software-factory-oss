"""Tests for factory/learn/decisions — L0 decision + outcome learning log.

Spec (plan v3 §12, L0):
  1. When learning_log flag is off (default): no file written.
  2. When learning_log flag is on: decisions.jsonl created with correct schema.
  3. join_to_labeled: provisional Grok labels excluded.
  4. class-P redaction: only ID-level fields persisted.
  5. Hooks integration: preflight records routing, postflight records outcome.
"""
import json
import os
from pathlib import Path

import pytest
import yaml

from factory.flags import REPO_ROOT
from factory.learn import (
    DecisionStore,
    RoutingDecision,
    OutcomeRecord,
    join_to_labeled,
    FLAG_NAME,
    OFF,
    is_on_learning_log,
    record_routing_decision,
    record_outcome,
)


# ── helpers ─────────────────────────────────────────────────────────────

def _write_flags(tmp_path: Path, content: str) -> str:
    """Write a factory-flags.yaml file and return its path."""
    path = tmp_path / "factory-flags.yaml"
    path.write_text(content)
    return str(path)


def _tmp_state_dir(tmp_path: Path) -> str:
    """Create and return a state/learn directory inside tmp_path."""
    d = tmp_path / "state" / "learn"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


# ── 1. When learning_log is off: no file written ─────────────────────────

def test_learning_log_off_no_file(tmp_path: Path):
    """Flag off (default) => DecisionStore writes nothing."""
    flags_path = _write_flags(tmp_path, "learning_log: off\n")
    state_dir = str(tmp_path / "state" / "learn")
    # Do NOT pre-create state_dir — verify that no directory is created.
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)

    store.record_routing_decision(
        card="test-001", data_class="", engine="hermes",
        alternatives=["grok"], confidence=0.8,
    )
    store.record_outcome(
        decision_id="test-001", card="test-001", data_class="",
        tests_rc=0, claude_verdict="APPROVE",
    )

    # No file or directory should be created when flag is off.
    learn_dir = Path(state_dir)
    assert not learn_dir.exists(), f"state_dir {state_dir} was unexpectedly created"
    decisions_file = os.path.join(state_dir, "decisions.jsonl")
    assert not os.path.exists(decisions_file)


def test_is_off_flag_off(tmp_path: Path):
    """Flag off => is_on_learning_log returns False."""
    assert is_on_learning_log is not None  # symbol exists
    flags_path = _write_flags(tmp_path, "learning_log: off\n")
    assert not is_on_learning_log(flags_path)


# ── 2. When learning_log is on: decisions.jsonl created with correct schema ─

def test_learning_log_on_decisions_written(tmp_path: Path):
    """Flag on => both routing_decision and outcome rows written."""
    flags_path = _write_flags(tmp_path, "learning_log: on\n")
    state_dir = _tmp_state_dir(tmp_path)
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)

    dec = store.record_routing_decision(
        card="test-002", data_class="", engine="strands",
        alternatives=["hermes", "grok"], confidence=0.75,
    )
    assert dec is not None
    assert dec.row_type == "routing_decision"
    assert dec.id != ""
    assert dec.card == "test-002"
    assert dec.data_class == ""
    assert dec.engine == "strands"
    alts = dec.alternatives or []
    assert set(alts) == {"hermes", "grok"}
    assert dec.confidence == 0.75
    assert "ts" in dec.to_row()
    assert "breaker_states" in dec.to_row()

    rec = store.record_outcome(
        decision_id="test-002", card="test-002", data_class="",
        tests_rc=0, claude_verdict="APPROVE", rounds=2, wall_time_s=45.0,
    )
    assert rec is not None
    assert rec.row_type == "outcome"
    assert rec.tests_rc == 0
    assert rec.claude_verdict == "APPROVE"
    assert rec.rounds == 2
    assert rec.wall_time_s == 45.0

    # Verify file content
    rows = store.read_all()
    assert len(rows) == 2
    assert rows[0]["row_type"] == "routing_decision"
    assert rows[1]["row_type"] == "outcome"
    assert rows[1]["decision_id"] == dec.id  # linked back


def test_learning_log_schema_field_names():
    """Verify RoutingDecision.to_row() contains expected fields."""
    # Non-class-P case: all fields preserved
    dec = RoutingDecision(
        card="x", data_class="", engine="claude",
        confidence=1.0,
    )
    row = dec.to_row()
    expected = {"row_type", "id", "ts", "card", "data_class",
                "engine", "alternatives", "confidence",
                "breaker_states", "flags_snapshot"}
    assert set(row.keys()) == expected

    outcome_row = OutcomeRecord(
        decision_id="abc", card="x", data_class="", tests_rc=0,
        claude_verdict="APPROVE", rounds=1, wall_time_s=10.0,
    ).to_row()
    expected_out = {"row_type", "id", "decision_id", "ts", "card",
                    "data_class", "tests_rc", "claude_verdict",
                    "provisional", "rounds", "wall_time_s", "tokens", "cost_usd"}
    assert set(outcome_row.keys()) == expected_out


# ── 3. join_to_labeled: provisional Grok excluded ────────────────────────

def test_join_to_labeled_excludes_provisional_grok():
    """Provisional outcomes (Grok-only) excluded from labeled set."""
    routing_row = RoutingDecision(
        card="join-test", data_class="", engine="hermes",
        confidence=0.9,
    ).to_row()
    # Claude-labeled: should appear in labeled set.
    claude_outcome = OutcomeRecord(
        decision_id=routing_row["id"], card="join-test",
        data_class="", tests_rc=0, claude_verdict="APPROVE",
        provisional=False,
    ).to_row()
    # Grok-provisional: should NOT appear in labeled set.
    grok_outcome = OutcomeRecord(
        decision_id=routing_row["id"], card="join-test",
        data_class="", tests_rc=0, claude_verdict="NONE",
        provisional=True,
    ).to_row()

    rows = [routing_row, claude_outcome, grok_outcome]
    labeled = join_to_labeled(rows)

    assert len(labeled) == 1
    assert labeled[0]["claude_verdict"] == "APPROVE"
    assert "provisional" not in labeled[0]  # not included in labeled output
    assert labeled[0]["confidence"] == 0.9
    assert labeled[0]["engine"] == "hermes"


def test_join_to_labeled_empty():
    """Empty rows => empty labeled."""
    assert join_to_labeled([]) == []
    # Only outcomes, no decisions
    outcome = OutcomeRecord(
        decision_id="no-match", card="x", data_class="",
        tests_rc=0, claude_verdict="APPROVE",
    ).to_row()
    assert join_to_labeled([outcome]) == []


# ── 4. class-P redaction: only ID-level fields persisted ─────────────────

def test_class_p_redaction_routing_decision():
    """Class-P rows strip all but id-level fields."""
    dec = RoutingDecision(
        card="classP-001", data_class="class-P", engine="claude",
        alternatives=["hermes", "grok"], confidence=0.95,
        breaker_states={"claude": "closed"},
        flags_snapshot={"circuit_breaker": "on"},
    )
    row = dec.to_row()
    # Redacted: only row_type, id, ts, card, data_class
    expected_keys = {"row_type", "id", "ts", "card", "data_class"}
    assert set(row.keys()) == expected_keys
    assert "engine" not in row  # engine stripped
    assert "confidence" not in row  # confidence stripped


def test_class_p_redaction_data_class_P():
    """data_class='P' is also treated as class-P (engine uses 'P')."""
    dec = RoutingDecision(
        card="test-P", data_class="P", engine="claude",
        alternatives=["hermes", "grok"], confidence=0.95,
    )
    row = dec.to_row()
    expected_keys = {"row_type", "id", "ts", "card", "data_class"}
    assert set(row.keys()) == expected_keys
    assert "engine" not in row
    assert "confidence" not in row


def test_class_p_redaction_outcome_record():
    """Class-P outcome rows keep all fields (all fields are numeric/enum, safe).

    Unlike routing decisions where engine, confidence, and breaker_states
    are stripped for class-P, outcome fields are all numeric or enum,
    so no stripping is necessary.
    """
    rec = OutcomeRecord(
        decision_id="abc123", card="classP-002", data_class="class-P",
        tests_rc=1, claude_verdict="CHANGES_REQUESTED",
        provisional=True, rounds=3, wall_time_s=120.0,
        tokens=5000, cost_usd=0.05,
    )
    row = rec.to_row()
    # All fields preserved (class-P outcomes are inherently safe).
    expected = {"row_type", "id", "decision_id", "ts", "card",
                "data_class", "tests_rc", "claude_verdict",
                "provisional", "rounds", "wall_time_s", "tokens", "cost_usd"}
    assert set(row.keys()) == expected


def test_non_class_p_no_redaction():
    """Non-class-P rows keep all fields."""
    dec = RoutingDecision(
        card="reg-001", data_class="", engine="strands",
        alternatives=["hermes"], confidence=0.5,
        breaker_states={}, flags_snapshot={"circuit_breaker": "off"},
    )
    row = dec.to_row()
    assert set(row.keys()) == {
        "row_type", "id", "ts", "card", "data_class",
        "engine", "alternatives", "confidence",
        "breaker_states", "flags_snapshot",
    }


# ── 5. DecisionStore clear + read_all round-trip ─────────────────────────

def test_store_clear(tmp_path: Path):
    """Clear removes decisions.jsonl and outcomes.json."""
    flags_path = _write_flags(tmp_path, "learning_log: on\n")
    state_dir = _tmp_state_dir(tmp_path)
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)

    # Write some data
    store.record_routing_decision(
        card="clear-test", data_class="", engine="hermes",
        alternatives=[], confidence=0.0,
    )
    assert len(store.read_all()) == 1

    # Clear and verify
    store.clear()
    assert store.read_all() == []
    assert len(store.read_all()) == 0


# ── 6. Flag constants ───────────────────────────────────────────────────

def test_flag_constants():
    """Flag NAME and OFF values are correct strings."""
    assert FLAG_NAME == "learning_log"
    assert OFF == "off"


# ── 7. Hooks integration: preflight/postflight record to learning log ───

def test_hooks_integration_preflight_records_decision(tmp_path):
    """Preflight with flag on records a routing_decision."""
    from factory.runner import hooks
    flags_path = _write_flags(tmp_path, "learning_log: on\n")
    state_dir = str(tmp_path / "state" / "learn")

    result = hooks.main([
        "preflight",
        "--card", "test-010",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--data-class", "",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])
    assert result == 0

    # Verify the learning log was written.
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows = store.read_all()
    routing_rows = [r for r in rows if r.get("row_type") == "routing_decision"]
    assert len(routing_rows) >= 1
    assert routing_rows[-1].get("card") == "test-010"
    assert routing_rows[-1].get("engine") == "hermes"
    store.clear()


def test_hooks_integration_postflight_records_outcome(tmp_path):
    """Postflight with flag on records an outcome."""
    from factory.runner import hooks
    flags_path = _write_flags(tmp_path, "learning_log: on\ncircuit_breaker: off\n")
    state_dir = str(tmp_path / "state" / "learn")

    result = hooks.main([
        "postflight",
        "--card", "test-011",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--round", "1",
        "--tests-rc", "0",
        "--verdict", "APPROVE",
        "--wall-s", "30.0",
        "--reviewer", "claude",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])
    assert result == 0

    # Verify the learning log was written.
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows = store.read_all()
    outcome_rows = [r for r in rows if r.get("row_type") == "outcome"]
    assert len(outcome_rows) >= 1
    assert outcome_rows[-1].get("card") == "test-011"
    assert outcome_rows[-1].get("claude_verdict") == "APPROVE"
    assert outcome_rows[-1].get("provisional") == False  # Claude reviewer
    store.clear()


def test_hooks_integration_grok_provisional(tmp_path):
    """Postflight with Grok reviewer => provisional=True excluded from labeled."""
    from factory.runner import hooks
    flags_path = _write_flags(tmp_path, "learning_log: on\ncircuit_breaker: off\n")
    state_dir = str(tmp_path / "state" / "learn")

    # First, record a routing decision.
    hooks.main([
        "preflight",
        "--card", "test-012",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--data-class", "",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    # Then, record a Grok-provisional outcome.
    hooks.main([
        "postflight",
        "--card", "test-012",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--round", "1",
        "--tests-rc", "1",
        "--verdict", "NONE",
        "--wall-s", "60.0",
        "--reviewer", "grok",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    # Verify the outcome has provisional=True.
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows = store.read_all()
    outcome_rows = [r for r in rows if r.get("row_type") == "outcome"]
    grok_outcome = [r for r in outcome_rows if r.get("provisional") == True]
    assert len(grok_outcome) >= 1

    # Join to labeled: Grok-provisional excluded.
    labeled = join_to_labeled(rows)
    assert all(r.get("card") != "test-012" for r in labeled), \
        "Grok-provisional outcome should be excluded from labeled set"

    store.clear()


def test_hooks_full_path_claude_final(tmp_path):
    """Full path: preflight -> Claude outcome -> join_to_labeled includes the card."""
    from factory.runner import hooks
    flags_path = _write_flags(tmp_path, "learning_log: on\ncircuit_breaker: off\n")
    state_dir = str(tmp_path / "state" / "learn")

    # Record routing decision.
    hooks.main([
        "preflight",
        "--card", "test-013",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--data-class", "",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    # Record Claude outcome.
    hooks.main([
        "postflight",
        "--card", "test-013",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--round", "2",
        "--tests-rc", "0",
        "--verdict", "APPROVE",
        "--wall-s", "45.0",
        "--reviewer", "claude",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    # Join to labeled: Claude outcome should appear.
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows = store.read_all()
    labeled = join_to_labeled(rows)

    claude_labels = [r for r in labeled if r.get("card") == "test-013"]
    assert len(claude_labels) == 1
    assert claude_labels[0].get("claude_verdict") == "APPROVE"
    assert claude_labels[0].get("data_class") == ""  # non-class-P: all fields intact

    store.clear()


def test_hooks_integration_class_p_redacted(tmp_path):
    """Class-P cards: routing_decision redacted, outcome fully preserved."""
    from factory.runner import hooks
    flags_path = _write_flags(tmp_path, "learning_log: on\n")
    state_dir = str(tmp_path / "state" / "learn")

    # Record class-P routing decision.
    hooks.main([
        "preflight",
        "--card", "test-014",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--data-class", "class-P",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    # Record class-P outcome.
    hooks.main([
        "postflight",
        "--card", "test-014",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--round", "1",
        "--tests-rc", "0",
        "--verdict", "APPROVE",
        "--wall-s", "30.0",
        "--data-class", "class-P",
        "--reviewer", "claude",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows = store.read_all()
    routing_rows = [r for r in rows if r.get("row_type") == "routing_decision"]
    assert len(routing_rows) >= 1
    # Class-P redacted: only id-level fields
    assert set(routing_rows[-1].keys()) == {"row_type", "id", "ts", "card", "data_class"}

    outcome_rows = [r for r in rows if r.get("row_type") == "outcome"]
    assert len(outcome_rows) >= 1
    # Class-P outcome: all fields preserved (numeric/enum are safe).
    expected_out_keys = {"row_type", "id", "decision_id", "ts", "card",
                         "data_class", "tests_rc", "claude_verdict",
                         "provisional", "rounds", "wall_time_s", "tokens", "cost_usd"}
    assert set(outcome_rows[-1].keys()) == expected_out_keys

    store.clear()


def test_hooks_postflight_claude_reviewer_yields_false_provisional(tmp_path):
    """Explicit --reviewer claude yields provisional=False."""
    from factory.runner import hooks
    flags_path = _write_flags(tmp_path, "learning_log: on\ncircuit_breaker: off\n")
    state_dir = str(tmp_path / "state" / "learn")

    hooks.main([
        "preflight",
        "--card", "test-015",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--data-class", "",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    hooks.main([
        "postflight",
        "--card", "test-015",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--round", "1",
        "--tests-rc", "0",
        "--verdict", "APPROVE",
        "--wall-s", "30.0",
        "--reviewer", "claude",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows = store.read_all()
    outcome_rows = [r for r in rows if r.get("row_type") == "outcome"]
    assert outcome_rows[-1].get("provisional") == False


def test_hooks_integration_no_reviewer_is_provisional(tmp_path):
    """Without --reviewer, provisional=True (unknown reviewer)."""
    from factory.runner import hooks
    flags_path = _write_flags(tmp_path, "learning_log: on\ncircuit_breaker: off\n")
    state_dir = str(tmp_path / "state" / "learn")

    # Record routing decision.
    hooks.main([
        "preflight",
        "--card", "test-016",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--data-class", "",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    # Postflight WITHOUT --reviewer => provisional=True.
    hooks.main([
        "postflight",
        "--card", "test-016",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--round", "1",
        "--tests-rc", "0",
        "--verdict", "APPROVE",
        "--wall-s", "30.0",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows = store.read_all()
    outcome_rows = [r for r in rows if r.get("row_type") == "outcome"]
    assert len(outcome_rows) >= 1
    assert outcome_rows[-1].get("provisional") == True  # no reviewer => provisional


# ── 8. Non-class-P outcome preserves all fields ─────────────────────────

def test_non_class_p_outcome_has_all_fields():
    """Non-class-P outcome: all fields present (no redaction)."""
    rec = OutcomeRecord(
        decision_id="abc123", card="reg-001", data_class="",
        tests_rc=0, claude_verdict="APPROVE",
        provisional=False, rounds=2, wall_time_s=45.0,
        tokens=1000, cost_usd=0.01,
    )
    row = rec.to_row()
    expected = {"row_type", "id", "decision_id", "ts", "card",
                "data_class", "tests_rc", "claude_verdict",
                "provisional", "rounds", "wall_time_s", "tokens", "cost_usd"}
    assert set(row.keys()) == expected


# ── 9. Router route_coding and route write decision row when flag on ───

def test_router_coding_writes_decision_row(tmp_path):
    """When learning_log is on and kill switch is on, router.route_coding() forces local and writes a decision row."""
    from factory.breaker.router import Router
    from factory.breaker.breaker import CircuitBreaker
    flags_path = _write_flags(tmp_path, "learning_log: on\ncircuit_breaker: off\nkill_switch: on\n")
    state_dir = _tmp_state_dir(tmp_path)

    # Ensure state/learn directory exists (it's created lazily by the router).
    b = CircuitBreaker()
    router = Router(breaker=b, flags_path=flags_path, state_dir=state_dir)
    res = router.route_coding("card-100", preferred="grok", mode="off")
    assert res["applied_engine"] == "qwen_local"
    assert "kill switch" in res["reason"]

    # Verify the decision row was written.
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows = store.read_all()
    routing_rows = [r for r in rows if r.get("row_type") == "routing_decision"]
    assert len(routing_rows) >= 1
    assert routing_rows[-1].get("card") == "card-100"
    assert routing_rows[-1].get("engine") == "qwen_local"
    # Non-class-P: all fields preserved, including flags_snapshot.
    assert "flags_snapshot" in routing_rows[-1]
    assert routing_rows[-1].get("flags_snapshot") != {}  # flags_snapshot populated
    store.clear()


def test_router_review_writes_decision_row(tmp_path):
    """When learning_log is on, router.route() writes a decision row."""
    from factory.breaker.router import Router
    from factory.breaker.breaker import CircuitBreaker
    flags_path = _write_flags(tmp_path, "learning_log: on\ncircuit_breaker: off\n")
    state_dir = _tmp_state_dir(tmp_path)

    b = CircuitBreaker()
    router = Router(breaker=b, flags_path=flags_path, state_dir=state_dir)
    res = router.route("card-rev-1", mode="off")
    assert res["applied_engine"] == "claude"

    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows = store.read_all()
    routing_rows = [r for r in rows if r.get("row_type") == "routing_decision"]
    assert len(routing_rows) >= 1
    assert routing_rows[-1].get("card") == "card-rev-1"
    assert routing_rows[-1].get("engine") == "claude"
    assert "alternatives" in routing_rows[-1]
    assert "breaker_states" in routing_rows[-1]
    assert "flags_snapshot" in routing_rows[-1]
    store.clear()


def test_learning_log_off_router_noop_no_dir_created(tmp_path):
    """When learning_log is off, router.route() and route_coding() write nothing."""
    from factory.breaker.router import Router
    from factory.breaker.breaker import CircuitBreaker
    flags_path = _write_flags(tmp_path, "learning_log: off\n")
    # Do NOT pre-create state/learn directory.
    state_dir = str(tmp_path / "state" / "learn")

    b = CircuitBreaker()
    router = Router(breaker=b, flags_path=flags_path, state_dir=state_dir)
    res_code = router.route_coding("card-200", preferred="claude", mode="off")
    assert res_code["applied_engine"] == "claude"
    res_rev = router.route("card-201", mode="off")
    assert res_rev["applied_engine"] == "claude"

    # Verify no files or directories were created.
    learn_dir = Path(state_dir)
    assert not learn_dir.exists(), f"state_dir {state_dir} was unexpectedly created"
    decisions_file = os.path.join(state_dir, "decisions.jsonl")
    assert not os.path.exists(decisions_file)


def test_preflight_does_not_duplicate_router_decision(tmp_path):
    """When Router has already recorded a decision, preflight does not write a duplicate."""
    from factory.runner import hooks
    from factory.breaker.router import Router
    from factory.breaker.breaker import CircuitBreaker

    flags_path = _write_flags(tmp_path, "learning_log: on\ncircuit_breaker: off\n")
    state_dir = _tmp_state_dir(tmp_path)

    # 1. Router logs decision
    b = CircuitBreaker()
    router = Router(breaker=b, flags_path=flags_path, state_dir=state_dir)
    router.route("card-dup-1", mode="off")

    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows_after_router = store.read_all()
    assert len(rows_after_router) == 1
    assert rows_after_router[0].get("card") == "card-dup-1"

    # 2. Preflight hook runs for same card
    hooks.main([
        "preflight",
        "--card", "card-dup-1",
        "--worktree", str(tmp_path),
        "--engine", "claude",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    # Ensure no second routing_decision row was added
    rows_after_preflight = store.read_all()
    routing_rows = [r for r in rows_after_preflight if r.get("row_type") == "routing_decision"]
    assert len(routing_rows) == 1
    assert routing_rows[0]["id"] == rows_after_router[0]["id"]


def test_postflight_recovers_class_p_when_worktree_omitted(tmp_path):
    """When --worktree is omitted at postflight, class-P data_class is recovered from outcomes.json."""
    from factory.runner import hooks

    flags_path = _write_flags(tmp_path, "learning_log: on\ncircuit_breaker: off\n")
    state_dir = _tmp_state_dir(tmp_path)

    # 1. Preflight records with class-P
    hooks.main([
        "preflight",
        "--card", "card-p-recovery",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--data-class", "class-P",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    # 2. Postflight runs WITHOUT --worktree or --data-class
    hooks.main([
        "postflight",
        "--card", "card-p-recovery",
        "--engine", "hermes",
        "--round", "1",
        "--tests-rc", "0",
        "--verdict", "APPROVE",
        "--wall-s", "25.0",
        "--reviewer", "claude",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows = store.read_all()
    outcome_rows = [r for r in rows if r.get("row_type") == "outcome"]
    assert len(outcome_rows) == 1
    assert outcome_rows[0].get("data_class") == "class-P"


# ── 10. Review cleanup: preflight vs Router, re-runs, tokens/cost, lock ────

def test_preflight_first_router_second_no_duplicate(tmp_path):
    """#103: When preflight runs first and Router second, no duplicate decision row is created."""
    from factory.runner import hooks
    from factory.breaker.router import Router
    from factory.breaker.breaker import CircuitBreaker

    flags_path = _write_flags(tmp_path, "learning_log: on\ncircuit_breaker: off\n")
    state_dir = _tmp_state_dir(tmp_path)

    # 1. Preflight hook runs first
    hooks.main([
        "preflight",
        "--card", "card-pfirst-1",
        "--worktree", str(tmp_path),
        "--engine", "claude",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows_after_pf = store.read_all()
    assert len(rows_after_pf) == 1
    pf_id = rows_after_pf[0]["id"]

    # 2. Router runs second for same card
    b = CircuitBreaker()
    router = Router(breaker=b, flags_path=flags_path, state_dir=state_dir)
    router.route("card-pfirst-1", mode="off")

    rows_after_router = store.read_all()
    routing_rows = [r for r in rows_after_router if r.get("row_type") == "routing_decision"]
    assert len(routing_rows) == 1
    assert routing_rows[0]["id"] == pf_id


def test_decision_refreshed_on_rerun(tmp_path):
    """#103: When a card is re-run after an outcome, a fresh decision row is created."""
    from factory.runner import hooks

    flags_path = _write_flags(tmp_path, "learning_log: on\ncircuit_breaker: off\n")
    state_dir = _tmp_state_dir(tmp_path)
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)

    # Run 1: Preflight + Postflight
    hooks.main([
        "preflight",
        "--card", "card-rerun-1",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])
    hooks.main([
        "postflight",
        "--card", "card-rerun-1",
        "--engine", "hermes",
        "--round", "1",
        "--tests-rc", "0",
        "--verdict", "APPROVE",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    rows1 = store.read_all()
    assert len(rows1) == 2
    dec1_id = rows1[0]["id"]
    out1_id = rows1[1]["decision_id"]
    assert out1_id == dec1_id

    # Run 2 (Re-run): Preflight + Postflight
    hooks.main([
        "preflight",
        "--card", "card-rerun-1",
        "--worktree", str(tmp_path),
        "--engine", "hermes",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])
    hooks.main([
        "postflight",
        "--card", "card-rerun-1",
        "--engine", "hermes",
        "--round", "2",
        "--tests-rc", "0",
        "--verdict", "APPROVE",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    rows2 = store.read_all()
    dec_rows = [r for r in rows2 if r.get("row_type") == "routing_decision"]
    out_rows = [r for r in rows2 if r.get("row_type") == "outcome"]
    assert len(dec_rows) == 2
    assert len(out_rows) == 2

    # Fresh decision row created with different id
    assert dec_rows[1]["id"] != dec_rows[0]["id"]
    # Second outcome joined to second decision
    assert out_rows[1]["decision_id"] == dec_rows[1]["id"]


def test_postflight_accepts_tokens_and_cost_usd_cli_options(tmp_path):
    """#104: Postflight accepts optional --tokens and --cost-usd CLI options."""
    from factory.runner import hooks

    flags_path = _write_flags(tmp_path, "learning_log: on\ncircuit_breaker: off\n")
    state_dir = _tmp_state_dir(tmp_path)

    hooks.main([
        "preflight",
        "--card", "card-tokens-1",
        "--worktree", str(tmp_path),
        "--engine", "claude",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])
    hooks.main([
        "postflight",
        "--card", "card-tokens-1",
        "--engine", "claude",
        "--round", "1",
        "--tests-rc", "0",
        "--verdict", "APPROVE",
        "--wall-s", "15.0",
        "--tokens", "1250",
        "--cost-usd", "0.0375",
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])

    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)
    rows = store.read_all()
    outcome_rows = [r for r in rows if r.get("row_type") == "outcome"]
    assert len(outcome_rows) == 1
    assert outcome_rows[0]["tokens"] == 1250
    assert outcome_rows[0]["cost_usd"] == pytest.approx(0.0375)


def test_outcomes_json_locked_and_atomic(tmp_path):
    """#106: outcomes.json is saved atomically with file lock."""
    flags_path = _write_flags(tmp_path, "learning_log: on\n")
    state_dir = _tmp_state_dir(tmp_path)
    store = DecisionStore(flags_path=flags_path, state_dir=state_dir)

    store.record_routing_decision(
        card="card-lock-test",
        data_class="O",
        engine="claude",
        alternatives=["grok"],
        confidence=1.0,
    )

    outcomes_file = Path(state_dir) / "outcomes.json"
    assert outcomes_file.exists()
    data = json.loads(outcomes_file.read_text())
    assert len(data) == 1
    assert data[0]["card"] == "card-lock-test"

    # Temporary files are cleaned up after atomic replace
    tmp_files = list(Path(state_dir).glob("outcomes.json.tmp.*"))
    assert len(tmp_files) == 0
