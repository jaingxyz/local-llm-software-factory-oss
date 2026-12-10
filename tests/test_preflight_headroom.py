"""factory-43e: preflight memory/context headroom check.

No network, no real LLM: all probes are mocked.  Tests cover:
  - enough headroom → ok
  - insufficient wired memory → insufficient
  - insufficient token headroom → insufficient
  - :8001 busy → insufficient
  - wait timeout → fallback (insufficient)
  - sysctl 0 default cap (75 % RAM)
  - learning-log integration
  - CLI output
  - headroom_from_probes (pure function)
  - preflight flag gating
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.learn.decisions import DecisionStore
from factory.runner import preflight_headroom as ph


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_flags(tmp_path: Path) -> str:
    """Flags file with learning_log on."""
    p = tmp_path / "flags.yaml"
    p.write_text("learning_log: on\n")
    return str(p)


@pytest.fixture
def tmp_state(tmp_path: Path) -> str:
    """State dir for DecisionStore."""
    d = tmp_path / "state"
    d.mkdir()
    return str(d)


# ---------------------------------------------------------------------------
# headroom() — pure function
# ---------------------------------------------------------------------------

def _mock_headroom(**overrides):
    """Run headroom() with all probes mocked to return controlled values."""
    wired_mb = overrides.pop("wired_mb", 100)
    wired_limit_mb = overrides.pop("wired_limit_mb", 2048)
    context_length = overrides.pop("context_length", 131072)
    prompt_text = overrides.pop("prompt_text", "")
    port_8001_busy = overrides.pop("port_8001", False)

    # Apply patches inside the function body (not at definition time)
    m1 = patch.object(ph, "_read_vm_stat_wired", return_value=wired_mb)
    m2 = patch.object(ph, "_read_iogpu_wired_limit_mb", return_value=wired_limit_mb)
    m3 = patch.object(ph, "_probe_server_context_length", return_value=context_length)
    m4 = patch.object(ph, "_probe_port_8001", return_value=port_8001_busy)
    for m in (m1, m2, m3, m4):
        m.start()
    try:
        return ph.headroom(
            card="test-card",
            engine=overrides.pop("engine", "hermes"),
            prompt_text=prompt_text,
            port=overrides.pop("port", 8000),
            models_url=overrides.pop("models_url", None),
            config_path=overrides.pop("config_path", None),
        )
    finally:
        for m in (m1, m2, m3, m4):
            m.stop()


def test_enough_headroom_proceeds():
    """All probes within thresholds → ok."""
    r = _mock_headroom(
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_text="Hello world",
    )
    assert r.ok
    assert r.wired_mb == 500
    assert r.wired_limit_mb == 2048
    assert r.context_length == 131072
    assert r.prompt_tokens > 0
    assert r.port_8001_busy is False
    assert r.reason == ""


def test_insufficient_wired_memory():
    """Wired memory exceeds threshold → insufficient."""
    r = _mock_headroom(
        wired_mb=1800,
        wired_limit_mb=2048,
        context_length=131072,
    )
    assert not r.ok
    assert "wired memory" in r.reason
    assert "headroom" in r.reason


def test_insufficient_token_headroom():
    """Prompt too large relative to context → insufficient."""
    r = _mock_headroom(
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_text="x" * 500000,  # ~125k tokens, leaving < 8192 headroom
    )
    assert not r.ok
    assert "tokens" in r.reason


def test_all_probes_fail():
    """Multiple failures → all reasons listed."""
    r = _mock_headroom(
        wired_mb=1900,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_text="x" * 500000,  # ~125k tokens, leaving < 8192 headroom
        port_8001=True,
    )
    assert not r.ok
    assert "wired memory" in r.reason
    assert "tokens" in r.reason
    assert ":8001" in r.reason


def test_port_8001_busy():
    """Another model on :8001 → insufficient."""
    r = _mock_headroom(
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        port_8001=True,
    )
    assert not r.ok
    assert ":8001 is serving another model" in r.reason


def test_sysctl_0_default_cap():
    """When sysctl returns 0 (meaning ~75 % RAM), the 75% cap is used."""
    # Mock _get_ram_mb to return 32 GB (32768 MB), so 75% = 24576 MB
    with patch.object(ph, "_get_ram_mb", return_value=32768):
        r = _mock_headroom(
            wired_mb=100,
            wired_limit_mb=0,  # sysctl 0 → ~75 % of RAM (24576 MB)
        )
        # With limit=0, effective limit is 24576, headroom = 24576 - 100 = 24476
        # That's well above 512, so ok should be True (no wired_pct issue either)
        assert r.ok
        assert r.wired_limit_mb == 24576  # 0.75 * 32768


def test_sysctl_0_with_high_wired_still_insufficient():
    """Even with sysctl 0, high wired memory can exceed threshold."""
    with patch.object(ph, "_get_ram_mb", return_value=32768):
        r = _mock_headroom(
            wired_mb=20000,
            wired_limit_mb=0,  # effective limit = 24576
        )
        # 20000/24576 = 81.4% < 85% threshold, but headroom = 4576 > 512
        # So it should be ok
        assert r.ok
        # But with higher wired:
        r2 = _mock_headroom(
            wired_mb=23000,
            wired_limit_mb=0,  # effective limit = 24576
        )
        # 23000/24576 = 93.5% >= 85% → insufficient
        assert not r2.ok
        assert "wired memory" in r2.reason


def test_empty_prompt_no_token_issue():
    """Empty prompt → no token headroom issue."""
    r = _mock_headroom(
        wired_mb=500,
        wired_limit_mb=2048,
        prompt_text="",
    )
    assert r.ok


def test_headroom_mb_attribute():
    """headroom_mb is wired_limit_mb - wired_mb."""
    r = _mock_headroom(wired_mb=300, wired_limit_mb=2048)
    assert r.headroom_mb == 2048 - 300


def test_headroom_tokens_attribute():
    """headroom_tokens is context_length - prompt_tokens."""
    r = _mock_headroom(
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_text="Hello",
    )
    assert r.headroom_tokens == 131072 - r.prompt_tokens


def test_insufficient_property():
    """insufficient is the negation of ok."""
    ok_r = _mock_headroom(wired_mb=500, wired_limit_mb=2048)
    bad_r = _mock_headroom(wired_mb=1900, wired_limit_mb=2048)
    assert not ok_r.insufficient
    assert bad_r.insufficient


def test_skipped_list():
    """skipped contains the reason strings."""
    r = _mock_headroom(
        wired_mb=1900,
        wired_limit_mb=2048,
        port_8001=True,
    )
    assert len(r.skipped) >= 2


# ---------------------------------------------------------------------------
# headroom_from_probes — pure function
# ---------------------------------------------------------------------------

def test_headroom_from_probes_ok():
    """All probes within thresholds → ok."""
    r = ph.headroom_from_probes(
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
    )
    assert r.ok
    assert r.reason == ""


def test_headroom_from_probes_insufficient_wired():
    """Wired memory exceeds threshold → insufficient."""
    r = ph.headroom_from_probes(
        wired_mb=1800,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
    )
    assert not r.ok
    assert "wired memory" in r.reason


def test_headroom_from_probes_sysctl_0():
    """sysctl 0 → 75% RAM cap is applied."""
    with patch("subprocess.run", side_effect=AssertionError("pure: no subprocess")):
        r = ph.headroom_from_probes(
            wired_mb=100,
            wired_limit_mb=0,  # sysctl 0 → 75% of 32768 = 24576
            context_length=131072,
            prompt_tokens=100,
            port_8001_busy=False,
            ram_mb=32768,
        )
    assert r.ok
    assert r.wired_limit_mb == 24576


def test_headroom_from_probes_sysctl_0_ram_unknown_fails_closed():
    """sysctl 0 and RAM unknown → no limit known → insufficient."""
    r = ph.headroom_from_probes(wired_mb=100, wired_limit_mb=0, context_length=0,
                                prompt_tokens=0, port_8001_busy=False, ram_mb=0)
    assert not r.ok


def test_headroom_from_probes_wired_unknown_fails_closed():
    """vm_stat unreadable (None) → insufficient, not a free machine."""
    r = ph.headroom_from_probes(wired_mb=None, wired_limit_mb=2048, context_length=131072,
                                prompt_tokens=0, port_8001_busy=False)
    assert not r.ok
    assert "vm_stat" in r.reason


def test_headroom_vm_stat_failure_is_insufficient():
    """headroom(): vm_stat probe failing → insufficient."""
    r = _mock_headroom(wired_mb=None, wired_limit_mb=2048)
    assert not r.ok


def test_explicit_zero_threshold_is_honoured(monkeypatch):
    """An explicit 0 override is not treated as "unset" (env would say 99)."""
    monkeypatch.setenv("HEADROOM_TOKENS", "999999")
    monkeypatch.setenv("HEADROOM_MB", "999999")
    with (
        patch.object(ph, "_read_vm_stat_wired", return_value=100),
        patch.object(ph, "_read_iogpu_wired_limit_mb", return_value=2048),
        patch.object(ph, "_probe_server_context_length", return_value=1000),
        patch.object(ph, "_probe_port_8001", return_value=False),
    ):
        r = ph.headroom(prompt_text="x" * 3000, headroom_tokens=0, headroom_mb=0)
    assert r.ok, r.reason


def test_headroom_from_probes_port_8001_busy():
    """Port 8001 busy → insufficient."""
    r = ph.headroom_from_probes(
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=True,
    )
    assert not r.ok
    assert ":8001 is serving another model" in r.reason


# ---------------------------------------------------------------------------
# check_with_retry — wait-and-retry
# ---------------------------------------------------------------------------

def test_retry_succeeds_after_wait():
    """Headroom starts insufficient, then ok → returns ok."""
    call_count = [0]

    def side_effect(*a, **kw):
        call_count[0] += 1
        if call_count[0] == 1:
            return ph.HeadroomResult(
                ok=False, wired_mb=1900, wired_limit_mb=2048,
                context_length=131072, prompt_tokens=0,
                reason="wired memory high",
            )
        return ph.HeadroomResult(
            ok=True, wired_mb=500, wired_limit_mb=2048,
            context_length=131072, prompt_tokens=0,
        )

    m = patch.object(ph, "headroom", side_effect=side_effect)
    m.start()
    try:
        r = ph.check_with_retry(
            max_wait_sec=2,
            check_interval_sec=0.01,
        )
        assert r.ok
    finally:
        m.stop()


def test_retry_timeout_returns_insufficient():
    """Headroom never ok within max_wait → returns insufficient."""
    call_count = [0]

    def side_effect(*a, **kw):
        call_count[0] += 1
        return ph.HeadroomResult(
            ok=False, wired_mb=1900, wired_limit_mb=2048,
            context_length=131072, prompt_tokens=0,
            reason="wired memory high",
        )

    m = patch.object(ph, "headroom", side_effect=side_effect)
    m.start()
    try:
        r = ph.check_with_retry(
            max_wait_sec=1,
            check_interval_sec=0.01,
        )
        assert not r.ok
        assert call_count[0] >= 2  # at least 2 calls (first + retry)
    finally:
        m.stop()


def test_retry_max_wait_zero():
    """max_wait_sec=0 → one check, no retry, returns result."""
    call_count = [0]

    def side_effect(*a, **kw):
        call_count[0] += 1
        return ph.HeadroomResult(
            ok=False, wired_mb=1900, wired_limit_mb=2048,
            context_length=131072, prompt_tokens=0,
            reason="wired memory high",
        )

    m = patch.object(ph, "headroom", side_effect=side_effect)
    m.start()
    try:
        r = ph.check_with_retry(
            max_wait_sec=0,
            check_interval_sec=0.01,
        )
        assert not r.ok
        assert call_count[0] == 1  # exactly one call
    finally:
        m.stop()


def test_retry_sleeps_before_each_recheck():
    """No back-to-back probe: every re-check follows a sleep."""
    events = []
    bad = ph.HeadroomResult(ok=False, reason="wired memory high")
    good = ph.HeadroomResult(ok=True)
    results = iter([bad, bad, good])

    def fake_headroom(*a, **kw):
        events.append("probe")
        return next(results)

    with patch.object(ph, "headroom", side_effect=fake_headroom):
        r = ph.check_with_retry(max_wait_sec=60, check_interval_sec=5,
                                sleep=lambda s: events.append(("sleep", s)))
    assert r.ok
    assert events == ["probe", ("sleep", 5), "probe", ("sleep", 5), "probe"]


def test_retry_timeout_logs_to_given_paths(tmp_flags, tmp_state):
    """Timeout row is written with the caller's flags_path/state_dir."""
    bad = ph.HeadroomResult(ok=False, reason="wired memory high")
    with patch.object(ph, "headroom", return_value=bad):
        r = ph.check_with_retry(card="c", engine="strands", max_wait_sec=0,
                                flags_path=tmp_flags, state_dir=tmp_state)
    assert not r.ok
    rows = [x for x in DecisionStore(state_dir=tmp_state).read_all()
            if x.get("row_type") == "preflight_headroom"]
    assert len(rows) == 1 and rows[0]["timeout"] is True and rows[0]["engine"] == "strands"


