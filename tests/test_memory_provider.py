"""Tests for MemoryProvider — S6/M4 Hermes memory plugin.

Rules:
- Use ONLY a tmp_path fake KB tree — NEVER touch the real ~/code/garvis-memory.
- Feature flag: memory_provider (default: "builtin").  Values: builtin|garvis.
- Personal data: class P — local engines only (strands, hermes).
  No personal data is committed to this repository.
- Cost: $0 (local filesystem operations only).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Ensure factory package is importable
_FACTORY_DIR = str(Path(__file__).resolve().parent.parent)
if _FACTORY_DIR not in sys.path:
    sys.path.insert(0, _FACTORY_DIR)

from factory.memory.provider import (
    MemoryProvider,
    MemoryProviderError,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_fake_kb(tmp_path: Path) -> Path:
    """Build a minimal fake KB tree with all five memory types.

    KBServer globs *.md files, so we use .md extensions.
    """
    root = tmp_path / "kb-fake"
    for t in ("policy", "preference", "fact", "episodic", "trace"):
        (root / t).mkdir(parents=True)
    (root / "preference" / "theme.md").write_text("dark mode")
    (root / "preference" / "lang.md").write_text("python")
    (root / "fact" / "version.md").write_text("v2.1.0")
    return root


def _make_flags(tmp_path: Path, value: str = "builtin") -> Path:
    """Write a factory-flags.yaml with memory_provider: <value>."""
    p = tmp_path / "factory-flags.yaml"
    p.write_text(f"memory_provider: {value}\n")
    return p


def _make_full_flags(tmp_path: Path, memory_provider: str = "builtin",
                     kb_mcp: str = "on", personal_memory: str = "readonly") -> Path:
    """Write a factory-flags.yaml with all relevant flags."""
    p = tmp_path / "factory-flags.yaml"
    p.write_text(
        f"memory_provider: {memory_provider}\n"
        f"kb_mcp: {kb_mcp}\n"
        f"personal_memory: {personal_memory}\n"
    )
    return p


def test_flag_default_is_builtin(tmp_path):
    """When no memory_provider flag is set, the default is 'builtin'."""
    root = _make_fake_kb(tmp_path)
    flags = _make_flags(tmp_path)  # no memory_provider key => default
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.mode == "builtin"


def test_flag_default_is_builtin_no_flags_file(tmp_path):
    """When a temp flags file has no memory_provider key, the default is 'builtin'.

    (Passing flags_path=None would fall back to the repo's factory-flags.yaml,
    whose value may change — so we pin a temp file instead.)
    """
    root = _make_fake_kb(tmp_path)
    flags = _make_flags(tmp_path)  # no memory_provider key => default
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.mode == "builtin"


def test_flag_builtin_allows(tmp_path):
    """When flag is 'builtin', construction succeeds (plugin not used)."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="builtin")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.mode == "builtin"


# =============================================================================
# Feature flag: kb
# =============================================================================


def test_flag_kb_allows(tmp_path):
    """When flag is 'kb', construction succeeds (KB server + PersonalMemory)."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.mode == "kb"


def test_flag_legacy_value_reads_as_kb(tmp_path):
    """factory-56b: the older flag value is still read, as mode 'kb'."""
    from factory import external_names

    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(
        tmp_path, memory_provider=external_names.LEGACY_MEMORY_PROVIDER_VALUE)
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.mode == "kb"


def test_flag_unknown_value_is_builtin(tmp_path):
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="bogus")
    assert MemoryProvider(kb_root=str(root), flags_path=str(flags)).mode == "builtin"


# =============================================================================
# Builtin mode: all operations are no-ops
# =============================================================================


def test_builtin_mode_get_preferences_returns_empty(tmp_path):
    """In builtin mode, get_preferences() returns []."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="builtin")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.get_preferences() == []


def test_builtin_mode_push_preferences_returns_zero(tmp_path):
    """In builtin mode, push_preferences() returns 0."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="builtin")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.push_preferences() == 0


def test_builtin_mode_recall_returns_empty(tmp_path):
    """In builtin mode, recall() returns []."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="builtin")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.recall() == []


def test_builtin_mode_on_session_start_returns_zero(tmp_path):
    """In builtin mode, on_session_start() returns 0."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="builtin")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.on_session_start() == 0


def test_builtin_mode_on_turn_returns_empty(tmp_path):
    """In builtin mode, on_turn() returns []."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="builtin")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.on_turn() == []


def test_builtin_mode_get_prompt_prefix_returns_empty(tmp_path):
    """In builtin mode, get_prompt_prefix() returns ''."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="builtin")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.get_prompt_prefix() == ""


def test_builtin_mode_check_promotion_returns_false(tmp_path):
    """In builtin mode, check_promotion() returns False."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="builtin")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.check_promotion() is False


