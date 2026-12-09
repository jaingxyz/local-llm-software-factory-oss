"""Tests for factory/kanban/shadow_hook.py (factory-42b).

Verifies:
  - flag off (default launchd) writes nothing
  - flag rust-shadow writes one record per tick
  - dispatcher decisions are unchanged (no behaviour change)
  - shadow file path is state/controller/shadow.jsonl (not state/learn/...)
  - slots_used counts only fj- round jobs, excluding next card's own cron
  - the hook never crashes tick() even when the log is unwritable
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.kanban import shadow_hook
from factory.flags import REPO_ROOT


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _shadow_file(root) -> str:
    """Where the hook writes when REPO_ROOT is patched to ``root``."""
    return os.path.join(str(root), "state", "controller", "shadow.jsonl")


def _read_rows(root) -> list:
    path = _shadow_file(root)
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(l) for l in f if l.strip()]


@pytest.fixture
def tmp_flags_rust_shadow(tmp_path: Path) -> str:
    """Flags file with controller=rust-shadow."""
    p = tmp_path / "factory-flags.yaml"
    p.write_text("controller: rust-shadow\n")
    return str(p)


@pytest.fixture
def tmp_flags_launchd(tmp_path: Path) -> str:
    """Flags file with controller=launchd (default)."""
    p = tmp_path / "factory-flags.yaml"
    p.write_text("controller: launchd\n")
    return str(p)


@pytest.fixture
def tmp_flags_missing(tmp_path: Path) -> str:
    """Flags file without a controller key."""
    p = tmp_path / "factory-flags.yaml"
    p.write_text("version: 1\n")
    return str(p)


@pytest.fixture
def shadow_state_dir(tmp_path: Path) -> str:
    """State directory for shadow.jsonl."""
    d = tmp_path / "state" / "controller"
    d.mkdir(parents=True)
    return str(d)


@pytest.fixture
def sample_args():
    """Common arguments for write_shadow_record."""
    return dict(
        status="started",
        reason="started r1 on strands",
        next_card="test-card-42b",
        active_crons={"fj-other-r1"},
        merged_cards=set(),
        card_ids=["test-card-42b"],
        card_states={},
        eligible_cards=["test-card-42b"],
    )


# ---------------------------------------------------------------------------
# Flag-gated: off writes nothing
# ---------------------------------------------------------------------------


def test_flag_off_writes_nothing(sample_args, tmp_flags_launchd, tmp_path):
    """controller=launchd (default): write_shadow_record is a no-op."""
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(
            **sample_args,
            flags_path=tmp_flags_launchd,
        )
    assert not os.path.exists(_shadow_file(tmp_path))
    assert not os.path.exists(tmp_path / "state")


def test_flag_missing_controller_writes_nothing(sample_args, tmp_flags_missing, tmp_path):
    """Missing controller key → default launchd → no write."""
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(
            **sample_args,
            flags_path=tmp_flags_missing,
        )
    assert not os.path.exists(_shadow_file(tmp_path))
    assert not os.path.exists(tmp_path / "state")


def test_no_flags_path_writes_nothing(sample_args, tmp_path):
    """No flags_path uses factory.flags.FLAGS_PATH (the checkout flags file).
    Pin that path to a launchd file so the test does not depend on the live
    controller value (rust-shadow on main would otherwise write a row)."""
    flags = tmp_path / "isolated-flags.yaml"
    flags.write_text("controller: launchd\n")
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)), \
         patch("factory.flags.FLAGS_PATH", str(flags)):
        shadow_hook.write_shadow_record(
            **sample_args,
            flags_path=None,
        )
    assert not os.path.exists(_shadow_file(tmp_path))
    assert not os.path.exists(tmp_path / "state")


# ---------------------------------------------------------------------------
# rust-shadow: writes one record per tick
# ---------------------------------------------------------------------------


def test_flag_rust_shadow_writes_record(sample_args, tmp_flags_rust_shadow, tmp_path):
    """controller=rust-shadow: one record is written to state/controller/shadow.jsonl."""
    shadow_dir = str(tmp_path / "state" / "controller")
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(
            **sample_args,
            flags_path=tmp_flags_rust_shadow,
        )
    shadow_file = os.path.join(shadow_dir, "shadow.jsonl")
    assert os.path.exists(shadow_file)
    with open(shadow_file) as f:
        lines = [l.strip() for l in f if l.strip()]
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["tick_id"] == 1
    assert row["slots_total"] == 1
    assert row["slots_used"] == 1  # fj-other-r1 counts
    assert row["slots_free"] == 0
    assert row["next_card"] == "test-card-42b"
    assert row["status"] == "started"
    assert "inputs_hash" in row
    assert isinstance(row["inputs_hash"], str) and len(row["inputs_hash"]) == 64


def test_multiple_ticks_increment_tick_id(sample_args, tmp_flags_rust_shadow, tmp_path):
    """Multiple calls increment tick_id monotonically."""
    shadow_dir = str(tmp_path / "state" / "controller")
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        for i in range(3):
            args = dict(sample_args)
            args["reason"] = f"tick {i}"
            shadow_hook.write_shadow_record(**args, flags_path=tmp_flags_rust_shadow)
    shadow_file = os.path.join(shadow_dir, "shadow.jsonl")
    with open(shadow_file) as f:
        lines = [json.loads(l) for l in f if l.strip()]
    assert len(lines) == 3
    assert [r["tick_id"] for r in lines] == [1, 2, 3]


def test_one_record_per_tick(sample_args, tmp_flags_rust_shadow, tmp_path):
    """Each tick call writes exactly one record."""
    shadow_dir = str(tmp_path / "state" / "controller")
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        for _ in range(5):
            shadow_hook.write_shadow_record(
                **sample_args,
                flags_path=tmp_flags_rust_shadow,
            )
    shadow_file = os.path.join(shadow_dir, "shadow.jsonl")
    with open(shadow_file) as f:
        lines = [l.strip() for l in f if l.strip()]
    assert len(lines) == 5


# ---------------------------------------------------------------------------
# Shadow file path: state/controller/shadow.jsonl (not state/learn/...)
# ---------------------------------------------------------------------------


def test_shadow_path_independent_of_state_dir(sample_args, tmp_flags_rust_shadow, tmp_path):
    """Shadow file goes to state/controller/shadow.jsonl, not state/learn/..."""
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(
            **sample_args,
            flags_path=tmp_flags_rust_shadow,
        )
    # Should be in state/controller/shadow.jsonl
    shadow_file = os.path.join(str(tmp_path), "state", "controller", "shadow.jsonl")
    assert os.path.exists(shadow_file)
    # Should NOT be in state/learn/controller/shadow.jsonl
    learn_shadow = os.path.join(str(tmp_path), "state", "learn", "controller", "shadow.jsonl")
    assert not os.path.exists(learn_shadow)


# ---------------------------------------------------------------------------
# Slot counting: only fj- round jobs, excluding next card's own cron
# ---------------------------------------------------------------------------


def test_slots_used_excludes_next_card_own_cron(sample_args, tmp_flags_rust_shadow, tmp_path):
    """slots_used excludes the next card's own cron (matching dispatcher logic)."""
    args = dict(sample_args)
    args["active_crons"] = {"fj-test-card-42b-r1"}  # next card's own cron
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(
            **args,
            flags_path=tmp_flags_rust_shadow,
        )
    shadow_file = os.path.join(str(tmp_path), "state", "controller", "shadow.jsonl")
    with open(shadow_file) as f:
        row = json.loads(f.readline())
    assert row["slots_used"] == 0  # next card's own cron is excluded
    assert row["slots_free"] == 1