def test_retry_ok_logged_once(tmp_flags, tmp_state):
    """An ok check is logged once, timeout false."""
    with patch.object(ph, "headroom", return_value=ph.HeadroomResult(ok=True)):
        ph.check_with_retry(card="c", max_wait_sec=0, flags_path=tmp_flags, state_dir=tmp_state)
    rows = [x for x in DecisionStore(state_dir=tmp_state).read_all()
            if x.get("row_type") == "preflight_headroom"]
    assert len(rows) == 1 and rows[0]["timeout"] is False


# ---------------------------------------------------------------------------
# Learning-log integration
# ---------------------------------------------------------------------------

def test_log_preflight_appends_to_learning_log(tmp_flags, tmp_state):
    """When learning_log is on, a preflight row is appended."""
    r = _mock_headroom(wired_mb=1900, wired_limit_mb=2048)
    ph._log_preflight(
        "test-card", "hermes", r,
        flags_path=tmp_flags, state_dir=tmp_state,
    )
    rows = DecisionStore(state_dir=tmp_state).read_all()
    preflight_rows = [row for row in rows if row.get("row_type") == "preflight_headroom"]
    assert len(preflight_rows) == 1
    row = preflight_rows[0]
    assert row["card"] == "test-card"
    assert row["engine"] == "hermes"
    assert row["ok"] is False
    assert row["wired_mb"] == 1900
    assert row["wired_limit_mb"] == 2048


