"""Tests: burst stub always refuses and does not affect the slot gate (factory-45d).

Verifies:
- The real binary's burst_status is in the tick JSON and shadow rows, with the
  right refusal for each guard, and refuses on the committed config.
- burst_status never changes a slot, budget or start decision: rust_slot drops
  it, and even an ``approved`` value starts nothing.
- divergence_report does not count it as a decision field.
"""
import json
import subprocess
from pathlib import Path

import pytest

from factory.kanban import divergence_report, rust_slot
from test_rust_next_card_authority import (  # noqa: F401
    _assert_not_started,
    _run_tick,
    _setup_env,
    _write_cards,
    controller_bin,
    needs_cargo,
)

REPO = Path(__file__).resolve().parent.parent
PAID_CAPS = "caps:\n  per_card: { max_paid_usd: 5 }\n  per_day: { max_paid_usd: 5 }\n"
ZERO_CAPS = "caps:\n  per_card: { max_paid_usd: 0 }\n  per_day: { max_paid_usd: 0 }\n"
STUB_REFUSAL = "refuse: stub: burst not implemented (S8/46e)"


def _stub_binary(tmp_path: Path, burst_status: str, next_card="factory-05", status="started") -> str:
    """A stub binary reporting a fixed slot result with ``burst_status``."""
    path = tmp_path / "burst-controller"
    body = json.dumps({
        "slots_total": 1,
        "slots_used": 0,
        "slots_free": 1,
        "next_card": next_card,
        "status": status,
        "reason": f"stub: {status}",
        "burst_status": burst_status,
    })
    path.write_text(f"#!/bin/sh\necho '{body}'\nexit 0\n")
    path.chmod(0o755)
    return str(path)


def _scratch_root(tmp_path: Path, flags: str, caps: str = None) -> Path:
    """A scratch repo root; ``caps=None`` leaves cost-caps.yaml missing."""
    root = tmp_path / "root"
    (root / "config").mkdir(parents=True)
    (root / "state").mkdir()
    (root / "config" / "factory-flags.yaml").write_text(flags)
    if caps is not None:
        (root / "config" / "cost-caps.yaml").write_text(caps)
    return root


