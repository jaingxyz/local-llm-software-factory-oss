"""Contract tests for CellRuntime interface + local launchd adapter (factory-46a-s8).

Tests verify:

1. **Schema contract** — RuntimeResult and SlotAccount data classes
   have the expected fields and types.

2. **Refuse-when-killed** — LocalLaunchdRuntime and InMemoryRuntime
   both refuse all operations when the kill switch is active, returning
   a RuntimeResult with success=False and status="refused".  The unified
   contract refuses all operations (start, stop, scale_to, scale_to_zero)
   when killed.

3. **Slot accounting hook** — When a slot_hook is provided, it is
   called with a valid SlotAccount on every successful operation.

4. **RefuseWhenKilled wrapper** — The wrapper correctly intercepts
   all operations and refuses when the kill switch is active.

5. **Validation helpers** — validate_runtime_result and
   validate_slot_account return empty lists for valid objects and
   non-empty lists for invalid ones.

6. **LocalLaunchdRuntime behavioural tests** — start/stop with a stub
   script, refusal when killed (file, flags, caps, corrupt YAML).

No real cluster and no live launchd. ``tests/contract/conftest.py`` fails
a test that reaches real ``launchctl``, ``ops/setup/launchagents.sh``, or
``~/Library/LaunchAgents``. Stub binaries stand in for ``launchctl`` and
``hermes``.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import List

import pytest

from factory.cell.runtime import (
    InMemoryRuntime,
    LocalLaunchdRuntime,
    RefuseWhenKilled,
    RuntimeResult,
    SlotAccount,
    validate_runtime_result,
    validate_slot_account,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def valid_result() -> RuntimeResult:
    return RuntimeResult(
        success=True,
        status="started",
        reason="test",
        slot_account=SlotAccount(
            slots_total=1, slots_used=0, slots_free=1,
        ),
    )


@pytest.fixture
def valid_account() -> SlotAccount:
    return SlotAccount(
        slots_total=1, slots_used=0, slots_free=1,
    )


@pytest.fixture
def in_memory_runtime(tmp_path: Path) -> InMemoryRuntime:
    return InMemoryRuntime(
        kill_file=str(tmp_path / "KILL"),
    )


@pytest.fixture
def killed_runtime(tmp_path: Path) -> InMemoryRuntime:
    kill_file = str(tmp_path / "KILL")
    Path(kill_file).touch()
    return InMemoryRuntime(kill_file=kill_file)


@pytest.fixture
def wrapper_runtime(tmp_path: Path) -> RefuseWhenKilled:
    """Wrapper fixture: creates the KILL file so refusal is triggered."""
    kill_file = str(tmp_path / "KILL")
    Path(kill_file).touch()  # Kill file exists → refusal path exercised
    delegate = InMemoryRuntime(
        kill_file=kill_file,
    )
    return RefuseWhenKilled(
        delegate=delegate,
        kill_file=kill_file,
    )


# ---------------------------------------------------------------------------
# Schema contract tests
# ---------------------------------------------------------------------------


def test_runtime_result_has_expected_fields(valid_result: RuntimeResult):
    """RuntimeResult must have success, status, reason, slot_account."""
    assert hasattr(valid_result, "success")
    assert hasattr(valid_result, "status")
    assert hasattr(valid_result, "reason")
    assert hasattr(valid_result, "slot_account")
    assert isinstance(valid_result.success, bool)
    assert isinstance(valid_result.status, str)
    assert isinstance(valid_result.reason, str)
    # slot_account is optional
    assert valid_result.slot_account is None or isinstance(
        valid_result.slot_account, SlotAccount
    )


def test_slot_account_has_expected_fields(valid_account: SlotAccount):
    """SlotAccount must have slots_total, slots_used, slots_free."""
    assert hasattr(valid_account, "slots_total")
    assert hasattr(valid_account, "slots_used")
    assert hasattr(valid_account, "slots_free")
    assert isinstance(valid_account.slots_total, int)
    assert isinstance(valid_account.slots_used, int)
    assert isinstance(valid_account.slots_free, int)


def test_slot_account_consistency(valid_account: SlotAccount):
    """slots_free must equal slots_total - slots_used."""
    assert valid_account.slots_free == valid_account.slots_total - valid_account.slots_used


def test_runtime_result_schema_validates(valid_result: RuntimeResult):
    """validate_runtime_result returns empty list for valid results."""
    errors = validate_runtime_result(valid_result)
    assert errors == []


def test_slot_account_schema_validates(valid_account: SlotAccount):
    """validate_slot_account returns empty list for valid accounts."""
    errors = validate_slot_account(valid_account)
    assert errors == []


# ---------------------------------------------------------------------------
# Refuse-when-killed tests
# ---------------------------------------------------------------------------


def test_in_memory_runtime_refuses_when_killed(killed_runtime: InMemoryRuntime):
    """InMemoryRuntime.start() refuses when kill file exists."""
    result = killed_runtime.start()
    assert result.success is False
    assert result.status == "refused"
    assert "kill_switch" in result.reason.lower() or "refused" in result.reason.lower()


def test_in_memory_runtime_stop_refuses_when_killed(killed_runtime: InMemoryRuntime):
    """InMemoryRuntime.stop() refuses when kill file exists."""
    result = killed_runtime.stop()
    assert result.success is False
    assert result.status == "refused"


def test_in_memory_runtime_scale_to_zero_refuses_when_killed(killed_runtime: InMemoryRuntime):
    """InMemoryRuntime.scale_to_zero() refuses when kill file exists."""
    result = killed_runtime.scale_to_zero()
    assert result.success is False
    assert result.status == "refused"


def test_wrapper_refuses_when_killed(wrapper_runtime: RefuseWhenKilled, tmp_path: Path):
    """RefuseWhenKilled wrapper refuses all operations when kill file exists.

    The wrapper_runtime fixture creates the KILL file, so all operations
    (start, stop, scale_to, scale_to_zero) should refuse when killed,
    since the unified contract refuses all operations under kill.
    """
    # start() refuses when killed
    result = wrapper_runtime.start()
    assert result.success is False
    assert result.status == "refused"

    # scale_to() refuses when killed
    result = wrapper_runtime.scale_to(1)
    assert result.success is False
    assert result.status == "refused"

    # stop() and scale_to_zero() also refuse (unified contract)
    result = wrapper_runtime.stop()
    assert result.success is False
    assert result.status == "refused"

    result = wrapper_runtime.scale_to_zero()
    assert result.success is False
    assert result.status == "refused"


def test_wrapper_allows_when_not_killed(tmp_path: Path):
    """RefuseWhenKilled wrapper allows operations when kill file does not exist."""
    delegate = InMemoryRuntime(
        kill_file=str(tmp_path / "KILL"),
        # No KILL file created
    )
    wrapper = RefuseWhenKilled(
        delegate=delegate,
        kill_file=str(tmp_path / "KILL"),
    )
    result = wrapper.start()
    assert result.success is True
    assert result.status == "started"

    result = wrapper.stop()
    assert result.success is True
    assert result.status == "stopped"

    result = wrapper.scale_to_zero()
    assert result.success is True
    assert result.status == "stopped"

    result = wrapper.scale_to(1)
    assert result.success is True


# ---------------------------------------------------------------------------
# Slot accounting hook tests
# ---------------------------------------------------------------------------


def test_slot_hook_called_on_start(in_memory_runtime: InMemoryRuntime):
    """slot_hook is called with a valid SlotAccount on successful start."""
    called_with: List[SlotAccount] = []

    def hook(account: SlotAccount) -> None:
        called_with.append(account)

    runtime = InMemoryRuntime(
        kill_file=str(in_memory_runtime.kill_file),
        slot_hook=hook,
    )
    result = runtime.start()
    assert result.success is True
    assert len(called_with) == 1
    assert isinstance(called_with[0], SlotAccount)
    assert called_with[0].slots_total == 1
    assert called_with[0].slots_free == 1


def test_slot_hook_called_on_stop(in_memory_runtime: InMemoryRuntime):
    """slot_hook is called with a valid SlotAccount on successful stop."""
    called_with: List[SlotAccount] = []

    def hook(account: SlotAccount) -> None:
        called_with.append(account)

    runtime = InMemoryRuntime(
        kill_file=str(in_memory_runtime.kill_file),
        slot_hook=hook,
    )
    runtime.start()  # start first
    result = runtime.stop()
    assert result.success is True
    assert len(called_with) == 2  # one from start, one from stop
    assert called_with[1].status == "stopped"


def test_no_hook_means_no_call(in_memory_runtime: InMemoryRuntime):
    """When no slot_hook is provided, operations succeed without calling anything."""
    result = in_memory_runtime.start()
    assert result.success is True
    # No hook was registered, so called_with stays empty
    account = in_memory_runtime.get_slot_account()
    assert isinstance(account, SlotAccount)


# ---------------------------------------------------------------------------
# Validation helper tests
# ---------------------------------------------------------------------------


def test_validate_runtime_result_invalid_type():
    """validate_runtime_result returns errors for non-RuntimeResult."""
    errors = validate_runtime_result("not a result")
    assert len(errors) > 0
    assert "not a RuntimeResult" in errors[0]


def test_validate_runtime_result_missing_fields():
    """validate_runtime_result returns errors for partial RuntimeResult."""
    # RuntimeResult is a dataclass, so we can't omit required fields,
    # but we can check that invalid types are caught.
    bad_result = RuntimeResult(
        success="yes",  # type: ignore
        status=123,  # type: ignore
        reason=456,  # type: ignore
    )
    errors = validate_runtime_result(bad_result)
    assert len(errors) > 0
    assert "must be bool" in errors[0]


def test_validate_slot_account_invalid_type():
    """validate_slot_account returns errors for non-SlotAccount."""
    errors = validate_slot_account("not an account")
    assert len(errors) > 0
    assert "not a SlotAccount" in errors[0]


def test_validate_slot_account_inconsistent():
    """validate_slot_account returns errors when slots_free != total - used."""
    bad_account = SlotAccount(
        slots_total=10,
        slots_used=3,
        slots_free=5,  # should be 7
    )
    errors = validate_slot_account(bad_account)
    assert len(errors) > 0
    assert "slots_free" in errors[0]


def test_validate_slot_account_valid_types():
    """validate_slot_account returns empty list for valid int types."""
    account = SlotAccount(
        slots_total=10,
        slots_used=3,
        slots_free=7,
    )
    errors = validate_slot_account(account)
    assert errors == []


# ---------------------------------------------------------------------------
# InMemoryRuntime state tests
# ---------------------------------------------------------------------------


def test_in_memory_runtime_state_transitions(in_memory_runtime: InMemoryRuntime):
    """InMemoryRuntime tracks started/stopped state correctly."""
    assert not in_memory_runtime.is_started()
    assert not in_memory_runtime.is_stopped()

    result = in_memory_runtime.start()
    assert result.success is True
    assert in_memory_runtime.is_started()
    assert not in_memory_runtime.is_stopped()

    result = in_memory_runtime.stop()
    assert result.success is True
    assert not in_memory_runtime.is_started()
    assert in_memory_runtime.is_stopped()


def test_in_memory_runtime_set_slots(in_memory_runtime: InMemoryRuntime):
    """InMemoryRuntime.set_slots() updates slot counts."""
    in_memory_runtime.set_slots(4, 2, 2)
    account = in_memory_runtime.get_slot_account()
    assert account.slots_total == 4
    assert account.slots_used == 2
    assert account.slots_free == 2


def test_in_memory_runtime_from_tuple():
    """SlotAccount.from_tuple() creates a valid SlotAccount."""
    account = SlotAccount.from_tuple((10, 3, 7))
    assert account.slots_total == 10
    assert account.slots_used == 3
    assert account.slots_free == 7





def test_in_memory_runtime_stop_updates_slots(in_memory_runtime: InMemoryRuntime):
    """InMemoryRuntime.stop() updates slots_used to 0, maintaining invariant."""
    in_memory_runtime.set_slots(4, 2, 2)
    result = in_memory_runtime.stop()
    assert result.success is True
    account = in_memory_runtime.get_slot_account()
    assert account.slots_used == 0
    assert account.slots_free == 4
    # validate_slot_account should pass
    errors = validate_slot_account(account)
    assert errors == []


# ---------------------------------------------------------------------------
# LocalLaunchdRuntime tests (no subprocess — schema + scale_to)
# ---------------------------------------------------------------------------


def test_local_launchd_runtime_has_protocol_methods():
    """LocalLaunchdRuntime implements all CellRuntime methods."""
    runtime = LocalLaunchdRuntime()
    assert hasattr(runtime, "start")
    assert hasattr(runtime, "stop")
    assert hasattr(runtime, "scale_to_zero")
    assert hasattr(runtime, "scale_to")
    assert hasattr(runtime, "get_slot_account")
    assert hasattr(runtime, "is_running")


def test_local_launchd_runtime_get_slot_account():
    """LocalLaunchdRuntime.get_slot_account() returns a valid SlotAccount."""
    runtime = LocalLaunchdRuntime()
    account = runtime.get_slot_account()
    assert isinstance(account, SlotAccount)
    assert isinstance(account.slots_total, int)
    assert isinstance(account.slots_used, int)
    assert isinstance(account.slots_free, int)


def test_local_launchd_runtime_validate_slot_account():
    """SlotAccount from LocalLaunchdRuntime passes validation."""
    runtime = LocalLaunchdRuntime()
    account = runtime.get_slot_account()
    errors = validate_slot_account(account)
    assert errors == []


def test_local_launchd_runtime_scale_to_refuses_over_1():
    """LocalLaunchdRuntime.scale_to(n) refuses n > 1 and n < 1."""
    runtime = LocalLaunchdRuntime()
    result = runtime.scale_to(2)
    assert result.success is False
    assert result.status == "refused"
    assert "2" in result.reason

    # scale_to(0) and scale_to(-3) also refused
    result = runtime.scale_to(0)
    assert result.success is False
    assert result.status == "refused"

    result = runtime.scale_to(-3)
    assert result.success is False
    assert result.status == "refused"

    # scale_to(1) is a no-op, succeeds
    result = runtime.scale_to(1)
    assert result.success is True
    assert result.status == "idle"


def test_local_launchd_runtime_default_repo_root():
    """LocalLaunchdRuntime defaults repo_root to the repo root (not factory/)."""
    runtime = LocalLaunchdRuntime()
    # repo_root should be the repo root (parent of factory/)
    expected_repo_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    assert runtime.repo_root == expected_repo_root
    # The script path should be at repo_root/ops/setup/launchagents.sh
    assert runtime._script.startswith(runtime.repo_root)
    assert runtime._script.endswith("ops/setup/launchagents.sh")


def test_local_launchd_start_refuses_when_killed(tmp_path: Path):
    """LocalLaunchdRuntime.start() refuses when kill file exists."""
    kill_file = str(tmp_path / "KILL")
    Path(kill_file).touch()
    runtime = LocalLaunchdRuntime(kill_file=kill_file)
    result = runtime.start()
    assert result.success is False
    assert result.status == "refused"
    assert "kill_switch" in result.reason.lower() or "refused" in result.reason.lower()


def test_local_launchd_start_with_hook_called(tmp_path: Path, monkeypatch):
    """LocalLaunchdRuntime.start() calls slot_hook when the stub script succeeds.

    ``LAUNCH_AGENTS_SCRIPT`` is read in ``__init__``. The override has to be
    set before construction; setting it afterwards leaves ``_script`` pointed
    at the real installer, which the launchd guard rejects.
    """
    called_with = []

    def hook(account: SlotAccount) -> None:
        called_with.append(account)

    script_path = tmp_path / "stub_script.sh"
    script_path.write_text("#!/bin/bash\nexit 0\n")
    script_path.chmod(0o755)
    monkeypatch.setenv("LAUNCH_AGENTS_SCRIPT", str(script_path))

    runtime = LocalLaunchdRuntime(
        kill_file=str(tmp_path / "KILL"),
        slot_hook=hook,
    )
    result = runtime.start()
    assert result.success is True
    assert result.status == "started"
    assert len(called_with) == 1
    assert isinstance(called_with[0], SlotAccount)


def test_start_after_init_cannot_reach_real_installer(tmp_path: Path, monkeypatch):
    """A script override applied after construction must not run the installer."""
    runtime = LocalLaunchdRuntime(kill_file=str(tmp_path / "KILL"))
    monkeypatch.setenv(
        "LAUNCH_AGENTS_SCRIPT",
        str(tmp_path / "too-late.sh"),
    )
    with pytest.raises(pytest.fail.Exception, match="launchagents.sh"):
        runtime.start()


def test_local_launchd_start_nonzero_exit(tmp_path: Path, monkeypatch):
    """A non-zero installer exit is an error result and does not call the hook."""
    called_with = []
    script_path = tmp_path / "fail.sh"
    script_path.write_text("#!/bin/bash\necho boom >&2\nexit 7\n")
    script_path.chmod(0o755)
    monkeypatch.setenv("LAUNCH_AGENTS_SCRIPT", str(script_path))
    runtime = LocalLaunchdRuntime(
        kill_file=str(tmp_path / "KILL"),
        slot_hook=lambda account: called_with.append(account),
    )
    result = runtime.start()
    assert result.success is False
    assert result.status == "error"
    assert "boom" in result.reason
    assert called_with == []


def test_local_launchd_scale_to_refuses_zero_and_negative():
    """LocalLaunchdRuntime.scale_to(0) and scale_to(-3) are refused."""
    runtime = LocalLaunchdRuntime()
    result = runtime.scale_to(0)
    assert result.success is False
    assert result.status == "refused"

    result = runtime.scale_to(-3)
    assert result.success is False
    assert result.status == "refused"


def test_local_launchd_scale_to_one_succeeds():
    """LocalLaunchdRuntime.scale_to(1) succeeds (no-op)."""
    runtime = LocalLaunchdRuntime()
    result = runtime.scale_to(1)
    assert result.success is True
    assert result.status == "idle"


def test_local_launchd_refuses_when_killed_via_flags(tmp_path: Path):
    """LocalLaunchdRuntime.start() refuses when flags indicate kill."""
    flags_path = str(tmp_path / "factory-flags.yaml")
    with open(flags_path, "w") as f:
        f.write("kill_switch: on\n")
    runtime = LocalLaunchdRuntime(flags_path=flags_path)
    result = runtime.start()
    assert result.success is False
    assert result.status == "refused"


def test_local_launchd_refuses_when_killed_via_caps(tmp_path: Path):
    """LocalLaunchdRuntime.start() refuses when caps indicate kill."""
    caps_path = str(tmp_path / "cost-caps.yaml")
    with open(caps_path, "w") as f:
        f.write("kill_switch: on\n")
    runtime = LocalLaunchdRuntime(caps_path=caps_path)
    result = runtime.start()
    assert result.success is False
    assert result.status == "refused"


def test_local_launchd_refuses_when_killed_via_file(tmp_path: Path):
    """LocalLaunchdRuntime.start() refuses when kill file exists."""
    kill_file = str(tmp_path / "KILL")
    Path(kill_file).touch()
    runtime = LocalLaunchdRuntime(kill_file=kill_file)
    result = runtime.start()
    assert result.success is False
    assert result.status == "refused"


def test_local_launchd_refuses_when_killed_via_corrupt_yaml(tmp_path: Path):
    """LocalLaunchdRuntime.start() refuses when flags YAML is corrupt."""
    flags_path = str(tmp_path / "factory-flags.yaml")
    with open(flags_path, "w") as f:
        f.write("this is not valid yaml: [[[")
    runtime = LocalLaunchdRuntime(flags_path=flags_path)
    result = runtime.start()
    assert result.success is False
    assert result.status == "refused"


def test_local_launchd_refuses_when_killed_via_corrupt_caps(tmp_path: Path):
    """LocalLaunchdRuntime.start() refuses when caps YAML is corrupt."""
    caps_path = str(tmp_path / "cost-caps.yaml")
    with open(caps_path, "w") as f:
        f.write("corrupt!!!")
    runtime = LocalLaunchdRuntime(caps_path=caps_path)
    result = runtime.start()
    assert result.success is False
    assert result.status == "refused"


def test_local_launchd_script_path_uses_repo_root():
    """LocalLaunchdRuntime._script points to repo_root/ops/setup/launchagents.sh."""
    runtime = LocalLaunchdRuntime()
    expected = os.path.join(
        runtime.repo_root, "ops", "setup", "launchagents.sh"
    )
    assert runtime._script == expected


# ---------------------------------------------------------------------------
# RefuseWhenKilled wrapper tests (schema)
# ---------------------------------------------------------------------------


def test_refuse_when_killed_wrapper_has_protocol_methods():
    """RefuseWhenKilled exposes all CellRuntime methods."""
    delegate = InMemoryRuntime()
    wrapper = RefuseWhenKilled(delegate=delegate)
    assert hasattr(wrapper, "start")
    assert hasattr(wrapper, "stop")
    assert hasattr(wrapper, "scale_to_zero")
    assert hasattr(wrapper, "scale_to")
    assert hasattr(wrapper, "get_slot_account")


def test_refuse_when_killed_get_slot_account():
    """RefuseWhenKilled.get_slot_account() delegates correctly."""
    delegate = InMemoryRuntime()
    wrapper = RefuseWhenKilled(delegate=delegate)
    account = wrapper.get_slot_account()
    assert isinstance(account, SlotAccount)


# ---------------------------------------------------------------------------
# Integration: full lifecycle with kill switch
# ---------------------------------------------------------------------------


def test_full_lifecycle_with_kill_switch(tmp_path: Path):
    """Full lifecycle: start, stop, scale_to_zero with kill switch."""
    kill_file = str(tmp_path / "KILL")
    runtime = InMemoryRuntime(kill_file=kill_file)

    # Before kill: operations succeed
    result = runtime.start()
    assert result.success is True

    # Create kill file
    Path(kill_file).touch()

    # After kill: all operations refuse (unified contract)
    result = runtime.start()
    assert result.success is False
    assert result.status == "refused"

    result = runtime.stop()
    assert result.success is False
    assert result.status == "refused"

    result = runtime.scale_to_zero()
    assert result.success is False
    assert result.status == "refused"

    # Slot account is still accessible
    account = runtime.get_slot_account()
    assert isinstance(account, SlotAccount)


def test_full_lifecycle_without_kill_switch(tmp_path: Path):
    """Full lifecycle: start, stop, scale_to_zero without kill switch."""
    runtime = InMemoryRuntime(
        kill_file=str(tmp_path / "KILL"),
        # No KILL file
    )

    result = runtime.start()
    assert result.success is True
    assert result.status == "started"

    result = runtime.stop()
    assert result.success is True
    assert result.status == "stopped"

    result = runtime.scale_to_zero()
    assert result.success is True
    assert result.status == "stopped"

    account = runtime.get_slot_account()
    assert isinstance(account, SlotAccount)
    assert account.slots_free == 1


def test_wrapper_stop_allowed_when_killed(tmp_path: Path):
    """RefuseWhenKilled refuses all operations when killed (unified contract)."""
    kill_file = str(tmp_path / "KILL")
    Path(kill_file).touch()
    delegate = InMemoryRuntime(kill_file=kill_file)
    wrapper = RefuseWhenKilled(delegate=delegate, kill_file=kill_file)

    # All operations refuse when killed (unified contract)
    result = wrapper.start()
    assert result.success is False
    assert result.status == "refused"

    result = wrapper.scale_to(1)
    assert result.success is False
    assert result.status == "refused"

    result = wrapper.stop()
    assert result.success is False
    assert result.status == "refused"

    result = wrapper.scale_to_zero()
    assert result.success is False
    assert result.status == "refused"


def test_wrapper_scale_to_refuses_when_killed(tmp_path: Path):
    """RefuseWhenKilled.scale_to() refuses when killed."""
    kill_file = str(tmp_path / "KILL")
    Path(kill_file).touch()
    delegate = InMemoryRuntime(kill_file=kill_file)
    wrapper = RefuseWhenKilled(delegate=delegate, kill_file=kill_file)

    result = wrapper.scale_to(2)
    assert result.success is False
    assert result.status == "refused"


# ---------------------------------------------------------------------------
# Launchd guard, real slot inputs, worker drain, kill-switch contract
# ---------------------------------------------------------------------------

_CELL_ACTIONS = ("start", "stop", "scale_to", "scale_to_zero")

_INFRA_LABELS = (
    "com.example.factory-boot-recover",
    "com.example.rapidmlx-chotu",
    "com.example.factory-page",
    "com.example.rapidmlx",
    "com.example.hermes-dashboard",
    "com.example-messages-mcp.daemon",
    "ai.hermes.gateway",
)

_LAUNCHCTL_STUB = """#!/usr/bin/env python3
import os
import sys
from pathlib import Path