def test_slots_used_counts_other_fj_jobs(sample_args, tmp_flags_rust_shadow, tmp_path):
    """slots_used counts other fj- jobs but not the next card's own."""
    args = dict(sample_args)
    args["active_crons"] = {"fj-other-r1", "fj-another-r2", "fj-test-card-42b-r1"}
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(
            **args,
            flags_path=tmp_flags_rust_shadow,
        )
    shadow_file = os.path.join(str(tmp_path), "state", "controller", "shadow.jsonl")
    with open(shadow_file) as f:
        row = json.loads(f.readline())
    assert row["slots_used"] == 2  # fj-other-r1 and fj-another-r2
    assert row["slots_free"] == -1  # slots_total=1, slots_used=2


def test_slots_used_with_no_next_card(sample_args, tmp_flags_rust_shadow, tmp_path):
    """When next_card is None, all fj- jobs count."""
    args = dict(sample_args)
    args["next_card"] = None
    args["active_crons"] = {"fj-other-r1", "fj-test-card-42b-r1"}
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(
            **args,
            flags_path=tmp_flags_rust_shadow,
        )
    shadow_file = os.path.join(str(tmp_path), "state", "controller", "shadow.jsonl")
    with open(shadow_file) as f:
        row = json.loads(f.readline())
    assert row["slots_used"] == 2  # both count when next_card is None


