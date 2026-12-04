"""Cloud cell gate (factory-46d-s8).

``RefuseUnlessCloudApproved`` wraps a **cloud** ``CellRuntime`` adapter and
enforces the S8 ``cloud_cell`` flag (``off | approved | on``):

- The kill switch is checked first, on every operation, and wins over
  ``cloud_cell``: ``approved`` and ``on`` do not get past it.
- ``start()`` and ``scale_to(n)`` are refused unless ``cloud_cell`` is
  ``approved`` or ``on``.  ``off`` (the committed default), a missing or
  unparsable flags file, and unknown values all refuse.
- ``stop()`` and ``scale_to_zero()`` are not gated on ``cloud_cell``, so
  turning the flag back to ``off`` never blocks tearing a cloud cell down.

Local runtimes (``LocalLaunchdRuntime``, ``InMemoryRuntime``) are **not**
gated on ``cloud_cell``; only cloud entrypoints go through this wrapper.
No cloud adapter exists yet (real burst logic is S8/46e and needs the maintainer's
budget approval); the Rust burst stub in ``controller/src/burst.rs`` applies
the same off/approved/on rule and always refuses.
"""
from __future__ import annotations

from typing import Optional, Tuple

from factory.cell.runtime import (
    CellRuntime,
    RuntimeResult,
    SlotAccount,
    _check_kill_switch,
)
from factory.flags import get_cloud_cell_flag


def check_cloud_cell(flags_path: Optional[str] = None) -> Tuple[bool, str]:
    """Return ``(allowed, reason)`` for the cloud_cell flag alone."""
    value = get_cloud_cell_flag(flags_path)
    if value in ("approved", "on"):
        return True, ""
    return False, f"cloud_cell={value} (not approved)"


class RefuseUnlessCloudApproved:
    """Guard for cloud ``CellRuntime`` adapters; see the module docstring."""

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

    def _refusal(self, gate_cloud_cell: bool) -> Optional[RuntimeResult]:
        """Kill switch first (it always wins), then cloud_cell if gated."""
        killed, reason = _check_kill_switch(
            self.kill_file, self.flags_path, self.caps_path
        )
        if killed:
            return RuntimeResult(success=False, status="refused", reason=reason)
        if gate_cloud_cell:
            allowed, reason = check_cloud_cell(self.flags_path)
            if not allowed:
                return RuntimeResult(success=False, status="refused", reason=reason)
        return None

    def start(self) -> RuntimeResult:
        refused = self._refusal(gate_cloud_cell=True)
        return refused if refused is not None else self._delegate.start()

    def stop(self) -> RuntimeResult:
        refused = self._refusal(gate_cloud_cell=False)
        return refused if refused is not None else self._delegate.stop()

    def scale_to_zero(self) -> RuntimeResult:
        refused = self._refusal(gate_cloud_cell=False)
        return refused if refused is not None else self._delegate.scale_to_zero()

    def scale_to(self, n: int) -> RuntimeResult:
        refused = self._refusal(gate_cloud_cell=True)
        return refused if refused is not None else self._delegate.scale_to(n)

    def get_slot_account(self) -> SlotAccount:
        return self._delegate.get_slot_account()
