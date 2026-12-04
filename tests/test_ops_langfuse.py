"""Tests for langfuse engine aliases and store.py configuration."""
import os
import pytest
from factory.s0 import langfuse_scores
from factory.breaker import store


def test_langfuse_engine_allowlist_claude():
    """langfuse_scores accepts 'claude' in engine allowlist."""
    cr = langfuse_scores.CardResult(
        card_id="card-test",
        trace_id="card-test",
        ci_result="pass",
        claude_verdict="APPROVE",
        fix_rounds=1,
        wall_time_s=10.0,
        tokens=100,
        cost_usd=0.0,
        engine="claude",
    )
    scores = langfuse_scores.build_scores(cr)
    eng_score = next(s for s in scores if s["name"] == "engine")
    assert eng_score["value"] == "claude"


def test_langfuse_engine_allowlist_agy_alias():
    """langfuse_scores accepts 'agy' as an alias of 'antigravity'."""
    cr = langfuse_scores.CardResult(
        card_id="card-test",
        trace_id="card-test",
        ci_result="pass",
        claude_verdict="APPROVE",
        fix_rounds=1,
        wall_time_s=10.0,
        tokens=100,
        cost_usd=0.0,
        engine="agy",
    )
    scores = langfuse_scores.build_scores(cr)
    eng_score = next(s for s in scores if s["name"] == "engine")
    assert eng_score["value"] == "antigravity"


def test_langfuse_engine_unknown_rejected():
    """langfuse_scores rejects unrecognized engines."""
    cr = langfuse_scores.CardResult(
        card_id="card-test",
        trace_id="card-test",
        ci_result="pass",
        claude_verdict="APPROVE",
        fix_rounds=1,
        wall_time_s=10.0,
        tokens=100,
        cost_usd=0.0,
        engine="unknown_engine",
    )
    with pytest.raises(ValueError, match="unknown engine"):
        langfuse_scores.build_scores(cr)


def test_langfuse_scores_keyed_by_card_and_round():
    """Scores are keyed by card and round so history across rounds is preserved."""
    cr1 = langfuse_scores.CardResult(
        card_id="card-test",
        trace_id="card-test",
        ci_result="pass",
        claude_verdict="APPROVE",
        fix_rounds=1,
        wall_time_s=10.0,
        tokens=100,
        cost_usd=0.0,
        engine="claude",
    )
    cr2 = langfuse_scores.CardResult(
        card_id="card-test",
        trace_id="card-test",
        ci_result="pass",
        claude_verdict="APPROVE",
        fix_rounds=2,
        wall_time_s=12.0,
        tokens=150,
        cost_usd=0.0,
        engine="claude",
    )
    scores1 = langfuse_scores.build_scores(cr1)
    scores2 = langfuse_scores.build_scores(cr2)

    ids1 = {s["id"] for s in scores1}
    ids2 = {s["id"] for s in scores2}

    # All IDs in r1 should have :r1:
    assert all(":r1:" in sid for sid in ids1)
    # All IDs in r2 should have :r2:
    assert all(":r2:" in sid for sid in ids2)
    # Disjoint ID sets ensure r2 does not overwrite r1 in Langfuse
    assert ids1.isdisjoint(ids2)


def test_langfuse_trace_created_on_emit(tmp_path, monkeypatch):
    """emit creates a trace for the card so it appears in the Langfuse UI."""
    flags_file = tmp_path / "flags.yaml"
    flags_file.write_text("langfuse_scores: on\n")

    traces_created = []
    scores_posted = []

    def mock_trace_poster(host, r, auth, timeout):
        traces_created.append((host, r.card_id, r.trace_id, auth))
        return True

    def mock_poster(host, score, auth, timeout):
        scores_posted.append(score)
        return True

    cr = langfuse_scores.CardResult(
        card_id="factory-24",
        trace_id="card-factory-24",
        ci_result="pass",
        claude_verdict="APPROVE",
        fix_rounds=2,
        wall_time_s=42.0,
        tokens=200,
        cost_usd=0.0,
        engine="hermes",
    )

    env = {"LANGFUSE_PUBLIC_KEY": "pk-1", "LANGFUSE_SECRET_KEY": "sk-1"}
    res = langfuse_scores.emit(
        cr,
        flags_path=str(flags_file),
        env=env,
        poster=mock_poster,
        trace_poster=mock_trace_poster,
    )

    assert res == "sent"
    assert len(traces_created) == 1
    host, card_id, trace_id, auth = traces_created[0]
    assert card_id == "factory-24"
    assert trace_id == "card-factory-24"
    assert auth.startswith("Basic ")
    assert len(scores_posted) == 7


def test_breaker_store_reads_env_vars_and_secrets(tmp_path, monkeypatch):
    """breaker store reads LANGFUSE_* env vars and falls back to ~/.hermes/secrets/langfuse.env."""
    captured = []

    def mock_urlopen(req, timeout=3):
        captured.append(req)

        class MockResp:
            def read(self):
                return b'{"status":"ok"}'
        return MockResp()

    import base64
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)
    monkeypatch.delenv("FACTORY_BREAKER_NO_LANGFUSE", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    secrets_dir = fake_home / ".hermes" / "secrets"
    secrets_dir.mkdir(parents=True)
    env_file = secrets_dir / "langfuse.env"
    env_file.write_text("LANGFUSE_PUBLIC_KEY=pk-file\nLANGFUSE_SECRET_KEY=sk-file\nLANGFUSE_HOST=http://localhost:3000\n")

    event = {"engine": "hermes", "from_state": "closed", "to_state": "open"}

    # 1. Fallback to ~/.hermes/secrets/langfuse.env
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    store._langfuse_event(event)
    assert len(captured) == 1
    expected_file_auth = "Basic " + base64.b64encode(b"pk-file:sk-file").decode()
    assert captured[0].headers.get("Authorization") == expected_file_auth

    # 2. Direct env vars override
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-env")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-env")
    store._langfuse_event(event)
    assert len(captured) == 2
    expected_env_auth = "Basic " + base64.b64encode(b"pk-env:sk-env").decode()
    assert captured[1].headers.get("Authorization") == expected_env_auth
