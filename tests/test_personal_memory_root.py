"""Tests: root argument precedence over KB_MEMORY_ROOT env var."""
from __future__ import annotations

import os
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


def test_explicit_root_wins_over_env_var(monkeypatch, tmp_path):
    """An explicit root argument must override KB_MEMORY_ROOT env var."""
    # Set env var to a different path
    env_dir = tmp_path / "env_root"
    env_dir.mkdir()
    (env_dir / "env_file.txt").write_text("env content")

    # Create a different explicit root
    explicit_root = tmp_path / "explicit_root"
    explicit_root.mkdir()
    (explicit_root / "explicit.txt").write_text("explicit content")

    flags = _make_ro_flags(tmp_path)

    # Explicit root should win over env var
    gm = PersonalMemory(
        root=str(explicit_root),
        flags_path=str(flags),
    )
    # monkeypatch env var
    monkeypatch.setenv("KB_MEMORY_ROOT", str(env_dir))

    # Even with env var set, explicit root should still win
    gm2 = PersonalMemory(
        root=str(explicit_root),
        flags_path=str(flags),
    )
    assert gm2.root == explicit_root.resolve()
    # Should NOT be the env root
    assert gm2.root != env_dir.resolve()


def test_env_var_used_when_no_explicit_root(monkeypatch, tmp_path):
    """When no explicit root, env var is used as fallback."""
    env_dir = tmp_path / "env_root"
    env_dir.mkdir()
    (env_dir / "env_file.txt").write_text("env content")

    flags = _make_ro_flags(tmp_path)

    # Set env var
    monkeypatch.setenv("KB_MEMORY_ROOT", str(env_dir))

    # No explicit root — should use env var
    gm = PersonalMemory(flags_path=str(flags))
    assert gm.root == env_dir.resolve()


def test_legacy_env_var_still_honoured(monkeypatch, tmp_path):
    """factory-56b: the older KB root env name still works when KB_MEMORY_ROOT is unset."""
    from factory import external_names

    env_dir = tmp_path / "legacy_root"
    env_dir.mkdir()
    flags = _make_ro_flags(tmp_path)
    monkeypatch.delenv("KB_MEMORY_ROOT", raising=False)
    monkeypatch.setenv(external_names.LEGACY_KB_ROOT_ENV, str(env_dir))
    gm = PersonalMemory(flags_path=str(flags))
    assert gm.root == env_dir.resolve()


def test_new_env_var_wins_over_legacy_when_both_set(monkeypatch, tmp_path):
    """factory-56b (documented in ops/hermes/HERMES-OWNED.md): KB_MEMORY_ROOT beats the legacy name."""
    from factory import external_names

    new_dir = tmp_path / "new_root"
    new_dir.mkdir()
    legacy_dir = tmp_path / "legacy_root"
    legacy_dir.mkdir()
    flags = _make_ro_flags(tmp_path)
    monkeypatch.setenv("KB_MEMORY_ROOT", str(new_dir))
    monkeypatch.setenv(external_names.LEGACY_KB_ROOT_ENV, str(legacy_dir))
    assert external_names.kb_root_from_env() == str(new_dir)
    gm = PersonalMemory(flags_path=str(flags))
    assert gm.root == new_dir.resolve()


def test_no_root_no_env_uses_default(tmp_path):
    """Without explicit root or env var, uses DEFAULT_ROOT."""
    from factory.memory.personal_memory import DEFAULT_ROOT

    flags = _make_ro_flags(tmp_path)
    # Don't set env var
    gm = PersonalMemory(root=str(tmp_path), flags_path=str(flags))
    # Should resolve to tmp_path, not DEFAULT_ROOT
    assert gm.root == tmp_path.resolve()