def _binary_tick(bin_path: str, root: Path, *extra: str) -> dict:
    """Call the binary directly: ``tick()`` does not pass burst_status on."""
    proc = subprocess.run(
        [bin_path, "--repo-root", str(root), *extra],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# Real binary: burst_status output
# ---------------------------------------------------------------------------


@needs_cargo
@pytest.mark.parametrize("flags,caps,expected", [
    ("controller: rust\n", PAID_CAPS, "refuse: cloud_cell=off (not approved)"),
    ("cloud_cell: off\n", PAID_CAPS, "refuse: cloud_cell=off (not approved)"),
    ("cloud_cell: on\nkill_switch: on\n", PAID_CAPS, "refuse: kill_switch=on (flags)"),
    ("cloud_cell: on\n", "kill_switch: on\n" + PAID_CAPS, "refuse: kill_switch=on (caps)"),
    (
        "cloud_cell: on\n", ZERO_CAPS,
        "refuse: max_paid_usd: per_card max_paid_usd=0, per_day max_paid_usd=0 (must be > 0)",
    ),
    (
        "cloud_cell: approved\n",
        "caps:\n  per_card: { max_paid_usd: -1 }\n  per_day: { max_paid_usd: 5 }\n",
        "refuse: max_paid_usd: per_card max_paid_usd=-1 (must be > 0)",
    ),
    (
        "cloud_cell: on\n", None,
        "refuse: max_paid_usd: per_card cap missing, per_day cap missing (must be > 0)",
    ),
    ("cloud_cell: on\n", PAID_CAPS, STUB_REFUSAL),
    ("cloud_cell: approved\n", PAID_CAPS, STUB_REFUSAL),
    # Same off|approved|on rule as factory.flags.cloud_cell_allows: unknown
    # values refuse, case is ignored.
    ("cloud_cell: bogus\n", PAID_CAPS, "refuse: cloud_cell=bogus (not approved)"),
    ("cloud_cell: APPROVED\n", PAID_CAPS, STUB_REFUSAL),
])
def test_binary_reports_each_refusal(tmp_path: Path, controller_bin, flags, caps, expected):
    root = _scratch_root(tmp_path, flags, caps)
    assert _binary_tick(controller_bin, root, "--dry-run")["burst_status"] == expected


@needs_cargo
def test_committed_config_refuses(tmp_path: Path, controller_bin):
    root = _scratch_root(tmp_path, "")
    result = _binary_tick(
        controller_bin, root, "--dry-run",
        "--flags", str(REPO / "config" / "factory-flags.yaml"),
        "--caps", str(REPO / "config" / "cost-caps.yaml"),
    )
    assert result["burst_status"] == "refuse: cloud_cell=off (not approved)"


@needs_cargo
def test_burst_status_is_in_the_shadow_row(tmp_path: Path, controller_bin):
    root = _scratch_root(tmp_path, "controller: rust-shadow\n", ZERO_CAPS)
    result = _binary_tick(controller_bin, root)
    rows = (root / "state" / "controller" / "shadow.jsonl").read_text().splitlines()
    assert len(rows) == 1
    assert json.loads(rows[0])["burst_status"] == result["burst_status"]
    assert result["burst_status"].startswith("refuse:")


@needs_cargo
@pytest.mark.parametrize("caps,engine,status", [
    (ZERO_CAPS, "agy", "budget"),
    (ZERO_CAPS, "hermes", "started"),
    (PAID_CAPS, "agy", "started"),
])
def test_burst_refusal_leaves_the_budget_gate_alone(tmp_path, controller_bin, caps, engine, status):
    root = _scratch_root(tmp_path, "controller: rust\ncloud_cell: on\n", caps)
    (root / "state" / "queue.json").write_text(json.dumps({"cards": [{"card": "factory-05"}]}))
    # factory-96: only cards with a spec can be picked.
    (root / "state" / "tasks").mkdir(parents=True, exist_ok=True)
    (root / "state" / "tasks" / "factory-05.md").write_text("# factory-05\n")
    result = _binary_tick(controller_bin, root, "--dry-run", "--engine", engine)
    assert result["status"] == status
    assert result["burst_status"].startswith("refuse:")


# ---------------------------------------------------------------------------
# Python: burst_status is ignored
# ---------------------------------------------------------------------------


def _slot_stdout(**extra) -> str:
    return json.dumps({
        "slots_total": 1, "slots_used": 0, "slots_free": 1,
        "next_card": "factory-05", "status": "started", "reason": "ok", **extra,
    })


@pytest.mark.parametrize("burst_status", [STUB_REFUSAL, "approved"])
def test_burst_status_does_not_change_check_slot(tmp_path: Path, monkeypatch, burst_status):
    stub = tmp_path / "bin"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    monkeypatch.setenv("CELL_CONTROLLER_BIN", str(stub))

    def slot(stdout: str):
        proc = type("P", (), {"stdout": stdout, "returncode": 0})
        return rust_slot.check_slot(
            active_crons=set(), next_card=None, agent_running=False,
            runner=lambda args: proc,
        )

    plain = slot(_slot_stdout())
    assert plain[4] == "started"
    assert slot(_slot_stdout(burst_status=burst_status)) == plain


def _burst_tick(tmp_path: Path, bin_path: str):
    tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir, _ = _setup_env(tmp_path)
    _write_cards(tasks_dir, 5)
    result = _run_tick(
        tmp_path, tasks_dir, jobs_dir, scripts_dir, flags_path, state_dir, bin_path,
    )
    return result, scripts_dir


def test_burst_refusal_does_not_block_a_free_slot(tmp_path: Path):
    result, _ = _burst_tick(tmp_path, _stub_binary(tmp_path, STUB_REFUSAL))
    assert result.get("status") == "started"
    assert result.get("card") == "factory-05"


def test_approved_burst_status_starts_nothing(tmp_path: Path):
    """No caller reads it, so even a value the stub never emits does nothing."""
    bin_path = _stub_binary(tmp_path, "approved", next_card=None, status="idle")
    result, scripts_dir = _burst_tick(tmp_path, bin_path)
    _assert_not_started(result, scripts_dir, "idle")


def test_burst_status_is_not_a_decision_field():
    decision = {
        "slots_total": 1, "slots_used": 0, "slots_free": 1,
        "next_card": "factory-05", "status": "started",
    }
    rust_row = dict(decision, writer="rust", burst_status=STUB_REFUSAL)
    report = divergence_report.build_report([(decision, rust_row)])
    assert report["divergences"] == []
