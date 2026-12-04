"""Tests for factory/learn/history.py — parsing card outcomes."""
import json
import os
from factory.learn.history import parse_history, _classify_card_kind, _extract_blocker_categories


def test_classify_card_kind_and_blockers():
    kind = _classify_card_kind("factory-21", ["factory/runner/auto_recovery.py"], ["recovery"])
    assert kind == "runner"
    kind_learn = _classify_card_kind("factory-23", ["factory/learn/history.py"], ["learn"])
    assert kind_learn == "learn"

    cats = _extract_blocker_categories(
        "1. BLOCKING: tests writing into real state in tests/test_foo.py\n"
        "2. MAJOR: wrong arg order when calling runner hook\n"
        "3. MINOR: malformed scripts in ops/hermes"
    )
    assert "tests writing into real state" in cats
    assert "wrong arg order" in cats
    # MINOR findings should not be counted as blockers
    assert "malformed scripts" not in cats


def test_extract_blocker_categories_no_false_positives():
    clean_approve = (
        "Summary: All tests pass. Factory flags must stay off. tmp_path used correctly.\n"
        "Major changes look solid.\n"
        "VERDICT: APPROVE"
    )
    assert _extract_blocker_categories(clean_approve) == []


def test_parse_history_full(tmp_path):
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()

    # Create task spec
    task_file = tasks_dir / "card-1.md"
    task_file.write_text("Card card-1. Data class: O. Files: factory/runner/hooks.py, tests/test_hooks.py")

    # Round 1: failed empty round
    (jobs_dir / "card-1.r1.status").write_text("failed empty round engine=hermes rc=0")
    (jobs_dir / "card-1.r1.tests.log").write_text("1 failed, 5 passed in 0.2s")
    (jobs_dir / "card-1.r1.review.md").write_text(
        "1. BLOCKING: tests writing into real state\nVERDICT: CHANGES REQUESTED"
    )

    # Round 2: approved
    (jobs_dir / "card-1.r2.status").write_text("done engine=strands tests=0 verdict=APPROVE")
    (jobs_dir / "card-1.r2.tests.log").write_text("6 passed in 0.2s")
    (jobs_dir / "card-1.r2.review.md").write_text("All findings resolved.\nVERDICT: APPROVE")

    # Decisions log
    decisions_file = state_dir / "decisions.jsonl"
    decisions_file.write_text(
        json.dumps({"row_type": "routing_decision", "card": "card-1", "engine": "hermes", "data_class": "class-O"}) + "\n"
        + json.dumps({"row_type": "outcome", "card": "card-1", "rounds": 2, "claude_verdict": "APPROVE"}) + "\n"
    )

    history = parse_history(
        jobs_dir=str(jobs_dir),
        decisions_path=str(decisions_file),
        tasks_dir=str(tasks_dir),
        state_dir=str(state_dir),
    )

    assert "card-1" in history
    rec = history["card-1"]
    assert rec.card == "card-1"
    assert rec.data_class == "class-O"
    assert rec.card_kind == "runner"
    assert rec.engine_per_round[1] == "hermes"
    assert rec.engine_per_round[2] == "strands"
    assert rec.rounds_to_merge == 2
    assert rec.empty_rounds == 1
    assert rec.claude_verdict == "APPROVE"
    assert "tests writing into real state" in rec.blocker_categories
    assert rec.test_counts["r2"]["passed"] == 6
