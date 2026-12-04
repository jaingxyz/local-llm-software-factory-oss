"""Tests for the Hermes context-cap install/rollback (factory-43d). Temp HERMES_HOME only."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from factory.engine import hermes_context_cap as hcc

ORIGINAL = (
    "model:\n"
    "  provider: custom\n"
    "  context_length: 262144   # comment kept\n"
    "agent:\n"
    "  temperature: 0.3\n"
    "compression:\n"
    "  enabled: true\n"
    "  threshold: 0.5\n"
)


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    d = tmp_path / ".hermes"
    d.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(d))
    return d


def _write(home: Path, text: str = ORIGINAL) -> Path:
    p = home / "config.yaml"
    p.write_bytes(text.encode())
    return p


def _backups(home: Path) -> list[Path]:
    return sorted(home.glob(f"config.yaml-*{hcc._BACKUP_SUFFIX}"))


def test_install_backs_up_and_writes_keys_hermes_reads(home):
    cfg = _write(home)
    changed = hcc.install()
    assert changed == {"model.context_length": 131072, "compression.threshold_tokens": 98304}
    [backup] = _backups(home)
    assert backup.read_bytes() == ORIGINAL.encode()
    data = yaml.safe_load(cfg.read_text())
    assert data["model"]["context_length"] == 131072
    assert data["compression"]["threshold_tokens"] == 98304
    # Untouched: the ratio threshold, other keys, and no inert agent.* keys added.
    assert data["compression"]["threshold"] == 0.5
    assert data["model"]["provider"] == "custom"
    assert data["agent"] == {"temperature": 0.3}


def test_install_is_idempotent_and_adds_no_backup(home):
    cfg = _write(home)
    hcc.install()
    after_first = cfg.read_bytes()
    assert hcc.install() == {}
    assert cfg.read_bytes() == after_first
    assert len(_backups(home)) == 1


def test_install_twice_then_rollback_restores_original_byte_for_byte(home):
    cfg = _write(home)
    hcc.install()
    hcc.install()
    assert hcc.rollback() is True
    assert cfg.read_bytes() == ORIGINAL.encode()


def test_install_removes_inert_r1_agent_keys(home):
    cfg = _write(home, ORIGINAL.replace(
        "  temperature: 0.3\n",
        "  temperature: 0.3\n  context_length: 131072\n  compression_threshold: 32768\n"))
    changed = hcc.install()
    assert changed["agent.context_length"] is None
    assert changed["agent.compression_threshold"] is None
    assert yaml.safe_load(cfg.read_text())["agent"] == {"temperature": 0.3}


def test_install_keeps_agent_keys_with_other_values(home):
    cfg = _write(home, ORIGINAL.replace("  temperature: 0.3\n", "  temperature: 0.3\n  context_length: 5000\n"))
    hcc.install()
    assert yaml.safe_load(cfg.read_text())["agent"]["context_length"] == 5000


def test_install_creates_missing_compression_section(home):
    cfg = _write(home, "model:\n  provider: custom\n")
    hcc.install()
    data = yaml.safe_load(cfg.read_text())
    assert data["compression"] == {"threshold_tokens": 98304}
    assert hcc.rollback() and cfg.read_bytes() == b"model:\n  provider: custom\n"


def test_install_dry_run_writes_nothing(home):
    cfg = _write(home)
    changed = hcc.install(dry_run=True)
    assert "model.context_length" in changed and "compression.threshold_tokens" in changed
    assert cfg.read_bytes() == ORIGINAL.encode()
    assert _backups(home) == []


def test_install_no_config_file(home):
    assert hcc.install() == {}
    assert list(home.iterdir()) == []


def test_rollback_no_backup(home):
    _write(home)
    assert hcc.rollback() is False


def test_cli_install_and_rollback(home):
    cfg = _write(home)
    assert hcc.main(["install", "--dry-run"]) == 0
    assert cfg.read_bytes() == ORIGINAL.encode()
    assert hcc.main(["install"]) == 0
    assert yaml.safe_load(cfg.read_text())["model"]["context_length"] == 131072
    assert hcc.main(["rollback"]) == 0
    assert cfg.read_bytes() == ORIGINAL.encode()
    assert hcc.main([]) == 2
    assert hcc.main(["bogus"]) == 2