def test_builtin_mode_remember_raises(tmp_path):
    """In builtin mode, remember() raises MemoryProviderError."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="builtin")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    with pytest.raises(MemoryProviderError, match="builtin"):
        mp.remember(
            memory_type="preference",
            filename="test",
            content="test content",
        )


def test_builtin_mode_supersede_raises(tmp_path):
    """In builtin mode, supersede() raises MemoryProviderError."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="builtin")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    with pytest.raises(MemoryProviderError, match="builtin"):
        mp.supersede(
            memory_type="preference",
            filename="test",
            content="new content",
        )


# =============================================================================
# Engine guard: agy / cloud => PermissionError
# =============================================================================


def test_engine_agy_raises_permission_error(tmp_path):
    """Engine 'agy' raises PermissionError."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    with pytest.raises(PermissionError, match="refuses engine"):
        MemoryProvider(kb_root=str(root), flags_path=str(flags), engine="agy")


def test_engine_cloud_raises_permission_error(tmp_path):
    """Engine 'cloud' raises PermissionError."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    with pytest.raises(PermissionError, match="refuses engine"):
        MemoryProvider(kb_root=str(root), flags_path=str(flags), engine="cloud")


def test_engine_strands_allowed(tmp_path):
    """Engine 'strands' is allowed."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags), engine="strands")
    assert mp.mode == "kb"


# =============================================================================
# Session lifecycle: push_preferences (garvis mode)
# =============================================================================


def test_push_preferences_returns_count(tmp_path):
    """push_preferences() returns the count of preference entries."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    count = mp.push_preferences()
    # Should return 2 (theme.md and lang.md)
    assert count == 2


def test_on_session_start_pushes_preferences(tmp_path):
    """on_session_start() calls push_preferences and returns count."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    count = mp.on_session_start()
    assert isinstance(count, int)
    assert count == 2


def test_on_session_start_pushes_once(tmp_path):
    """on_session_start() only pushes preferences once per session.

    Calling on_session_start() a second time returns 0 (no re-push).
    """
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    count1 = mp.on_session_start()
    count2 = mp.on_session_start()
    assert count1 == 2
    assert count2 == 0


def test_preferences_pushed_once_per_session(tmp_path, monkeypatch):
    """Preferences are read once at session start; N turns never re-read them."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    calls = {"get_preferences": 0}
    real = mp.get_preferences

    def spy():
        calls["get_preferences"] += 1
        return real()

    monkeypatch.setattr(mp, "get_preferences", spy)
    assert mp.on_session_start() == 2
    for q in ("dark", "python", "v2", "nothing-matches"):
        mp.on_turn(query=q)
        mp.get_prompt_prefix()
    mp.on_session_start()
    mp.push_preferences()  # deprecated alias: must not re-read either
    assert calls["get_preferences"] == 1


def test_push_preferences_cannot_change_frozen_prefix(tmp_path):
    """A direct push_preferences() after a disk change keeps the prefix frozen."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    mp.on_session_start()
    before = mp.get_prompt_prefix()
    (root / "preference" / "theme.md").write_text("light mode")
    assert mp.push_preferences() == 0
    assert mp.get_prompt_prefix() == before


def test_reset_session_repushes_current_preferences(tmp_path):
    """reset_session() (resume/fork/new) makes the next session see disk changes."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    mp.on_session_start()
    assert "dark mode" in mp.get_prompt_prefix()
    (root / "preference" / "theme.md").write_text("light mode")
    mp.reset_session()
    assert mp.on_session_start() == 2
    prefix = mp.get_prompt_prefix()
    assert "light mode" in prefix and "dark mode" not in prefix


# =============================================================================
# Recall per turn (garvis mode)
# =============================================================================


def test_recall_returns_entries(tmp_path):
    """recall() with no query returns every entry across types."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    entries = mp.recall(query="")
    assert sorted(e["filename"] for e in entries) == ["lang", "theme", "version"]


def test_recall_with_memory_type_filter(tmp_path):
    """recall() filters by memory_type."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    entries = mp.recall(memory_type="fact")
    assert [(e["memory_type"], e["filename"], e["content"]) for e in entries] == [
        ("fact", "version", "v2.1.0")
    ]


def test_recall_with_query(tmp_path):
    """recall(query='dark') returns exactly the theme entry."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    entries = mp.recall(query="dark")
    assert len(entries) == 1
    assert entries[0]["filename"] == "theme"
    assert entries[0]["content"].strip() == "dark mode"


def test_recall_limit(tmp_path):
    """recall() honours limit."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert len(mp.recall(limit=1)) == 1