def test_log_preflight_noop_when_flag_off(tmp_path):
    """When learning_log is off, no row is appended."""
    flags = tmp_path / "flags_off.yaml"
    flags.write_text("learning_log: off\n")
    state = str(tmp_path / "state")
    os.makedirs(state)
    r = _mock_headroom(wired_mb=500, wired_limit_mb=2048)
    ph._log_preflight("c", "hermes", r, flags_path=str(flags), state_dir=state)
    rows = DecisionStore(state_dir=state).read_all()
    assert len(rows) == 0


def test_log_preflight_timeout_flag(tmp_flags, tmp_state):
    """timeout=True is recorded when retry times out."""
    r = _mock_headroom(wired_mb=1900, wired_limit_mb=2048)
    ph._log_preflight("c", "hermes", r, timeout=True,
                      flags_path=tmp_flags, state_dir=tmp_state)
    rows = DecisionStore(state_dir=tmp_state).read_all()
    assert rows[0]["timeout"] is True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_ok_exits_zero(tmp_path, capsys):
    """CLI prints 'headroom ok' and exits 0."""
    flags = tmp_path / "flags.yaml"
    flags.write_text("learning_log: on\npreflight_headroom: on\n")
    state = str(tmp_path / "state")

    m1 = patch.object(ph, "headroom", return_value=_mock_headroom(
        wired_mb=500, wired_limit_mb=2048, context_length=131072))
    m2 = patch.object(ph, "_probe_port_8001", return_value=False)
    m1.start()
    m2.start()
    try:
        rc = ph.main([
            "--card", "test-card", "--engine", "hermes",
            "--wait-sec", "0",
            "--flags-path", str(flags), "--state-dir", state,
            "--preflight-flag", "preflight_headroom",
        ])
        assert rc == 0
        out = capsys.readouterr().out
        assert "headroom ok" in out
        assert "wired=500/2048" in out
    finally:
        m1.stop()
        m2.stop()


