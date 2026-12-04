"""Cell runtime protocol and local launchd adapter (factory-46a-s8).

This module defines:

1. **CellRuntime** — abstract interface for cell lifecycle management:
   - ``start()`` — bring up the cell (launch agents, cron jobs, etc.)
   - ``stop()`` — tear down the cell (bootout agents, remove cron)
   - ``scale_to_zero()`` — drain all workers, return to idle
   - ``scale_to(n)`` — scale workers up to *n* (local adapter refuses n > 1)

2. **SlotAccountingHook** — callable that receives per-tick slot data
   (``slots_total``, ``slots_used``, ``slots_free``) for audit/logging.

3. **LocalLaunchdRuntime** — thin adapter that wraps the existing
   ``ops/setup/launchagents.sh`` behaviour (read-only / thin wrappers;
   no rewrite of Hermes).  It calls the shell script via ``subprocess``
   and exposes the same ``CellRuntime`` interface.

4. **RefuseWhenKilled** — a guard that checks the kill switch before
   every operation.  When the kill switch is active, **all** operations
   (start, stop, scale_to, scale_to_zero) return a refusal status
   without side effects.  There is no emergency-drain bypass.

No real cluster, no k8s, no images — pure Python + shell contract.
"""
from __future__ import annotations

import os
import subprocess
from typing import List, Optional, Protocol, Tuple

from factory.s0.killswitch import is_killed as _is_killed


# Launchd identity of the cell itself.  Infrastructure agents installed by
# ops/setup/launchagents.sh (boot recovery, the chotu model server, the page
# server, Rapid-MLX, the Hermes dashboard) are not cell workers and are
# never booted out from here.  Round workers are ``fj-`` Hermes crons plus
# a running local agent; those are drained separately.
CELL_WORKER_LABELS: Tuple[str, ...] = (
    "com.example.factory-cell-controller",
)

_CRON_GONE_MARKERS = (
    "not found",
    "no such",
    "unknown",
    "does not exist",
    "doesn't exist",
)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

