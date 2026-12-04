"""Factory docs↔code drift gate.

Submodules:
    drift  — read-only checker (flags, review-and-merge, STATUS claims)
    cli    — CLI entry point (python -m factory.docs.cli check)
"""
from __future__ import annotations

from factory.docs.drift import check  # noqa: F401

__all__ = ["check"]
