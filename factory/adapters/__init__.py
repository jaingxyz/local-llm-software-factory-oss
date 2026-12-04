"""Managed model/runtime adapter interfaces (factory-47a-s9; ADR-F01).

Interfaces and the enablement gate only.  No vendor adapter exists, and every
adapter flag reads ``off``; see ``docs/design/managed-adapters.md``.
"""
from __future__ import annotations

from factory.adapters.base import (
    ADAPTER_FLAGS,
    PROVIDERS,
    AdapterRefusedError,
    GatedModelAdapter,
    GatedRuntimeAdapter,
    ManagedModelAdapter,
    ManagedRuntimeAdapter,
    adapter_flag_name,
    check_adapter_enabled,
    get_adapter_flag,
    get_managed_adapters_paid_path,
    load_model_adapter,
    load_runtime_adapter,
)

__all__ = [
    "ADAPTER_FLAGS",
    "PROVIDERS",
    "AdapterRefusedError",
    "GatedModelAdapter",
    "GatedRuntimeAdapter",
    "ManagedModelAdapter",
    "ManagedRuntimeAdapter",
    "adapter_flag_name",
    "check_adapter_enabled",
    "get_adapter_flag",
    "get_managed_adapters_paid_path",
    "load_model_adapter",
    "load_runtime_adapter",
]