log = Path(os.environ["CELL_CALL_LOG"])
loaded_path = Path(os.environ["CELL_LOADED_FILE"])
with log.open("a", encoding="utf-8") as handle:
    handle.write("launchctl " + " ".join(sys.argv[1:]) + "\\n")
if len(sys.argv) < 3 or sys.argv[1] not in ("print", "bootout"):
    sys.stderr.write("unexpected launchctl args\\n")
    raise SystemExit(2)
label = sys.argv[2].rsplit("/", 1)[-1]
loaded = {item for item in loaded_path.read_text(encoding="utf-8").split() if item}
if sys.argv[1] == "print":
    raise SystemExit(0 if label in loaded else 1)
if label not in loaded:
    sys.stderr.write("Could not find service\\n")
    raise SystemExit(3)
loaded.discard(label)
loaded_path.write_text(" ".join(sorted(loaded)), encoding="utf-8")
raise SystemExit(0)
"""

_HERMES_STUB = """#!/usr/bin/env python3
import os
import sys
from pathlib import Path

log = Path(os.environ["CELL_CALL_LOG"])
state = Path(os.environ["CELL_CRON_STATE"])
with log.open("a", encoding="utf-8") as handle:
    handle.write("hermes " + " ".join(sys.argv[1:]) + "\\n")
