"""Tests verifying state isolation during test runs.

Ensures that default state paths do not pollute the repository's real state/
directory when flags are enabled.
"""
from __future__ import annotations

import os
from pathlib import Path

from factory.flags import REPO_ROOT
from factory.learn.decisions import (
    record_routing_decision,
    record_outcome,
)
from factory.s0 import langfuse_scores
from factory.runner import stall
from factory.breaker.router import Router


def test_default_state_paths_point_to_temp_dir():
    import factory.learn.decisions as d
    repo_state = os.path.join(REPO_ROOT, "state")
    assert not d._DEFAULT_STATE_DIR.startswith(repo_state)
    assert not langfuse_scores.SPOOL.startswith(repo_state)
    assert not stall._DEFAULT_STATE_DIR.startswith(repo_state)


def test_decisions_and_outcomes_do_not_touch_repo_state():
    repo_decisions = os.path.join(REPO_ROOT, "state", "learn", "decisions.jsonl")
    repo_outcomes = os.path.join(REPO_ROOT, "state", "learn", "outcomes.json")
    decisions_before = Path(repo_decisions).read_text() if os.path.exists(repo_decisions) else None
    outcomes_before = Path(repo_outcomes).read_text() if os.path.exists(repo_outcomes) else None

    record_routing_decision(
        card="test-iso-1",
        engine="hermes",
        data_class="class-O",
        flags_path=None,
        state_dir=None,
    )
    if decisions_before is None:
        assert not os.path.exists(repo_decisions)
    else:
        assert Path(repo_decisions).read_text() == decisions_before
        assert "test-iso-1" not in decisions_before

    record_outcome(
        card="test-iso-1",
        engine="hermes",
        data_class="class-O",
        verdict="APPROVE",
        tests_rc=0,
        rounds=1,
        wall_time_s=1.0,
        flags_path=None,
        state_dir=None,
    )
    if outcomes_before is None:
        assert not os.path.exists(repo_outcomes)
    else:
        assert Path(repo_outcomes).read_text() == outcomes_before
        assert "test-iso-1" not in outcomes_before


def test_router_route_does_not_touch_repo_state():
    repo_decisions = os.path.join(REPO_ROOT, "state", "learn", "decisions.jsonl")
    decisions_before = Path(repo_decisions).read_text() if os.path.exists(repo_decisions) else None
    router = Router()
    router.route("test-iso-router-card", mode="off")
    if decisions_before is None:
        assert not os.path.exists(repo_decisions)
    else:
        assert Path(repo_decisions).read_text() == decisions_before
        assert "test-iso-router-card" not in decisions_before


def test_stall_state_does_not_touch_repo_state():
    repo_stall_file = os.path.join(REPO_ROOT, "state", "stall", "test-iso-card.json")
    path = stall._stale_state_path("test-iso-card")
    assert not path.startswith(os.path.join(REPO_ROOT, "state"))
    assert not os.path.exists(repo_stall_file)


def test_langfuse_spool_does_not_touch_repo_state(monkeypatch):
    for k in list(os.environ):
        if k.startswith("LANGFUSE_"):
            monkeypatch.delenv(k, raising=False)
    repo_spool = os.path.join(REPO_ROOT, "state", "langfuse-spool.jsonl")
    spool_before = Path(repo_spool).read_text() if os.path.exists(repo_spool) else None
    card_result = langfuse_scores.CardResult(
        card_id="test-iso-card",
        trace_id="card-test-iso-card",
        ci_result="pass",
        claude_verdict="APPROVE",
        fix_rounds=1,
        wall_time_s=1.0,
        tokens=0,
        cost_usd=0.0,
        engine="hermes",
    )
    res = langfuse_scores.emit(card_result, env={})
    assert res == "spooled"
    if spool_before is None:
        assert not os.path.exists(repo_spool)
    else:
        assert Path(repo_spool).read_text() == spool_before
        assert "test-iso-card" not in spool_before
