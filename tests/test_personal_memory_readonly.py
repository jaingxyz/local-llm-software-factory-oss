"""Tests: per-call flag check (readonly guard on every method call)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from factory.memory.personal_memory import (
    PersonalMemory,
    PersonalMemoryError,
)


def _make_fake_tree(tmp_path: Path) -> Path:
    root = tmp_path / "garvis-fake"
    notes = root / "notes"
    docs = root / "docs"
    notes.mkdir(parents=True)
    docs.mkdir(parents=True)
    (notes / "a.txt").write_text("hello world")
    (docs / "b.txt").write_text("docs content here")
    return root


def _make_ro_flags(tmp_path: Path) -> Path:
    p = tmp_path / "garvis_flags.yaml"
    p.write_text("personal_memory: readonly\n")
    return p


def _make_off_flags(tmp_path: Path) -> Path:
    p = tmp_path / "garvis_flags.yaml"
    p.write_text("personal_memory: off\n")
    return p


def test_list_entries_raises_when_flag_off(tmp_path):
    """list_entries must raise RuntimeError when flag is off."""
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = PersonalMemory(root=str(root), flags_path=str(flags))
    # Flip the flag file to 'off' — next call should raise
    flags.write_text("personal_memory: off\n")
    with pytest.raises(RuntimeError, match="personal_memory flag is off"):
        gm.list_entries("")


def test_read_entry_raises_when_flag_off(tmp_path):
    """read_entry must raise RuntimeError when flag is off."""
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = PersonalMemory(root=str(root), flags_path=str(flags))
    # First call works (flag is readonly)
    gm.read_entry("notes/a.txt")
    # Flip to off
    flags.write_text("personal_memory: off\n")
    with pytest.raises(RuntimeError, match="personal_memory flag is off"):
        gm.read_entry("notes/a.txt")


def test_search_raises_when_flag_off(tmp_path):
    """search must raise RuntimeError when flag is off."""
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = PersonalMemory(root=str(root), flags_path=str(flags))
    # First call works
    gm.search("hello")
    # Flip to off
    flags.write_text("personal_memory: off\n")
    with pytest.raises(RuntimeError, match="personal_memory flag is off"):
        gm.search("hello")