def test_on_turn_recalls_every_turn(tmp_path, monkeypatch):
    """on_turn() calls recall once per turn with that turn's query and returns hits."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    mp.on_session_start()
    seen = []
    real = mp.recall

    def spy(**kw):
        seen.append(kw.get("query"))
        return real(**kw)

    monkeypatch.setattr(mp, "recall", spy)
    t1 = mp.on_turn(query="dark")
    t2 = mp.on_turn(query="python")
    t3 = mp.on_turn(query="zzz-no-match")
    assert seen == ["dark", "python", "zzz-no-match"]
    assert [e["filename"] for e in t1] == ["theme"]
    assert [e["filename"] for e in t2] == ["lang"]
    assert t3 == []


def test_recall_sees_new_entries_mid_session(tmp_path):
    """Recall is live (not frozen like the prefix): new disk entries show up."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    mp.on_session_start()
    assert mp.on_turn(query="kubernetes") == []
    (root / "fact" / "cluster.md").write_text("kubernetes 1.30")
    assert [e["filename"] for e in mp.on_turn(query="kubernetes")] == ["cluster"]


# =============================================================================
# get_preferences (garvis mode)
# =============================================================================


def test_get_preferences_returns_list(tmp_path):
    """get_preferences() returns a list of preference entries."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    prefs = mp.get_preferences()
    assert sorted((p["filename"], p["content"]) for p in prefs) == [
        ("lang", "python"), ("theme", "dark mode"),
    ]


# =============================================================================
# get_prompt_prefix (byte-stable)
# =============================================================================


def test_prompt_prefix_is_deterministic(tmp_path):
    """get_prompt_prefix() produces the same bytes for the same preferences."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    # Call on_session_start to cache preferences
    mp.on_session_start()
    prefix1 = mp.get_prompt_prefix()
    prefix2 = mp.get_prompt_prefix()
    assert prefix1 == prefix2, "Prompt prefix must be byte-stable"


def test_prompt_prefix_empty_when_no_prefs(tmp_path):
    """get_prompt_prefix() returns empty string when no preferences exist."""
    root = tmp_path / "kb-empty"
    root.mkdir()
    for t in ("policy", "preference", "fact", "episodic", "trace"):
        (root / t).mkdir()
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    prefix = mp.get_prompt_prefix()
    assert prefix == ""


def test_prompt_prefix_contains_prefs(tmp_path):
    """get_prompt_prefix() contains preference content."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    mp.on_session_start()
    prefix = mp.get_prompt_prefix()
    assert "dark mode" in prefix


def test_byte_stable_prefix_across_sessions(tmp_path):
    """The prompt prefix stays byte-stable across multiple calls.

    After on_session_start caches preferences, repeated get_prompt_prefix()
    calls return identical bytes even if disk changes.
    """
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    mp.on_session_start()
    # Get initial prefix
    prefix0 = mp.get_prompt_prefix()
    # Now modify the KB on disk (simulating another session's write)
    (root / "preference" / "theme.md").write_text("light mode")
    # Repeated calls should still return the cached prefix
    prefixes = [mp.get_prompt_prefix() for _ in range(10)]
    # All prefixes must be identical to the first call (cached, not re-read)
    assert all(p == prefix0 for p in prefixes), (
        "Prompt prefix must be byte-stable within a session"
    )


def test_get_prompt_prefix_before_session_start_reads_from_disk(tmp_path):
    """get_prompt_prefix() called before on_session_start reads from disk."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    # Call get_prompt_prefix BEFORE on_session_start
    prefix = mp.get_prompt_prefix()
    # Should contain "dark mode" from theme.md (read from disk)
    assert "dark mode" in prefix


# =============================================================================
# check_promotion (garvis mode)
# =============================================================================


def test_promotion_garvis_returns_true(tmp_path):
    """check_promotion() returns True in 'garvis' mode (KB server available)."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.check_promotion() is True


def test_promotion_builtin_returns_false(tmp_path):
    """check_promotion() returns False in 'builtin' mode (plugin not used)."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="builtin")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.check_promotion() is False


# =============================================================================
# Mode property
# =============================================================================


def test_mode_property_returns_mode(tmp_path):
    """The mode property returns the current mode."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.mode == "kb"


def test_mode_property_builtin(tmp_path):
    """The mode property returns 'builtin' when configured."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="builtin")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.mode == "builtin"


# =============================================================================
# KB root property
# =============================================================================


