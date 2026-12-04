"""Tests for PersonalMemory — S6 read-only adapter for ~/code/garvis-memory.

Rules:
- Use ONLY a tmp_path fake memory tree — NEVER read the real ~/code/garvis-memory.
- Flag off => raises RuntimeError.
- Engine=agy / cloud => PermissionError.
- Path traversal and symlink escape refused (PersonalMemoryError).
- No write methods exist on PersonalMemory.
- Content absent from logs (caplog).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest


_FACTORIES_DIR = str(Path(__file__).resolve().parent)
if _FACTORIES_DIR not in sys.path:
    sys.path.insert(0, _FACTORIES_DIR)

from factory.memory.personal_memory import (
    PersonalMemory,
    PersonalMemoryError,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_fake_tree(tmp_path: Path) -> Path:
    """Build a minimal fake garvis-memory tree: root/notes/a.txt root/docs/b.txt."""
    root = tmp_path / "garvis-fake"
    notes = root / "notes"
    docs = root / "docs"
    notes.mkdir(parents=True)
    docs.mkdir(parents=True)
    (notes / "a.txt").write_text("hello world")
    (docs / "b.txt").write_text("docs content here")
    return root


def _make_ro_flags(tmp_path: Path) -> Path:
    """Write a tiny factory-flags.yaml with personal_memory: readonly."""
    p = tmp_path / "garvis_flags.yaml"
    p.write_text("personal_memory: readonly\n")
    return p


def _make_off_flags(tmp_path: Path) -> Path:
    """Write a tiny factory-flags.yaml with personal_memory: off."""
    p = tmp_path / "garvis_flags.yaml"
    p.write_text("personal_memory: off\n")
    return p


def _make_gm(root: Path, flags_path: Path, engine: str = "hermes") -> PersonalMemory:
    """Build a PersonalMemory, pointing at a flags file with 'readonly'."""
    return PersonalMemory(root=str(root), engine=engine, flags_path=str(flags_path))


# =============================================================================
# Flag off => raises RuntimeError
# =============================================================================


def test_flag_off_raises(tmp_path):
    """When flag is off, constructor raises RuntimeError."""
    root = _make_fake_tree(tmp_path)
    flags = _make_off_flags(tmp_path)
    with pytest.raises(RuntimeError, match="personal_memory flag is off"):
        PersonalMemory(root=str(root), flags_path=str(flags))


# =============================================================================
# Engine guard: agy / cloud => PermissionError
# =============================================================================


def test_engine_agy_raises_permission_error(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    with pytest.raises(PermissionError, match="refuses engine"):
        PersonalMemory(root=str(root), engine="agy", flags_path=str(flags))


def test_engine_cloud_raises_permission_error(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    with pytest.raises(PermissionError, match="refuses engine"):
        PersonalMemory(root=str(root), engine="cloud", flags_path=str(flags))


def test_engine_strands_allowed(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags, engine="strands")
    assert gm.root == root.resolve()


# =============================================================================
# Path traversal / symlink escape refused
# =============================================================================


def test_path_traversal_refused(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    with pytest.raises(PersonalMemoryError):
        gm.read_entry("../factory-flags.yaml")


def test_subdir_traversal_refused(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    with pytest.raises(PersonalMemoryError):
        gm.list_entries("../..")


def test_symlink_escape_refused(tmp_path):
    """Symlink inside root that points outside root is refused."""
    root = _make_fake_tree(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top secret")

    # Create a symlink inside root that points outside
    link = root / "link_to_outside"
    link.symlink_to(outside / "secret.txt")

    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    with pytest.raises(PersonalMemoryError):
        gm.read_entry("link_to_outside")


def test_nonexistent_entry_raises(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    with pytest.raises(PersonalMemoryError, match="does not exist"):
        gm.read_entry("no/such/file.txt")


# =============================================================================
# Normal read operations
# =============================================================================


def test_list_entries_returns_files(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    files = gm.list_entries("")
    assert len(files) == 2
    names = {Path(f).name for f in files}
    assert names == {"a.txt", "b.txt"}


def test_list_entries_subdir(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    files = gm.list_entries("notes")
    assert len(files) == 1
    assert files[0].endswith("notes/a.txt")


def test_list_entries_nonexistent_subdir(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    files = gm.list_entries("does_not_exist")
    assert files == []


def test_read_entry(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    content = gm.read_entry("notes/a.txt")
    assert content == "hello world"


def test_read_entry_subdir_file(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    content = gm.read_entry("docs/b.txt")
    assert "docs content here" in content


def test_read_entry_directory_raises(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    with pytest.raises(PersonalMemoryError, match="is a directory"):
        gm.read_entry("notes")


# =============================================================================
# Search
# =============================================================================


def test_search_finds_matching_files(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    matches = gm.search("hello")
    assert len(matches) == 1
    assert matches[0].endswith("notes/a.txt")


def test_search_case_insensitive(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    matches = gm.search("HELLO")
    assert len(matches) == 1


def test_search_no_match(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    matches = gm.search("zzzzzzz_not_here")
    assert matches == []


def test_search_respects_limit(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    matches = gm.search("o", limit=1)
    assert len(matches) <= 1


# =============================================================================
# No write methods exist
# =============================================================================


def test_no_write_methods_exist():
    """PersonalMemory has no write/rename/delete methods on its public API."""
    public_methods = [m for m in dir(PersonalMemory) if not m.startswith("_")]
    for name in ("write", "delete", "rename", "create", "append"):
        assert name not in public_methods, f"PersonalMemory exposes '{name}'"


def test_read_entry_uses_read_only(tmp_path):
    """read_entry uses read_text / open('r') — never write."""
    import inspect
    from factory.memory import personal_memory as gm_mod

    source = inspect.getsource(gm_mod.PersonalMemory.read_entry)
    assert ".write" not in source


# =============================================================================
# Logging discipline: no entry content in logs
# =============================================================================


def test_logging_no_content_in_logs(tmp_path, caplog):
    """Entry content must NOT appear in logs — only relpaths and counts."""
    import logging

    caplog.set_level(logging.INFO, logger="factory.memory.personal_memory")
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)

    # Trigger read and search (these produce log messages)
    _ = gm.read_entry("notes/a.txt")
    _ = gm.search("hello")

    recorded_text = caplog.text
    # The file content "hello world" must NOT appear in any log
    assert "hello world" not in recorded_text, (
        "Entry content leaked into logs! Logs must contain only relpaths/counts."
    )
    # The file content "docs content here" must NOT appear in any log
    assert "docs content here" not in recorded_text, (
        "Entry content leaked into logs! Logs must contain only relpaths/counts."
    )


# =============================================================================
# Flag guard
# =============================================================================


def test_flag_off_raises_in_constructor(tmp_path):
    """When flag is off, constructor raises RuntimeError."""
    root = _make_fake_tree(tmp_path)
    flags = _make_off_flags(tmp_path)
    with pytest.raises(RuntimeError, match="personal_memory flag is off"):
        PersonalMemory(root=str(root), flags_path=str(flags))


def test_flag_readonly_allows(tmp_path):
    """When flag is 'readonly', construction succeeds."""
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    gm = _make_gm(root, flags)
    assert gm.root == root.resolve()


# =============================================================================
# Non-existent root
# =============================================================================


def test_nonexistent_root_raises(tmp_path):
    root = _make_fake_tree(tmp_path)
    flags = _make_ro_flags(tmp_path)
    with pytest.raises(PersonalMemoryError, match="does not exist"):
        PersonalMemory(root=str(tmp_path / "does_not_exist"), flags_path=str(flags))
