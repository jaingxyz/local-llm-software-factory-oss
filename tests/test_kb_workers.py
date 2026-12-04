"""Tests for S6/M5: local workers read preferences/skills via KB read-only; cloud gets skills only.

Acceptance:
  - strands/hermes read-only KB access tested.
  - agy/cloud refused KB and get scanned skills only.
  - Suite passes; $0.

Feature flag: worker_kb (off by default). Rollback: flag off.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from factory.kb.client import (
    KBClient,
    get_preferences_readonly,
    recall_readonly,
    _is_worker_kb_enabled,
)
from factory.kb.skill_scan import (
    scan_skills_for_class_p,
    scan_and_refuse_if_class_p,
    is_cloud_engine,
    check_engine_kb_access,
)
from factory.kb.server import (
    KBServer,
    ConfirmationError,
    MEMORY_TYPES,
)


# =============================================================================
# Helpers
# =============================================================================


@pytest.fixture(autouse=True)
def _isolate_kb_root(tmp_path, monkeypatch):
    """Never let a test read the real KB (~/code/garvis-memory)."""
    monkeypatch.delenv("KB_MEMORY_ROOT", raising=False)
    monkeypatch.setattr(
        "factory.kb.server.DEFAULT_ROOT", str(tmp_path / "no-default-kb")
    )


def _make_fake_kb(tmp_path: Path) -> Path:
    """Build a minimal fake KB tree with all five memory types."""
    root = tmp_path / "kb-fake"
    for t in MEMORY_TYPES:
        (root / t).mkdir(parents=True)
    return root


def _make_kb_flags(tmp_path: Path) -> Path:
    """Write a tiny factory-flags.yaml with worker_kb: on and kb_mcp: on."""
    p = tmp_path / "kb_flags.yaml"
    p.write_text("worker_kb: on\nkb_mcp: on\n")
    return p


def _make_off_flags(tmp_path: Path) -> Path:
    """Write a tiny factory-flags.yaml with worker_kb: off."""
    p = tmp_path / "kb_flags.yaml"
    p.write_text("worker_kb: off\n")
    return p


def _make_kb_with_prefs(tmp_path: Path) -> Path:
    """Build a fake KB tree with a preference entry."""
    kb_root = _make_fake_kb(tmp_path)
    (kb_root / "preference" / "theme.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc123\n---\nDark mode enabled."
    )
    (kb_root / "preference" / "language.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: def456\n---\nEnglish preferred."
    )
    return kb_root


# =============================================================================
# Feature flag: worker_kb (off by default)
# =============================================================================


def test_worker_kb_flag_off_prevents_client(tmp_path):
    """When worker_kb flag is off, KBClient raises RuntimeError."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_off_flags(tmp_path)
    with pytest.raises(RuntimeError, match="worker_kb flag is off"):
        KBClient(kb_root=str(kb_root), engine="strands", flags_path=str(flags))


def test_worker_kb_flag_off_prevents_readonly_functions(tmp_path):
    """When worker_kb flag is off, read-only functions raise RuntimeError."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_off_flags(tmp_path)
    with pytest.raises(RuntimeError, match="worker_kb flag is off"):
        get_preferences_readonly(kb_root=str(kb_root), flags_path=str(flags))
    with pytest.raises(RuntimeError, match="worker_kb flag is off"):
        recall_readonly(kb_root=str(kb_root), flags_path=str(flags))


def test_worker_kb_flag_on_allows_client(tmp_path):
    """When worker_kb flag is on, KBClient is allowed."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    client = KBClient(kb_root=str(kb_root), engine="strands", flags_path=str(flags))
    assert client.root == kb_root.resolve()


def test_is_worker_kb_enabled_off(tmp_path):
    """_is_worker_kb_enabled returns False when flag is off."""
    flags = _make_off_flags(tmp_path)
    assert _is_worker_kb_enabled(flags_path=str(flags)) is False


def test_is_worker_kb_enabled_on(tmp_path):
    """_is_worker_kb_enabled returns True when flag is on."""
    flags = _make_kb_flags(tmp_path)
    assert _is_worker_kb_enabled(flags_path=str(flags)) is True


# =============================================================================
# Engine guard: cloud/agy refused KB access
# =============================================================================


