"""Tests: the rust-mode tick honors the budget gate (factory-45b).

Verifies:
- The orchestrator sends Rust's pick and its chosen engine in a second call.
- A ``budget`` result defers the tick with Rust's reason, holds the card, sends
  one report, and never reaches the sizing review or ``start_round``.
- A failed or busy second call defers without holding the card.
- The real binary refuses a paid engine at $0 and allows a local one, and the
  card behind a refused card starts on the next tick (cargo permitting).
"""
import json
import os
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.kanban import orchestrator, rust_slot
from factory.s0.killswitch import LOCAL_ROUTES
from test_rust_next_card_authority import (  # noqa: F401 (controller_bin is a fixture)
    _assert_not_started,
    _run_tick,
    _setup_env,
    controller_bin,
    needs_cargo,
)

REPO = Path(__file__).resolve().parent.parent
BUDGET_REASON = "factory-05 blocked: budget: per_card max_paid_usd=0 (paid engine agy)"
ZERO_CAPS = "caps:\n  per_card: { max_paid_usd: 0 }\n  per_day: { max_paid_usd: 0 }\n"
PAID_CAPS = "caps:\n  per_card: { max_paid_usd: 5 }\n  per_day: { max_paid_usd: 5 }\n"


def _row(status="started", slots_free=1, next_card="factory-05", reason="stub"):
    return {
        "slots_total": 1, "slots_used": 1 - slots_free, "slots_free": slots_free,
        "next_card": next_card, "status": status, "reason": reason,
    }


def _two_call_stub(tmp_path: Path, second: dict) -> str:
    """A stub binary: a free slot for the pick, *second* once --engine is sent."""
    path = tmp_path / "two-call-controller"
    path.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = "--engine" ]; then\n'
        f"    echo '{json.dumps(second)}'\n"
        "    exit 0\n"
        "  fi\n"
        "done\n"
        f"echo '{json.dumps(_row())}'\n"
    )
    path.chmod(0o755)
    return str(path)


def _write_card(tasks_dir: str, order: int, allowlist: str = "") -> None:
    body = f"# factory-{order:02d}\nOrder: {order}\n"
    if allowlist:
        body += f"Engine allowlist: {allowlist}\n"
    Path(tasks_dir, f"factory-{order:02d}.md").write_text(body)


def _stub_tick(tmp_path: Path, second: dict, calls=None, allowlist: str = "agy"):
    """Run one tick against a two-call stub; return (result, tasks_dir, scripts_dir)."""
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir, _ = _setup_env(tmp_path)
    _write_card(tasks_dir, 5, allowlist)
    res = _run_tick(
        tmp_path, tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir,
        _two_call_stub(tmp_path, second), calls=calls,
    )
    return res, tasks_dir, scripts_dir


def _hold(tasks_dir: str, card: str = "factory-05") -> Path:
    return Path(tasks_dir, f"{card}.hold")


# ---------------------------------------------------------------------------
# Orchestrator against a stub binary
# ---------------------------------------------------------------------------


def test_budget_block_defers_with_rust_reason_and_holds_card(tmp_path: Path):
    with patch.object(orchestrator, "_run_card_sizing_review") as review, \
            patch.object(orchestrator, "send_report") as report:
        res, tasks_dir, scripts_dir = _stub_tick(
            tmp_path, _row("budget", reason=BUDGET_REASON),
        )
    _assert_not_started(res, scripts_dir, "budget")
    assert BUDGET_REASON in res["reason"]
    review.assert_not_called()
    assert BUDGET_REASON in _hold(tasks_dir).read_text()
    needs_action = [c for c in report.call_args_list if c.args[1] == "needs-action"]
    assert len(needs_action) == 1
    assert BUDGET_REASON in needs_action[0].args[2]


def test_second_call_sends_the_pick_and_its_engine(tmp_path: Path):
    calls: list = []
    _stub_tick(tmp_path, _row("budget", reason=BUDGET_REASON), calls=calls)
    assert len(calls) == 2
    assert "--engine" not in calls[0]
    argv = calls[1]
    assert "--select-only" not in argv
    assert argv[argv.index("--next-card") + 1] == "factory-05"
    assert argv[argv.index("--engine") + 1] == "agy"


def test_second_call_sends_claude_for_a_claude_only_allowlist(tmp_path: Path):
    calls: list = []
    reason = "stub: second call should still send --engine claude"
    _stub_tick(tmp_path, _row("budget", reason=reason), calls=calls, allowlist="claude")
    argv = calls[1]
    assert argv[argv.index("--engine") + 1] == "claude"


def test_allowed_budget_check_starts_the_round(tmp_path: Path):
    res, tasks_dir, _ = _stub_tick(tmp_path, _row("started"), allowlist="hermes")
    assert res.get("status") == "started"
    assert res.get("engine") == "hermes"
    assert not _hold(tasks_dir).exists()


@pytest.mark.parametrize("second,status", [
    (_row("running", slots_free=0), "running"),
    (_row("disabled"), "error"),
    (_row("error: something"), "error"),
    ({"slots_free": 1}, "error"),
    ({"status": "started"}, "error"),
    ([], "error"),
])
def test_refused_second_call_defers_without_a_hold(tmp_path: Path, second, status):
    res, tasks_dir, scripts_dir = _stub_tick(tmp_path, second)
    _assert_not_started(res, scripts_dir, status)
    assert not _hold(tasks_dir).exists()