def test_cli_insufficient_exits_five(tmp_path, capsys):
    """CLI prints 'headroom insufficient' and exits 5 (route to fallback)."""
    flags = tmp_path / "flags.yaml"
    flags.write_text("learning_log: on\npreflight_headroom: on\n")
    state = str(tmp_path / "state")

    m1 = patch.object(ph, "headroom", return_value=_mock_headroom(
        wired_mb=1900, wired_limit_mb=2048, context_length=131072))
    m2 = patch.object(ph, "_probe_port_8001", return_value=False)
    m1.start()
    m2.start()
    try:
        rc = ph.main([
            "--card", "test-card", "--engine", "strands",
            "--wait-sec", "0",
            "--flags-path", str(flags), "--state-dir", state,
            "--preflight-flag", "preflight_headroom",
        ])
        assert rc == ph.EXIT_INSUFFICIENT == 5
        out = capsys.readouterr().out
        assert "headroom insufficient" in out
    finally:
        m1.stop()
        m2.stop()


def test_cli_port_8001_busy(tmp_path, capsys):
    """CLI reports :8001 busy."""
    flags = tmp_path / "flags.yaml"
    flags.write_text("learning_log: on\npreflight_headroom: on\n")
    state = str(tmp_path / "state")

    m1 = patch.object(ph, "headroom", return_value=_mock_headroom(
        wired_mb=500, wired_limit_mb=2048, context_length=131072, port_8001=True))
    m2 = patch.object(ph, "_probe_port_8001", return_value=True)
    m1.start()
    m2.start()
    try:
        rc = ph.main([
            "--card", "test-card", "--engine", "hermes",
            "--wait-sec", "0",
            "--flags-path", str(flags), "--state-dir", state,
            "--preflight-flag", "preflight_headroom",
        ])
        assert rc == ph.EXIT_INSUFFICIENT
        out = capsys.readouterr().out
        assert "8001_busy=True" in out
    finally:
        m1.stop()
        m2.stop()