def test_cloud_engine_refused_by_client(tmp_path):
    """KBClient refuses cloud engine."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    with pytest.raises(PermissionError, match="refuses engine"):
        KBClient(kb_root=str(kb_root), engine="cloud", flags_path=str(flags))


def test_agy_engine_refused_by_client(tmp_path):
    """KBClient refuses agy engine."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    with pytest.raises(PermissionError, match="refuses engine"):
        KBClient(kb_root=str(kb_root), engine="agy", flags_path=str(flags))


def test_hermes_allowed_by_client(tmp_path):
    """KBClient allows hermes engine."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    client = KBClient(kb_root=str(kb_root), engine="hermes", flags_path=str(flags))
    assert client.engine == "hermes"


def test_strands_allowed_by_client(tmp_path):
    """KBClient allows strands engine."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    client = KBClient(kb_root=str(kb_root), engine="strands", flags_path=str(flags))
    assert client.engine == "strands"


# =============================================================================
# KBClient read-only operations
# =============================================================================


def test_client_get_preferences_empty(tmp_path):
    """KBClient.get_preferences returns empty when no preferences exist."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    client = KBClient(kb_root=str(kb_root), engine="strands", flags_path=str(flags))
    prefs = client.get_preferences()
    assert prefs == []


def test_client_get_preferences_returns_entries(tmp_path):
    """KBClient.get_preferences returns preference entries."""
    kb_root = _make_kb_with_prefs(tmp_path)
    flags = _make_kb_flags(tmp_path)
    client = KBClient(kb_root=str(kb_root), engine="strands", flags_path=str(flags))
    prefs = client.get_preferences()
    assert len(prefs) == 2
    filenames = {p["filename"] for p in prefs}
    assert "theme" in filenames
    assert "language" in filenames


def test_client_recall_all_types(tmp_path):
    """KBClient.recall returns entries from all memory types."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc1\n---\nParis is the capital of France."
    )
    (kb_root / "policy" / "security.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc2\n---\nAll data must be encrypted."
    )
    client = KBClient(kb_root=str(kb_root), engine="strands", flags_path=str(flags))
    results = client.recall()
    assert len(results) == 2
    types_found = {r["memory_type"] for r in results}
    assert types_found == {"fact", "policy"}


def test_client_recall_filters_by_type(tmp_path):
    """KBClient.recall filters by memory_type."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc1\n---\nParis is the capital of France."
    )
    (kb_root / "policy" / "security.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc2\n---\nAll data must be encrypted."
    )
    client = KBClient(kb_root=str(kb_root), engine="strands", flags_path=str(flags))
    results = client.recall(memory_type="fact")
    assert len(results) == 1
    assert results[0]["memory_type"] == "fact"


def test_client_recall_filters_by_filename(tmp_path):
    """KBClient.recall filters by filename."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc1\n---\nParis is the capital of France."
    )
    (kb_root / "fact" / "population.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc2\n---\nParis has 2 million people."
    )
    client = KBClient(kb_root=str(kb_root), engine="strands", flags_path=str(flags))
    results = client.recall(filename="capital")
    assert len(results) == 1
    assert results[0]["filename"] == "capital"


def test_client_recall_filters_by_query(tmp_path):
    """KBClient.recall filters by query (case-insensitive)."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc1\n---\nParis is the capital of France."
    )
    (kb_root / "fact" / "population.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc2\n---\nLondon has 9 million people."
    )
    client = KBClient(kb_root=str(kb_root), engine="strands", flags_path=str(flags))
    results = client.recall(query="paris")
    assert len(results) == 1
    assert results[0]["filename"] == "capital"


def test_client_list_types(tmp_path):
    """KBClient.list_types returns all five memory types."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    client = KBClient(kb_root=str(kb_root), engine="strands", flags_path=str(flags))
    types = client.list_types()
    assert types == list(MEMORY_TYPES)
    assert len(types) == 5


