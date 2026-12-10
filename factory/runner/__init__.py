"""Factory runner package.

Re-exports the 43f decider shadow entry points (factory/runner/decider_shadow.py).
factory-job.sh runs ``python -m factory.runner.decider_shadow`` once per build
round; with the decider flag ``shadow`` it probes headroom(), passes the result
to decide() and logs the shadow pick to state/shadow-decisions.jsonl without
changing the applied engine. ``off`` (default) does nothing; ``on`` is refused.

The re-export is lazy so importing other runner submodules (or running
``-m factory.runner.decider_shadow``) does not import the decider eagerly.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from factory.runner.decider_shadow import (
        run_decider_shadow,
        run_decider_shadow_from_probes,
    )

__all__ = ["run_decider_shadow", "run_decider_shadow_from_probes"]


def __getattr__(name: str):
    if name in __all__:
        from factory.runner import decider_shadow
        return getattr(decider_shadow, name)
    raise AttributeError(f"module 'factory.runner' has no attribute {name!r}")