def test_slots_used_with_none_active_crons(sample_args, tmp_flags_rust_shadow, tmp_path):
    """When active_crons is None, slots_used is 0."""
    args = dict(sample_args)
    args["active_crons"] = None
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(
            **args,
            flags_path=tmp_flags_rust_shadow,
        )
    shadow_file = os.path.join(str(tmp_path), "state", "controller", "shadow.jsonl")
    with open(shadow_file) as f:
        row = json.loads(f.readline())
    assert row["slots_used"] == 0
    assert row["slots_free"] == 1


def test_slots_used_counts_running_agent(sample_args, tmp_flags_rust_shadow, tmp_path):
    """A running local agent with no other fj- cron still uses the slot."""
    args = dict(sample_args)
    args["active_crons"] = set()
    args["status"] = "running"
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(**args, flags_path=tmp_flags_rust_shadow, agent_running=True)
    row = _read_rows(tmp_path)[0]
    assert row["slots_used"] == 1
    assert row["slots_free"] == 0


def test_running_agent_not_double_counted(sample_args, tmp_flags_rust_shadow, tmp_path):
    """agent_running plus one other fj- cron is still one used slot."""
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(**sample_args, flags_path=tmp_flags_rust_shadow, agent_running=True)
    assert _read_rows(tmp_path)[0]["slots_used"] == 1


def test_legacy_shadow_value_writes(sample_args, tmp_path):
    """controller: shadow maps to rust-shadow (factory/flags.py), so it writes."""
    flags = tmp_path / "factory-flags.yaml"
    flags.write_text("controller: shadow\n")
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(**sample_args, flags_path=str(flags))
    assert len(_read_rows(tmp_path)) == 1


@pytest.mark.parametrize("mode", ["off"])
def test_other_controller_modes_write_nothing(sample_args, tmp_path, mode):
    """controller=off (maps to launchd): write_shadow_record is a no-op."""
    flags = tmp_path / "factory-flags.yaml"
    flags.write_text(f"controller: {mode}\n")
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(**sample_args, flags_path=str(flags))
    assert not os.path.exists(_shadow_file(tmp_path))


@pytest.mark.parametrize("mode", ["rust", "on"])
def test_rust_mode_writes_record(sample_args, tmp_path, mode):
    """controller=rust (and on, which maps to rust): write_shadow_record writes."""
    flags = tmp_path / "factory-flags.yaml"
    flags.write_text(f"controller: {mode}\n")
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(**sample_args, flags_path=str(flags))
    assert len(_read_rows(tmp_path)) == 1


# ---------------------------------------------------------------------------
# Fail-safe: never crashes tick() even when unwritable
# ---------------------------------------------------------------------------


def test_unwritable_path_does_not_crash(sample_args, tmp_flags_rust_shadow):
    """When the shadow directory is unwritable, the hook silently ignores it."""
    with patch.object(shadow_hook, "REPO_ROOT", "/nonexistent/path"):
        # Should not raise
        shadow_hook.write_shadow_record(
            **sample_args,
            flags_path=tmp_flags_rust_shadow,
        )


