"""Tests: feature flag off => no-op (exit 0)."""
from pathlib import Path

from factory.runner.auto_recovery import (
    _is_auto_recovery_enabled,
    decide,
)
from factory.runner.hooks import main


def _write_flags(tmp_path: Path, content: str) -> str:
    p = tmp_path / "factory-flags.yaml"
    p.write_text(content)
    return str(p)


def test_flag_off_is_noop(tmp_path):
    """auto_stall_recovery: off => _is_auto_recovery_enabled returns False."""
    flags_path = _write_flags(tmp_path, "auto_stall_recovery: off\n")
    assert not _is_auto_recovery_enabled(flags_path)


def test_flag_missing_is_noop(tmp_path):
    """Missing flag key => defaults to off."""
    flags_path = _write_flags(tmp_path, "")
    assert not _is_auto_recovery_enabled(flags_path)


def test_flag_not_present_file_is_noop(tmp_path):
    """Non-existent flags file => defaults to off."""
    assert not _is_auto_recovery_enabled(str(tmp_path / "nope.yaml"))


def test_decide_flag_off_returns_none(tmp_path):
    """When flag is off, decide() returns None."""
    flags_path = _write_flags(tmp_path, "auto_stall_recovery: off\n")
    result = decide(
        card="card-001", round=1, engine="hermes",
        status="aborted stalled", jobs_dir=str(tmp_path / "jobs"),
        tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
    )
    assert result is None


def test_main_auto_recover_flag_off_exits_0(tmp_path):
    """hooks main auto-recover phase with flag off => exits 0."""
    flags_path = _write_flags(tmp_path, "auto_stall_recovery: off\n")
    rc = main([
        "auto-recover",
        "--card", "card-001",
        "--round", "1",
        "--engine", "hermes",
        "--status", "aborted stalled",
        "--flags-path", flags_path,
    ])
    assert rc == 0