def test_hold_write_failure_still_refuses_the_start(tmp_path: Path):
    with patch.object(orchestrator, "send_report") as report, \
            patch("builtins.open", side_effect=_refuse_hold_write(open)):
        res, _, scripts_dir = _stub_tick(tmp_path, _row("budget", reason=BUDGET_REASON))
    _assert_not_started(res, scripts_dir, "budget")
    assert not any(c.args[1] == "needs-action" for c in report.call_args_list)


def _refuse_hold_write(real_open):
    def fake_open(path, *args, **kwargs):
        if str(path).endswith(".hold") and args[:1] == ("x",):
            raise OSError("read-only")
        return real_open(path, *args, **kwargs)
    return fake_open


# ---------------------------------------------------------------------------
# rust_slot helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("slots_free,status,allowed", [
    (1, "started", True),
    (1, "budget", False),
    (0, "budget", False),
])
def test_slot_is_free_refuses_budget(slots_free, status, allowed):
    assert rust_slot.slot_is_free(slots_free, status) is allowed


def test_check_budget_returns_rust_reason(tmp_path: Path, monkeypatch):
    stub = _two_call_stub(tmp_path, _row("budget", reason=BUDGET_REASON))
    monkeypatch.setenv("CELL_CONTROLLER_BIN", stub)
    assert rust_slot.check_budget("factory-05", "agy", set(), False) == (
        1, "budget", BUDGET_REASON,
    )


def test_check_budget_missing_binary_fails_closed(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CELL_CONTROLLER_BIN", str(tmp_path / "missing"))
    free, status, _ = rust_slot.check_budget("factory-05", "agy", set(), False)
    assert free == 0 and status.startswith("error")


def test_check_slot_asks_for_the_pick_only(tmp_path: Path, monkeypatch):
    seen = []
    monkeypatch.setenv("CELL_CONTROLLER_BIN", _two_call_stub(tmp_path, _row()))

    def runner(args):
        seen.append(args)
        return type("P", (), {"stdout": json.dumps(_row()), "returncode": 0})

    rust_slot.check_slot(set(), None, False, runner=runner)
    assert "--select-only" in seen[0] and "--engine" not in seen[0]


def test_local_routes_match_killswitch():
    source = (REPO / "controller" / "src" / "slot_math.rs").read_text()
    block = re.search(r"const LOCAL_ROUTES: &\[&str\] =\s*&\[(.*?)\];", source, re.DOTALL)
    assert set(re.findall(r'"([^"]+)"', block.group(1))) == LOCAL_ROUTES


# ---------------------------------------------------------------------------
# Real binary
# ---------------------------------------------------------------------------


def _real_env(tmp_path: Path, monkeypatch, cards: dict, caps=ZERO_CAPS):
    """Build a scratch repo root and queue; return the _run_tick arguments.

    *cards* maps card order to allowlist, in queue order; *caps* None means no
    cost-caps.yaml.  The caps live only in the scratch root.
    """
    env = _setup_env(tmp_path)
    tasks_dir = env[0]
    for order, allowlist in cards.items():
        _write_card(tasks_dir, order, allowlist)
    state = tmp_path / "inbox" / "state"
    state.mkdir(parents=True)
    queue = [{"card": f"factory-{order:02d}"} for order in cards]
    (state / "queue.json").write_text(json.dumps({"cards": queue}))
    root = tmp_path / "repo-root"
    (root / "config").mkdir(parents=True)
    if caps is not None:
        (root / "config" / "cost-caps.yaml").write_text(caps)
    monkeypatch.setattr(rust_slot, "REPO_ROOT", str(root))
    return env[:5]


@needs_cargo
@pytest.mark.parametrize("caps", [ZERO_CAPS, None, ""])
def test_real_binary_refuses_paid_engine(tmp_path, monkeypatch, controller_bin, caps):
    """$0, missing and empty caps files all refuse a paid engine."""
    args = _real_env(tmp_path, monkeypatch, {5: "agy"}, caps)
    res = _run_tick(tmp_path, *args, controller_bin)
    _assert_not_started(res, args[2], "budget")
    assert "factory-05 blocked: budget" in res["reason"]
    assert _hold(args[0]).exists()


@needs_cargo
def test_real_binary_starts_claude_at_zero_caps(tmp_path, monkeypatch, controller_bin):
    """Subscription Engine: claude is not billed against max_paid_usd (factory-66)."""
    args = _real_env(tmp_path, monkeypatch, {5: "claude"}, ZERO_CAPS)
    res = _run_tick(tmp_path, *args, controller_bin)
    assert res.get("status") == "started"
    assert res.get("engine") == "claude"
    assert not _hold(args[0]).exists()


@needs_cargo
def test_real_binary_starts_local_engine_at_zero_caps(tmp_path, monkeypatch, controller_bin):
    args = _real_env(tmp_path, monkeypatch, {5: "hermes"})
    res = _run_tick(tmp_path, *args, controller_bin)
    assert res.get("status") == "started"
    assert res.get("engine") == "hermes"


@needs_cargo
def test_real_binary_paid_engine_passes_only_above_zero(tmp_path, monkeypatch, controller_bin):
    args = _real_env(tmp_path, monkeypatch, {5: "agy"}, PAID_CAPS)
    res = _run_tick(tmp_path, *args, controller_bin)
    assert res.get("status") == "started"
    assert res.get("engine") == "agy"


@needs_cargo
def test_real_binary_refused_card_does_not_stall_the_queue(tmp_path, monkeypatch, controller_bin):
    args = _real_env(tmp_path, monkeypatch, {5: "agy", 7: "hermes"})
    first = _run_tick(tmp_path, *args, controller_bin)
    _assert_not_started(first, args[2], "budget")
    second = _run_tick(tmp_path, *args, controller_bin)
    assert second.get("status") == "started"
    assert second.get("card") == "factory-07"
