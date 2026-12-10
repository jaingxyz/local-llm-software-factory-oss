"""Self-tuning sub-package.

Contains path helpers (paths.py), the round-telemetry module
(telemetry.py), the per-engine cap tuner (tuner.py), the shadow recorder
(shadow.py, CLI ``shadow.main`` / ``python -m factory.selftune``) and the
digest section (digest.py).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from factory.flags import self_tuning_mode
    from factory.selftune.apply import (
        apply_recommendations,
        effective_caps,
        rollback_to_shadow,
        run_selftune_apply,
        validate_recommendations,
    )
    from factory.selftune.digest import write_digest_section
    from factory.selftune.shadow import record_shadow_row, run_selftune_shadow
    from factory.selftune.tuner import (
        BanditContext,
        BanditPolicy,
        EnginePolicy,
        EngineRecommendation,
        RulesPolicy,
        learn,
    )

# Lazy imports keep `python -m factory.selftune.wired_sampler` (started on
# every build) and the telemetry hook from loading the tuner/shadow code.

__all__ = [
    "BanditContext",
    "BanditPolicy",
    "EnginePolicy",
    "EngineRecommendation",
    "RulesPolicy",
    "apply_recommendations",
    "effective_caps",
    "learn",
    "record_shadow_row",
    "rollback_to_shadow",
    "run_selftune_apply",
    "run_selftune_shadow",
    "self_tuning_mode",
    "validate_recommendations",
    "write_digest_section",
]


def __getattr__(name: str):
    """Lazy-load symbols from sub-modules."""
    if name == "BanditContext":
        from factory.selftune.tuner import BanditContext
        return BanditContext
    if name == "BanditPolicy":
        from factory.selftune.tuner import BanditPolicy
        return BanditPolicy
    if name == "EnginePolicy":
        from factory.selftune.tuner import EnginePolicy
        return EnginePolicy
    if name == "EngineRecommendation":
        from factory.selftune.tuner import EngineRecommendation
        return EngineRecommendation
    if name == "RulesPolicy":
        from factory.selftune.tuner import RulesPolicy
        return RulesPolicy
    if name == "learn":
        from factory.selftune.tuner import learn
        return learn
    if name == "record_shadow_row":
        from factory.selftune.shadow import record_shadow_row
        return record_shadow_row
    if name == "run_selftune_shadow":
        from factory.selftune.shadow import run_selftune_shadow
        return run_selftune_shadow
    if name == "self_tuning_mode":
        from factory.flags import self_tuning_mode
        return self_tuning_mode
    if name == "write_digest_section":
        from factory.selftune.digest import write_digest_section
        return write_digest_section
    if name == "effective_caps":
        from factory.selftune.apply import effective_caps
        return effective_caps
    if name == "apply_recommendations":
        from factory.selftune.apply import apply_recommendations
        return apply_recommendations
    if name == "rollback_to_shadow":
        from factory.selftune.apply import rollback_to_shadow
        return rollback_to_shadow
    if name == "run_selftune_apply":
        from factory.selftune.apply import run_selftune_apply
        return run_selftune_apply
    if name == "validate_recommendations":
        from factory.selftune.apply import validate_recommendations
        return validate_recommendations
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