def test_kb_root_property(tmp_path):
    """The kb_root property returns the resolved root path."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.kb_root == root.resolve()


# =============================================================================
# PersonalMemory fallback (garvis mode, kb_mcp off, personal_memory readonly)
# =============================================================================


def _fallback_mp(tmp_path):
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="kb",
                             kb_mcp="off", personal_memory="readonly")
    return root, MemoryProvider(kb_root=str(root), flags_path=str(flags))


def test_fallback_uses_personal_memory_and_warns(tmp_path, caplog):
    """kb_mcp off => PersonalMemory fallback, with a warning log."""
    with caplog.at_level("WARNING", logger="factory.memory.provider"):
        _, mp = _fallback_mp(tmp_path)
    assert mp._kb_server is None and mp._personal_memory is not None
    assert "read-only PersonalMemory fallback" in caplog.text
    assert mp.check_promotion() is False


def test_recall_fallback_to_personal_memory(tmp_path):
    """Fallback recall matches content and returns the theme entry."""
    _, mp = _fallback_mp(tmp_path)
    entries = mp.recall(query="dark")
    assert [(e["memory_type"], e["filename"]) for e in entries] == [("preference", "theme")]
    assert entries[0]["content"].strip() == "dark mode"


def test_recall_fallback_type_filter_is_directory_not_substring(tmp_path):
    """memory_type filters on the top-level dir, not a path substring."""
    root, mp = _fallback_mp(tmp_path)
    # A fact whose filename contains "preference" must not match memory_type=preference
    (root / "fact" / "preference-notes.md").write_text("dark roast coffee")
    entries = mp.recall(query="dark", memory_type="preference")
    assert [e["file"] for e in entries] == ["preference/theme.md"]
    facts = mp.recall(memory_type="fact")
    assert sorted(e["filename"] for e in facts) == ["preference-notes", "version"]


def test_recall_fallback_limit_applies_after_filter(tmp_path):
    """limit counts filtered matches, not raw search hits."""
    root, mp = _fallback_mp(tmp_path)
    for i in range(5):
        (root / "episodic" / f"e{i}.md").write_text("dark sky")
    entries = mp.recall(query="dark", memory_type="preference", limit=1)
    assert [e["filename"] for e in entries] == ["theme"]
    assert len(mp.recall(query="dark", memory_type="episodic", limit=3)) == 3


def test_get_preferences_fallback_to_personal_memory(tmp_path):
    """Fallback get_preferences lists preference/ files with content."""
    _, mp = _fallback_mp(tmp_path)
    prefs = mp.get_preferences()
    assert sorted((p["filename"], p["content"].strip()) for p in prefs) == [
        ("lang", "python"), ("theme", "dark mode"),
    ]
    mp.on_session_start()
    assert "dark mode" in mp.get_prompt_prefix()


def test_fallback_remember_and_supersede_raise(tmp_path):
    """Read-only fallback refuses writes."""
    _, mp = _fallback_mp(tmp_path)
    with pytest.raises(MemoryProviderError, match="requires KB server"):
        mp.remember(memory_type="fact", filename="x", content="y",
                    confirm_callback=lambda p: True)
    with pytest.raises(MemoryProviderError, match="requires KB server"):
        mp.supersede(memory_type="fact", filename="version", content="y",
                     confirm_callback=lambda p: True)


def test_kb_root_is_none_in_builtin_mode(tmp_path):
    """kb_root is None (not AttributeError) in builtin mode."""
    root = _make_fake_kb(tmp_path)
    flags = _make_full_flags(tmp_path, memory_provider="builtin")
    mp = MemoryProvider(kb_root=str(root), flags_path=str(flags))
    assert mp.kb_root is None


# =============================================================================
# Non-existent root
# =============================================================================


def test_nonexistent_root_raises(tmp_path):
    """A non-existent KB root raises MemoryProviderError."""
    flags = _make_full_flags(tmp_path, memory_provider="kb")
    with pytest.raises(MemoryProviderError, match="does not exist"):
        MemoryProvider(kb_root=str(tmp_path / "does_not_exist"), flags_path=str(flags))


# =============================================================================
# KB server init failure in garvis mode => raises MemoryProviderError
# =============================================================================


def test_garvis_mode_kb_init_failure_raises(tmp_path):
    """When both KB server and PersonalMemory fail in garvis mode, constructor raises MemoryProviderError."""
    root = _make_fake_kb(tmp_path)
    # Use a path that will cause KBServer init to fail (kb_mcp off)
    # and PersonalMemory also fails (personal_memory off)
    flags = _make_full_flags(tmp_path, memory_provider="kb", kb_mcp="off", personal_memory="off")
    with pytest.raises(MemoryProviderError, match="KB server init failed"):
        MemoryProvider(kb_root=str(root), flags_path=str(flags))
