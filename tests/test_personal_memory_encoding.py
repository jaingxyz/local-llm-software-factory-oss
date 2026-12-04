"""Tests: non-UTF-8 files handled gracefully, .git skipped."""
from __future__ import annotations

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


def test_non_utf8_file_read_gracefully(tmp_path):
    """Files with invalid UTF-8 bytes must not crash read_entry."""
    root = _make_fake_tree(tmp_path)
    # Write a file with non-UTF-8 bytes
    binary_file = root / "notes" / "binary.txt"
    binary_file.write_bytes(b"\xff\xfe\x80\x81garvis")

    flags = _make_ro_flags(tmp_path)
    gm = PersonalMemory(root=str(root), flags_path=str(flags))

    # Must not raise; returns replaced content
    content = gm.read_entry("notes/binary.txt")
    assert isinstance(content, str)
    # The replaced character should appear (replacement char U+FFFD)
    assert "\ufffd" in content


def test_non_utf8_in_search_does_not_crash(tmp_path):
    """search must not crash when encountering non-UTF-8 files."""
    root = _make_fake_tree(tmp_path)
    binary_file = root / "notes" / "binary.txt"
    binary_file.write_bytes(b"\xff\xfe\x80\x81garvis")

    flags = _make_ro_flags(tmp_path)
    gm = PersonalMemory(root=str(root), flags_path=str(flags))

    # Must not raise
    matches = gm.search("garvis")
    assert isinstance(matches, list)


def test_git_dir_skipped_in_list(tmp_path):
    """list_entries must skip .git directories and their contents."""
    root = _make_fake_tree(tmp_path)
    # Also create a docs dir so we have 2 top-level files
    (root / "docs").mkdir()
    (root / "docs" / "b.txt").write_text("docs content here")

    git_dir = root / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("core=true")
    (git_dir / "objects").mkdir()
    (git_dir / "objects" / "pack").write_text("packfile")

    flags = _make_ro_flags(tmp_path)
    gm = PersonalMemory(root=str(root), flags_path=str(flags))

    files = gm.list_entries("")
    # Should list a.txt and b.txt but NOT .git/* files
    for f in files:
        assert ".git" not in f, f".git content leaked: {f}"
    assert len(files) == 2
    names = {Path(f).name for f in files}
    assert names == {"a.txt", "b.txt"}
    names = {Path(f).name for f in files}
    assert names == {"a.txt", "b.txt"}