def test_client_read_all_entries_latest_only(tmp_path):
    """KBClient.read_all_entries returns only the latest version (no superseded)."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: base1234567890\n---\nParis is the capital of France."
    )
    (kb_root / "fact" / "capital_v1.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-02T00:00:00+00:00\n- source: manual\n- entry_id: v11234567890\n- supersedes: base1234567890\n---\nLyon is the capital."
    )
    client = KBClient(kb_root=str(kb_root), engine="strands", flags_path=str(flags))
    all_entries = client.read_all_entries(memory_type="fact")
    # Now returns only the latest version (same as recall)
    assert len(all_entries) == 1
    # capital_v1 is the versioned file (higher version number) so it wins
    assert all_entries[0]["filename"] == "capital_v1"
    assert "Lyon is the capital" in all_entries[0]["content"]


# =============================================================================
# Convenience functions
# =============================================================================


def test_get_preferences_readonly_returns_entries(tmp_path):
    """get_preferences_readonly returns preference entries."""
    kb_root = _make_kb_with_prefs(tmp_path)
    flags = _make_kb_flags(tmp_path)
    prefs = get_preferences_readonly(
        kb_root=str(kb_root), engine="strands", flags_path=str(flags)
    )
    assert len(prefs) == 2


def test_recall_readonly_returns_entries(tmp_path):
    """recall_readonly returns memory entries."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    (kb_root / "fact" / "capital.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc1\n---\nParis is the capital of France."
    )
    results = recall_readonly(
        kb_root=str(kb_root), engine="strands", flags_path=str(flags)
    )
    assert len(results) == 1
    assert results[0]["filename"] == "capital"


# =============================================================================
# Skill scanning for class P content
# =============================================================================


def test_scan_skills_no_violations(tmp_path):
    """scan_skills_for_class_p returns empty when no class P content."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "skill1.md").write_text("# Skill 1\nSome generic content.\n")
    (skills_dir / "skill2.md").write_text("# Skill 2\nAnother generic skill.\n")
    flags = _make_kb_flags(tmp_path)
    violations = scan_skills_for_class_p(
        skills_dir=str(skills_dir), flags_path=str(flags)
    )
    assert violations == []


def test_scan_skills_finds_class_p_content(tmp_path):
    """scan_skills_for_class_p detects class P indicators in skills."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "skill1.md").write_text(
        "# Skill\npreference: dark mode\n"
    )
    flags = _make_kb_flags(tmp_path)
    violations = scan_skills_for_class_p(
        skills_dir=str(skills_dir), flags_path=str(flags)
    )
    assert len(violations) == 1
    assert violations[0]["file"] == "skill1.md"


def test_scan_skills_finds_kb_content(tmp_path):
    """scan_skills_for_class_p detects KB content in skills."""
    kb_root = _make_fake_kb(tmp_path)
    (kb_root / "preference" / "theme.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc123\n---\nDark mode enabled."
    )
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "skill1.md").write_text(
        "# Skill\npreference: dark mode\n"
    )
    flags = _make_kb_flags(tmp_path)
    violations = scan_skills_for_class_p(
        skills_dir=str(skills_dir), kb_root=str(kb_root), flags_path=str(flags)
    )
    assert len(violations) >= 1


def test_scan_skills_nonexistent_dir_returns_empty(tmp_path):
    """scan_skills_for_class_p returns empty when skills_dir doesn't exist."""
    flags = _make_kb_flags(tmp_path)
    violations = scan_skills_for_class_p(
        skills_dir=str(tmp_path / "nonexistent"), flags_path=str(flags)
    )
    assert violations == []


def test_scan_and_refuse_if_class_p_raises(tmp_path):
    """scan_and_refuse_if_class_p raises PermissionError when class P found."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "skill1.md").write_text(
        "# Skill\npreference: dark mode\n"
    )
    flags = _make_kb_flags(tmp_path)
    with pytest.raises(PermissionError, match="Class P content found"):
        scan_and_refuse_if_class_p(
            skills_dir=str(skills_dir), flags_path=str(flags)
        )


def test_scan_and_refuse_if_class_p_succeeds_when_clean(tmp_path):
    """scan_and_refuse_if_class_p succeeds when no class P content."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "skill1.md").write_text(
        "# Skill\nSome generic content.\n"
    )
    flags = _make_kb_flags(tmp_path)
    scan_and_refuse_if_class_p(
        skills_dir=str(skills_dir), flags_path=str(flags)
    )  # no error


