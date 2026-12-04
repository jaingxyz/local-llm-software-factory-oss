"""Tests: Rust next_card is authoritative when controller=rust (factory-45a).

Verifies:
- When controller=rust, the binary selects the card (no --next-card is sent, the
  inbox queue is) and a different eligible card from Rust wins.
- No Rust card, a card outside eligible_cards, or a binary error never starts a
  round (fail closed).
- When controller != rust, the binary is not called and Python's card starts.
- The real binary selects from the inbox queue (cargo permitting).
"""
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.kanban import orchestrator, rust_slot
from factory.kanban.orchestrator import tick

MANIFEST = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "controller", "Cargo.toml"
)


def _make_flags(tmp_path: Path, controller: str = "rust") -> str:
    """Write factory-flags.yaml with the given controller and return path."""
    flags = tmp_path / "config" / "factory-flags.yaml"
    flags.parent.mkdir(parents=True, exist_ok=True)
    flags.write_text(f"controller: {controller}\nkanban_orchestrator: on\n")
    return str(flags)


def _make_stub_binary(
    tmp_path: Path,
    next_card=None,
    slots_free: int = 1,
    status: str = "started",
) -> str:
    """Create a stub factory-cell-controller binary that returns fixed JSON."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    bin_path = bin_dir / "factory-cell-controller"

    result = {
        "slots_total": 1,
        "slots_used": 0,
        "slots_free": slots_free,
        "next_card": next_card,
        "status": status,
        "reason": f"stub: next={next_card} free={slots_free} status={status}",
    }
    bin_path.write_text(
        f"#!/bin/sh\necho '{json.dumps(result)}'\nexit 0\n"
    )
    bin_path.chmod(0o755)
    return str(bin_path)


def _make_stub_binary_error(tmp_path: Path) -> str:
    """Create a stub binary that exits with error."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    bin_path = bin_dir / "factory-cell-controller"
    bin_path.write_text("#!/bin/sh\necho 'error'\nexit 1\n")
    bin_path.chmod(0o755)
    return str(bin_path)


def _setup_env(
    tmp_path: Path,
    controller: str = "rust",
    stub_next_card=None,
    stub_slots_free: int = 1,
    stub_status: str = "started",
    use_error_binary: bool = False,
    no_binary: bool = False,
) -> tuple[str, str, str, str, str, str]:
    """Set up a full tick environment with a stub Rust binary.

    Returns (tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir,
             cell_controller_bin).
    """
    tasks_dir = str(tmp_path / "tasks")
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    state_dir = str(tmp_path / "learn")
    for d in (tasks_dir, jobs_dir, scripts_dir, state_dir):
        os.makedirs(d, exist_ok=True)

    flags_path = _make_flags(tmp_path, controller)

    if no_binary:
        cell_controller_bin = str(tmp_path / "bin" / "factory-cell-controller")
        # Ensure the file does not exist
        os.makedirs(os.path.dirname(cell_controller_bin), exist_ok=True)
    elif use_error_binary:
        cell_controller_bin = _make_stub_binary_error(tmp_path)
    else:
        cell_controller_bin = _make_stub_binary(
            tmp_path,
            next_card=stub_next_card,
            slots_free=stub_slots_free,
            status=stub_status,
        )

    return (
        tasks_dir,
        jobs_dir,
        scripts_dir,
        flags_path,
        state_dir,
        cell_controller_bin,
    )


def _make_runner(
    tmp_path: Path,
    cell_controller_bin: str,
    calls: list | None = None,
    crons: str = "",
) -> callable:
    """Create a tick-compatible runner that handles both the cell controller
    binary and the standard fake commands."""

    def fake_runner(cmd):
        # If the command starts with our stub binary, execute it.
        if cmd and cell_controller_bin in cmd[0]:
            if calls is not None:
                calls.append(cmd)
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            return proc
        # Standard fake responses for other commands.
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "cron" in cmd and "list" in cmd:
            return type("P", (), {"stdout": crons, "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": "[]", "returncode": 0})()
        if "pgrep" in cmd:
            return type("P", (), {"stdout": "", "returncode": 1})()
        return type("P", (), {"stdout": "ok", "returncode": 0})()

    return fake_runner


def _run_tick(
    tmp_path: Path,
    tasks_dir: str,
    jobs_dir: str,
    scripts_dir: str,
    flags_path: str,
    state_dir: str,
    cell_controller_bin: str,
    merged_cards=None,
    calls=None,
    crons="",
):
    """Run tick() with CELL_CONTROLLER_BIN set in os.environ."""
    old_env = os.environ.get("CELL_CONTROLLER_BIN")
    try:
        os.environ["CELL_CONTROLLER_BIN"] = cell_controller_bin
        runner = _make_runner(tmp_path, cell_controller_bin, calls, crons)
        res = tick(
            tasks_dir=tasks_dir,
            jobs_dir=jobs_dir,
            scripts_dir=scripts_dir,
            flags_path=flags_path,
            state_dir=state_dir,
            runner=runner,
            merged_cards_override=merged_cards if merged_cards is not None else set(),
        )
        return res
    finally:
        if old_env is None:
            os.environ.pop("CELL_CONTROLLER_BIN", None)
        else:
            os.environ["CELL_CONTROLLER_BIN"] = old_env


