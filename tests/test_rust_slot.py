"""Tests for factory/kanban/rust_slot.py (factory-44b).

Verifies:
  - check_slot: binary missing, non-zero exit, bad JSON, and timeout
    all fail closed; success parse returns the right values.
  - The orchestrator gate: rust mode with a busy slot should defer,
    a free slot should call start_round, and non-rust modes should
    never call the helper.
  - Dual-writer behaviour in rust mode (shadow_hook writes).
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.kanban import rust_slot
from factory.kanban import shadow_hook


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _proc(stdout: str = "", rc: int = 0):
    return type("P", (), {"stdout": stdout, "returncode": rc})


def _make_flags(tmp_path: Path, controller: str) -> str:
    p = tmp_path / "factory-flags.yaml"
    p.write_text(f"kanban_orch orchestrator: true\ncontroller: {controller}\n")
    return str(p)


# ---------------------------------------------------------------------------
# check_slot: fail-closed on errors
# ---------------------------------------------------------------------------


@pytest.fixture
def stub_bin(tmp_path, monkeypatch):
    """A stub binary file that exists; CELL_CONTROLLER_BIN points at it."""
    p = tmp_path / "factory-cell-controller"
    p.write_text("#!/bin/sh\nexit 1\n")
    p.chmod(0o755)
    monkeypatch.setenv("CELL_CONTROLLER_BIN", str(p))
    return str(p)


@pytest.fixture
def missing_bin(tmp_path, monkeypatch):
    """CELL_CONTROLLER_BIN points at a path that does not exist."""
    p = tmp_path / "no-such-controller"
    monkeypatch.setenv("CELL_CONTROLLER_BIN", str(p))
    return str(p)


def _json(**kw) -> str:
    out = {"slots_total": 1, "slots_used": 0, "slots_free": 1,
           "next_card": None, "status": "started"}
    out.update(kw)
    return json.dumps(out)


def test_check_slot_binary_missing_fails_closed(tmp_path, missing_bin):
    """Binary not present → slots_free=0 (fail closed); runner never called."""
    calls = []
    result = rust_slot.check_slot(
        active_crons=None, next_card="test-card", agent_running=False,
        flags_path=_make_flags(tmp_path, "rust"),
        runner=lambda args: calls.append(args) or _proc(_json()),
    )
    assert result == (1, 1, 0, None, "error: rust binary unavailable")
    assert calls == []


def test_check_slot_non_zero_exit_fails_closed(tmp_path, stub_bin):
    result = rust_slot.check_slot(
        active_crons=None, next_card="test-card", agent_running=False,
        flags_path=_make_flags(tmp_path, "rust"),
        runner=lambda args: _proc(stdout="", rc=1),
    )
    assert result == (1, 1, 0, None, "error: rust binary failed")


@pytest.mark.parametrize("stdout", ["not json", "[]", '"x"'])
def test_check_slot_bad_json_fails_closed(tmp_path, stub_bin, stdout):
    result = rust_slot.check_slot(
        active_crons=None, next_card="test-card", agent_running=False,
        flags_path=_make_flags(tmp_path, "rust"),
        runner=lambda args: _proc(stdout=stdout),
    )
    assert result == (1, 1, 0, None, "error: rust binary unavailable")


def test_check_slot_real_stub_binary_nonzero_fails_closed(tmp_path, stub_bin):
    """No runner: the real subprocess path runs the stub (exit 1) → fail closed."""
    result = rust_slot.check_slot(
        active_crons=None, next_card="test-card", agent_running=False,
        flags_path=_make_flags(tmp_path, "rust"),
    )
    assert result == (1, 1, 0, None, "error: rust binary failed")


def test_check_slot_success_parses_values(tmp_path, stub_bin):
    result = rust_slot.check_slot(
        active_crons=None, next_card="factory-05", agent_running=False,
        flags_path=_make_flags(tmp_path, "rust"),
        runner=lambda args: _proc(stdout=_json(next_card="factory-05")),
    )
    assert result == (1, 0, 1, "factory-05", "started")


def test_check_slot_busy_and_overbooked(tmp_path, stub_bin):
    flags_path = _make_flags(tmp_path, "rust")
    busy = rust_slot.check_slot(
        active_crons={"fj-other-r1"}, next_card="factory-05", agent_running=False,
        flags_path=flags_path,
        runner=lambda args: _proc(_json(slots_used=1, slots_free=0, status="running")),
    )
    assert busy == (1, 1, 0, None, "running")
    over = rust_slot.check_slot(
        active_crons={"fj-a-r1", "fj-b-r1", "fj-c-r1"}, next_card="factory-05",
        agent_running=False, flags_path=flags_path,
        runner=lambda args: _proc(_json(slots_used=3, slots_free=-2, status="running")),
    )
    assert over == (1, 3, -2, None, "running")


def test_check_slot_does_not_check_mode(tmp_path, stub_bin):
    """The helper never returns a synthetic 'free' result for non-rust modes."""
    result = rust_slot.check_slot(
        active_crons=None, next_card="test-card", agent_running=False,
        flags_path=_make_flags(tmp_path, "launchd"),
        runner=lambda args: _proc(stdout="", rc=1),
    )
    assert result[2] == 0


def test_check_slot_passes_args(tmp_path, stub_bin):
    """check_slot passes --flags, --tasks-dir, --dry-run, crons, next card, agent."""
    flags_path = _make_flags(tmp_path, "rust")
    captured = []

    def capturing_runner(args):
        captured.extend(args)
        return _proc(stdout=_json())

    rust_slot.check_slot(
        active_crons={"fj-a-r1"}, next_card="factory-05", agent_running=True,
        flags_path=flags_path, tasks_dir=str(tmp_path / "tasks"),
        runner=capturing_runner,
    )
    assert captured[0] == stub_bin
    assert captured[captured.index("--flags") + 1] == flags_path
    assert captured[captured.index("--tasks-dir") + 1] == str(tmp_path / "tasks")
    assert "--dry-run" in captured
    assert captured[captured.index("--active-crons") + 1] == '["fj-a-r1"]'
    assert captured[captured.index("--next-card") + 1] == "factory-05"
    assert captured[captured.index("--agent-running") + 1] == "true"


def test_engine_health_path_is_passed_to_both_calls(tmp_path, stub_bin):
    """Isolated runs name the store; the arg reaches both binary calls."""
    calls = []

    def capturing_runner(args):
        calls.append(args)
        return _proc(stdout=_json())

    health = str(tmp_path / "engine_health.json")
    rust_slot.check_slot(
        active_crons=set(), next_card=None, agent_running=False,
        runner=capturing_runner, engine_health_path=health,
    )
    rust_slot.check_budget(
        "factory-05", "strands", set(), False,
        runner=capturing_runner, engine_health_path=health,
    )
    assert [c[c.index("--engine-health") + 1] for c in calls] == [health, health]


def test_inbox_dir_does_not_move_the_engine_health_store(tmp_path, stub_bin):
    """The store is in the repo, not the inbox: tick() must keep the default."""
    captured = []

    def capturing_runner(args):
        captured.extend(args)
        return _proc(stdout=_json())

    rust_slot.check_slot(
        active_crons=set(), next_card=None, agent_running=False,
        runner=capturing_runner, inbox_dir=str(tmp_path / "inbox"),
    )
    assert "--queue" in captured and "--engine-health" not in captured


def test_breaker_states_in_result_do_not_change_the_gate(tmp_path, stub_bin):
    """An open breaker in the mirror leaves the slot result alone."""
    stdout = _json(breaker_states={"strands": "open"})
    result = rust_slot.check_slot(
        active_crons=set(), next_card=None, agent_running=False,
        runner=lambda args: _proc(stdout=stdout),
    )
    plain = rust_slot.check_slot(
        active_crons=set(), next_card=None, agent_running=False,
        runner=lambda args: _proc(stdout=_json()),
    )
    assert result == plain


@pytest.mark.parametrize("slots_free,status,ok", [
    (1, "started", True),
    (1, "idle", True),
    (0, "running", False),
    (-2, "running", False),
    (1, "disabled", False),
    (1, "error: rust binary failed", False),
])
def test_slot_is_free(slots_free, status, ok):
    assert rust_slot.slot_is_free(slots_free, status) is ok


# ---------------------------------------------------------------------------
# Orchestrator gate: tick() in rust mode with a stub binary
# ---------------------------------------------------------------------------


def _tick(tmp_path, controller: str, rust_stdout: str = "", rust_rc: int = 0,
          agent_running: bool = False, crons: str = ""):
    """Run one tick(); return (result, rust_calls, rows)."""
    from factory.kanban.orchestrator import tick

    home = tmp_path / "hermes"
    tasks_dir = home / "handoffs" / "tasks"
    jobs_dir = home / "handoffs" / "jobs"
    scripts_dir = home / "scripts"
    state_dir = tmp_path / "learn"
    for d in (tasks_dir, jobs_dir, scripts_dir, state_dir):
        d.mkdir(parents=True, exist_ok=True)

    flags = tmp_path / "flags.yaml"
    flags.write_text(f"kanban_orchestrator: true\ncontroller: {controller}\n")
    (tasks_dir / "factory-05.md").write_text("# factory-05\nOrder: 5\n")

    bin_path = os.environ.get("CELL_CONTROLLER_BIN", "")
    rust_calls = []

    def runner(cmd):
        if cmd and cmd[0] == bin_path:
            rust_calls.append(cmd)
            return _proc(rust_stdout, rust_rc)
        if "boards" in cmd and "list" in cmd:
            return _proc("software-factory\n")
        if "cron" in cmd and "list" in cmd:
            return _proc(crons)
        if "list" in cmd:
            return _proc("[]")
        if "pgrep" in cmd:
            return _proc("", 1)
        return _proc("ok")

    def agent_check_runner(cmd):
        if agent_running and "pgrep" in cmd:
            return _proc("99999\n")
        return _proc("", 1)

    with patch.dict(os.environ, {"HERMES_HOME": str(home)}), \
            patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        result = tick(
            tasks_dir=str(tasks_dir),
            jobs_dir=str(jobs_dir),
            scripts_dir=str(scripts_dir),
            flags_path=str(flags),
            state_dir=str(state_dir),
            runner=runner,
            agent_check_runner=agent_check_runner,
            merged_cards_override={"factory-22"},
        )
    shadow_file = tmp_path / "state" / "controller" / "shadow.jsonl"
    rows = []
    if shadow_file.exists():
        rows = [json.loads(l) for l in shadow_file.read_text().splitlines() if l.strip()]
    return result, rust_calls, rows


def test_rust_mode_busy_slot_defers(tmp_path, stub_bin):
    result, calls, rows = _tick(
        tmp_path, "rust",
        _json(slots_used=1, slots_free=0, status="running", next_card="factory-05"),
    )
    assert len(calls) == 1
    assert result == {"status": "running", "action": "deferred",
                      "reason": "rust slot gate: slots_free=0 (status=running)"}
    assert len(rows) == 1 and rows[0]["status"] == "running"
    assert "writer" not in rows[0]


def test_rust_mode_free_slot_starts(tmp_path, stub_bin):
    result, calls, rows = _tick(tmp_path, "rust", _json(next_card="factory-05"))
    assert len(calls) == 2  # the pick, then the budget check
    assert result["status"] == "started"
    assert result["card"] == "factory-05"
    assert len(rows) == 1 and rows[0]["status"] == "started"


def test_rust_mode_overbooked_defers(tmp_path, stub_bin):
    result, _, _ = _tick(
        tmp_path, "rust", _json(slots_used=3, slots_free=-2, status="running"),
    )
    assert result["action"] == "deferred"
    assert "slots_free=-2" in result["reason"]


def test_rust_mode_disabled_status_defers(tmp_path, stub_bin):
    result, _, _ = _tick(tmp_path, "rust", _json(status="disabled"))
    assert result["status"] == "error"
    assert result["action"] == "deferred"
    assert "status=disabled" in result["reason"]


def test_rust_mode_binary_failure_defers(tmp_path, stub_bin):
    result, calls, _ = _tick(tmp_path, "rust", "", rust_rc=1)
    assert len(calls) == 1
    assert result["status"] == "error"
    assert result["action"] == "deferred"
    assert "rust binary failed" in result["reason"]


def test_rust_mode_binary_missing_defers(tmp_path, missing_bin):
    result, calls, _ = _tick(tmp_path, "rust", _json())
    assert calls == []
    assert result["status"] == "error"
    assert result["action"] == "deferred"
    assert "rust binary unavailable" in result["reason"]


def test_rust_mode_skips_python_slot_test(tmp_path, stub_bin):
    """Rust is the sole authority: a local agent Python would treat as busy
    does not defer when Rust reports a free slot."""
    result, calls, _ = _tick(
        tmp_path, "rust", _json(next_card="factory-05"), agent_running=True,
    )
    assert len(calls) == 2  # the pick, then the budget check
    assert calls[0][calls[0].index("--agent-running") + 1] == "true"
    assert result["status"] == "started"


def test_rust_mode_logs_next_card_divergence(tmp_path, stub_bin, capsys):
    result, _, _ = _tick(tmp_path, "rust", _json(next_card="factory-99"))
    assert result["status"] == "error"
    assert result["action"] == "deferred"
    assert "factory-99" in result["reason"]
    assert "divergence" in capsys.readouterr().err


@pytest.mark.parametrize("controller", ["launchd", "rust-shadow", "off"])
def test_non_rust_mode_skips_rust_gate(tmp_path, stub_bin, controller):
    with patch("factory.kanban.rust_slot.check_slot") as mock_check:
        result, calls, _ = _tick(tmp_path, controller, _json())
        mock_check.assert_not_called()
    assert calls == []
    assert result["status"] == "started"


@pytest.mark.parametrize("controller", ["launchd", "rust-shadow"])
def test_non_rust_mode_python_slot_test_unchanged(tmp_path, stub_bin, controller):
    result, _, _ = _tick(tmp_path, controller, agent_running=True)
    assert result == {"status": "running", "action": "deferred",
                      "reason": "local agent running or scheduled"}


# ---------------------------------------------------------------------------
# Dual-writer behaviour: shadow_hook writes in rust mode
# ---------------------------------------------------------------------------


def _write_one(tmp_path, controller):
    flags_path = _make_flags(tmp_path, controller)
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(
            status="started", reason="gate passed",
            next_card="factory-05", active_crons={"fj-other-r1"},
            merged_cards=set(), card_ids=["factory-05"], card_states={},
            eligible_cards=["factory-05"],
            flags_path=flags_path,
        )
    shadow_file = os.path.join(str(tmp_path), "state", "controller", "shadow.jsonl")
    if not os.path.exists(shadow_file):
        return []
    with open(shadow_file) as f:
        return [json.loads(l) for l in f if l.strip()]


@pytest.mark.parametrize("controller", ["rust", "rust-shadow"])
def test_python_shadow_hook_writes_distinguishable_rows(tmp_path, controller):
    """Python rows are written in rust and rust-shadow modes and carry no
    ``writer: rust`` tag, so divergence_report can tell them from Rust rows."""
    rows = _write_one(tmp_path, controller)
    assert len(rows) == 1
    assert rows[0]["status"] == "started"
    assert rows[0].get("writer") != "rust"


def test_off_mode_shadow_hook_no_write(tmp_path):
    assert _write_one(tmp_path, "off") == []