def test_readonly_filesystem_does_not_crash(sample_args, tmp_flags_rust_shadow, tmp_path):
    """When the shadow directory is read-only, the hook silently ignores it."""
    shadow_dir = tmp_path / "state" / "controller"
    shadow_dir.mkdir(parents=True)
    os.chmod(shadow_dir, 0o500)
    try:
        with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
            # Should not raise
            shadow_hook.write_shadow_record(
                **sample_args,
                flags_path=tmp_flags_rust_shadow,
            )
    finally:
        os.chmod(shadow_dir, 0o700)
    assert not os.path.exists(_shadow_file(tmp_path))


def test_gate_error_does_not_crash(sample_args, tmp_flags_rust_shadow, tmp_path):
    """An exception from the flag gate itself is swallowed too."""
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)), \
            patch.object(shadow_hook, "get_controller_mode", side_effect=RuntimeError("boom")):
        shadow_hook.write_shadow_record(**sample_args, flags_path=tmp_flags_rust_shadow)
    assert not os.path.exists(_shadow_file(tmp_path))


# ---------------------------------------------------------------------------
# Schema: record contains status, not ts
# ---------------------------------------------------------------------------


def test_record_has_status_field(sample_args, tmp_flags_rust_shadow, tmp_path):
    """Record contains 'status' field, not 'ts'."""
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(
            **sample_args,
            flags_path=tmp_flags_rust_shadow,
        )
    shadow_file = os.path.join(str(tmp_path), "state", "controller", "shadow.jsonl")
    with open(shadow_file) as f:
        row = json.loads(f.readline())
    assert "status" in row
    assert row["status"] == "started"
    assert "ts" not in row


# ---------------------------------------------------------------------------
# Deterministic inputs_hash
# ---------------------------------------------------------------------------


def test_inputs_hash_is_deterministic(sample_args, tmp_flags_rust_shadow, tmp_path):
    """Same inputs produce the same inputs_hash."""
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(
            **sample_args,
            flags_path=tmp_flags_rust_shadow,
        )
    shadow_file = os.path.join(str(tmp_path), "state", "controller", "shadow.jsonl")
    with open(shadow_file) as f:
        row1 = json.loads(f.readline())

    # Write again with same inputs
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(
            **sample_args,
            flags_path=tmp_flags_rust_shadow,
        )
    with open(shadow_file) as f:
        lines = [json.loads(l) for l in f if l.strip()]
    assert lines[0]["inputs_hash"] == lines[1]["inputs_hash"]


# ---------------------------------------------------------------------------
# tick()-level: flag off writes nothing, on writes one record per tick,
# dispatcher decisions unchanged (card 42b test spec)
# ---------------------------------------------------------------------------


def _proc(stdout: str = "", rc: int = 0):
    return type("P", (), {"stdout": stdout, "returncode": rc})()


def _tick_once(root: Path, controller: str, scenario: str):
    """Run one tick() in an isolated temp HERMES_HOME; return (result, rows, scripts)."""
    from factory.kanban.orchestrator import tick

    home = root / "hermes"
    tasks_dir = home / "handoffs" / "tasks"
    jobs_dir = home / "handoffs" / "jobs"
    scripts_dir = home / "scripts"
    state_dir = root / "learn"
    for d in (tasks_dir, jobs_dir, scripts_dir, state_dir):
        d.mkdir(parents=True, exist_ok=True)
    flags = root / "flags.yaml"
    enabled = "false" if scenario == "disabled" else "true"
    flags.write_text(f"kanban_orchestrator: {enabled}\ncontroller: {controller}\n")
    if scenario != "idle":
        (tasks_dir / "factory-05.md").write_text("# factory-05\nOrder: 5\n")

    def runner(cmd):
        if "boards" in cmd and "list" in cmd:
            return _proc("software-factory\n")
        if "cron" in cmd and "list" in cmd:
            return _proc("", 1) if scenario == "cron-error" else _proc("")
        if "list" in cmd:
            return _proc("[]")
        if "pgrep" in cmd:
            return _proc("", 1)
        return _proc("ok")

    def agent_check_runner(cmd):
        if scenario == "running" and "pgrep" in cmd:
            return _proc("99999\n")
        if scenario == "running":
            return _proc("", 1)  # ps unavailable: pid 99999 stays a live agent
        return _proc("", 1)

    with patch.dict(os.environ, {"HERMES_HOME": str(home)}), \
            patch.object(shadow_hook, "REPO_ROOT", str(root)):
        res = tick(
            tasks_dir=str(tasks_dir),
            jobs_dir=str(jobs_dir),
            scripts_dir=str(scripts_dir),
            flags_path=str(flags),
            state_dir=str(state_dir),
            runner=runner,
            agent_check_runner=agent_check_runner,
            merged_cards_override={"factory-22"},
        )
    return res, _read_rows(root), sorted(os.listdir(scripts_dir))


