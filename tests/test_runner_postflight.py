"""Tests for factory runner postflight reporting (factory-07b)."""
import os
from unittest.mock import MagicMock

import pytest
import yaml

from factory.runner.postflight import main, run_postflight
from factory.s0 import langfuse_scores


def _write_flags(tmp_path, content: str) -> str:
    path = tmp_path / "factory-flags.yaml"
    path.write_text(content)
    return str(path)


def test_all_flags_off_no_network_breaker_noop(capsys, tmp_path, monkeypatch):
    """When all flags are off, no network calls are made, breaker is noop, returns 0."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: off\ncircuit_breaker: off\n")

    # Ensure network poster is never called
    network_called = []

    def mock_post(*args, **kwargs):
        network_called.append(True)
        raise AssertionError("Network poster must not be called when langfuse_scores=off")

    monkeypatch.setattr(langfuse_scores, "_post", mock_post)

    mock_router = MagicMock()

    rc = run_postflight(
        card="I01",
        engine="hermes",
        round=1,
        tests_rc=0,
        verdict="APPROVE",
        wall_s=12.5,
        flags_path=flags_path,
        router=mock_router,
    )

    assert rc == 0
    assert len(network_called) == 0
    assert mock_router.call_count == 0

    out, err = capsys.readouterr()
    assert "postflight langfuse=off breaker=noop" in out


def test_circuit_breaker_shadow_calls_router_success(capsys, tmp_path):
    """When circuit_breaker=shadow and tests pass with APPROVE, router is called with outcome='success'."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: off\ncircuit_breaker: shadow\n")

    mock_router = MagicMock()

    rc = run_postflight(
        card="I02",
        engine="hermes",
        round=1,
        tests_rc=0,
        verdict="APPROVE",
        wall_s=45.0,
        flags_path=flags_path,
        router=mock_router,
    )

    assert rc == 0
    assert mock_router.call_count == 1
    mock_router.assert_called_once_with(card="I02", engine="hermes", outcome="success")

    out, err = capsys.readouterr()
    assert "postflight langfuse=off breaker=recorded" in out


def test_circuit_breaker_shadow_calls_router_failure_tests_rc(capsys, tmp_path):
    """When tests_rc is non-zero, router is called with outcome='failure'."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: off\ncircuit_breaker: shadow\n")

    mock_router = MagicMock()

    rc = run_postflight(
        card="I03",
        engine="hermes",
        round=1,
        tests_rc=1,
        verdict="APPROVE",
        wall_s=30.0,
        flags_path=flags_path,
        router=mock_router,
    )

    assert rc == 0
    assert mock_router.call_count == 1
    mock_router.assert_called_once_with(card="I03", engine="hermes", outcome="failure")

    out, err = capsys.readouterr()
    assert "postflight langfuse=off breaker=recorded" in out


def test_circuit_breaker_shadow_calls_router_failure_verdict(capsys, tmp_path):
    """When verdict is CHANGES_REQUESTED, router is called with outcome='failure'."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: off\ncircuit_breaker: shadow\n")

    mock_router = MagicMock()

    rc = run_postflight(
        card="I04",
        engine="hermes",
        round=2,
        tests_rc=0,
        verdict="CHANGES_REQUESTED",
        wall_s=35.0,
        flags_path=flags_path,
        router=mock_router,
    )

    assert rc == 0
    assert mock_router.call_count == 1
    mock_router.assert_called_once_with(card="I04", engine="hermes", outcome="failure")

    out, err = capsys.readouterr()
    assert "postflight langfuse=off breaker=recorded" in out


def test_circuit_breaker_shadow_default_router(capsys, tmp_path):
    """When circuit_breaker=shadow and router=None, uses default Router and records outcome."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: off\ncircuit_breaker: shadow\n")

    rc = run_postflight(
        card="I05",
        engine="hermes",
        round=1,
        tests_rc=0,
        verdict="APPROVE",
        wall_s=10.0,
        flags_path=flags_path,
        router=None,
    )

    assert rc == 0
    out, err = capsys.readouterr()
    assert "postflight langfuse=off breaker=recorded" in out


def test_langfuse_on_with_fake_poster_builds_scores(capsys, tmp_path, monkeypatch):
    """When langfuse_scores=on with fake poster, scores are properly built and emitted."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: on\ncircuit_breaker: off\n")

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")

    posted = []

    def fake_poster(host, score, auth, timeout):
        posted.append(score)
        return True

    monkeypatch.setattr(langfuse_scores, "_post", fake_poster)

    rc = run_postflight(
        card="I06",
        engine="hermes",
        round=2,
        tests_rc=0,
        verdict="APPROVE",
        wall_s=123.4,
        flags_path=flags_path,
    )

    assert rc == 0
    assert len(posted) == 7

    names = {s["name"]: s["value"] for s in posted}
    assert names["ci_result"] == "pass"
    assert names["claude_verdict"] == "APPROVE"
    assert names["fix_rounds"] == 2.0
    assert names["wall_time_s"] == 123.4
    assert names["tokens"] == 0.0
    assert names["cost_usd"] == 0.0
    assert names["engine"] == "hermes"

    out, err = capsys.readouterr()
    assert "postflight langfuse=sent breaker=noop" in out


