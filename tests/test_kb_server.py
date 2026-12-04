"""Tests for KB server — confirm-before-save, supersede history, provenance,
concurrent writes (file = txn, commit = txn).

Rules:
- Use ONLY a tmp_path fake KB tree — NEVER touch the real ~/code/garvis-memory.
- Personal data: class P — local engines only (strands, hermes).
  No personal data is committed to this repository.
"""
from __future__ import annotations

import json
import multiprocessing
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from factory.kb.server import (
    KBServer,
    ConfirmationError,
    MEMORY_TYPES,
    _split_version,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_fake_kb(tmp_path: Path) -> Path:
    """Build a minimal fake KB tree with all five memory types."""
    root = tmp_path / "kb-fake"
    for t in MEMORY_TYPES:
        (root / t).mkdir(parents=True)
    return root


def _make_kb_flags(tmp_path: Path) -> Path:
    """Write a tiny factory-flags.yaml with kb_mcp: on."""
    p = tmp_path / "kb_flags.yaml"
    p.write_text("kb_mcp: on\n")
    return p


def _make_off_flags(tmp_path: Path) -> Path:
    """Write a tiny factory-flags.yaml with kb_mcp: off."""
    p = tmp_path / "kb_flags.yaml"
    p.write_text("kb_mcp: off\n")
    return p


def _make_server(
    kb_root: Path, flags_path: Path, engine: str = "hermes",
    confirm_callback=None,
) -> KBServer:
    """Build a KBServer pointing at a flags file with 'on'."""
    return KBServer(
        kb_root=str(kb_root),
        engine=engine,
        flags_path=str(flags_path),
        confirm_callback=confirm_callback,
    )


def _accept_callback(proposal):
    """Always-accept confirmation callback."""
    return True


def _decline_callback(proposal):
    """Always-decline confirmation callback."""
    return False


# =============================================================================
# Flag off => raises RuntimeError
# =============================================================================


def test_flag_off_raises_on_construct(tmp_path):
    """When flag is off, constructor raises RuntimeError."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_off_flags(tmp_path)
    with pytest.raises(RuntimeError, match="kb_mcp flag is off"):
        KBServer(kb_root=str(kb_root), flags_path=str(flags))


def test_flag_off_prevents_all_operations(tmp_path):
    """When flag is off, no operations can be performed."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_off_flags(tmp_path)
    with pytest.raises(RuntimeError, match="kb_mcp flag is off"):
        KBServer(kb_root=str(kb_root), flags_path=str(flags))


# =============================================================================
# Engine guard: agy / cloud => PermissionError
# =============================================================================


def test_engine_agy_raises_permission_error(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    with pytest.raises(PermissionError, match="refuses engine"):
        KBServer(kb_root=str(kb_root), engine="agy", flags_path=str(flags))


def test_engine_cloud_raises_permission_error(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    with pytest.raises(PermissionError, match="refuses engine"):
        KBServer(kb_root=str(kb_root), engine="cloud", flags_path=str(flags))


def test_engine_strands_allowed(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = KBServer(
        kb_root=str(kb_root), engine="strands", flags_path=str(flags)
    )
    assert server.root == kb_root.resolve()


# =============================================================================
# get_preferences
# =============================================================================


def test_get_preferences_returns_empty_when_no_entries(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)
    prefs = server.get_preferences()
    assert prefs == []


def test_get_preferences_returns_preference_entries(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    # Write a preference entry directly
    pref_file = kb_root / "preference" / "theme.md"
    pref_file.write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc123\n---\nDark mode enabled."
    )

    prefs = server.get_preferences()
    assert len(prefs) == 1
    assert prefs[0]["filename"] == "theme"
    assert "Dark mode enabled" in prefs[0]["content"]
    assert prefs[0]["provenance"]["author"] == "user"


def test_get_preferences_returns_only_latest_after_supersede(tmp_path):
    """After supersede, get_preferences returns only the latest version."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)

    # Create initial entry
    (kb_root / "preference" / "theme.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc123\n---\nLight mode."
    )

    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    # Supersede to dark mode
    server.supersede(
        memory_type="preference", filename="theme",
        new_content="Dark mode.",
    )

    prefs = server.get_preferences()
    # Should return only the latest (theme_v1), not the old theme.md
    assert len(prefs) == 1
    assert "Dark mode" in prefs[0]["content"]
    assert "Light mode" not in prefs[0]["content"]


# =============================================================================
# recall
# =============================================================================


def test_recall_returns_all_entries_when_no_filters(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: def456\n---\nParis is the capital of France."
    )
    (kb_root / "policy" / "security.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: ghi789\n---\nAll data must be encrypted."
    )

    results = server.recall()
    assert len(results) == 2
    types_found = {r["memory_type"] for r in results}
    assert types_found == {"fact", "policy"}


def test_recall_filters_by_memory_type(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc1\n---\nParis is the capital of France."
    )
    (kb_root / "policy" / "security.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc2\n---\nAll data must be encrypted."
    )

    results = server.recall(memory_type="fact")
    assert len(results) == 1
    assert results[0]["memory_type"] == "fact"


def test_recall_filters_by_filename(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc1\n---\nParis is the capital of France."
    )
    (kb_root / "fact" / "population.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc2\n---\nParis has 2 million people."
    )

    results = server.recall(filename="capital")
    assert len(results) == 1
    assert results[0]["filename"] == "capital"


def test_recall_filters_by_query(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc1\n---\nParis is the capital of France."
    )
    (kb_root / "fact" / "population.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc2\n---\nLondon has 9 million people."
    )

    results = server.recall(query="paris")
    assert len(results) == 1
    assert results[0]["filename"] == "capital"


def test_recall_returns_empty_for_missing_type(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)
    results = server.recall(memory_type="nonexistent")
    assert results == []


def test_recall_returns_only_latest_after_supersede(tmp_path):
    """After supersede, recall returns only the latest version."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: old1234567890\n---\nParis is the capital of France."
    )

    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    # First supersede
    server.supersede(
        memory_type="fact", filename="capital",
        new_content="Lyon is the capital.",
    )

    # Second supersede
    server.supersede(
        memory_type="fact", filename="capital",
        new_content="Bordeaux is the capital.",
    )

    results = server.recall(memory_type="fact")
    # Should return only the latest (capital_v2)
    assert len(results) == 1
    assert results[0]["filename"] == "capital_v2"
    assert "Bordeaux" in results[0]["content"]


# =============================================================================
# remember — confirm-before-save (no bypass)
# =============================================================================


def test_remember_saves_entry_with_provenance(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    result = server.remember(
        memory_type="fact",
        filename="capital",
        content="Paris is the capital of France.",
        author="the maintainer",
        source="manual",
    )

    assert result["status"] == "saved"
    assert result["filename"] == "capital"
    assert result["memory_type"] == "fact"
    assert result["provenance"]["author"] == "the maintainer"
    assert "timestamp" in result["provenance"]
    assert "entry_id" in result["provenance"]

    # Verify file was written
    filepath = kb_root / "fact" / "capital.md"
    assert filepath.exists()
    content = filepath.read_text()
    assert "Paris is the capital of France." in content
    assert "the maintainer" in content


def test_remember_requires_confirmation_no_bypass(tmp_path):
    """Without a confirm_callback, remember() refuses to save."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    # No confirm_callback provided
    server = KBServer(
        kb_root=str(kb_root), engine="hermes", flags_path=str(flags)
    )

    with pytest.raises(ConfirmationError, match="No confirmation callback"):
        server.remember(
            memory_type="fact",
            filename="test",
            content="test content",
        )

    # Verify no file was created
    test_file = kb_root / "fact" / "test.md"
    assert not test_file.exists()


def test_remember_declined_by_callback(tmp_path):
    """When confirm_callback returns False, remember() raises ConfirmationError."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_decline_callback)

    with pytest.raises(ConfirmationError, match="declined"):
        server.remember(
            memory_type="fact",
            filename="test",
            content="test content",
        )

    # Verify no file was created
    test_file = kb_root / "fact" / "test.md"
    assert not test_file.exists()


def test_remember_invalid_memory_type_raises(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    with pytest.raises(ValueError, match="Invalid memory_type"):
        server.remember(
            memory_type="invalid_type",
            filename="test",
            content="test",
        )


def test_remember_refuses_existing_file(tmp_path):
    """remember() refuses to overwrite an existing file."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    # Create the file first
    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc123\n---\nExisting content."
    )

    with pytest.raises(FileExistsError, match="already exists"):
        server.remember(
            memory_type="fact",
            filename="capital",
            content="New content",
        )


def test_remember_invalid_filename_raises(tmp_path):
    """Invalid filenames (path traversal, special chars) are rejected."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    for bad_name in ["../../etc/passwd", "foo/bar", "a b c"]:
        with pytest.raises(ValueError, match="Invalid filename"):
            server.remember(
                memory_type="fact",
                filename=bad_name,
                content="content",
            )

    # Empty string is also rejected
    with pytest.raises(ValueError, match="must not be empty"):
        server.remember(
            memory_type="fact",
            filename="",
            content="content",
        )


def test_remember_provenance_injection_rejected(tmp_path):
    """Newlines in provenance values are rejected."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    with pytest.raises(ValueError, match="contains newlines"):
        server.remember(
            memory_type="fact",
            filename="test",
            content="content",
            provenance={"author": "user\n- fake: injected"},
        )


# =============================================================================
# supersede — keeps history
# =============================================================================


def test_supersede_creates_versioned_file(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: old1234567890\n---\nParis is the capital of France."
    )

    result = server.supersede(
        memory_type="fact",
        filename="capital",
        new_content="Lyon is the new capital.",
        author="the maintainer",
    )

    assert result["status"] == "superseded"
    assert "old_path" in result
    assert "new_path" in result

    # Old file still exists
    assert (kb_root / "fact" / "capital.md").exists()

    # New versioned file exists
    new_files = list((kb_root / "fact").glob("capital_v*.md"))
    assert len(new_files) == 1
    new_content = new_files[0].read_text()
    assert "Lyon is the new capital." in new_content


def test_supersede_preserves_history_multiple_versions(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: old1234567890\n---\nParis is the capital of France."
    )

    server.supersede(
        memory_type="fact", filename="capital",
        new_content="Lyon is the capital.",
    )

    server.supersede(
        memory_type="fact", filename="capital",
        new_content="Bordeaux is the capital.",
    )

    all_files = sorted((kb_root / "fact").glob("capital*.md"))
    assert len(all_files) == 3  # original + 2 versions
    filenames = [f.stem for f in all_files]
    assert "capital" in filenames
    assert "capital_v1" in filenames
    assert "capital_v2" in filenames


def test_supersede_nonexistent_entry_raises(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    with pytest.raises(FileNotFoundError, match="No existing entry found"):
        server.supersede(
            memory_type="fact",
            filename="nonexistent",
            new_content="new content",
        )


def test_supersede_declined_by_callback(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_decline_callback)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: old1234567890\n---\nParis is the capital of France."
    )

    with pytest.raises(ConfirmationError, match="declined"):
        server.supersede(
            memory_type="fact",
            filename="capital",
            new_content="Lyon is the capital.",
        )

    # Only the original file should exist
    all_files = list((kb_root / "fact").glob("capital*.md"))
    assert len(all_files) == 1
    assert all_files[0].stem == "capital"


def test_supersede_provenance_has_supersedes_key(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: old1234567890\n---\nParis is the capital of France."
    )

    result = server.supersede(
        memory_type="fact",
        filename="capital",
        new_content="Lyon is the capital.",
    )

    new_prov = result["provenance"]
    assert "supersedes" in new_prov
    assert new_prov["supersedes"] == "old1234567890"


# =============================================================================
# Provenance on every fact
# =============================================================================


def test_every_fact_has_provenance(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    result = server.remember(
        memory_type="fact",
        filename="test",
        content="test content",
        author="the maintainer",
        source="test",
    )

    prov = result["provenance"]
    assert "author" in prov
    assert "timestamp" in prov
    assert "source" in prov
    assert "entry_id" in prov
    assert prov["author"] == "the maintainer"
    assert prov["source"] == "test"
    assert len(prov["entry_id"]) == 16  # SHA-256 first 16 hex chars


def test_provenance_in_file_content(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    server.remember(
        memory_type="fact",
        filename="test",
        content="test content",
        author="the maintainer",
        source="test",
    )

    filepath = kb_root / "fact" / "test.md"
    content = filepath.read_text()

    assert "the maintainer" in content
    assert "test" in content
    assert "---" in content  # frontmatter delimiter


def test_unique_entry_ids_for_same_content(tmp_path):
    """Different timestamps produce different entry IDs even with same content."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    # Two remember calls with same content but different timestamps
    r1 = server.remember(
        memory_type="fact", filename="test1", content="same content"
    )
    r2 = server.remember(
        memory_type="fact", filename="test2", content="same content"
    )

    assert r1["provenance"]["entry_id"] != r2["provenance"]["entry_id"]


# =============================================================================
# Git commit: commit = txn
# =============================================================================


def test_remember_creates_git_commit(tmp_path):
    """remember() makes a git commit after saving."""
    kb_root = _make_fake_kb(tmp_path)
    # Initialize git repo
    subprocess.run(["git", "init"], cwd=str(kb_root), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "factory"],
        cwd=str(kb_root), check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "factory@local"],
        cwd=str(kb_root), check=True, capture_output=True
    )
    # Create a placeholder so git has something to commit
    (kb_root / "README.md").write_text("# KB\n")
    subprocess.run(
        ["git", "add", "."], cwd=str(kb_root), check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(kb_root), check=True, capture_output=True
    )

    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    server.remember(
        memory_type="fact",
        filename="capital",
        content="Paris is the capital of France.",
    )

    # Check git log has a commit
    log = subprocess.run(
        ["git", "log", "--oneline"],
        cwd=str(kb_root), check=True, capture_output=True, text=True
    )
    assert "remember" in log.stdout


# =============================================================================
# Concurrent writes are serialized (file = txn, commit = txn)
# =============================================================================


def test_concurrent_writes_are_serialized(tmp_path):
    """Multiple concurrent writes must be serialized via file-level locking."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    errors = []
    results = []

    def write_entry(thread_id: int):
        try:
            r = server.remember(
                memory_type="fact",
                filename=f"concurrent_{thread_id}",
                content=f"Thread {thread_id} content",
            )
            results.append(r)
        except Exception as e:
            errors.append(e)

    # Launch 5 concurrent threads
    threads = [threading.Thread(target=write_entry, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(errors) == 0, f"Errors: {errors}"
    assert len(results) == 5

    fact_dir = kb_root / "fact"
    written_files = list(fact_dir.glob("concurrent_*.md"))
    assert len(written_files) == 5


def test_concurrent_supersede_is_serialized(tmp_path):
    """Multiple concurrent supersede calls must be serialized, producing distinct versions."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: old1234567890\n---\nParis is the capital of France."
    )

    errors = []
    results = []

    def supersede_entry(thread_id: int):
        try:
            r = server.supersede(
                memory_type="fact",
                filename="capital",
                new_content=f"Thread {thread_id} content",
            )
            results.append(r)
        except Exception as e:
            errors.append(e)

    # Launch 3 concurrent supersede threads
    threads = [threading.Thread(target=supersede_entry, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(errors) == 0, f"Errors: {errors}"
    assert len(results) == 3

    # All 3 versioned files should exist with distinct content
    all_files = sorted((kb_root / "fact").glob("capital*.md"))
    assert len(all_files) == 4  # original + 3 versions
    versioned = sorted([f for f in all_files if f.stem.startswith("capital_v")])
    assert len(versioned) == 3

    # Check that versioned files have distinct content
    contents = [f.read_text() for f in versioned]
    assert len(set(contents)) == 3  # all distinct


def test_concurrent_supersede_produces_v1_v2_v3(tmp_path):
    """Three concurrent supersede calls produce capital_v1, capital_v2, capital_v3."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: old1234567890\n---\nParis is the capital of France."
    )

    errors = []
    results = []

    def supersede_entry(thread_id: int):
        try:
            r = server.supersede(
                memory_type="fact",
                filename="capital",
                new_content=f"Thread {thread_id} content",
            )
            results.append(r)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=supersede_entry, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(errors) == 0
    assert len(results) == 3

    filenames = sorted([f.stem for f in (kb_root / "fact").glob("capital*.md")])
    assert "capital_v1" in filenames
    assert "capital_v2" in filenames
    assert "capital_v3" in filenames


# =============================================================================
# Cross-process concurrent writes (multiprocessing)
# =============================================================================


def _cross_process_worker(
    kb_root_str: str, flags_path_str: str, thread_id: int, result_queue
):
    """Worker for cross-process concurrent supersede test."""
    from factory.kb.server import KBServer
    try:
        server = KBServer(
            kb_root=kb_root_str,
            engine="hermes",
            flags_path=flags_path_str,
            confirm_callback=_accept_callback,
        )
        r = server.supersede(
            memory_type="fact",
            filename="capital",
            new_content=f"Process {thread_id} content",
        )
        result_queue.put(("ok", r))
    except Exception as e:
        result_queue.put(("error", str(e)))


def test_cross_process_concurrent_supersede(tmp_path):
    """Cross-process concurrent supersede calls must be serialized."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: old1234567890\n---\nParis is the capital of France."
    )

    # Use multiprocessing for cross-process test
    result_queue = multiprocessing.Queue()
    processes = []
    for i in range(3):
        p = multiprocessing.Process(
            target=_cross_process_worker,
            args=(str(kb_root), str(flags), i, result_queue),
        )
        processes.append(p)
        p.start()

    for p in processes:
        p.join(timeout=30)

    # Collect results
    results = []
    errors = []
    while not result_queue.empty():
        status, data = result_queue.get()
        if status == "ok":
            results.append(data)
        else:
            errors.append(data)

    assert len(errors) == 0, f"Errors: {errors}"
    assert len(results) == 3

    # All 3 versioned files should exist
    versioned = sorted(
        [f for f in (kb_root / "fact").glob("capital_v*.md")]
    )
    assert len(versioned) == 3

    # Contents should be distinct
    contents = [f.read_text() for f in versioned]
    assert len(set(contents)) == 3


# =============================================================================
# list_types
# =============================================================================


def test_list_types_returns_all_five_types(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)
    types = server.list_types()
    assert types == list(MEMORY_TYPES)
    assert len(types) == 5


# =============================================================================
# MCP stdio server
# =============================================================================


REPO_ROOT = Path(__file__).resolve().parents[1]


def _start_stdio(kb_root: Path, flags: Path) -> subprocess.Popen:
    """Start the stdio server with setup supplied via its own env only."""
    env = dict(os.environ)
    env["KB_MEMORY_ROOT"] = str(kb_root)
    env["KB_FLAGS_PATH"] = str(flags)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.Popen(
        [sys.executable, "-m", "factory.kb.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(REPO_ROOT),
        env=env,
    )


def _rpc(proc: subprocess.Popen, req_id: int, method: str, params: dict) -> dict:
    proc.stdin.write(json.dumps({
        "jsonrpc": "2.0", "id": req_id, "method": method, "params": params,
    }) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, proc.stderr.read()
    return json.loads(line)


def _stop(proc: subprocess.Popen) -> None:
    proc.stdin.close()
    proc.wait(timeout=10)


def test_mcp_stdio_server_get_preferences(tmp_path):
    """stdio server responds to get_preferences using env-supplied setup."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    proc = _start_stdio(kb_root, flags)
    try:
        resp = _rpc(proc, 1, "get_preferences", {})
        assert resp.get("result") == [], resp
    finally:
        _stop(proc)


def test_mcp_stdio_server_flag_off_via_env(tmp_path):
    """stdio server honours a flags file that says off."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_off_flags(tmp_path)
    proc = _start_stdio(kb_root, flags)
    try:
        resp = _rpc(proc, 1, "get_preferences", {})
        assert "kb_mcp flag is off" in resp["error"]["message"]
    finally:
        _stop(proc)


def test_mcp_stdio_server_ignores_client_setup(tmp_path):
    """Client-supplied kb_root/flags_path params are ignored."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    other = tmp_path / "other-kb"
    (other / "preference").mkdir(parents=True)
    (other / "preference" / "x.md").write_text("---\n- author: a\n---\nleak")
    proc = _start_stdio(kb_root, flags)
    try:
        resp = _rpc(proc, 1, "get_preferences", {"kb_root": str(other)})
        assert resp.get("result") == [], resp
    finally:
        _stop(proc)


def test_mcp_stdio_server_remember_with_token_flow(tmp_path):
    """stdio remember via propose -> token -> confirm saves to disk."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    proc = _start_stdio(kb_root, flags)
    try:
        resp = _rpc(proc, 1, "remember", {
            "propose": True,
            "memory_type": "fact", "filename": "test",
            "content": "test content", "author": "testuser",
        })
        token = resp["result"]["token"]
        assert isinstance(token, str) and token
        # Propose alone must not write anything
        assert not (kb_root / "fact" / "test.md").exists()

        resp = _rpc(proc, 2, "remember", {"token": token})
        assert resp.get("result", {}).get("status") == "saved", resp
        saved = (kb_root / "fact" / "test.md").read_text()
        assert "test content" in saved
        assert "- author: testuser" in saved

        # Token is single-use
        resp = _rpc(proc, 3, "remember", {"token": token})
        assert "Invalid or expired confirmation token" in resp["error"]["message"]
    finally:
        _stop(proc)


def test_mcp_stdio_server_remember_without_token_fails(tmp_path):
    """stdio remember without a propose/token step is refused, nothing saved."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    proc = _start_stdio(kb_root, flags)
    try:
        resp = _rpc(proc, 1, "remember", {
            "memory_type": "fact", "filename": "test",
            "content": "test content",
        })
        assert "Invalid or expired confirmation token" in resp["error"]["message"]
        assert not (kb_root / "fact" / "test.md").exists()
    finally:
        _stop(proc)


def test_mcp_stdio_server_supersede_with_token_flow(tmp_path):
    """stdio supersede via propose -> token -> confirm writes _v1.md."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: old1234567890\n---\nParis is the capital of France."
    )
    proc = _start_stdio(kb_root, flags)
    try:
        resp = _rpc(proc, 1, "supersede", {
            "propose": True,
            "memory_type": "fact", "filename": "capital",
            "new_content": "Lyon is the capital.",
        })
        token = resp["result"]["token"]
        assert not (kb_root / "fact" / "capital_v1.md").exists()

        resp = _rpc(proc, 2, "supersede", {"token": token})
        assert resp.get("result", {}).get("status") == "superseded", resp
        v1 = (kb_root / "fact" / "capital_v1.md").read_text()
        assert "Lyon is the capital." in v1
        assert "- supersedes: old1234567890" in v1
        # Old version untouched
        assert "Paris" in (kb_root / "fact" / "capital.md").read_text()
    finally:
        _stop(proc)


def test_mcp_stdio_server_token_bound_to_method(tmp_path):
    """A remember token cannot be redeemed through supersede (and stays valid)."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    proc = _start_stdio(kb_root, flags)
    try:
        token = _rpc(proc, 1, "remember", {
            "propose": True, "memory_type": "fact",
            "filename": "t", "content": "c",
        })["result"]["token"]
        resp = _rpc(proc, 2, "supersede", {"token": token})
        assert "Invalid or expired confirmation token" in resp["error"]["message"]
        resp = _rpc(proc, 3, "remember", {"token": token})
        assert resp.get("result", {}).get("status") == "saved", resp
    finally:
        _stop(proc)


# =============================================================================
# kb-init.sh guard
# =============================================================================


KB_INIT = REPO_ROOT / "ops" / "setup" / "kb-init.sh"


def _run_kb_init(arg: str, cwd: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["HOME"] = str(cwd)  # never touch the real ~/code/garvis-memory
    return subprocess.run(
        ["bash", str(KB_INIT), arg],
        cwd=str(cwd), env=env, capture_output=True, text=True, timeout=30,
    )


def test_kb_init_sh_is_executable():
    assert KB_INIT.exists()
    assert KB_INIT.stat().st_mode & 0o111


@pytest.mark.parametrize("arg", [
    "kb-inside",                 # relative, resolved against cwd = repo
    ".",                         # repo root itself
    "docs/../kb-inside",         # .. inside the repo
    "{repo}/ops/../kb-inside",   # absolute with ..
    "{repo}/ops/..",             # trailing .. (used to loop forever)
])
def test_kb_init_sh_refuses_inside_repo(arg):
    """kb-init.sh exits non-zero and creates nothing for paths in the repo."""
    target = arg.format(repo=REPO_ROOT)
    before = set(REPO_ROOT.iterdir())
    res = _run_kb_init(target, REPO_ROOT)
    assert res.returncode != 0, res.stdout + res.stderr
    assert "inside this repository" in res.stderr
    assert set(REPO_ROOT.iterdir()) == before


def test_kb_init_sh_refuses_symlink_into_repo(tmp_path):
    """A symlink pointing into the repo is resolved and refused."""
    link = tmp_path / "link"
    link.symlink_to(REPO_ROOT)
    res = _run_kb_init(str(link / "kb-inside"), tmp_path)
    assert res.returncode != 0
    assert "inside this repository" in res.stderr
    assert not (REPO_ROOT / "kb-inside").exists()


def test_kb_init_sh_creates_kb_outside_repo(tmp_path):
    """kb-init.sh with a relative path outside the repo builds the KB repo."""
    res = _run_kb_init("sub/../kb", tmp_path)
    assert res.returncode == 0, res.stderr
    kb = tmp_path / "kb"
    for t in MEMORY_TYPES:
        assert (kb / t).is_dir()
    assert (kb / ".git").is_dir()
    log = subprocess.run(
        ["git", "log", "--oneline"], cwd=kb, capture_output=True, text=True,
    )
    assert "initialize KB repo" in log.stdout
    # Idempotent re-run
    res = _run_kb_init(str(kb), tmp_path)
    assert res.returncode == 0, res.stderr


# =============================================================================
# Additional tests for round-3 fixes
# =============================================================================


def test_remember_refuses_versioned_filename(tmp_path):
    """remember() rejects filenames that look like versioned names (e.g. capital_v1)."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    with pytest.raises(ValueError, match="collides with version namespace"):
        server.remember(
            memory_type="fact",
            filename="capital_v1",
            content="content",
        )


def test_supersede_refuses_versioned_filename(tmp_path):
    """supersede() rejects filenames that look like versioned names."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: old1234567890\n---\nParis is the capital of France."
    )

    with pytest.raises(ValueError, match="collides with version namespace"):
        server.supersede(
            memory_type="fact",
            filename="capital_v1",
            new_content="new content",
        )


def test_recall_filename_filter_after_supersede(tmp_path):
    """recall(filename=base) returns the latest versioned file after supersede."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: old1234567890\n---\nParis is the capital of France."
    )

    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)
    server.supersede(
        memory_type="fact", filename="capital",
        new_content="Lyon is the capital.",
    )

    results = server.recall(filename="capital")
    assert len(results) == 1
    assert results[0]["filename"] == "capital_v1"
    assert "Lyon" in results[0]["content"]


def test_split_version_handles_v10_and_later():
    """_split_version correctly handles _v10, _v100, etc."""
    assert _split_version("capital_v1") == ("capital", 1)
    assert _split_version("capital_v10") == ("capital", 10)
    assert _split_version("capital_v100") == ("capital", 100)
    assert _split_version("my_vacation_v3") == ("my_vacation", 3)
    assert _split_version("my_visa_v10") == ("my_visa", 10)
    assert _split_version("no_version") is None
    assert _split_version("capital") is None


def test_recall_returns_only_latest_after_supersede_v10(tmp_path):
    """recall returns only the latest (highest _vN) after multiple supersedes."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: old1234567890\n---\nParis is the capital of France."
    )

    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    # First supersede
    server.supersede(
        memory_type="fact", filename="capital",
        new_content="Lyon is the capital.",
    )

    # Second supersede
    server.supersede(
        memory_type="fact", filename="capital",
        new_content="Bordeaux is the capital.",
    )

    results = server.recall(memory_type="fact")
    # Should return only the latest (capital_v2)
    assert len(results) == 1
    assert results[0]["filename"] == "capital_v2"
    assert "Bordeaux" in results[0]["content"]


def test_supersede_provenance_written_to_file(tmp_path):
    """The 'supersedes' key in provenance is written to the file, not just returned."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: old1234567890\n---\nParis is the capital of France."
    )

    server.supersede(
        memory_type="fact",
        filename="capital",
        new_content="Lyon is the capital.",
    )

    # Check the file on disk has the supersedes key
    v1_file = kb_root / "fact" / "capital_v1.md"
    assert v1_file.exists()
    content = v1_file.read_text()
    assert "supersedes" in content
    assert "old1234567890" in content


def test_supersede_chain_provenance(tmp_path):
    """Supersede chain: v2 supersedes v1's entry_id, not just the base file."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: base1234567890\n---\nParis is the capital of France."
    )

    # First supersede
    r1 = server.supersede(
        memory_type="fact", filename="capital",
        new_content="Lyon is the capital.",
    )
    v1_id = r1["provenance"]["entry_id"]

    # Second supersede
    r2 = server.supersede(
        memory_type="fact", filename="capital",
        new_content="Bordeaux is the capital.",
    )

    # v2's supersedes should point to v1's entry_id, not the base file's
    assert r2["provenance"]["supersedes"] == v1_id
    assert r2["provenance"]["supersedes"] != "base1234567890"

    # Check the file on disk
    v2_file = kb_root / "fact" / "capital_v2.md"
    content = v2_file.read_text()
    assert v1_id in content


# =============================================================================
# Round-5: per-call confirmation, commit = txn
# =============================================================================


def test_per_call_confirm_callback_overrides_instance(tmp_path):
    """A per-call confirm_callback is used instead of the instance callback."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_decline_callback)
    seen = []

    def cb(p):
        seen.append(p)
        return True

    server.remember("fact", "x", "body", confirm_callback=cb)
    assert seen[0]["action"] == "remember"
    assert seen[0]["filename"] == "x"
    # Instance callback is unchanged
    with pytest.raises(ConfirmationError):
        server.remember("fact", "y", "body")


def test_supersede_proposal_has_action_and_plain_filename(tmp_path):
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    (kb_root / "fact" / "capital.md").write_text("---\n- entry_id: a\n---\nParis")
    seen = []
    server = _make_server(
        kb_root, flags, confirm_callback=lambda p: seen.append(p) or True,
    )
    server.supersede("fact", "capital", "Lyon")
    assert seen[0]["action"] == "supersede"
    assert seen[0]["filename"] == "capital"
    assert seen[0]["content"] == "Lyon"


def _git(kb_root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=kb_root, check=True, capture_output=True, text=True,
    ).stdout


def _make_git_kb(tmp_path: Path) -> Path:
    kb_root = _make_fake_kb(tmp_path)
    _git(kb_root, "init", "-q")
    _git(kb_root, "config", "user.name", "t")
    _git(kb_root, "config", "user.email", "t@local")
    _git(kb_root, "config", "commit.gpgsign", "false")
    (kb_root / ".gitignore").write_text(".kb_lock\n")
    _git(kb_root, "add", ".gitignore")
    _git(kb_root, "commit", "-q", "-m", "init")
    return kb_root


def test_remember_commits_only_the_written_file(tmp_path):
    """Each write is its own commit and stray files are never staged."""
    kb_root = _make_git_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    (kb_root / "stray.txt").write_text("do not commit")
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    server.remember("fact", "capital", "Paris")
    server.supersede("fact", "capital", "Lyon")

    files = _git(kb_root, "ls-files").split()
    assert "fact/capital.md" in files
    assert "fact/capital_v1.md" in files
    assert "stray.txt" not in files
    assert _git(kb_root, "status", "--porcelain").strip() == "?? stray.txt"
    log = _git(kb_root, "log", "--format=%s")
    assert "S6/M3: remember fact/capital" in log
    assert "S6/M3: supersede fact/capital -> capital_v1" in log


def test_failed_commit_removes_written_file(tmp_path):
    """If the commit fails, the entry file is removed and unstaged (commit = txn)."""
    kb_root = _make_git_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    hook = kb_root / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)  # git without templates (guest VM) creates no .git/hooks
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)

    with pytest.raises(subprocess.CalledProcessError):
        server.remember("fact", "capital", "Paris")

    assert not (kb_root / "fact" / "capital.md").exists()
    assert _git(kb_root, "status", "--porcelain").strip() == ""

    # After the hook is removed the same write succeeds
    hook.unlink()
    server.remember("fact", "capital", "Paris")
    assert "fact/capital.md" in _git(kb_root, "ls-files")


def test_kb_nested_in_other_repo_is_not_committed_to_parent(tmp_path):
    """A KB root inside another git repo does not stage into that repo."""
    outer = tmp_path / "outer"
    outer.mkdir()
    _git(outer, "init", "-q")
    kb_root = _make_fake_kb(outer)
    flags = _make_kb_flags(tmp_path)
    server = _make_server(kb_root, flags, confirm_callback=_accept_callback)
    server.remember("fact", "capital", "Paris")
    assert (kb_root / "fact" / "capital.md").exists()
    assert _git(outer, "ls-files").strip() == ""
