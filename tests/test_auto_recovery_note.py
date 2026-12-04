"""Tests: note writing and content."""
import os
from pathlib import Path

from factory.runner.auto_recovery import (
    RecoveryPlan,
    write_note,
    _build_note_content,
    _extract_findings,
    _filter_secrets,
)


def _make_plan(
    card: str = "card-020",
    prev: int = 2,
    status: str = "aborted",
    review_findings: str = "BLOCKING: import missing\nMAJOR: fix config\n",
) -> RecoveryPlan:
    return RecoveryPlan(
        card=card,
        prev_round=prev,
        next_round=prev + 1,
        engine="strands",
        stall_status=status,
        last_log_lines="ERROR: max tokens exceeded\n",
        review_findings=review_findings,
    )


def test_write_note_creates_file(tmp_path):
    """write_note creates a .note file and returns its path."""
    jobs_dir = str(tmp_path / "jobs")
    state_dir = str(tmp_path / "learn")
    os.makedirs(jobs_dir, exist_ok=True)
    plan = _make_plan()
    note_path = write_note(plan, jobs_dir, jobs_dir, state_dir=state_dir)
    assert os.path.exists(note_path)
    assert note_path.endswith(".note")


def test_note_contains_card_and_round(tmp_path):
    """Note file contains the card ID and round number."""
    jobs_dir = str(tmp_path / "jobs")
    state_dir = str(tmp_path / "learn")
    os.makedirs(jobs_dir, exist_ok=True)
    plan = _make_plan(card="card-x", prev=5)
    write_note(plan, jobs_dir, jobs_dir, state_dir=state_dir)
    note_path = os.path.join(jobs_dir, "card-x.r6.note")
    with open(note_path) as f:
        content = f.read()
    assert "card-x" in content
    assert "6" in content


def test_note_contains_stall_reason(tmp_path):
    """Note file contains the stall status and log lines."""
    jobs_dir = str(tmp_path / "jobs")
    state_dir = str(tmp_path / "learn")
    os.makedirs(jobs_dir, exist_ok=True)
    plan = _make_plan(status="watchdog-timeout")
    write_note(plan, jobs_dir, jobs_dir, state_dir=state_dir)
    note_path = os.path.join(jobs_dir, "card-020.r3.note")
    with open(note_path) as f:
        content = f.read()
    assert "watchdog-timeout" in content


def test_note_contains_instructions(tmp_path):
    """Note file contains small-edit instructions."""
    jobs_dir = str(tmp_path / "jobs")
    state_dir = str(tmp_path / "learn")
    os.makedirs(jobs_dir, exist_ok=True)
    plan = _make_plan()
    write_note(plan, jobs_dir, jobs_dir, state_dir=state_dir)
    note_path = os.path.join(jobs_dir, "card-020.r3.note")
    with open(note_path) as f:
        content = f.read()
    assert "small files" in content.lower()
    assert "small pieces" in content.lower()
    assert "split" in content.lower()


def test_note_contains_review_findings(tmp_path):
    """Note file contains Claude's review findings."""
    jobs_dir = str(tmp_path / "jobs")
    state_dir = str(tmp_path / "learn")
    os.makedirs(jobs_dir, exist_ok=True)
    plan = _make_plan(review_findings="1. **BLOCKING:** missing import\n")
    write_note(plan, jobs_dir, jobs_dir, state_dir=state_dir)
    note_path = os.path.join(jobs_dir, "card-020.r3.note")
    with open(note_path) as f:
        content = f.read()
    assert "BLOCKING" in content


def test_extract_findings_numbered_markdown():
    """Extracts findings matching 1. **BLOCKING:** and filters secrets."""
    review_text = (
        "Summary of review\n"
        "1. **BLOCKING:** fix import missing\n"
        "2. **MAJOR:** split big tests (secret: api_key=12345)\n"
        "3. **MINOR:** cleanup comments\n"
    )
    findings = _extract_findings(review_text)
    assert "BLOCKING" in findings
    assert "MAJOR" not in findings  # filtered due to secret on that line
    assert "MINOR" in findings
    assert "12345" not in findings
    assert "[FILTERED]" in findings


def test_extract_findings_preserves_sub_bullets():
    """Extracts findings along with their indented sub-bullets."""
    review_text = (
        "Here is the review:\n"
        "1. **BLOCKING:** Missing import in module\n"
        "   - Line 42 in foo.py references Bar which is undefined\n"
        "   - Add import statement at top\n"
        "2. **MAJOR:** Big file split required\n"
        "   - Split test suite into files under 150 lines\n"
        "General summary: a minor formatting note was also mentioned here.\n"
    )
    findings = _extract_findings(review_text)
    assert "BLOCKING" in findings
    assert "Line 42 in foo.py" in findings
    assert "Add import statement" in findings
    assert "MAJOR" in findings
    assert "Split test suite into files" in findings
    assert "General summary" not in findings


def test_extract_findings_ignores_lowercase_ordinary_words():
    """Lowercase words like 'minor' or 'blocking' are not treated as severity findings."""
    review_with_real = (
        "1. **BLOCKING:** Real blocker\n"
        "   - Details on the blocker\n"
        "Some paragraph mentioning minor adjustments:\n"
        "- minor fix for typos\n"
        "- blocking queue used\n"
    )
    findings = _extract_findings(review_with_real)
    assert "BLOCKING" in findings
    assert "Real blocker" in findings
    assert "minor fix" not in findings
    assert "blocking queue" not in findings