def _write_cards(tasks_dir: str, *orders: int) -> None:
    for n in orders:
        with open(os.path.join(tasks_dir, f"factory-{n:02d}.md"), "w") as f:
            f.write(f"# factory-{n:02d}\nOrder: {n}\n")


def _rust_tick(tmp_path: Path, cards=(5, 7), calls=None, crons="", setup=None, **env):
    """Write the cards, run one tick; return (result, tasks_dir, scripts_dir)."""
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir, bin_path = _setup_env(tmp_path, **env)
    _write_cards(tasks_dir, *cards)
    if setup:
        setup(tasks_dir)
    res = _run_tick(
        tmp_path, tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir, bin_path,
        calls=calls, crons=crons,
    )
    return res, tasks_dir, scripts_dir


def _assert_not_started(res, scripts_dir: str, status: str) -> None:
    assert res.get("status") == status
    assert res.get("action") == "deferred"
    assert list(Path(scripts_dir).glob("fj-*")) == []


# ---------------------------------------------------------------------------
# Rust mode: Rust next_card wins
# ---------------------------------------------------------------------------


def test_rust_mode_uses_rust_next_card(tmp_path: Path, capsys):
    """Python would pick factory-05; the eligible card Rust picks wins."""
    res, _, _ = _rust_tick(tmp_path, stub_next_card="factory-07")
    assert res.get("status") == "started"
    assert res.get("card") == "factory-07"
    assert "divergence" in capsys.readouterr().err


def test_rust_mode_same_card_works(tmp_path: Path):
    res, _, _ = _rust_tick(tmp_path, stub_next_card="factory-05")
    assert res.get("status") == "started"
    assert res.get("card") == "factory-05"


def test_rust_mode_lets_binary_select_from_inbox_queue(tmp_path: Path):
    """--next-card would be echoed back, so it must not be sent; the queue must."""
    calls: list = []
    _rust_tick(tmp_path, calls=calls, stub_next_card="factory-05")
    assert len(calls) == 2  # the pick, then the budget check
    argv = calls[0]
    assert "--next-card" not in argv
    assert "--select-only" in argv
    inbox_state = str(tmp_path / "inbox" / "state")
    assert argv[argv.index("--queue") + 1] == os.path.join(inbox_state, "queue.json")
    assert argv[argv.index("--waiting") + 1] == os.path.join(inbox_state, "waiting.json")


# ---------------------------------------------------------------------------
# Rust mode: fail closed
# ---------------------------------------------------------------------------


def test_rust_mode_idle_no_card_fails_closed(tmp_path: Path):
    """An empty Rust queue is a normal idle tick, not an error."""
    res, _, scripts_dir = _rust_tick(tmp_path, stub_next_card=None, stub_status="idle")
    _assert_not_started(res, scripts_dir, "idle")
    assert "no rust next_card" in res.get("reason", "")


def test_rust_mode_null_card_with_started_status_is_error(tmp_path: Path):
    res, _, scripts_dir = _rust_tick(tmp_path, stub_next_card=None, stub_status="started")
    _assert_not_started(res, scripts_dir, "error")


@pytest.mark.parametrize("bad_card", ["", 7, ["factory-05"]])
def test_rust_mode_malformed_card_fails_closed(tmp_path: Path, bad_card):
    res, _, scripts_dir = _rust_tick(tmp_path, stub_next_card=bad_card)
    _assert_not_started(res, scripts_dir, "error")


def test_rust_mode_unknown_card_fails_closed(tmp_path: Path):
    """A card with no task file has no metadata, so it must never start."""
    res, _, scripts_dir = _rust_tick(tmp_path, stub_next_card="factory-rust-picked")
    _assert_not_started(res, scripts_dir, "error")
    assert "factory-rust-picked not eligible" in res.get("reason", "")


def test_rust_mode_failed_card_fails_closed_and_keeps_marker(tmp_path: Path):
    """start_round clears .failed, so a failed Rust pick must not reach it."""
    def mark_failed(tasks_dir):
        Path(tasks_dir, "factory-07.failed").write_text("boom\n")

    res, tasks_dir, scripts_dir = _rust_tick(
        tmp_path, stub_next_card="factory-07", setup=mark_failed,
    )
    _assert_not_started(res, scripts_dir, "error")
    assert Path(tasks_dir, "factory-07.failed").exists()


