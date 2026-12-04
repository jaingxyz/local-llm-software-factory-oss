"""Names owned OUTSIDE the factory (personal agent / Hermes), in one place.

The factory build/ship path does not depend on any of these (factory-56a:
memory_provider=builtin, personal_memory=off, kb_sweep=off). They exist so
class-P guards, the opt-in KB adapters and the LoRA/dreaming idle gate can
still find the external KB directory and recognise its owner's names.

factory-56b: this is the ONLY file under factory/ allowed to spell those
names (tests/test_no_personal_agent_names.py allowlists it). Everything else
imports from here. The directory / skill / cron names are external — they are
not chosen by the factory and must match what exists on disk.
"""
from __future__ import annotations

import os
import re

# Environment variable naming the external KB directory (class P).
KB_ROOT_ENV = "KB_MEMORY_ROOT"
# Older env name still honoured so existing cron/launchd envs keep working.
LEGACY_KB_ROOT_ENV = "GARVIS_MEMORY_ROOT"
# Name of the external KB directory (owned by the personal agent, not the factory).
KB_DIRNAME = "garvis-memory"
DEFAULT_KB_ROOT = os.path.expanduser(f"~/code/{KB_DIRNAME}")

# Regex fragment matching a mention of the external KB location (class-P marker).
KB_LOCATION_PATTERN = rf"{re.escape(KB_DIRNAME)}|{KB_ROOT_ENV}"

# Hermes skill owned by the personal agent; local-only (never synced to cloud).
PERSONAL_AGENT_SKILL = "garvis"

# Hermes cron job name used by the personal agent's dreaming job (idle gate).
DREAMING_CRON_NAME = "garvis-dreaming"

# Older memory_provider flag value; read as the current "kb" value.
LEGACY_MEMORY_PROVIDER_VALUE = "garvis"

# Older interpreter env var still honoured by ops/lib/toolchain.sh.
LEGACY_VENV_PYTHON_ENV = "GARVIS_VENV_PYTHON"


def kb_root_from_env(default: str | None = None) -> str:
    """Return the KB root: $KB_MEMORY_ROOT, then the legacy env, then *default*."""
    return (
        os.environ.get(KB_ROOT_ENV)
        or os.environ.get(LEGACY_KB_ROOT_ENV)
        or (default if default is not None else DEFAULT_KB_ROOT)
    )