names = [
    line.strip()
    for line in state.read_text(encoding="utf-8").splitlines()
    if line.strip()
]
cmd = sys.argv[1:]
if cmd[:2] == ["cron", "list"]:
    for name in names:
        print(f"id-{name} [scheduled]")
        print(f"Name: {name}")
    raise SystemExit(0)
if cmd[:2] == ["cron", "delete"] and len(cmd) >= 3:
    target = cmd[2]
    if target not in names:
        sys.stderr.write(f"job {target} not found\\n")
        raise SystemExit(1)
    state.write_text(
        "".join(name + "\\n" for name in names if name != target),
        encoding="utf-8",
    )
    raise SystemExit(0)
sys.stderr.write("unexpected hermes args\\n")
raise SystemExit(2)
"""


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(0o755)


def _install_cell_stubs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    loaded_labels=(),
    cron_names=(),
) -> Path:
    """Point LAUNCHCTL and HERMES at stubs. Returns the shared call log."""
    log = tmp_path / "cell-calls.log"
    log.write_text("")
    loaded = tmp_path / "loaded.txt"
    loaded.write_text(" ".join(loaded_labels))
    crons = tmp_path / "crons.txt"
    crons.write_text("".join(name + "\n" for name in cron_names))
    launchctl = tmp_path / "launchctl"
    hermes = tmp_path / "hermes"
    _write_executable(launchctl, _LAUNCHCTL_STUB)
    _write_executable(hermes, _HERMES_STUB)
    monkeypatch.setenv("CELL_CALL_LOG", str(log))
    monkeypatch.setenv("CELL_LOADED_FILE", str(loaded))
    monkeypatch.setenv("CELL_CRON_STATE", str(crons))
    monkeypatch.setenv("LAUNCHCTL", str(launchctl))
    monkeypatch.setenv("HERMES", str(hermes))
    return log


def _stub_start_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "stub_script.sh"
    script.write_text("#!/bin/bash\necho start >> \"$CELL_CALL_LOG\"\nexit 0\n")
    script.chmod(0o755)
    monkeypatch.setenv("LAUNCH_AGENTS_SCRIPT", str(script))


def _patch_agent(monkeypatch: pytest.MonkeyPatch, running: bool) -> None:
    monkeypatch.setattr(
        "factory.kanban.orchestrator.is_local_agent_running",
        lambda *args, **kwargs: running,
    )


def _patch_slot_probes(monkeypatch, crons, agent_running, calls):
    def read_crons(runner=None):
        calls["crons"] += 1
        return crons

    def read_agent(*args, **kwargs):
        calls["agent"] += 1
        return agent_running

    monkeypatch.setattr(
        "factory.kanban.orchestrator.get_active_cron_names",
        read_crons,
    )
    monkeypatch.setattr(
        "factory.kanban.orchestrator.is_local_agent_running",
        read_agent,
    )


def _invoke(runtime, action: str) -> RuntimeResult:
    if action == "scale_to":
        return runtime.scale_to(1)
    return getattr(runtime, action)()


def test_guard_blocks_real_launchctl_before_exec():
    """The cell-runtime guard rejects a real launchctl argv before exec."""
    with pytest.raises(pytest.fail.Exception, match="launchctl"):
        subprocess.run(
            ["launchctl", "print", "gui/0/com.example"],
            check=False,
        )


def test_guard_blocks_real_launchagents_script():
    """The guard rejects the repo installer even with --dry-run."""
    script = (
        Path(__file__).resolve().parents[2] / "ops" / "setup" / "launchagents.sh"
    )
    with pytest.raises(pytest.fail.Exception, match="launchagents.sh"):
        subprocess.run(["bash", str(script), "--dry-run"], check=False)


def test_guard_blocks_write_to_real_launchagents():
    """A write under the login LaunchAgents directory fails before it lands."""
    target = (
        Path.home()
        / "Library"
        / "LaunchAgents"
        / "com.factory-cell-runtime-guard-test.plist"
    )
    try:
        with pytest.raises(pytest.fail.Exception, match="LaunchAgents"):
            target.write_text("nope\n")
        assert not target.exists()
    finally:
        if target.exists():
            target.unlink()


def test_guard_allows_stub_launchctl(tmp_path: Path):
    """A temporary launchctl stub is not the real binary."""
    stub = tmp_path / "launchctl"
    _write_executable(stub, "#!/bin/bash\nexit 0\n")
    proc = subprocess.run([str(stub), "print", "gui/1/com.example"], check=False)
    assert proc.returncode == 0


def test_slot_account_counts_live_worker_crons(monkeypatch):
    """A live fj- cron occupies the slot. Non-worker crons do not."""
    calls = {"crons": 0, "agent": 0}
    _patch_slot_probes(
        monkeypatch,
        {"fj-card-r1", "factory-kanban-orchestrator"},
        False,
        calls,
    )
    account = LocalLaunchdRuntime().get_slot_account()
    assert calls["crons"] >= 1
    assert calls["agent"] >= 1
    assert account.slots_total == 1
    assert account.slots_used == 1
    assert account.slots_free == 0
    assert account.status != "idle"


def test_slot_account_not_free_when_local_agent_running(monkeypatch):
    """A running local worker occupies the slot even with no fj- cron."""
    calls = {"crons": 0, "agent": 0}
    _patch_slot_probes(monkeypatch, set(), True, calls)
    account = LocalLaunchdRuntime().get_slot_account()
    assert calls["agent"] >= 1
    assert account.slots_used >= 1
    assert account.slots_free == 0
    assert account.status != "idle"


def test_slot_account_not_free_when_cron_probe_fails(monkeypatch):
    """An unreadable cron list must not be reported as a free slot."""
    calls = {"crons": 0, "agent": 0}
    _patch_slot_probes(monkeypatch, None, False, calls)
    account = LocalLaunchdRuntime().get_slot_account()
    assert calls["crons"] >= 1
    assert account.slots_free == 0
    assert account.slots_used >= 1
    assert account.status != "idle"


def test_slot_account_free_only_when_probes_say_idle(monkeypatch):
    """Idle is the probe result, not a hardcoded 1/0/1."""
    calls = {"crons": 0, "agent": 0}
    _patch_slot_probes(
        monkeypatch,
        {"factory-kanban-orchestrator"},
        False,
        calls,
    )
    account = LocalLaunchdRuntime().get_slot_account()
    assert calls["crons"] >= 1
    assert calls["agent"] >= 1
    assert account.slots_total == 1
    assert account.slots_used == 0
    assert account.slots_free == 1
    assert account.status == "idle"
    errors = validate_slot_account(account)
    assert errors == []


def test_stop_drains_worker_cron_and_loaded_worker_label(tmp_path: Path, monkeypatch):
    """stop() deletes fj- crons and boots out the loaded cell worker label."""
    log = _install_cell_stubs(
        tmp_path,
        monkeypatch,
        loaded_labels=("com.example.factory-cell-controller",),
        cron_names=("fj-card-r1", "factory-kanban-orchestrator"),
    )
    _patch_agent(monkeypatch, False)
    called_with = []
    runtime = LocalLaunchdRuntime(
        kill_file=str(tmp_path / "KILL"),
        slot_hook=lambda account: called_with.append(account),
    )
    result = runtime.stop()
    text = log.read_text()
    assert "hermes cron delete fj-card-r1" in text
    assert "hermes cron delete factory-kanban-orchestrator" not in text
    assert "launchctl bootout" in text
    assert "factory-cell-controller" in text
    for label in _INFRA_LABELS:
        assert label not in text
    assert result.success is True
    assert result.status == "stopped"
    assert result.slot_account is not None
    assert result.slot_account.slots_free == 1
    assert len(called_with) == 1
    assert called_with[0].slots_free == 1


def test_stop_not_loaded_worker_label_is_noop(tmp_path: Path, monkeypatch):
    """A worker label that is not loaded is a clean success, not an error."""
    log = _install_cell_stubs(
        tmp_path,
        monkeypatch,
        loaded_labels=(),
        cron_names=(),
    )
    _patch_agent(monkeypatch, False)
    runtime = LocalLaunchdRuntime(kill_file=str(tmp_path / "KILL"))
    result = runtime.stop()
    text = log.read_text()
    assert "bootout" not in text
    for label in _INFRA_LABELS:
        assert label not in text
    assert result.success is True
    assert result.status == "stopped"


def test_scale_to_zero_drains_workers(tmp_path: Path, monkeypatch):
    """scale_to_zero() drains the same workers as stop()."""
    log = _install_cell_stubs(
        tmp_path,
        monkeypatch,
        loaded_labels=("com.example.factory-cell-controller",),
        cron_names=("fj-other-r2",),
    )
    _patch_agent(monkeypatch, False)
    runtime = LocalLaunchdRuntime(kill_file=str(tmp_path / "KILL"))
    result = runtime.scale_to_zero()
    text = log.read_text()
    assert "hermes cron delete fj-other-r2" in text
    assert "launchctl bootout" in text
    assert "factory-cell-controller" in text
    for label in _INFRA_LABELS:
        assert label not in text
    assert result.success is True
    assert result.status == "stopped"
    assert result.slot_account is not None
    assert result.slot_account.slots_used == 0


def test_stop_does_not_report_stopped_while_worker_process_runs(
    tmp_path: Path, monkeypatch
):
    """A drained cron list still is not 'stopped' while a local worker runs."""
    _install_cell_stubs(tmp_path, monkeypatch, loaded_labels=(), cron_names=())
    _patch_agent(monkeypatch, True)
    runtime = LocalLaunchdRuntime(kill_file=str(tmp_path / "KILL"))
    result = runtime.stop()
    assert result.success is False
    assert result.status != "stopped"
    assert result.slot_account is not None
    assert result.slot_account.slots_free == 0
    assert result.slot_account.slots_used >= 1


def test_stop_missing_launchctl_is_result_not_exception(tmp_path: Path, monkeypatch):
    """A missing launchctl binary is an error result, not a raised exception."""
    _install_cell_stubs(tmp_path, monkeypatch, loaded_labels=(), cron_names=())
    monkeypatch.setenv("LAUNCHCTL", str(tmp_path / "missing-launchctl"))
    _patch_agent(monkeypatch, False)
    runtime = LocalLaunchdRuntime(kill_file=str(tmp_path / "KILL"))
    result = runtime.stop()
    assert result.success is False
    assert result.status == "error"
    assert "launchctl" in result.reason.lower()


def test_is_running_follows_worker_label_only(tmp_path: Path, monkeypatch):
    """is_running() probes the cell worker label, not infrastructure agents."""
    log = _install_cell_stubs(
        tmp_path,
        monkeypatch,
        loaded_labels=("com.example.factory-cell-controller",),
    )
    runtime = LocalLaunchdRuntime()
    assert runtime.is_running() is True
    text = log.read_text()
    assert "factory-cell-controller" in text
    assert "print" in text
    for label in ("factory-boot-recover", "rapidmlx-chotu", "factory-page"):
        assert label not in text


def test_cron_delete_already_gone_is_noop(tmp_path: Path, monkeypatch):
    """Deleting a worker cron that disappeared is not a stop failure."""
    log = _install_cell_stubs(
        tmp_path,
        monkeypatch,
        loaded_labels=(),
        cron_names=("fj-gone-r1",),
    )
    hermes = tmp_path / "hermes"
    hermes.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "log = Path(os.environ['CELL_CALL_LOG'])\n"
        "flag = Path(os.environ['CELL_CRON_STATE'])\n"
        "log.open('a').write('hermes ' + ' '.join(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1:3] == ['cron', 'list']:\n"
        "    if flag.read_text().strip() == 'gone':\n"
        "        raise SystemExit(0)\n"
        "    print('id-fj-gone-r1 [scheduled]')\n"
        "    print('Name: fj-gone-r1')\n"
        "    raise SystemExit(0)\n"
        "if sys.argv[1:3] == ['cron', 'delete']:\n"
        "    flag.write_text('gone\\n')\n"
        "    sys.stderr.write('job not found\\n')\n"
        "    raise SystemExit(1)\n"
        "raise SystemExit(2)\n"
    )
    hermes.chmod(0o755)
    _patch_agent(monkeypatch, False)
    runtime = LocalLaunchdRuntime(kill_file=str(tmp_path / "KILL"))
    result = runtime.stop()
    assert "hermes cron delete fj-gone-r1" in log.read_text()
    assert result.success is True
    assert result.status == "stopped"


def test_in_memory_scale_to_refuses_when_killed(tmp_path: Path):
    """InMemoryRuntime.scale_to() refuses when killed and does not move slots."""
    kill_file = tmp_path / "KILL"
    kill_file.touch()
    runtime = InMemoryRuntime(kill_file=str(kill_file), initial_slots=(1, 0, 1))
    result = runtime.scale_to(1)
    assert result.success is False
    assert result.status == "refused"
    assert "kill_switch" in result.reason.lower()
    account = runtime.get_slot_account()
    assert account.slots_used == 0
    assert account.slots_free == 1


@pytest.mark.parametrize("action", _CELL_ACTIONS)
def test_in_memory_kill_switch_refuses_every_action(tmp_path: Path, action: str):
    """Every in-memory action refuses while the kill file exists."""
    kill_file = tmp_path / "KILL"
    kill_file.touch()
    runtime = InMemoryRuntime(kill_file=str(kill_file))
    result = _invoke(runtime, action)
    assert result.success is False
    assert result.status == "refused"
    assert "kill_switch" in result.reason.lower()
    assert runtime.is_started() is False


@pytest.mark.parametrize("action", _CELL_ACTIONS)
@pytest.mark.parametrize("trigger", ("file", "flags", "caps"))
def test_launchd_kill_switch_refuses_every_action(
    tmp_path: Path, monkeypatch, action: str, trigger: str
):
    """LocalLaunchdRuntime refuses every action on every kill trigger.

    No stub command may run: there is no emergency-drain bypass.
    """
    log = _install_cell_stubs(tmp_path, monkeypatch)
    _stub_start_script(tmp_path, monkeypatch)
    flags = tmp_path / "flags.yaml"
    caps = tmp_path / "caps.yaml"
    flags.write_text("kill_switch: off\n")
    caps.write_text("kill_switch: off\n")
    kill = tmp_path / "KILL"
    if trigger == "file":
        kill.touch()
    elif trigger == "flags":
        flags.write_text("kill_switch: on\n")
    else:
        caps.write_text("kill_switch: on\n")
    runtime = LocalLaunchdRuntime(
        kill_file=str(kill),
        flags_path=str(flags),
        caps_path=str(caps),
    )
    result = _invoke(runtime, action)
    assert result.success is False
    assert result.status == "refused"
    assert "kill_switch" in result.reason.lower()
    assert log.read_text() == ""


def test_launchd_scale_to_bounds_refused_as_kill_when_killed(tmp_path: Path):
    """While killed, scale_to refuses before the local n=1 limit."""
    kill = tmp_path / "KILL"
    kill.touch()
    runtime = LocalLaunchdRuntime(kill_file=str(kill))
    for n in (0, 1, 2, -3):
        result = runtime.scale_to(n)
        assert result.success is False
        assert result.status == "refused"
        assert "kill_switch" in result.reason.lower()


@pytest.mark.parametrize("action", _CELL_ACTIONS)
def test_wrapper_kill_switch_refuses_every_action(tmp_path: Path, action: str):
    """RefuseWhenKilled refuses every action, including stop and scale_to_zero."""
    kill_file = tmp_path / "KILL"
    kill_file.touch()
    delegate = InMemoryRuntime(kill_file=str(kill_file))
    wrapper = RefuseWhenKilled(delegate=delegate, kill_file=str(kill_file))
    result = _invoke(wrapper, action)
    assert result.success is False
    assert result.status == "refused"
    assert "kill_switch" in result.reason.lower()
    assert delegate.is_started() is False
    assert delegate.is_stopped() is False
