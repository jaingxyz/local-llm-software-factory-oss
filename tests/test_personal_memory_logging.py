"""Tests: search query text is NEVER logged."""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from factory.memory.personal_memory import PersonalMemory


def _make_fake_tree(tmp_path: Path) -> Path:
    root = tmp_path / "garvis-fake"
    notes = root / "notes"
    notes.mkdir(parents=True)
    (notes / "a.txt").write_text("hello world")
    return root


def _make_ro_flags(tmp_path: Path) -> Path:
    p = tmp_path / "garvis_flags.yaml"
    p.write_text("personal_memory: readonly\n")
    return p


def test_query_not_in_logs(caplog, tmp_path):
    """The search query string must never appear in captured logs."""
    caplog.set_level(logging.INFO, logger="factory.memory.personal_memory")
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = PersonalMemory(root=str(root), flags_path=str(flags))

    # Search with a distinctive query
    gm.search("MY_SECRET_QUERY_xyz")

    recorded_text = caplog.text
    assert "MY_SECRET_QUERY_xyz" not in recorded_text, (
        "Search query text leaked into logs!"
    )
    # Verify the log line exists but doesn't contain the query
    assert any("search: found" in line for line in caplog.messages), (
        "Expected search log message not found."
    )


def test_query_not_in_logs_multiple_searches(caplog, tmp_path):
    """Multiple searches with different queries must never leak query text."""
    caplog.set_level(logging.INFO, logger="factory.memory.personal_memory")
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = PersonalMemory(root=str(root), flags_path=str(flags))

    queries = ["alpha_123", "beta_456!", "gamma#789"]
    for q in queries:
        gm.search(q)

    recorded_text = caplog.text
    for q in queries:
        assert q not in recorded_text, (
            f"Query '{q}' leaked into logs!"
        )