def test_cli_preflight_flag_off_exits_zero(tmp_path, capsys):
    """When preflight flag is off, CLI prints 'skipped' and exits 0."""
    flags = tmp_path / "flags.yaml"
    flags.write_text("learning_log: on\n")
    state = str(tmp_path / "state")

    m1 = patch.object(ph, "headroom", return_value=_mock_headroom(
        wired_mb=500, wired_limit_mb=2048, context_length=131072))
    m1.start()
    try:
        rc = ph.main([
            "--card", "test-card", "--engine", "hermes",
            "--wait-sec", "0",
            "--flags-path", str(flags), "--state-dir", state,
            "--preflight-flag", "preflight_headroom",
        ])
        assert rc == 0
        out = capsys.readouterr().out
        assert "headroom skipped" in out
    finally:
        m1.stop()


def test_cli_preflight_flag_off_no_probe_called(tmp_path, capsys):
    """When preflight flag is off, headroom() is never called."""
    flags = tmp_path / "flags.yaml"
    flags.write_text("learning_log: on\n")
    state = str(tmp_path / "state")

    call_count = [0]
    original_headroom = ph.headroom
    def counting_headroom(*a, **kw):
        call_count[0] += 1
        return original_headroom(*a, **kw)

    with patch.object(ph, "headroom", counting_headroom):
        rc = ph.main([
            "--card", "test-card", "--engine", "hermes",
            "--wait-sec", "0",
            "--flags-path", str(flags), "--state-dir", state,
            "--preflight-flag", "preflight_headroom",
        ])
        assert rc == 0
        # headroom() should NOT have been called
        assert call_count[0] == 0


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------

def test_estimate_prompt_tokens_empty():
    """Empty / None text → 0 tokens."""
    assert ph._estimate_prompt_tokens("") == 0
    assert ph._estimate_prompt_tokens(None) == 0


def test_estimate_prompt_tokens_short():
    """Short text → small token count."""
    tokens = ph._estimate_prompt_tokens("Hello world")
    assert tokens > 0
    assert tokens < 100


def test_estimate_prompt_tokens_long():
    """Long text → proportional token count."""
    text = "x" * 40000  # ~10000 tokens
    tokens = ph._estimate_prompt_tokens(text)
    assert tokens >= 9000  # 40000 / 4 = 10000, minus some rounding


