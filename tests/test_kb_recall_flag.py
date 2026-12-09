"""factory_kb_recall flag: accessor + drift registration (factory-147)."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

import factory.docs.drift as drift
from factory import flags

REPO = Path(__file__).resolve().parent.parent
FLAGS_PATH = REPO / "config" / "factory-flags.yaml"


def _flags(tmp_path: Path, text: str) -> str:
    p = tmp_path / "factory-flags.yaml"
    p.write_text(text)
    return str(p)


def test_missing_key_reads_off(tmp_path):
    path = _flags(tmp_path, "version: 1\n")
    assert flags.factory_kb_recall_mode(path) == "off"


def test_each_valid_value_parses(tmp_path):
    for v in ("off", "shadow", "on"):
        path = _flags(tmp_path, f"factory_kb_recall: {v}\n")
        assert flags.factory_kb_recall_mode(path) == v


def test_bad_value_reads_off(tmp_path):
    path = _flags(tmp_path, "factory_kb_recall: maybe\n")
    assert flags.factory_kb_recall_mode(path) == "off"


def test_drift_accepts_three_values_and_rejects_others(monkeypatch):
    allowed = drift.FLAG_ALLOWED.get("factory_kb_recall")
    assert allowed == ("off", "shadow", "on")
    for v in ("off", "shadow", "on"):
        assert v in allowed
    assert "maybe" not in allowed
    real_read = drift._read

    def _read(rel, errors):
        if rel == drift.FLAGS_YAML:
            return re.sub(
                r"^(factory_kb_recall:[ \t]*)(off|shadow|on)\b", r"\g<1>maybe",
                FLAGS_PATH.read_text(), count=1, flags=re.M,
            )
        return real_read(rel, errors)

    monkeypatch.setattr(drift, "_read", _read)
    errors = drift.check_flags_and_kill_switch()
    assert any("factory_kb_recall" in e and "maybe" in e for e in errors)


def test_memory_provider_and_personal_memory_unchanged():
    data = yaml.safe_load(FLAGS_PATH.read_text())
    assert {False: "off", True: "on"}.get(data["factory_kb_recall"], data["factory_kb_recall"]) == "on"  # shadow soak passed; the maintainer 7 Dec 2026 11:48 AM PT: keep on
    assert data["memory_provider"] == "builtin"
    assert {False: "off", True: "on"}.get(data["personal_memory"], data["personal_memory"]) == "off"