def test_scan_skills_flag_off_raises(tmp_path):
    """scan_skills_for_class_p raises RuntimeError when worker_kb flag is off."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    flags = _make_off_flags(tmp_path)
    with pytest.raises(RuntimeError, match="worker_kb flag is off"):
        scan_skills_for_class_p(
            skills_dir=str(skills_dir), flags_path=str(flags)
        )


# =============================================================================
# Cloud engine detection
# =============================================================================


def test_is_cloud_engine_cloud():
    """is_cloud_engine returns True for cloud."""
    assert is_cloud_engine("cloud") is True


def test_is_cloud_engine_agy():
    """is_cloud_engine returns True for agy."""
    assert is_cloud_engine("agy") is True


def test_is_cloud_engine_hermes():
    """is_cloud_engine returns False for hermes."""
    assert is_cloud_engine("hermes") is False


def test_is_cloud_engine_strands():
    """is_cloud_engine returns False for strands."""
    assert is_cloud_engine("strands") is False


def test_check_engine_kb_access_cloud():
    """check_engine_kb_access returns False for cloud."""
    assert check_engine_kb_access("cloud") is False


def test_check_engine_kb_access_agy():
    """check_engine_kb_access returns False for agy."""
    assert check_engine_kb_access("agy") is False


def test_check_engine_kb_access_hermes():
    """check_engine_kb_access returns True for hermes."""
    assert check_engine_kb_access("hermes") is True


def test_check_engine_kb_access_strands():
    """check_engine_kb_access returns True for strands."""
    assert check_engine_kb_access("strands") is True


# =============================================================================
# KBClient integration with KBServer (read-only access)
# =============================================================================


def test_client_reads_server_written_entries(tmp_path):
    """KBClient can read entries written by KBServer."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)

    # Write an entry via KBServer (write operations)
    server = KBServer(
        kb_root=str(kb_root),
        engine="hermes",
        flags_path=str(flags),
        confirm_callback=lambda p: True,
    )
    server.remember(
        memory_type="fact",
        filename="test",
        content="test content from server",
        author="testuser",
    )

    # Read the same entry via KBClient (read-only)
    client = KBClient(kb_root=str(kb_root), engine="strands", flags_path=str(flags))
    results = client.recall(memory_type="fact")
    assert len(results) == 1
    assert "test content from server" in results[0]["content"]
    assert results[0]["provenance"]["author"] == "testuser"


def test_client_prefers_latest_version(tmp_path):
    """KBClient.get_preferences returns only the latest version after supersede."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)

    # Write initial entry
    (kb_root / "preference" / "theme.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc123\n---\nLight mode."
    )

    server = KBServer(
        kb_root=str(kb_root),
        engine="hermes",
        flags_path=str(flags),
        confirm_callback=lambda p: True,
    )
    server.supersede(
        memory_type="preference",
        filename="theme",
        new_content="Dark mode.",
    )

    client = KBClient(kb_root=str(kb_root), engine="strands", flags_path=str(flags))
    prefs = client.get_preferences()
    assert len(prefs) == 1
    assert "Dark mode" in prefs[0]["content"]
    assert "Light mode" not in prefs[0]["content"]


def test_client_refuses_cloud_engine(tmp_path):
    """KBClient refuses cloud engine — cloud gets scanned skills only."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    with pytest.raises(PermissionError, match="refuses engine"):
        KBClient(kb_root=str(kb_root), engine="cloud", flags_path=str(flags))
    # Cloud should use skill_scan instead
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "skill1.md").write_text("# Generic skill\n")
    scan_and_refuse_if_class_p(
        skills_dir=str(skills_dir), flags_path=str(flags)
    )  # succeeds — no class P


def test_client_refuses_agy_engine(tmp_path):
    """KBClient refuses agy engine — agy gets scanned skills only."""
    kb_root = _make_fake_kb(tmp_path)
    flags = _make_kb_flags(tmp_path)
    with pytest.raises(PermissionError, match="refuses engine"):
        KBClient(kb_root=str(kb_root), engine="agy", flags_path=str(flags))


# =============================================================================
# Strands session KB read hook
# =============================================================================