def test_vm_stat_failure_returns_none():
    """vm_stat failure → None (caller fails closed)."""
    with patch("subprocess.run", side_effect=OSError("no vm_stat")):
        assert ph._read_vm_stat_wired() is None


def test_iogpu_sysctl_failure_returns_zero():
    """sysctl failure → 0."""
    with patch("subprocess.run", side_effect=OSError("no sysctl")):
        assert ph._read_iogpu_wired_limit_mb() == 0


def test_context_length_fallback_to_config(tmp_path):
    """When /v1/models fails, falls back to config file."""
    config = tmp_path / "config.yaml"
    config.write_text("model:\n  context_length: 65536\n")
    with (
        patch("subprocess.run", side_effect=OSError("no server")),
        patch("urllib.request.urlopen", side_effect=OSError("no network")),
    ):
        cl = ph._probe_server_context_length(config_path=str(config))
    assert cl == 65536


def test_context_length_from_v1_models():
    """When /v1/models works, returns context_length."""
    mock_response = json.dumps({
        "data": [{"info": {"context_length": 98304}}]
    })

    class MockResp:
        def read(self):
            return mock_response.encode()

    class MockURlopen:
        def __init__(self, *a, **kw):
            pass
        def __enter__(self):
            return MockResp()
        def __exit__(self, *a):
            pass

    with patch("urllib.request.urlopen", MockURlopen):
        cl = ph._probe_server_context_length(
            port=8000,
            models_url="http://localhost:8000/v1/models",
        )
    assert cl == 98304


def test_env_overrides_thresholds():
    """Env vars override default thresholds."""
    import os
    saved = {}
    for key in ("HEADROOM_WIRED_PCT_THRESHOLD",
                "HEADROOM_MB", "HEADROOM_TOKENS"):
        if key in os.environ:
            saved[key] = os.environ[key]
    try:
        os.environ["HEADROOM_WIRED_PCT_THRESHOLD"] = "50"
        os.environ["HEADROOM_MB"] = "1024"
        os.environ["HEADROOM_TOKENS"] = "16384"
        r = _mock_headroom(
            wired_mb=1200,
            wired_limit_mb=2048,
            context_length=131072,
            prompt_text="x" * 30000,
        )
        # 1200/2048 = 58.6% >= 50% threshold → insufficient
        assert not r.ok
        # 131072 - 7500 = 123572 >= 100000 → ok on tokens
        # 2048 - 1200 = 848 < 1024 → insufficient on headroom_mb
        assert "headroom" in r.reason
    finally:
        for key in saved:
            os.environ[key] = saved[key]
        for key in ("HEADROOM_WIRED_PCT_THRESHOLD",
                    "HEADROOM_MB", "HEADROOM_TOKENS"):
            if key in os.environ:
                del os.environ[key]


def test_headroom_with_no_prompt_text():
    """No prompt text → prompt_tokens=0, no token issue."""
    r = _mock_headroom(
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_text="",
    )
    assert r.ok
    assert r.prompt_tokens == 0


def test_wired_pct_calculation():
    """wired_pct is correctly calculated."""
    r = _mock_headroom(wired_mb=1024, wired_limit_mb=2048)
    assert abs(r.wired_pct - 50.0) < 0.1


class _Out:
    def __init__(self, stdout):
        self.stdout = stdout


def test_get_page_size():
    """_get_page_size parses sysctl hw.pagesize (mocked)."""
    with patch("subprocess.run", return_value=_Out("hw.pagesize: 16384\n")):
        assert ph._get_page_size() == 16384
    with patch("subprocess.run", side_effect=OSError("no sysctl")):
        assert ph._get_page_size() == 4096


def test_get_ram_mb():
    """_get_ram_mb parses sysctl hw.memsize (mocked)."""
    with patch("subprocess.run", return_value=_Out("hw.memsize: 34359738368\n")):
        assert ph._get_ram_mb() == 32768
    with patch("subprocess.run", side_effect=OSError("no sysctl")):
        assert ph._get_ram_mb() == 0


