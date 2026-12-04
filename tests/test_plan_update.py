"""Tests for factory.docs.plan_update — the Current plan Done-line helper."""
from __future__ import annotations

from pathlib import Path

import pytest

from factory.docs import plan_update as pu
from factory.docs.cli import cli

SAMPLE = """# Title

## 5. Stage-by-stage milestone plan

### Current plan (updated 2026-11-30, America/Los_Angeles)

**Goal.** A factory anyone can install fresh.

**Done (30 Nov 2026, America/Los_Angeles).**
- Local-only review path (PR #181).
- Setup builder profile (PR #182).

**Next (in order).**
- Start the test VM on demand.

**Milestone.** Fresh-install retest.

### Status at a glance

| Stage | Status |
| ----- | ------ |
| S1 | done |
"""


def test_current_plan_span_stops_at_next_heading():
    start, end = pu.current_plan_span(SAMPLE)
    lines = SAMPLE.splitlines()
    assert lines[start].startswith("### Current plan")
    assert lines[end].startswith("### Status at a glance")
    assert "Fresh-install retest" in "\n".join(lines[start:end])
    assert "| S1 | done |" not in "\n".join(lines[start:end])


def test_append_done_inserts_before_next_and_is_idempotent():
    once = pu.append_done(SAMPLE, "Default local-factory skill", pr="184")
    assert "- Default local-factory skill (PR #184)" in once
    # Stays above Next
    done_at = once.index("- Default local-factory skill (PR #184)")
    next_at = once.index("**Next (in order).**")
    assert done_at < next_at
    twice = pu.append_done(once, "Default local-factory skill", pr="184")
    assert twice == once


def test_append_done_rejects_missing_section():
    with pytest.raises(ValueError, match="Current plan"):
        pu.append_done("# no plan here\n", "something")
    with pytest.raises(ValueError, match="\\*\\*Done\\*\\*"):
        pu.append_done("### Current plan\n\n**Goal.** x\n", "something")


def test_cli_dry_run_and_write(tmp_path):
    doc = tmp_path / "plan.md"
    doc.write_text(SAMPLE)
    assert cli(["plan-update", "--item", "Stuck-tests fix", "--pr", "185",
                "--file", str(doc), "--dry-run"]) == 0
    assert doc.read_text() == SAMPLE
    assert cli(["plan-update", "--item", "Stuck-tests fix", "--pr", "185",
                "--file", str(doc)]) == 0
    text = doc.read_text()
    assert "- Stuck-tests fix (PR #185)" in text
    # already present is success
    assert cli(["plan-update", "--item", "Stuck-tests fix", "--pr", "185",
                "--file", str(doc)]) == 0


def test_cli_missing_file_is_error(tmp_path):
    assert cli(["plan-update", "--item", "x", "--file", str(tmp_path / "nope.md")]) == 2