@pytest.mark.parametrize("scenario,status", [
    ("started", "started"),
    ("idle", "idle"),
    ("running", "running"),
    ("disabled", "disabled"),
    ("cron-error", "error"),
])
def test_tick_flag_off_vs_on(tmp_path, scenario, status):
    off_res, off_rows, off_scripts = _tick_once(tmp_path / "off", "launchd", scenario)
    on_res, on_rows, on_scripts = _tick_once(tmp_path / "on", "rust-shadow", scenario)

    # Dispatcher decision and side effects are identical with the hook on.
    assert off_res == on_res
    assert off_res["status"] == status
    assert off_scripts == on_scripts

    # Flag off writes nothing; flag on writes exactly one record for the tick.
    assert off_rows == []
    assert not os.path.exists(tmp_path / "off" / "state" / "controller")
    assert len(on_rows) == 1
    row = on_rows[0]
    assert row["status"] == status
    assert row["tick_id"] == 1
    if scenario in ("started", "running"):
        assert row["next_card"] == "factory-05"
    else:
        assert row["next_card"] is None
    if scenario == "running":
        # agent running, no fj- cron: the slot is taken (finding 42b-r2#5)
        assert (row["slots_used"], row["slots_free"]) == (1, 0)
    else:
        assert (row["slots_used"], row["slots_free"]) == (0, 1)


def test_tick_one_record_per_tick(tmp_path):
    """Consecutive ticks append one record each with increasing tick_id."""
    root = tmp_path / "on"
    _tick_once(root, "rust-shadow", "idle")
    _, rows, _ = _tick_once(root, "rust-shadow", "idle")
    assert [r["tick_id"] for r in rows] == [1, 2]


# ---------------------------------------------------------------------------
# Breaker state mirror (factory-45c)
# ---------------------------------------------------------------------------

HEALTH_FIXTURE = Path(__file__).parent / "fixtures" / "engine_health.json"


def _state_dir(root: Path) -> Path:
    state = root / "state"
    state.mkdir(exist_ok=True)
    return state


def test_shadow_row_carries_breaker_states(sample_args, tmp_flags_rust_shadow, tmp_path):
    (_state_dir(tmp_path) / "engine_health.json").write_text(HEALTH_FIXTURE.read_text())
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.write_shadow_record(**sample_args, flags_path=tmp_flags_rust_shadow)
    [row] = _read_rows(tmp_path)
    assert row["breaker_states"] == {
        "agy": "closed", "claude": "open", "hermes": "half_open", "strands": "closed",
    }


@pytest.mark.parametrize("body", [None, "", "not json", "[]"])
def test_breaker_states_unreadable_store_is_empty(tmp_path, body):
    if body is not None:
        (_state_dir(tmp_path) / "engine_health.json").write_text(body)
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        assert shadow_hook.read_breaker_states() == {}


def test_breaker_states_skip_bad_records(tmp_path):
    (_state_dir(tmp_path) / "engine_health.json").write_text(
        json.dumps({"agy": "open", "claude": {"state": 1}, "hermes": {"state": "open"}})
    )
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        assert shadow_hook.read_breaker_states() == {"hermes": "open"}


def test_read_breaker_states_creates_nothing(tmp_path):
    with patch.object(shadow_hook, "REPO_ROOT", str(tmp_path)):
        shadow_hook.read_breaker_states()
    assert not (tmp_path / "state").exists()