def test_vm_stat_wired_uses_page_size():
    """Wired pages × hw.pagesize (16 KiB on Apple Silicon)."""
    def run(cmd, **kw):
        if cmd == ["sysctl", "hw.pagesize"]:
            return _Out("hw.pagesize: 16384\n")
        return _Out("Mach Virtual Memory Statistics:\nPages wired down:   65536.\n")
    with patch("subprocess.run", side_effect=run):
        assert ph._read_vm_stat_wired() == 1024


def _models_urlopen(payload):
    body = json.dumps(payload).encode()

    class Resp:
        def read(self):
            return body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    return lambda *a, **kw: Resp()


def test_context_length_vllm_top_level_model_field():
    """vLLM puts max_model_len on the model entry itself."""
    with patch("urllib.request.urlopen", _models_urlopen({"data": [{"id": "m", "max_model_len": 32768}]})):
        assert ph._probe_server_context_length(models_url="http://x/v1/models") == 32768


def test_context_length_ignores_max_tokens():
    """max_tokens is an output cap, never the context length."""
    with patch("urllib.request.urlopen", _models_urlopen({"data": [{"id": "m", "info": {"max_tokens": 4096}}]})):
        assert ph._probe_server_context_length(models_url="http://x/v1/models") == 0


# ---------------------------------------------------------------------------
# Routing: insufficient after the wait -> factory-job.sh -> 43c coder_fallback
# ---------------------------------------------------------------------------

FB_CARD = "factory-98-headroom"
JOB_SH = Path(__file__).resolve().parent.parent / "ops" / "hermes" / "factory-job.sh"


@pytest.fixture
def fb_env(tmp_path, monkeypatch):
    # The 43e cloud fallback is the memory_degrade: off rollback since factory-91 (on: the round is
    # recorded as pending behind a memory pause, tests/test_memory_degrade.py).
    from factory.runner import memory_degrade
    monkeypatch.setattr(memory_degrade, "enabled", lambda flags_path=None: False)
    d = {k: tmp_path / k for k in ("tasks", "jobs", "scripts", "learn", "health")}
    for p in d.values():
        p.mkdir()
    (d["tasks"] / f"{FB_CARD}.md").write_text(
        f"# {FB_CARD}\nData class: O. Engine allowlist: strands, hermes, claude, agy. Round cap: 3.\n")
    # factory-job.sh log of a round stopped by the preflight: no ENGINE START marker.
    (d["jobs"] / f"{FB_CARD}.r1.log").write_text(
        f"=== card={FB_CARD} engine=strands round=1\n"
        "PREFLIGHT HEADROOM INSUFFICIENT engine=strands; engine not started\n")
    return {k: str(v) for k, v in d.items()}


def _fb_decide(fb_env, engine="strands", status="aborted preflight-headroom"):
    from factory.runner import coder_fallback
    from factory.runner.agy_probe import ProbeResult
    return coder_fallback.decide(
        card=FB_CARD, round=1, engine=engine, status=status,
        jobs_dir=fb_env["jobs"], tasks_dir=fb_env["tasks"], scripts_dir=fb_env["scripts"],
        active_crons=set(), agent_running=lambda: False, probe=lambda: ProbeResult(True),
        state_dir=fb_env["learn"], health_dir=fb_env["health"],
    )


def test_wait_timeout_then_fallback_chosen(fb_env, tmp_path, capsys):
    """Insufficient for the whole wait → CLI exit 5 → coder_fallback queues r2 off :8000."""
    from factory.runner import coder_fallback
    flags = tmp_path / "flags.yaml"
    flags.write_text("learning_log: on\npreflight_headroom: on\n")
    bad = ph.HeadroomResult(ok=False, wired_mb=1900, wired_limit_mb=2048, reason="wired memory high")
    with patch.object(ph, "headroom", return_value=bad), patch.object(ph.time, "sleep", lambda s: None):
        rc = ph.main(["--card", FB_CARD, "--engine", "strands", "--wait-sec", "0",
                      "--flags-path", str(flags), "--state-dir", fb_env["learn"]])
    assert rc == ph.EXIT_INSUFFICIENT
    d = _fb_decide(fb_env)
    assert (d.action, d.to_engine, d.next_round, d.headroom, d.oom) == ("queue", "claude", 2, True, False)
    assert d.failure == "preflight headroom insufficient"

    calls = []

    class _P:
        returncode, stdout, stderr = 0, "", ""

    applied = coder_fallback.apply(d, fb_env["jobs"], fb_env["scripts"], runner=lambda c: calls.append(c) or _P(),
                                   state_dir=fb_env["learn"], tasks_dir=fb_env["tasks"])
    assert applied
    wrapper = Path(fb_env["scripts"], f"fj-{FB_CARD}-claude-r2.sh").read_text()
    assert "export FACTORY_REVIEWER=claude" in wrapper
    rows = DecisionStore(state_dir=fb_env["learn"]).read_all()
    pre = [r for r in rows if r.get("row_type") == "preflight_headroom"]
    fb = [r for r in rows if r.get("row_type") == "engine_fallback"]
    assert pre and pre[-1]["timeout"] is True
    assert fb and fb[-1]["headroom"] is True and fb[-1]["outcome"] == "queued"
    # de-dupe: a second call (fin() or an orchestrator tick) queues nothing
    assert _fb_decide(fb_env).action == "skip"


