"""Tests for factory/learn/card_memory.py — running card history and PR comments."""
import json
from factory.learn.card_memory import (
    Finding,
    format_card_memory,
    get_card_memory,
    post_pr_checklist,
)


def test_card_memory_from_pr_comments(tmp_path):
    card = "test-card-1"
    state_dir = tmp_path / "state"

    pr_comments = {
        "comments": [
            {
                "body": (
                    "**claude review (factory r1, engine=hermes, tests rc=1) — verdict: CHANGES REQUESTED**\n\n"
                    "1. BLOCKING: `factory/foo.py:10` - tests writing into real state\n"
                    "2. MAJOR: `factory/bar.py:20` - wrong arg order\n"
                )
            },
            {
                "body": (
                    "**claude review (factory r2, engine=strands, tests rc=0) — verdict: APPROVE**\n\n"
                    "Confirmed fixed: r1-f1 and r1-f2 addressed.\n"
                )
            },
        ]
    }

    def fake_gh_runner(args):
        assert "gh" in args
        return json.dumps(pr_comments)

    memory = get_card_memory(card, state_dir=str(state_dir), gh_runner=fake_gh_runner)

    # Verify open findings section is first
    assert memory.startswith(f"# Card Memory: {card}")
    assert "## Open / Actionable Findings" in memory
    assert "## Fixed Findings" in memory
    assert "[fixed] [r1-f1] BLOCKING" in memory
    assert "[fixed] [r1-f2] MAJOR" in memory
    assert "Round 1 | engine: hermes | reviewer: claude" in memory
    assert "Round 2 | engine: strands | reviewer: claude" in memory

    # Verify cache file was written
    cache_file = state_dir / "cards" / f"{card}.md"
    assert cache_file.exists()
    assert cache_file.read_text() == memory


def test_card_memory_offline_fallback_and_open_first(tmp_path):
    card = "offline-card"
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    state_dir = tmp_path / "state"

    (jobs_dir / f"{card}.r1.status").write_text("done engine=hermes tests=1 verdict=CHANGES REQUESTED")
    (jobs_dir / f"{card}.r1.tests.log").write_text("1 failed, 10 passed")
    (jobs_dir / f"{card}.r1.review.md").write_text(
        "1. BLOCKING: `factory/a.py:15` - unhandled exception\n"
        "2. MINOR: `factory/b.py:30` - missing docstring\n"
        "VERDICT: CHANGES REQUESTED"
    )

    # Offline runner raises exception
    def failing_gh(args):
        raise RuntimeError("offline / gh not found")

    memory = get_card_memory(card, jobs_dir=str(jobs_dir), state_dir=str(state_dir), gh_runner=failing_gh)

    # Open findings must be first and contain unhandled exception
    open_idx = memory.index("## Open / Actionable Findings")
    fixed_idx = memory.index("## Fixed Findings")
    assert open_idx < fixed_idx
    assert "[open] [r1-f1] BLOCKING factory/a.py:15" in memory


def test_card_memory_size_cap_truncation():
    # Construct many findings and rounds to exceed 4000 chars
    findings = [
        Finding(id=f"r1-f{i}", round=1, severity="BLOCKING", location=f"pkg/mod{i}.py:{i}", description="A"*80, status="open")
        for i in range(10)
    ]
    # Add many fixed findings
    findings.extend([
        Finding(id=f"r1-f{i}", round=1, severity="MINOR", location=f"pkg/fix{i}.py:{i}", description="B"*80, status="fixed")
        for i in range(50)
    ])

    formatted = format_card_memory("big-card", [], findings)
    assert len(formatted) <= 4000
    # Open findings preserved at top
    assert "[open] [r1-f0] BLOCKING" in formatted
    assert "[truncated to 4k cap]" in formatted


def test_post_pr_checklist(tmp_path):
    card = "check-card"
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    (jobs_dir / f"{card}.r1.status").write_text("done engine=hermes tests=0 verdict=APPROVE")
    (jobs_dir / f"{card}.r1.review.md").write_text("1. MINOR: `f.py:1` - typo\nVERDICT: APPROVE")

    calls = []
    def spy_gh(args):
        calls.append(args)
        if "view" in args:
            raise RuntimeError("fallback to offline")
        return "ok"

    res = post_pr_checklist(card, jobs_dir=str(jobs_dir), gh_runner=spy_gh)
    assert res is True
    assert any("comment" in call for call in calls)


def test_card_memory_negation_not_marked_fixed(tmp_path):
    card = "negation-card"
    comments = {
        "comments": [
            {"body": "**claude review (factory r1, engine=hermes, tests rc=1) — verdict: CHANGES REQUESTED**\n\n1. BLOCKING: `f.py:1` - err"},
            {"body": "**claude review (factory r2, engine=hermes, tests rc=1) — verdict: CHANGES REQUESTED**\n\n- r1-f1: NOT fixed, still err"},
        ]
    }
    mem = get_card_memory(card, state_dir=str(tmp_path), gh_runner=lambda args: json.dumps(comments))
    assert "[open] [r1-f1]" in mem
    assert "Reviewers: For each open finding above" in mem


def test_post_pr_checklist_empty_comments_falls_back(tmp_path):
    card = "c-empty"
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    (jobs_dir / f"{card}.r1.status").write_text("done engine=hermes tests=0 verdict=APPROVE")
    (jobs_dir / f"{card}.r1.review.md").write_text("1. MAJOR: `f.py:1` - bug\nVERDICT: CHANGES REQUESTED")
    calls = []
    res = post_pr_checklist(
        card,
        jobs_dir=str(jobs_dir),
        gh_runner=lambda args: calls.append(args) or ('{"comments": []}' if "view" in args else "ok"),
    )
    assert res is True
    comment_call = [c for c in calls if "comment" in c][0]
    assert "r1-f1" in comment_call[comment_call.index("--body") + 1]