def test_rust_mode_in_flight_card_reports_running(tmp_path: Path):
    """queue.json keeps a card until it merges, so Rust re-picks a live round."""
    res, _, scripts_dir = _rust_tick(
        tmp_path, stub_next_card="factory-07", crons="  abc [active]\n    Name: fj-factory-07-r1\n",
    )
    _assert_not_started(res, scripts_dir, "running")


def test_rust_mode_error_binary_fails_closed(tmp_path: Path):
    res, _, scripts_dir = _rust_tick(tmp_path, use_error_binary=True)
    _assert_not_started(res, scripts_dir, "error")
    assert "rust binary failed" in res.get("reason", "")


def test_rust_mode_missing_binary_fails_closed(tmp_path: Path):
    res, _, scripts_dir = _rust_tick(tmp_path, no_binary=True)
    _assert_not_started(res, scripts_dir, "error")
    assert "rust binary unavailable" in res.get("reason", "")


@pytest.mark.parametrize("next_card", ["factory-05", None])
def test_rust_mode_slot_busy_fails_closed(tmp_path: Path, next_card):
    """Busy stays busy whether or not Rust named a card."""
    res, _, scripts_dir = _rust_tick(
        tmp_path, stub_next_card=next_card, stub_slots_free=0, stub_status="running",
    )
    _assert_not_started(res, scripts_dir, "running")


def test_rust_mode_no_card_over_busy_slots_is_idle(tmp_path: Path):
    """The real binary derives idle before busy when it selects nothing."""
    res, _, scripts_dir = _rust_tick(
        tmp_path, stub_next_card=None, stub_slots_free=0, stub_status="idle",
    )
    _assert_not_started(res, scripts_dir, "idle")


# ---------------------------------------------------------------------------
# check_slot: --next-card and next_card normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["", 7, ["a"], {"a": 1}, None])
def test_check_slot_normalises_unusable_next_card(tmp_path: Path, monkeypatch, raw):
    bin_path = _make_stub_binary(tmp_path, next_card=raw)
    monkeypatch.setenv("CELL_CONTROLLER_BIN", bin_path)
    assert rust_slot.check_slot(set(), None, False)[3] is None


# ---------------------------------------------------------------------------
# Non-rust modes: Python's eligible_cards[0] is unchanged
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("controller", ["launchd", "rust-shadow"])
def test_non_rust_mode_ignores_rust_binary(tmp_path: Path, controller):
    """The binary is not called and Python's card starts."""
    calls: list = []
    with patch("factory.kanban.rust_slot.check_slot") as mock_check:
        res, _, _ = _rust_tick(
            tmp_path, calls=calls, controller=controller,
            stub_next_card="factory-07",
        )
        mock_check.assert_not_called()
    assert calls == []
    assert res.get("status") == "started"
    assert res.get("card") == "factory-05"


# ---------------------------------------------------------------------------
# Real binary: selection from the inbox queue
# ---------------------------------------------------------------------------


needs_cargo = pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not available")


@pytest.fixture(scope="module")
def controller_bin():
    from factory.kanban.controller_parity import target_dir
    target = target_dir(os.path.dirname(os.path.dirname(MANIFEST)))
    proc = subprocess.run(
        ["cargo", "build", "--release", "--quiet", "--manifest-path", MANIFEST],
        env=dict(os.environ, CARGO_TARGET_DIR=target),
        capture_output=True, text=True, timeout=600,
    )
    assert proc.returncode == 0, proc.stderr
    return os.path.join(target, "release", "factory-cell-controller")


def _real_tick(tmp_path: Path, binary: str, queue):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir, _ = _setup_env(tmp_path)
    _write_cards(tasks_dir, 5, 7)
    if queue is not None:
        state = tmp_path / "inbox" / "state"
        state.mkdir(parents=True)
        (state / "queue.json").write_text(json.dumps({"cards": [{"card": c} for c in queue]}))
    res = _run_tick(tmp_path, tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir, binary)
    return res, scripts_dir


@needs_cargo
def test_real_binary_pick_beats_python_order(tmp_path: Path, controller_bin, monkeypatch):
    """Python's order is reversed so the two disagree; the queue head still wins."""
    monkeypatch.setattr(
        orchestrator.inbox_hook, "order_eligible",
        lambda eligible, *a, **k: sorted(eligible),
    )
    res, _ = _real_tick(tmp_path, controller_bin, ["factory-07", "factory-05"])
    assert res.get("status") == "started"
    assert res.get("card") == "factory-07"


@needs_cargo
def test_real_binary_no_queue_picks_task_only_cards_like_python(tmp_path: Path, controller_bin):
    """factory-96: with no queue, Rust picks from tasks/*.md by Order, as Python does."""
    res, _ = _real_tick(tmp_path, controller_bin, None)
    assert res.get("status") == "started"
    assert res.get("card") == "factory-05"