def test_kb_preferences_load_hook_disabled(tmp_path, monkeypatch):
    """When worker_kb flag is off, _load_kb_preferences returns empty string."""
    import importlib.util

    flags = _make_off_flags(tmp_path)
    spec = importlib.util.spec_from_file_location(
        "strands_session",
        Path(__file__).resolve().parents[1] / "factory" / "engine" / "strands_session.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Monkeypatch FLAGS_PATH to a flags file with worker_kb: off.
    # This ensures the test doesn't read the real config/factory-flags.yaml.
    monkeypatch.setattr(
        "factory.flags.FLAGS_PATH",
        str(flags),
    )

    # With no KB root or flag off, should return ("", 0)
    result, count = mod._load_kb_preferences(str(tmp_path))
    assert result == ""
    assert count == 0


def test_kb_preferences_load_hook_enabled(tmp_path, monkeypatch):
    """When worker_kb flag is on, _load_kb_preferences returns preferences."""
    kb_root = _make_kb_with_prefs(tmp_path)
    flags = _make_kb_flags(tmp_path)

    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "strands_session",
        Path(__file__).resolve().parents[1] / "factory" / "engine" / "strands_session.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Set KB_MEMORY_ROOT to the temporary KB so the hook reads it.
    monkeypatch.setenv("KB_MEMORY_ROOT", str(kb_root))

    # Place the flags file where the hook resolves it:
    # The hook uses factory.flags.FLAGS_PATH which resolves to the repo root's
    # config/factory-flags.yaml. For a worktree, that's the worktree's own
    # config/ directory.  We set the FLAGS_PATH override to point to our
    # temporary flags file.
    monkeypatch.setattr(
        "factory.flags.FLAGS_PATH",
        str(flags),
    )

    supplement, count = mod._load_kb_preferences(str(tmp_path))
    assert "Dark mode" in supplement or "English" in supplement
    assert count == 2  # theme + language


# =============================================================================
# Additional tests: _strands_session with stub agent_factory, cloud no-KB
# =============================================================================


def test_strands_session_preferences_reach_prompt(tmp_path, monkeypatch, capsys):
    """_strands_session logs the KB trace and passes preferences to _create_agent."""
    from factory.engine import strands_session as ss

    kb_root = _make_kb_with_prefs(tmp_path)
    flags = _make_kb_flags(tmp_path)
    monkeypatch.setattr("factory.flags.FLAGS_PATH", str(flags))
    monkeypatch.setenv("KB_MEMORY_ROOT", str(kb_root))

    captured = {}

    def fake_create_agent(model_url, model_id, temperature, system_prompt=ss.SYSTEM_PROMPT):
        captured["system_prompt"] = system_prompt
        return lambda prompt: None

    monkeypatch.setattr(ss, "_model_url", lambda: "http://127.0.0.1:1/v1")
    monkeypatch.setattr(ss, "_resolve_model_id", lambda url: "stub")
    monkeypatch.setattr(ss, "_get_temperature", lambda: 0.2)
    monkeypatch.setattr(ss, "_create_agent", fake_create_agent)

    pf = tmp_path / "prompt.txt"
    pf.write_text("do work")
    ss._strands_session(str(tmp_path), str(pf))

    out = capsys.readouterr().out
    assert "KB preferences loaded: 2 entry(s)" in out
    prompt = captured["system_prompt"]
    assert prompt.startswith(ss.SYSTEM_PROMPT)
    assert "Your personal preferences (from KB):" in prompt
    assert "Dark mode enabled." in prompt
    assert "English preferred." in prompt


def test_strands_session_no_kb_trace_when_flag_off(tmp_path, monkeypatch, capsys):
    """With worker_kb off, no KB trace and the default system prompt is used."""
    from factory.engine import strands_session as ss

    flags = _make_off_flags(tmp_path)
    monkeypatch.setattr("factory.flags.FLAGS_PATH", str(flags))

    captured = {}

    def fake_create_agent(model_url, model_id, temperature, system_prompt=ss.SYSTEM_PROMPT):
        captured["system_prompt"] = system_prompt
        return lambda prompt: None

    monkeypatch.setattr(ss, "_model_url", lambda: "http://127.0.0.1:1/v1")
    monkeypatch.setattr(ss, "_resolve_model_id", lambda url: "stub")
    monkeypatch.setattr(ss, "_get_temperature", lambda: 0.2)
    monkeypatch.setattr(ss, "_create_agent", fake_create_agent)

    pf = tmp_path / "prompt.txt"
    pf.write_text("do work")
    ss._strands_session(str(tmp_path), str(pf))

    captured_io = capsys.readouterr()
    assert "KB preferences" not in captured_io.out
    assert "KB preferences" not in captured_io.err
    assert captured["system_prompt"] == ss.SYSTEM_PROMPT


def test_kb_preferences_load_error_is_logged(tmp_path, monkeypatch, capsys):
    """An unexpected KB error yields no preferences but logs one stderr line."""
    from factory.engine import strands_session as ss
    import factory.kb.client as kb_client

    flags = _make_kb_flags(tmp_path)
    monkeypatch.setattr("factory.flags.FLAGS_PATH", str(flags))
    monkeypatch.setenv("KB_MEMORY_ROOT", str(_make_kb_with_prefs(tmp_path)))

    def boom(self):
        raise OSError("disk gone")

    monkeypatch.setattr(kb_client.KBClient, "get_preferences", boom)
    supplement, count = ss._load_kb_preferences(str(tmp_path))
    assert (supplement, count) == ("", 0)
    err = capsys.readouterr().err
    assert "KB preferences not loaded: OSError: disk gone" in err


# =============================================================================
# Preflight cloud skill scan (Finding 1: MAJOR)
# =============================================================================


def test_preflight_cloud_scan_refuses_class_p(tmp_path, monkeypatch, capsys):
    """Preflight with cloud engine and class-P skills returns 3."""
    from factory.runner.hooks import main

    # Create a skills folder with class P content
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "SKILL.md").write_text(
        "# My Skill\npreference: dark mode\n"
    )

    # Create a flags file with worker_kb: on
    flags = _make_kb_flags(tmp_path)

    # Run preflight with a cloud engine
    rc = main([
        "preflight",
        "--card", "test-card",
        "--worktree", str(tmp_path),
        "--engine", "agy",
        "--flags-path", str(flags),
    ])
    assert rc == 3  # refused
    err = capsys.readouterr().err
    assert "refuse class-P in skills" in err
    assert "scan error" not in err