def test_injectable_emit(capsys, tmp_path):
    """Verify that custom injectable emit callable is called with CardResult."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: off\ncircuit_breaker: off\n")

    captured_result = []

    def mock_emit(card_result, flags_path=None):
        captured_result.append(card_result)
        return "custom_sent"

    rc = run_postflight(
        card="I07",
        engine="hermes",
        round=3,
        tests_rc=0,
        verdict="APPROVE",
        wall_s=50.0,
        flags_path=flags_path,
        emit=mock_emit,
    )

    assert rc == 0
    assert len(captured_result) == 1
    cr = captured_result[0]
    assert cr.card_id == "I07"
    assert cr.trace_id == "card-I07"
    assert cr.fix_rounds == 3
    assert cr.wall_time_s == 50.0

    out, err = capsys.readouterr()
    assert "postflight langfuse=custom_sent breaker=noop" in out


def test_exception_in_emit_swallowed(capsys, tmp_path):
    """Exceptions in emit are swallowed, logged to stderr, and function returns 0."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: on\ncircuit_breaker: off\n")

    def failing_emit(*args, **kwargs):
        raise RuntimeError("Langfuse server connection failure")

    rc = run_postflight(
        card="I08",
        engine="hermes",
        round=1,
        tests_rc=0,
        verdict="APPROVE",
        wall_s=10.0,
        flags_path=flags_path,
        emit=failing_emit,
    )

    assert rc == 0
    out, err = capsys.readouterr()
    assert "postflight langfuse=error breaker=noop" in out
    assert "postflight langfuse emit error: Langfuse server connection failure" in err


def test_exception_in_router_swallowed(capsys, tmp_path):
    """Exceptions in router are swallowed, logged to stderr, and function returns 0."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: off\ncircuit_breaker: shadow\n")

    def failing_router(*args, **kwargs):
        raise RuntimeError("Router database connection error")

    rc = run_postflight(
        card="I09",
        engine="hermes",
        round=1,
        tests_rc=0,
        verdict="APPROVE",
        wall_s=10.0,
        flags_path=flags_path,
        router=failing_router,
    )

    assert rc == 0
    out, err = capsys.readouterr()
    assert "postflight langfuse=off breaker=noop" in out
    assert "postflight breaker error: Router database connection error" in err


def test_cli_main(capsys, tmp_path):
    """CLI main parses arguments and executes run_postflight returning 0."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: off\ncircuit_breaker: off\n")

    rc = main([
        "--card", "I10",
        "--engine", "hermes",
        "--round", "2",
        "--tests-rc", "0",
        "--verdict", "APPROVE",
        "--wall-s", "25.0",
        "--flags-path", flags_path,
    ])

    assert rc == 0
    out, err = capsys.readouterr()
    assert "postflight langfuse=off breaker=noop" in out


def test_type_error_in_emit_does_not_retry(capsys, tmp_path):
    """TypeError inside emit callable does not cause a retry or duplicate calls."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: on\ncircuit_breaker: off\n")

    calls = 0

    def failing_emit(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise TypeError("TypeError inside emit logic")

    rc = run_postflight(
        card="I11",
        engine="hermes",
        round=1,
        tests_rc=0,
        verdict="APPROVE",
        wall_s=10.0,
        flags_path=flags_path,
        emit=failing_emit,
    )

    assert rc == 0
    assert calls == 1
    out, err = capsys.readouterr()
    assert "postflight langfuse=error breaker=noop" in out
    assert "postflight langfuse emit error: TypeError inside emit logic" in err


def test_type_error_in_router_does_not_retry(capsys, tmp_path):
    """TypeError inside router does not cause retry or duplicate breaker calls."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: off\ncircuit_breaker: shadow\n")

    calls = 0

    def failing_router(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise TypeError("TypeError inside router logic")

    rc = run_postflight(
        card="I12",
        engine="hermes",
        round=1,
        tests_rc=0,
        verdict="APPROVE",
        wall_s=10.0,
        flags_path=flags_path,
        router=failing_router,
    )

    assert rc == 0
    assert calls == 1
    out, err = capsys.readouterr()
    assert "postflight langfuse=off breaker=noop" in out
    assert "postflight breaker error: TypeError inside router logic" in err


def test_unknown_verdict_warns_stderr_and_defaults_to_none(capsys, tmp_path):
    """Unknown verdict emits stderr warning and defaults to NONE in CardResult."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: off\ncircuit_breaker: off\n")

    captured = []

    def mock_emit(card_result, flags_path=None):
        captured.append(card_result)
        return "ok"

    rc = run_postflight(
        card="I13",
        engine="hermes",
        round=1,
        tests_rc=0,
        verdict="BOGUS_VERDICT",
        wall_s=10.0,
        flags_path=flags_path,
        emit=mock_emit,
    )

    assert rc == 0
    assert len(captured) == 1
    assert captured[0].claude_verdict == "NONE"

    out, err = capsys.readouterr()
    assert "postflight unknown verdict 'BOGUS_VERDICT', defaulting to NONE" in err


def test_cli_main_catches_system_exit(capsys):
    """CLI main returns 0 instead of letting argparse SystemExit escape on invalid args."""
    # Missing required --card
    assert main([]) == 0
    # --help
    assert main(["--help"]) == 0


def test_cli_main_mocks_run_postflight_passes_args(monkeypatch, tmp_path):
    """CLI main parses arguments and passes all expected fields to run_postflight."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: off\ncircuit_breaker: off\n")

    mock_kwargs = {}

    def mock_run_postflight(*args, **kwargs):
        nonlocal mock_kwargs
        mock_kwargs = kwargs
        return 0

    monkeypatch.setattr("factory.runner.postflight.run_postflight", mock_run_postflight)

    rc = main([
        "--card", "I14",
        "--engine", "custom-engine",
        "--round", "4",
        "--tests-rc", "1",
        "--verdict", "CHANGES_REQUESTED",
        "--wall-s", "99.5",
        "--flags-path", flags_path,
    ])

    assert rc == 0
    assert mock_kwargs == {
        "card": "I14",
        "engine": "custom-engine",
        "round": 4,
        "tests_rc": 1,
        "verdict": "CHANGES_REQUESTED",
        "wall_s": 99.5,
        "flags_path": flags_path,
    }
