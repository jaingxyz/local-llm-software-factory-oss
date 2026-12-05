"""KB recall core: privacy filter, ranking, budget, timeout, job artifact (factory-147)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import factory.memory.kb_recall as kb_recall

FIXTURE_KB = Path(__file__).resolve().parent / "fixtures" / "kb"


def _flags(tmp_path: Path, mode: str) -> str:
    p = tmp_path / "factory-flags.yaml"
    p.write_text(f"factory_kb_recall: {mode}\nworker_kb: on\n")
    return str(p)


def _read_artifact(tmp_path: Path, card="test-card", round_num=1) -> dict:
    return json.loads((tmp_path / f"{card}.r{round_num}.kb-recall.json").read_text())


def test_off_is_noop(tmp_path):
    flags = _flags(tmp_path, "off")
    result = kb_recall.recall_kb("test-card", 1, tmp_path, flags_path=flags, kb_root=str(FIXTURE_KB))
    assert result["mode"] == "off"
    assert result["text"] == ""
    assert result["injection_happened"] is False
    assert not (tmp_path / "test-card.r1.kb-recall.json").exists()


def test_shadow_writes_artifact_no_text(tmp_path):
    flags = _flags(tmp_path, "shadow")
    result = kb_recall.recall_kb("test-card", 1, tmp_path, flags_path=flags, kb_root=str(FIXTURE_KB))
    assert result["mode"] == "shadow"
    assert result["text"] == ""
    assert result["injection_happened"] is False
    artifact = _read_artifact(tmp_path)
    assert artifact["mode"] == "shadow"
    assert artifact["injection_happened"] is False


def test_on_returns_only_allowlisted_ids(tmp_path):
    flags = _flags(tmp_path, "on")
    result = kb_recall.recall_kb("test-card", 1, tmp_path, flags_path=flags, kb_root=str(FIXTURE_KB))
    assert result["mode"] == "on"
    assert result["injection_happened"] is True
    recalled_ids = [r["id"] for r in result["recalled"]]
    assert "id-policy-dreaming" in recalled_ids
    assert "id-fact-dreaming" in recalled_ids
    assert "id-fact-learning-loop" in recalled_ids
    # denied types/authors never appear
    assert "id-pref-dreaming" not in recalled_ids
    assert "id-ep-dreaming" not in recalled_ids
    assert "id-trace-dreaming" not in recalled_ids
    assert "id-fact-backfill" not in recalled_ids
    assert "id-fact-mmw" not in recalled_ids
    assert "id-fact-hermes-filename" not in recalled_ids
    assert "id-fact-classp" not in recalled_ids
    assert "id-fact-user" not in recalled_ids
    # text only contains recalled content
    assert "prefer small focused commits" in result["text"]
    assert "build takes ~2 minutes" in result["text"]


def test_denied_types_never_appear(tmp_path):
    flags = _flags(tmp_path, "on")
    result = kb_recall.recall_kb("test-card", 1, tmp_path, flags_path=flags, kb_root=str(FIXTURE_KB))
    dropped_ids = [d["id"] for d in result["dropped"]]
    assert "id-pref-dreaming" in dropped_ids
    assert "id-ep-dreaming" in dropped_ids
    assert "id-trace-dreaming" in dropped_ids
    assert "id-fact-backfill" in dropped_ids
    assert "id-fact-mmw" in dropped_ids
    assert "id-fact-hermes-filename" in dropped_ids
    assert "id-fact-classp" in dropped_ids
    assert "id-fact-user" in dropped_ids


def test_budget_truncation_logs_dropped_ids(tmp_path):
    # craft a big KB with many fact entries to force truncation
    big_kb = tmp_path / "big_kb"
    (big_kb / "fact").mkdir(parents=True)
    for i in range(40):
        (big_kb / "fact" / f"fact_{i:03d}.md").write_text(
            "---\n- author: dreaming\n- source: learning-loop\n"
            f"- timestamp: 2026-12-04T02:00:{i:02d}Z\n- entry_id: id-big-{i}\n---\n"
            + ("word " * 200)
        )
    flags = _flags(tmp_path, "on")
    result = kb_recall.recall_kb("test-card", 1, tmp_path, flags_path=flags, kb_root=str(big_kb))
    assert result["truncated"], "expected truncation"
    assert result["token_count"] <= 800
    artifact = _read_artifact(tmp_path)
    assert artifact["truncated"] == result["truncated"]
    assert artifact["token_count"] == result["token_count"]


def test_slow_kb_triggers_timeout(tmp_path, monkeypatch):
    import time

    flags = _flags(tmp_path, "on")
    monkeypatch.setattr(kb_recall, "TIMEOUT_SECONDS", 0.2)

    def slow_do_recall(kb_root, flags_path, engine):
        time.sleep(2.0)
        return {"entries": [], "client": None}

    monkeypatch.setattr(kb_recall, "_do_recall", slow_do_recall)

    start = time.monotonic()
    result = kb_recall.recall_kb("test-card", 1, tmp_path, flags_path=flags, kb_root=str(FIXTURE_KB))
    elapsed = time.monotonic() - start
    assert result["timeout"] is True
    assert result["text"] == ""
    assert elapsed < 1.5
    artifact = _read_artifact(tmp_path)
    assert artifact["timeout"] is True


def test_private_term_entry_is_dropped(tmp_path):
    flags = _flags(tmp_path, "on")
    result = kb_recall.recall_kb("test-card", 1, tmp_path, flags_path=flags, kb_root=str(FIXTURE_KB))
    dropped = {d["id"]: d["reason"] for d in result["dropped"]}
    assert "id-fact-private-term" in dropped
    assert "private_term" in dropped["id-fact-private-term"]
    assert "id-fact-private-term" not in [r["id"] for r in result["recalled"]]


def test_recall_texts_returns_per_entry_texts(tmp_path):
    flags = _flags(tmp_path, "on")
    texts = kb_recall.recall_texts("test-card", 1, tmp_path, flags_path=flags, kb_root=str(FIXTURE_KB))
    assert any("prefer small focused commits" in t for t in texts)
    # each entry text is a single entry (no blank-line splitting)
    for t in texts:
        assert "\n\n" not in t


def test_artifact_contains_no_entry_bodies(tmp_path):
    flags = _flags(tmp_path, "on")
    result = kb_recall.recall_kb("test-card", 1, tmp_path, flags_path=flags, kb_root=str(FIXTURE_KB))
    artifact = _read_artifact(tmp_path)
    raw = json.dumps(artifact)
    # bodies never appear
    assert "prefer small focused commits" not in raw
    assert "build takes ~2 minutes" not in raw
    assert "imported from hermes backfill" not in raw
    # fields present
    assert "mode" in artifact
    assert "injection_happened" in artifact
    assert "considered" in artifact
    assert "recalled" in artifact
    assert "dropped" in artifact
    assert "truncated" in artifact
    assert "token_count" in artifact
    assert "elapsed_seconds" in artifact


def test_recall_texts_helper(tmp_path):
    flags = _flags(tmp_path, "on")
    texts = kb_recall.recall_texts("test-card", 1, tmp_path, flags_path=flags, kb_root=str(FIXTURE_KB))
    assert any("prefer small focused commits" in t for t in texts)
    # off returns no texts
    flags_off = _flags(tmp_path, "off")
    assert kb_recall.recall_texts("test-card", 1, tmp_path, flags_path=flags_off, kb_root=str(FIXTURE_KB)) == []