def test_preflight_cloud_scan_allows_clean_skills(tmp_path, monkeypatch):
    """Preflight with cloud engine and clean skills returns 0."""
    from factory.runner.hooks import main

    # Create a skills folder with no class P content
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "SKILL.md").write_text(
        "# My Skill\nGeneric content here.\n"
    )

    # Create a flags file with worker_kb: on
    flags = _make_kb_flags(tmp_path)

    # Run preflight with a cloud engine
    rc = main([
        "preflight",
        "--card", "test-card",
        "--worktree", str(tmp_path),
        "--engine", "cloud",
        "--flags-path", str(flags),
    ])
    assert rc == 0  # allowed


def test_preflight_cloud_scan_no_skills_folder(tmp_path, monkeypatch):
    """Preflight with cloud engine and no skills folder returns 0."""
    from factory.runner.hooks import main

    # No skills folder at all
    flags = _make_kb_flags(tmp_path)

    # Run preflight with a cloud engine
    rc = main([
        "preflight",
        "--card", "test-card",
        "--worktree", str(tmp_path),
        "--engine", "agy",
        "--flags-path", str(flags),
    ])
    assert rc == 0  # allowed (no skills to scan)


def test_preflight_cloud_scan_with_kb_root(tmp_path, monkeypatch):
    """Preflight with cloud engine, KB root, and matching KB content in skills."""
    from factory.runner.hooks import main

    # Create a KB with a preference entry
    kb_root = _make_fake_kb(tmp_path)
    (kb_root / "preference" / "theme.md").write_text(
        "---\n- author: user\n- timestamp: 2026-01-01T00:00:00+00:00\n- source: manual\n- entry_id: abc123\n---\nDark mode enabled."
    )

    # Create a skills folder that contains the KB content (cross-ref match)
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "SKILL.md").write_text(
        "# My Skill\nDark mode enabled.\n"
    )

    # Create a flags file with worker_kb: on
    flags = _make_kb_flags(tmp_path)

    # Set KB_MEMORY_ROOT so the cross-reference comparison works
    monkeypatch.setenv("KB_MEMORY_ROOT", str(kb_root))

    # Run preflight with cloud engine
    rc = main([
        "preflight",
        "--card", "test-card",
        "--worktree", str(tmp_path),
        "--engine", "cloud",
        "--flags-path", str(flags),
    ])
    # Should refuse because the skill file contains KB content
    assert rc == 3


