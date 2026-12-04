"""Tests for circuit breaker enable-path validation and CLI (card factory-14)."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, Any

import pytest
import yaml

from factory.breaker.breaker import CircuitBreaker, BreakerState
from factory.breaker.enable import check_enable, main
from factory.breaker.flags import get_circuit_breaker_mode
from factory.breaker.router import Router
from factory.breaker.store import EngineHealthStore
from factory.flags import FLAGS_PATH, REPO_ROOT, _norm

COST_CAPS_PATH = os.path.join(REPO_ROOT, "config", "cost-caps.yaml")


def _file_sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _git_show_sha256(relpath: str) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", REPO_ROOT, "show", f"HEAD:{relpath}"],
            capture_output=True,
            check=True,
        )
        return hashlib.sha256(res.stdout).hexdigest()
    except Exception:
        return None


# Record baseline hashes from git HEAD if available, falling back to disk read
FLAGS_HEAD_HASH = _git_show_sha256("config/factory-flags.yaml")
CAPS_HEAD_HASH = _git_show_sha256("config/cost-caps.yaml")
FLAGS_BASELINE_HASH = FLAGS_HEAD_HASH or _file_sha256(FLAGS_PATH)
CAPS_BASELINE_HASH = CAPS_HEAD_HASH or _file_sha256(COST_CAPS_PATH)


@pytest.fixture(autouse=True)
def verify_production_configs_untouched():
    """Verify that no test modifies production config files."""
    yield
    assert _file_sha256(FLAGS_PATH) == FLAGS_BASELINE_HASH, (
        f"CRITICAL: {FLAGS_PATH} was modified during tests!"
    )
    assert _file_sha256(COST_CAPS_PATH) == CAPS_BASELINE_HASH, (
        f"CRITICAL: {COST_CAPS_PATH} was modified during tests!"
    )


def test_production_circuit_breaker_shadow():
    """Production circuit_breaker is 'on' (shadow approved 2026-11-01, on approved by the maintainer 2026-11-02)."""
    with open(FLAGS_PATH) as f:
        data = yaml.safe_load(f)
    assert _norm(data.get("circuit_breaker"), "off") in ("on", True)
    assert get_circuit_breaker_mode() == "on"


def test_real_config_hash_check():
    """Direct hash verification of config files against baseline and git HEAD."""
    assert _file_sha256(FLAGS_PATH) == FLAGS_BASELINE_HASH
    assert _file_sha256(COST_CAPS_PATH) == CAPS_BASELINE_HASH
    # Verify the working copy matches git HEAD (catches uncommitted changes).
    if FLAGS_HEAD_HASH is not None:
        assert _file_sha256(FLAGS_PATH) == FLAGS_HEAD_HASH
    if CAPS_HEAD_HASH is not None:
        assert _file_sha256(COST_CAPS_PATH) == CAPS_HEAD_HASH


def _make_flags(tmp_path: Path, **kwargs: Any) -> Path:
    defaults: Dict[str, Any] = {
        "version": 1,
        "kill_switch": "off",
        "circuit_breaker": "off",
        "grok_interim_review": "off",
    }
    defaults.update(kwargs)
    path = tmp_path / "factory-flags.yaml"
    path.write_text(yaml.safe_dump(defaults))
    return path


def _make_caps(tmp_path: Path, **kwargs: Any) -> Path:
    defaults: Dict[str, Any] = {
        "version": 1,
        "kill_switch": "off",
        "caps": {"per_card": {"max_paid_usd": 0}},
    }
    defaults.update(kwargs)
    path = tmp_path / "cost-caps.yaml"
    path.write_text(yaml.safe_dump(defaults))
    return path


# ---------------------------------------------------------------------------
# Transition validation tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "current_mode,target_mode,expected_ok,reason_substr",
    [
        ("off", "shadow", True, None),
        ("shadow", "on", True, None),
        ("off", "off", True, None),
        ("shadow", "off", True, None),
        ("on", "off", True, None),
        ("shadow", "shadow", True, None),
        ("on", "on", True, None),
        ("off", "on", False, "direct transition off->on refused"),
        ("on", "shadow", False, "transition on->shadow refused"),
        ("off", "invalid", False, "unknown target mode"),
    ],
)
def test_transitions(
    tmp_path: Path,
    current_mode: str,
    target_mode: str,
    expected_ok: bool,
    reason_substr: str | None,
):
    flags = _make_flags(tmp_path, circuit_breaker=current_mode)
    caps = _make_caps(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    health = state_dir / "engine_health.json"
    health.write_text("{}")

    ok, reasons = check_enable(
        target_mode,
        flags_path=str(flags),
        caps_path=str(caps),
        state_dir=str(state_dir),
    )

    assert ok is expected_ok
    if reason_substr:
        assert any(reason_substr in r for r in reasons), (
            f"Expected {reason_substr!r} in {reasons}"
        )
    if expected_ok:
        assert reasons == []


# ---------------------------------------------------------------------------
# Precondition tests: kill_switch
# ---------------------------------------------------------------------------

def test_kill_switch_in_flags_refuses(tmp_path: Path):
    flags = _make_flags(tmp_path, circuit_breaker="off", kill_switch="on")
    caps = _make_caps(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "engine_health.json").write_text("{}")

    ok_shadow, reasons_shadow = check_enable(
        "shadow",
        flags_path=str(flags),
        caps_path=str(caps),
        state_dir=str(state_dir),
    )
    assert not ok_shadow
    assert any("kill" in r.lower() for r in reasons_shadow)

    # But rollback to off is always ok
    ok_off, reasons_off = check_enable(
        "off",
        flags_path=str(flags),
        caps_path=str(caps),
        state_dir=str(state_dir),
    )
    assert ok_off
    assert reasons_off == []


def test_kill_switch_in_caps_refuses(tmp_path: Path):
    flags = _make_flags(tmp_path, circuit_breaker="off", kill_switch="off")
    caps = _make_caps(tmp_path, kill_switch="on")
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "engine_health.json").write_text("{}")

    ok, reasons = check_enable(
        "shadow",
        flags_path=str(flags),
        caps_path=str(caps),
        state_dir=str(state_dir),
    )
    assert not ok
    assert any("kill" in r.lower() for r in reasons)


def test_kill_switch_file_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    flags = _make_flags(tmp_path, circuit_breaker="off")
    caps = _make_caps(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "engine_health.json").write_text("{}")
    kill_file = state_dir / "KILL"
    kill_file.write_text("killed")
    monkeypatch.setenv("FACTORY_KILL_FILE", str(kill_file))

    ok, reasons = check_enable(
        "shadow",
        flags_path=str(flags),
        caps_path=str(caps),
        state_dir=str(state_dir),
    )
    assert not ok
    assert any("kill" in r.lower() for r in reasons)


# ---------------------------------------------------------------------------
# Precondition tests: cost caps parsing
# ---------------------------------------------------------------------------

def test_missing_cost_caps_refuses(tmp_path: Path):
    flags = _make_flags(tmp_path, circuit_breaker="off")
    missing_caps = tmp_path / "nonexistent-caps.yaml"

    ok, reasons = check_enable(
        "shadow",
        flags_path=str(flags),
        caps_path=str(missing_caps),
    )
    assert not ok
    assert any("cost caps file not found" in r for r in reasons)


def test_unparseable_cost_caps_refuses(tmp_path: Path):
    flags = _make_flags(tmp_path, circuit_breaker="off")
    bad_caps = tmp_path / "cost-caps.yaml"
    bad_caps.write_text("::: unparseable YAML {{{")

    ok, reasons = check_enable(
        "shadow",
        flags_path=str(flags),
        caps_path=str(bad_caps),
    )
    assert not ok
    assert any("cost caps" in r.lower() for r in reasons)


def test_cost_caps_missing_caps_section_refuses(tmp_path: Path):
    flags = _make_flags(tmp_path, circuit_breaker="off")
    bad_caps = tmp_path / "cost-caps.yaml"
    bad_caps.write_text(yaml.safe_dump({"version": 1}))

    ok, reasons = check_enable(
        "shadow",
        flags_path=str(flags),
        caps_path=str(bad_caps),
    )
    assert not ok
    assert any("missing expected 'caps' section" in r for r in reasons)


def test_cost_caps_killswitch_only_refuses(tmp_path: Path):
    """Cost caps file with only kill_switch (missing caps mapping) must be refused."""
    flags = _make_flags(tmp_path, circuit_breaker="off")
    bad_caps = tmp_path / "cost-caps.yaml"
    bad_caps.write_text(yaml.safe_dump({"version": 1, "kill_switch": "off"}))

    ok, reasons = check_enable(
        "shadow",
        flags_path=str(flags),
        caps_path=str(bad_caps),
    )
    assert not ok
    assert any("missing expected 'caps' section" in r for r in reasons)


def test_cost_caps_caps_not_mapping_refuses(tmp_path: Path):
    """Cost caps file where caps is not a mapping must be refused."""
    flags = _make_flags(tmp_path, circuit_breaker="off")
    bad_caps = tmp_path / "cost-caps.yaml"
    bad_caps.write_text(yaml.safe_dump({"version": 1, "kill_switch": "off", "caps": "invalid"}))

    ok, reasons = check_enable(
        "shadow",
        flags_path=str(flags),
        caps_path=str(bad_caps),
    )
    assert not ok
    assert any("missing expected 'caps' section" in r for r in reasons)


# ---------------------------------------------------------------------------
# Precondition tests: breaker store readability
# ---------------------------------------------------------------------------

def test_corrupted_breaker_store_refuses(tmp_path: Path):
    flags = _make_flags(tmp_path, circuit_breaker="off")
    caps = _make_caps(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "engine_health.json").write_text("CORRUPTED NOT JSON {{{")

    ok, reasons = check_enable(
        "shadow",
        flags_path=str(flags),
        caps_path=str(caps),
        state_dir=str(state_dir),
    )
    assert not ok
    assert any("breaker state store" in r for r in reasons)


def test_nonexistent_state_dir_refuses(tmp_path: Path):
    flags = _make_flags(tmp_path, circuit_breaker="off")
    caps = _make_caps(tmp_path)
    nonexistent_state = tmp_path / "nonexistent_dir"

    ok, reasons = check_enable(
        "shadow",
        flags_path=str(flags),
        caps_path=str(caps),
        state_dir=str(nonexistent_state),
    )
    assert not ok
    assert any("breaker state directory" in r for r in reasons)


# ---------------------------------------------------------------------------
# Precondition tests: grok_interim_review flag
# ---------------------------------------------------------------------------

def test_grok_interim_review_only_allowed_when_target_on(tmp_path: Path):
    # Transition to shadow with grok_interim_review: on -> refused
    flags = _make_flags(tmp_path, circuit_breaker="off", grok_interim_review="on")
    caps = _make_caps(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "engine_health.json").write_text("{}")

    ok_shadow, reasons_shadow = check_enable(
        "shadow",
        flags_path=str(flags),
        caps_path=str(caps),
        state_dir=str(state_dir),
    )
    assert not ok_shadow
    assert any("grok_interim_review" in r for r in reasons_shadow)

    # Transition to on with grok_interim_review: on (from shadow) -> allowed
    flags_shadow = _make_flags(tmp_path, circuit_breaker="shadow", grok_interim_review="on")
    ok_on, reasons_on = check_enable(
        "on",
        flags_path=str(flags_shadow),
        caps_path=str(caps),
        state_dir=str(state_dir),
    )
    assert ok_on
    assert reasons_on == []

    # Transition to shadow with grok_interim_review: off -> allowed
    flags_off = _make_flags(tmp_path, circuit_breaker="off", grok_interim_review="off")
    ok_shadow_clean, reasons_shadow_clean = check_enable(
        "shadow",
        flags_path=str(flags_off),
        caps_path=str(caps),
        state_dir=str(state_dir),
    )
    assert ok_shadow_clean
    assert reasons_shadow_clean == []


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------

def test_cli_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    flags = _make_flags(tmp_path, circuit_breaker="off")
    caps = _make_caps(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "engine_health.json").write_text("{}")

    # Allowed: off -> shadow
    rc = main([
        "--check", "shadow",
        "--flags-path", str(flags),
        "--caps-path", str(caps),
        "--state-dir", str(state_dir),
    ])
    assert rc == 0

    # Refused: off -> on directly
    rc = main([
        "--check", "on",
        "--flags-path", str(flags),
        "--caps-path", str(caps),
        "--state-dir", str(state_dir),
    ])
    assert rc == 2

    # Always ok: -> off
    rc = main([
        "--check", "off",
        "--flags-path", str(flags),
        "--caps-path", str(caps),
        "--state-dir", str(state_dir),
    ])
    assert rc == 0

    # Refused: invalid mode
    rc = main([
        "--check", "turbo",
        "--flags-path", str(flags),
        "--caps-path", str(caps),
        "--state-dir", str(state_dir),
    ])
    assert rc == 2


def test_cli_subprocess_invocation(tmp_path: Path):
    """Verify CLI works via 'python -m factory.breaker.enable --check <mode>' hermetically."""
    flags = _make_flags(tmp_path, circuit_breaker="off")
    caps = _make_caps(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "engine_health.json").write_text("{}")

    env = dict(
        os.environ,
        PYTHONPATH=str(REPO_ROOT),
        FACTORY_KILL_FILE=str(tmp_path / "NO_KILL"),
    )

    cmd_shadow = [
        sys.executable, "-m", "factory.breaker.enable",
        "--check", "shadow",
        "--flags-path", str(flags),
        "--caps-path", str(caps),
        "--state-dir", str(state_dir),
    ]
    proc_shadow = subprocess.run(cmd_shadow, capture_output=True, text=True, cwd=str(tmp_path), env=env)
    assert proc_shadow.returncode == 0
    assert "OK" in proc_shadow.stdout

    cmd_on = [
        sys.executable, "-m", "factory.breaker.enable",
        "--check", "on",
        "--flags-path", str(flags),
        "--caps-path", str(caps),
        "--state-dir", str(state_dir),
    ]
    proc_on = subprocess.run(cmd_on, capture_output=True, text=True, cwd=str(tmp_path), env=env)
    assert proc_on.returncode == 2
    assert "REFUSED" in proc_on.stdout


# ---------------------------------------------------------------------------
# Router behavior in shadow vs on mode
# ---------------------------------------------------------------------------

def test_router_honors_shadow_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """In shadow mode, router computes breaker decisions and logs to shadow-decisions.jsonl,

    but applied_engine remains unchanged.
    """
    tmp_flags = _make_flags(tmp_path, circuit_breaker="shadow")
    monkeypatch.setattr("factory.breaker.flags._CONFIG_PATH", str(tmp_flags))

    state_dir = str(tmp_path / "state")
    store = EngineHealthStore(state_dir=state_dir)
    breaker = CircuitBreaker(store=store)

    # Trip the Claude breaker to OPEN
    breaker.open_breaker("claude", reason="Rate limit 429", consecutive_failures=3)
    assert breaker.get_state("claude") == BreakerState.OPEN

    router = Router(breaker=breaker, flags_path=str(tmp_flags), state_dir=state_dir)

    # Route review in shadow mode
    res = router.route(card="CARD-101", card_class="class-O")
    assert res["mode"] == "shadow"
    assert res["shadow"] is True
    # Routing is UNCHANGED: applied_engine stays 'claude'
    assert res["applied_engine"] == "claude"

    # Verify shadow log was appended
    shadow_log = Path(state_dir) / "shadow-decisions.jsonl"
    assert shadow_log.exists()
    lines = [json.loads(line) for line in shadow_log.read_text().splitlines() if line.strip()]
    assert len(lines) >= 1
    last_log = lines[-1]
    assert last_log["card"] == "CARD-101"
    assert last_log["mode"] == "shadow"
    assert last_log["applied_engine"] == "claude"

    # Route coding in shadow mode with qwen_local breaker OPEN
    breaker.open_breaker("qwen_local", reason="Model timeout", consecutive_failures=3)
    res_code = router.route_coding(card="CARD-101", card_class="class-O")
    assert res_code["mode"] == "shadow"
    # Coding routing is UNCHANGED: applied_engine stays 'qwen_local'
    assert res_code["applied_engine"] == "qwen_local"


def test_router_honors_on_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """In on mode, open breaker active reroutes or waits."""
    tmp_flags = _make_flags(
        tmp_path,
        circuit_breaker="on",
        grok_interim_review="off",
    )
    monkeypatch.setattr("factory.breaker.flags._CONFIG_PATH", str(tmp_flags))

    state_dir = str(tmp_path / "state")
    store = EngineHealthStore(state_dir=state_dir)
    breaker = CircuitBreaker(store=store)

    breaker.open_breaker("claude", reason="Rate limit 429", consecutive_failures=3)
    assert breaker.get_state("claude") == BreakerState.OPEN

    router = Router(breaker=breaker, flags_path=str(tmp_flags), state_dir=state_dir)

    # 1. Review when Claude breaker OPEN and grok_interim_review is OFF -> waits
    res = router.route(card="CARD-201", card_class="class-O")
    assert res["mode"] == "on"
    assert res["applied_engine"] is None
    assert res.get("wait") is True

    # 2. Review when Claude breaker OPEN and grok_interim_review is ON -> reroutes to grok
    tmp_flags_grok = _make_flags(
        tmp_path,
        circuit_breaker="on",
        grok_interim_review="on",
    )
    monkeypatch.setattr("factory.breaker.flags._CONFIG_PATH", str(tmp_flags_grok))
    router_grok = Router(breaker=breaker, flags_path=str(tmp_flags_grok), state_dir=state_dir)

    res_grok = router_grok.route(card="CARD-202", card_class="class-O")
    assert res_grok["mode"] == "on"
    assert res_grok["applied_engine"] == "grok"
    assert res_grok.get("grok_interim") is True

    # 3. Coding when preferred (qwen_local) breaker OPEN -> reroutes to fallback (grok)
    breaker.open_breaker("qwen_local", reason="Context length overflow", consecutive_failures=3)
    res_code = router_grok.route_coding(card="CARD-203", card_class="class-O")
    assert res_code["mode"] == "on"
    assert res_code["applied_engine"] == "grok"
