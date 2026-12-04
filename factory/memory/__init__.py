"""MemoryProvider — Hermes memory plugin (S6/M4).

Exports:
    MemoryProvider — the main memory provider class.
    MemoryProviderError — raised on policy/configuration violations.
"""
from __future__ import annotations

from factory.memory.provider import (
    MemoryProvider,
    MemoryProviderError,
)

__all__ = ["MemoryProvider", "MemoryProviderError"]