def test_port_8001_busy_routes_to_fallback(fb_env):
    """:8001 busy → insufficient → same fallback path (hermes round)."""
    r = ph.headroom_from_probes(wired_mb=100, wired_limit_mb=2048, context_length=0,
                                prompt_tokens=0, port_8001_busy=True)
    assert not r.ok
    d = _fb_decide(fb_env, engine="hermes")
    assert d.action == "queue" and d.to_engine == "claude" and d.headroom


def test_headroom_status_not_fallback_for_cloud_engine(fb_env):
    """Only local coders use the headroom path."""
    from factory.runner import coder_fallback
    assert not coder_fallback.headroom_round("aborted preflight-headroom", "claude")
    assert coder_fallback.headroom_round("aborted preflight-headroom", "strands")
    assert not coder_fallback.headroom_round("aborted stalled", "strands")


def test_orchestrator_tick_routes_headroom_round(fb_env, tmp_path):
    """A headroom-aborted round left for the orchestrator is routed the same way."""
    from factory.kanban.orchestrator import tick
    from factory.runner.agy_probe import ProbeResult
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_orchestrator: on\nauto_stall_recovery: off\nlearning_log: on\n")
    Path(fb_env["jobs"], f"{FB_CARD}.r1.status").write_text("aborted preflight-headroom\n")

    class _P:
        def __init__(self, rc=0, out=""):
            self.returncode, self.stdout, self.stderr = rc, out, ""

    def run(cmd):
        if "boards" in cmd and "list" in cmd:
            return _P(out="software-factory\n")
        if "pgrep" in cmd:
            return _P(rc=1)
        if "cron" in cmd and "list" in cmd:
            return _P(out="")
        if "create" in cmd and "cron" not in cmd:
            return _P(out='{"id": "t_98"}')
        if "list" in cmd:
            return _P(out="[]")
        return _P(out="ok")

    res = tick(tasks_dir=fb_env["tasks"], jobs_dir=fb_env["jobs"], scripts_dir=fb_env["scripts"],
               flags_path=str(flags), state_dir=fb_env["learn"], runner=run,
               merged_cards_override=set(), agy_probe_fn=lambda: ProbeResult(True))
    assert res == {"status": "fallback", "card": FB_CARD, "round": 2, "engine": "claude"}


def test_factory_job_runs_preflight_before_local_engine():
    """factory-job.sh calls the preflight for hermes/strands before ENGINE START; rc 5 → fallback."""
    sh = JOB_SH.read_text()
    call = sh.index("-m factory.runner.preflight_headroom")
    assert sh.index("factory.runner.hooks preflight") < call < sh.index('echo "ENGINE START')
    block = sh[sh.rindex("case \"$engine\" in hermes|strands)", 0, call):sh.index("esac", call)]
    assert '--prompt-file "$P"' in block
    assert "-eq 5" in block
    assert 'echo "aborted preflight-headroom" > "$S.status"' in block
    # factory-91: memory_degrade defer (pending behind a memory pause) first; rc 3 (flag off) => 43e fallback.
    assert block.index("aborted preflight-headroom") < block.index("memory_degrade defer") < block.index("coder_fallback")
    assert block.index("coder_fallback") < block.rindex("exit 0")