def test_preflight_cloud_scan_uses_default_kb_root(tmp_path, monkeypatch, capsys):
    """Without KB_MEMORY_ROOT, preflight compares skills against DEFAULT_ROOT."""
    from factory.runner.hooks import main

    kb_root = _make_kb_with_prefs(tmp_path)
    monkeypatch.delenv("KB_MEMORY_ROOT", raising=False)
    monkeypatch.setattr("factory.kb.server.DEFAULT_ROOT", str(kb_root))

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    # Unlabelled preference copied verbatim — only the KB comparison catches it.
    (skills_dir / "SKILL.md").write_text("# My Skill\nDark mode enabled.\n")
    flags = _make_kb_flags(tmp_path)

    rc = main([
        "preflight",
        "--card", "test-card",
        "--worktree", str(tmp_path),
        "--engine", "cloud",
        "--flags-path", str(flags),
    ])
    assert rc == 3
    err = capsys.readouterr().err
    assert "kb_content" in err
    assert "scan error" not in err


# =============================================================================
# Scanner precision: local-only skills, frontmatter, ordinary text
# =============================================================================


def test_scan_skips_local_only_garvis_skill(tmp_path):
    """The garvis skill is local-only: not scanned, not cloud-syncable."""
    from factory.kb.skill_scan import cloud_syncable_skills

    skills_dir = tmp_path / "skills"
    (skills_dir / "garvis").mkdir(parents=True)
    (skills_dir / "garvis" / "SKILL.md").write_text(
        "Log: `~/.hermes/logs/garvis-sweep.log`\nKB_MEMORY_ROOT=~/code/garvis-memory\n"
    )
    (skills_dir / "generic").mkdir()
    (skills_dir / "generic" / "SKILL.md").write_text("# Generic\nRun the tests.\n")
    flags = _make_kb_flags(tmp_path)

    assert scan_skills_for_class_p(skills_dir=str(skills_dir), flags_path=str(flags)) == []
    assert cloud_syncable_skills(skills_dir) == ["generic"]


def test_scan_repo_skills_dir_is_clean(tmp_path):
    """The repo's real ops/hermes/skills tree does not refuse cloud preflight."""
    repo_skills = Path(__file__).resolve().parents[1] / "ops" / "hermes" / "skills"
    flags = _make_kb_flags(tmp_path)
    assert scan_skills_for_class_p(skills_dir=str(repo_skills), flags_path=str(flags)) == []


@pytest.mark.parametrize("line", [
    "Pass the token: from the env",
    "memory: see the docs",
    "kb: optional",
    "account: per-user",
    "Build 2026103012 finished",
    "Co-Authored-By: Claude <noreply@anthropic.com>",
    "Signed-off-by: Dev <dev@example.com>",
])
def test_scan_ignores_ordinary_skill_text(tmp_path, line):
    """Ordinary skill prose, bare numbers and commit trailers are not class P."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "SKILL.md").write_text(f"# Skill\n{line}\n")
    flags = _make_kb_flags(tmp_path)
    assert scan_skills_for_class_p(skills_dir=str(skills_dir), flags_path=str(flags)) == []


@pytest.mark.parametrize("line", [
    "email: someone@example.org",
    "Call 415-555-0123 after six",
    "password: hunter22",
    "Stored under ~/code/garvis-memory",
])
def test_scan_flags_personal_data(tmp_path, line):
    """Labelled PII, separated phone numbers and the KB path are class P."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "SKILL.md").write_text(f"# Skill\n{line}\n")
    flags = _make_kb_flags(tmp_path)
    assert len(scan_skills_for_class_p(skills_dir=str(skills_dir), flags_path=str(flags))) == 1


def test_scan_skips_frontmatter(tmp_path):
    """YAML frontmatter is structural and not scanned; the body still is."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "SKILL.md").write_text(
        "---\nname: demo\nauthor_email: a@example.org\n---\n# Demo\npreference: dark\n"
    )
    flags = _make_kb_flags(tmp_path)
    v = scan_skills_for_class_p(skills_dir=str(skills_dir), flags_path=str(flags))
    assert [x["line"] for x in v] == [6]