class SlotAccount:
    """Immutable snapshot of slot accounting for one tick."""

    __slots__ = (
        "slots_total",
        "slots_used",
        "slots_free",
        "next_card",
        "status",
        "reason",
    )

    def __init__(
        self,
        slots_total: int,
        slots_used: int,
        slots_free: int,
        next_card: Optional[str] = None,
        status: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> None:
        self.slots_total = slots_total
        self.slots_used = slots_used
        self.slots_free = slots_free
        self.next_card = next_card
        self.status = status
        self.reason = reason

    @classmethod
    def from_tuple(cls, t: Tuple[int, int, int]) -> "SlotAccount":
        return cls(
            slots_total=t[0], slots_used=t[1], slots_free=t[2]
        )

    def __repr__(self) -> str:
        return (
            f"SlotAccount(slots_total={self.slots_total}, "
            f"slots_used={self.slots_used}, slots_free={self.slots_free})"
        )


class RuntimeResult:
    """Result of a runtime operation."""

    __slots__ = ("success", "status", "reason", "slot_account")

    def __init__(
        self,
        success: bool,
        status: str,
        reason: str = "",
        slot_account: Optional[SlotAccount] = None,
    ) -> None:
        self.success = success
        self.status = status
        self.reason = reason
        self.slot_account = slot_account

    def __repr__(self) -> str:
        return (
            f"RuntimeResult(success={self.success}, status={self.status!r}, "
            f"reason={self.reason!r})"
        )


# ---------------------------------------------------------------------------
# Protocol definitions
# ---------------------------------------------------------------------------

class SlotAccountingHook(Protocol):
    """Callable protocol for receiving per-tick slot accounting data."""

    def __call__(self, account: SlotAccount) -> None:
        """Receive a slot accounting snapshot.

        Args:
            account: The slot accounting data for this tick.
        """
        ...


class CellRuntime(Protocol):
    """Abstract interface for cell lifecycle management."""

    def start(self) -> RuntimeResult:
        """Start the cell (bring up launch agents, cron jobs, etc.).

        Returns:
            RuntimeResult with success=True on success, or
            success=False with a refusal reason.
        """
        ...

    def stop(self) -> RuntimeResult:
        """Stop the cell (tear down launch agents, remove cron).

        Returns:
            RuntimeResult with success=True on success.
        """
        ...

    def scale_to_zero(self) -> RuntimeResult:
        """Drain all workers and return to idle state.

        Returns:
            RuntimeResult with success=True on success.
        """
        ...

    def scale_to(self, n: int) -> RuntimeResult:
        """Scale workers up to *n*.

        Returns:
            RuntimeResult with success=True on success, or
            success=False if scaling is not supported for *n*.
        """
        ...

    def get_slot_account(self) -> SlotAccount:
        """Return the current slot accounting snapshot.

        Returns:
            SlotAccount with current slot counts.
        """
        ...


# ---------------------------------------------------------------------------
# Kill-switch integration
# ---------------------------------------------------------------------------

def _check_kill_switch(
    kill_file: Optional[str] = None,
    flags_path: Optional[str] = None,
    caps_path: Optional[str] = None,
) -> Tuple[bool, str]:
    """Check the kill-switch via ``factory.s0.killswitch.is_killed``.

    Checks three triggers (all fail-closed):
    1. ``FACTORY_KILL_FILE`` env var or ``<repo>/state/KILL`` file existence.
    2. ``kill_switch: on`` in ``config/factory-flags.yaml``.
    3. ``kill_switch: on`` in ``config/cost-caps.yaml``.

    Returns:
        (is_killed, reason) — is_killed is True when any trigger fires.
    """
    if _is_killed(
        flags_path=flags_path, caps_path=caps_path, kill_file=kill_file
    ):
        return True, "kill_switch=on (refused by runtime)"
    return False, ""


# ---------------------------------------------------------------------------
# LocalLaunchdRuntime — adapter for existing launchd behaviour
# ---------------------------------------------------------------------------

class LocalLaunchdRuntime:
    """Thin adapter wrapping ``ops/setup/launchagents.sh`` behaviour.

    This class does **not** rewrite the existing Hermes controller.  It
    simply calls the shell script via ``subprocess.run`` and exposes the
    ``CellRuntime`` interface.

    Production path: ``ops/setup/launchagents.sh`` is the real script
    (at the repo root, not under ``factory/``).
    Test override: set ``LAUNCH_AGENTS_SCRIPT`` env var to a stub script.

    Attributes:
        repo_root: Path to the factory repository root.
        kill_file: Path to the kill-switch file (default from env).
        slot_hook: Optional slot accounting callback.
    """

    def __init__(
        self,
        repo_root: Optional[str] = None,
        kill_file: Optional[str] = None,
        slot_hook: Optional[SlotAccountingHook] = None,
        flags_path: Optional[str] = None,
        caps_path: Optional[str] = None,
    ) -> None:
        # REPO_ROOT is factory/flags.py's repo root (three levels up)
        self.repo_root = repo_root or os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        self.kill_file = kill_file
        self.slot_hook = slot_hook
        self.flags_path = flags_path
        self.caps_path = caps_path

        # Default script path (production) — at repo root, not under factory/
        self._script = os.path.join(
            self.repo_root, "ops", "setup", "launchagents.sh"
        )
        # Test override
        test_script = os.environ.get("LAUNCH_AGENTS_SCRIPT")
        if test_script:
            self._script = test_script

    # -- CellRuntime implementation -----------------------------------------

    def start(self) -> RuntimeResult:
        """Start the cell by running the launchagents script.

        Note: ``launchagents.sh`` is really an installer — it writes plists
        and can reload changed agents.  The docstring says "bring up" but
        the script does more than just ``start``.
        """
        killed, reason = _check_kill_switch(
            self.kill_file, self.flags_path, self.caps_path
        )
        if killed:
            return RuntimeResult(
                success=False, status="refused", reason=reason
            )

        try:
            result = subprocess.run(
                ["bash", self._script],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if result.returncode == 0:
                account = self._build_slot_account()
                if self.slot_hook:
                    self.slot_hook(account)
                return RuntimeResult(
                    success=True, status="started", reason="",
                    slot_account=account,
                )
            return RuntimeResult(
                success=False, status="error", reason=result.stderr.strip(),
            )
        except subprocess.TimeoutExpired:
            return RuntimeResult(
                success=False, status="error",
                reason="launchagents.sh timed out",
            )

    def stop(self) -> RuntimeResult:
        """Drain cell workers and boot out the cell's own LaunchAgent.

        Infrastructure labels (boot-recover, chotu, the page server) are
        not touched.  A worker label that ``launchctl print`` says is not
        loaded is already stopped.  ``fj-`` Hermes crons are removed with
        ``hermes cron delete``.  A cron that is already gone is a no-op.
        If a local worker process is still running afterwards, the result
        is an error and the slot is not reported free.
        """
        killed, reason = _check_kill_switch(
            self.kill_file, self.flags_path, self.caps_path
        )
        if killed:
            return RuntimeResult(
                success=False, status="refused", reason=reason
            )

        errors: List[str] = []
        for label in CELL_WORKER_LABELS:
            err = self._bootout_if_loaded(label)
            if err:
                errors.append(err)
        errors.extend(self._delete_worker_crons())

        account = self._build_slot_account()
        if errors:
            return RuntimeResult(
                success=False, status="error",
                reason="; ".join(errors),
                slot_account=account,
            )
        if account.slots_used > 0 or account.slots_free <= 0:
            return RuntimeResult(
                success=False, status="error",
                reason=account.reason or "worker still occupies the slot",
                slot_account=account,
            )
        if self.slot_hook:
            self.slot_hook(account)
        return RuntimeResult(
            success=True, status="stopped", reason="", slot_account=account,
        )

    def scale_to_zero(self) -> RuntimeResult:
        """Drain all workers — equivalent to stop for launchd."""
        return self.stop()

    def scale_to(self, n: int) -> RuntimeResult:
        """Scale workers up to *n*.

        Refuses while the kill switch is on, before the local limit is
        applied.  The local launchd adapter only supports a single worker,
        so ``n > 1`` is refused.  ``n < 1`` is also refused (use
        ``scale_to_zero()`` for draining).
        """
        killed, reason = _check_kill_switch(
            self.kill_file, self.flags_path, self.caps_path
        )
        if killed:
            return RuntimeResult(
                success=False, status="refused", reason=reason
            )
        if n < 1:
            return RuntimeResult(
                success=False, status="refused",
                reason=f"LocalLaunchdRuntime requires n >= 1, got {n}",
            )
        if n > 1:
            return RuntimeResult(
                success=False, status="refused",
                reason=(
                    f"LocalLaunchdRuntime does not support scaling to "
                    f"{n} workers (max 1)"
                ),
            )
        # n == 1 is a no-op (already at 1 worker)
        return RuntimeResult(
            success=True, status="idle", reason="already at 1 worker",
        )

    def get_slot_account(self) -> SlotAccount:
        """Return current slot accounting snapshot using shadow_hook.compute_slots."""
        return self._build_slot_account()

    # -- Internal helpers ---------------------------------------------------

    def _build_slot_account(self) -> SlotAccount:
        """Slot snapshot from read-only cron and local-agent probes.

        ``next_card`` is left unset so a live ``fj-`` round counts as used.
        A cron list that cannot be read does not report the slot free.
        """
        try:
            from factory.kanban.shadow_hook import compute_slots
            crons, agent_running, probe_error = self._read_slot_inputs()
        except Exception as exc:
            return self._occupied_slot(f"slot probe failed: {exc}")
        if probe_error or crons is None:
            return self._occupied_slot(
                probe_error or "cron probe failed; slot not reported free"
            )
        try:
            slots_total, slots_used, slots_free = compute_slots(
                crons, None, agent_running
            )
        except (TypeError, ValueError) as exc:
            return self._occupied_slot(f"slot math failed: {exc}")
        if slots_used <= 0 and slots_free > 0:
            return SlotAccount(
                slots_total=slots_total,
                slots_used=slots_used,
                slots_free=slots_free,
                status="idle",
                reason="launchd mode",
            )
        return SlotAccount(
            slots_total=slots_total,
            slots_used=slots_used,
            slots_free=slots_free,
            status="busy",
            reason="worker occupies the slot",
        )

    def _occupied_slot(self, reason: str) -> SlotAccount:
        """Fail closed: an unknown slot is occupied, not free."""
        return SlotAccount(
            slots_total=1,
            slots_used=1,
            slots_free=0,
            status="busy",
            reason=reason,
        )

    def _read_slot_inputs(self):
        """Return ``(active_crons, agent_running, probe_error)``.

        ``active_crons`` is None when the cron list could not be read.
        Both probes are read-only.
        """
        from factory.kanban.orchestrator import (
            get_active_cron_names,
            is_local_agent_running,
        )
        try:
            crons = get_active_cron_names(runner=self._probe_runner)
        except Exception as exc:
            return None, True, f"cron probe failed: {exc}"
        try:
            agent_running = bool(is_local_agent_running(runner=self._probe_runner))
        except Exception:
            # Same fail-closed rule as is_local_agent_running itself.
            agent_running = True
        if crons is None:
            return None, True, "cron probe failed; slot not reported free"
        return crons, agent_running, None

    def _probe_runner(self, cmd: List[str]):
        """Run a read-only probe.  ``HERMES`` overrides the hermes binary."""
        argv = [str(part) for part in cmd]
        if argv and argv[0] == "hermes":
            argv[0] = self._hermes_bin()
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def _hermes_bin(self) -> str:
        return os.environ.get("HERMES", "hermes")

    def _launchctl(self) -> str:
        return os.environ.get("LAUNCHCTL", "launchctl")

    def _service_target(self, label: str) -> str:
        return f"gui/{os.getuid()}/{label}"

    def _label_loaded(self, label: str) -> Optional[bool]:
        """True when loaded, False when not, None when launchctl cannot be run."""
        try:
            result = subprocess.run(
                [self._launchctl(), "print", self._service_target(label)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.returncode == 0

    def _bootout_if_loaded(self, label: str) -> Optional[str]:
        """Boot out ``label`` if it is loaded.  Not loaded is a no-op."""
        loaded = self._label_loaded(label)
        if loaded is None:
            return f"bootout {label}: launchctl unavailable"
        if not loaded:
            return None
        try:
            result = subprocess.run(
                [self._launchctl(), "bootout", self._service_target(label)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return f"bootout {label}: timed out"
        except OSError:
            return f"bootout {label}: launchctl unavailable"
        if result.returncode == 0:
            return None
        # Unloaded between print and bootout: already stopped.
        if self._label_loaded(label) is False:
            return None
        detail = (result.stderr or result.stdout or "non-zero exit").strip()
        return f"bootout {label}: {detail}"

    def _delete_worker_crons(self) -> List[str]:
        """Remove live ``fj-`` crons.  A missing job is a no-op."""
        from factory.kanban.orchestrator import get_active_cron_names
        try:
            crons = get_active_cron_names(runner=self._probe_runner)
        except Exception as exc:
            return [f"could not read worker crons: {exc}"]
        if crons is None:
            return ["could not read worker crons"]
        errors: List[str] = []
        for name in sorted(cron for cron in crons if cron.startswith("fj-")):
            try:
                result = subprocess.run(
                    [self._hermes_bin(), "cron", "delete", name],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                errors.append(f"cron delete {name}: timed out")
                continue
            except OSError as exc:
                errors.append(f"cron delete {name}: {exc}")
                continue
            if result.returncode != 0 and not _cron_already_gone(result):
                detail = (result.stderr or result.stdout or "non-zero exit").strip()
                errors.append(f"cron delete {name}: {detail}")
        return errors

    # -- Thin wrappers for existing behaviour -------------------------------

    def is_running(self) -> bool:
        """Return True when the cell's own LaunchAgent is loaded.

        Read-only ``launchctl print``.  Infrastructure agents are ignored.
        A missing launchctl reports not running rather than raising.
        """
        try:
            for label in CELL_WORKER_LABELS:
                if self._label_loaded(label) is True:
                    return True
            return False
        except Exception:
            return False


# ---------------------------------------------------------------------------
# RefuseWhenKilled — wrapper for CellRuntime
# ---------------------------------------------------------------------------

class RefuseWhenKilled:
    """Wrapper that refuses all operations when the kill switch is active.

    This wrapper can be applied to any object implementing ``CellRuntime``
    to add kill-switch checking without modifying the underlying object.

    When killed:
    - All operations (``start()``, ``stop()``, ``scale_to()``,
      ``scale_to_zero()``) return a refusal status.

    Usage::

        runtime = RefuseWhenKilled(
            LocalLaunchdRuntime(repo_root="/path/to/factory"),
            kill_file="/path/to/KILL",
        )
    """

    def __init__(
        self,
        delegate: CellRuntime,
        kill_file: Optional[str] = None,
        flags_path: Optional[str] = None,
        caps_path: Optional[str] = None,
    ) -> None:
        self._delegate = delegate
        self.kill_file = kill_file
        self.flags_path = flags_path
        self.caps_path = caps_path

    def start(self) -> RuntimeResult:
        killed, reason = _check_kill_switch(
            self.kill_file, self.flags_path, self.caps_path
        )
        if killed:
            return RuntimeResult(success=False, status="refused", reason=reason)
        return self._delegate.start()

    def stop(self) -> RuntimeResult:
        killed, reason = _check_kill_switch(
            self.kill_file, self.flags_path, self.caps_path
        )
        if killed:
            return RuntimeResult(success=False, status="refused", reason=reason)
        return self._delegate.stop()

    def scale_to_zero(self) -> RuntimeResult:
        killed, reason = _check_kill_switch(
            self.kill_file, self.flags_path, self.caps_path
        )
        if killed:
            return RuntimeResult(success=False, status="refused", reason=reason)
        return self._delegate.scale_to_zero()

    def scale_to(self, n: int) -> RuntimeResult:
        killed, reason = _check_kill_switch(
            self.kill_file, self.flags_path, self.caps_path
        )
        if killed:
            return RuntimeResult(success=False, status="refused", reason=reason)
        return self._delegate.scale_to(n)

    def get_slot_account(self) -> SlotAccount:
        return self._delegate.get_slot_account()


# ---------------------------------------------------------------------------
# Stub / mock implementations for testing
# ---------------------------------------------------------------------------

class InMemoryRuntime:
    """In-memory runtime for contract testing — no subprocess calls.

    This class implements ``CellRuntime`` and tracks state in memory,
    making it suitable for tests that verify schema, refusal behaviour,
    and slot accounting without real cluster interactions.
    """

    def __init__(
        self,
        kill_file: Optional[str] = None,
        slot_hook: Optional[SlotAccountingHook] = None,
        initial_slots: Optional[Tuple[int, int, int]] = None,
        flags_path: Optional[str] = None,
        caps_path: Optional[str] = None,
    ) -> None:
        self.kill_file = kill_file
        self.slot_hook = slot_hook
        self.flags_path = flags_path
        self.caps_path = caps_path
        self._slots = list(initial_slots or (1, 0, 1))
        self._started = False
        self._stopped = False

    def start(self) -> RuntimeResult:
        killed, reason = _check_kill_switch(
            self.kill_file, self.flags_path, self.caps_path
        )
        if killed:
            return RuntimeResult(success=False, status="refused", reason=reason)
        self._started = True
        self._stopped = False
        account = SlotAccount(
            slots_total=self._slots[0],
            slots_used=self._slots[1],
            slots_free=self._slots[2],
            status="started",
            reason="cell started",
        )
        if self.slot_hook:
            self.slot_hook(account)
        return RuntimeResult(
            success=True, status="started", reason="", slot_account=account,
        )

    def stop(self) -> RuntimeResult:
        killed, reason = _check_kill_switch(
            self.kill_file, self.flags_path, self.caps_path
        )
        if killed:
            return RuntimeResult(success=False, status="refused", reason=reason)
        self._stopped = True
        self._started = False
        # Update slots_used to 0 on stop (maintain slot invariant)
        self._slots[1] = 0
        self._slots[2] = self._slots[0]  # free = total when used = 0
        account = SlotAccount(
            slots_total=self._slots[0],
            slots_used=0,
            slots_free=self._slots[2],
            status="stopped",
            reason="cell stopped",
        )
        if self.slot_hook:
            self.slot_hook(account)
        return RuntimeResult(
            success=True, status="stopped", reason="", slot_account=account,
        )

    def scale_to_zero(self) -> RuntimeResult:
        return self.stop()

    def scale_to(self, n: int) -> RuntimeResult:
        """Scale to *n* workers (in-memory supports any n >= 1)."""
        killed, reason = _check_kill_switch(
            self.kill_file, self.flags_path, self.caps_path
        )
        if killed:
            return RuntimeResult(success=False, status="refused", reason=reason)
        if n < 1:
            return RuntimeResult(
                success=False, status="refused",
                reason=f"scale_to requires n >= 1, got {n}",
            )
        # Adjust slots_used to reflect n workers
        self._slots[1] = min(n, self._slots[0])
        self._slots[2] = self._slots[0] - self._slots[1]
        account = SlotAccount(
            slots_total=self._slots[0],
            slots_used=self._slots[1],
            slots_free=self._slots[2],
            status=f"scaled_to_{n}",
        )
        if self.slot_hook:
            self.slot_hook(account)
        return RuntimeResult(
            success=True, status=f"scaled_to_{n}", reason="", slot_account=account,
        )

    def get_slot_account(self) -> SlotAccount:
        return SlotAccount(
            slots_total=self._slots[0],
            slots_used=self._slots[1],
            slots_free=self._slots[2],
            status="idle" if not self._started else "started",
        )

    def set_slots(self, total: int, used: int, free: int) -> None:
        """Update slot counts (for testing)."""
        self._slots = [total, used, free]

    def is_started(self) -> bool:
        return self._started

    def is_stopped(self) -> bool:
        return self._stopped


# ---------------------------------------------------------------------------
# Schema validation helpers
# ---------------------------------------------------------------------------

def _cron_already_gone(result) -> bool:
    """True when ``hermes cron delete`` failed because the job is gone."""
    text = f"{getattr(result, 'stdout', '')}\n{getattr(result, 'stderr', '')}".lower()
    return any(marker in text for marker in _CRON_GONE_MARKERS)


def validate_runtime_result(result: RuntimeResult) -> List[str]:
    """Validate a RuntimeResult's schema.

    Returns a list of error messages (empty when valid).
    """
    errors: List[str] = []
    if not isinstance(result, RuntimeResult):
        return ["result is not a RuntimeResult"]
    if not isinstance(result.success, bool):
        errors.append("success must be bool")
    if not isinstance(result.status, str):
        errors.append("status must be str")
    if not isinstance(result.reason, str):
        errors.append("reason must be str")
    if result.slot_account is not None:
        sa = result.slot_account
        if not isinstance(sa, SlotAccount):
            errors.append("slot_account must be SlotAccount or None")
        else:
            errors.extend(validate_slot_account(sa))
    return errors


def validate_slot_account(account: SlotAccount) -> List[str]:
    """Validate a SlotAccount's schema.

    Returns a list of error messages (empty when valid).
    """
    errors: List[str] = []
    if not isinstance(account, SlotAccount):
        return ["account is not a SlotAccount"]
    if not isinstance(account.slots_total, int):
        errors.append("slots_total must be int")
    if not isinstance(account.slots_used, int):
        errors.append("slots_used must be int")
    if not isinstance(account.slots_free, int):
        errors.append("slots_free must be int")
    if account.slots_free != account.slots_total - account.slots_used:
        errors.append(
            f"slots_free ({account.slots_free}) != "
            f"slots_total - slots_used ({account.slots_total - account.slots_used})"
        )
    return errors
