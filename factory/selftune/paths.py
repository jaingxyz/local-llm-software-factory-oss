"""Path helpers for self-tuning state files.

Provides hermes_home() and the three state file paths used by the
round-telemetry module:

  - state/round-telemetry.jsonl
  - state/self-tuning-shadow.jsonl
  - state/self-tuning-digest.md

All paths live under $HERMES_HOME/state/ (or ~/.hermes/state/).
"""
from __future__ import annotations

import os
from pathlib import Path


def hermes_home() -> Path:
    """Return $HERMES_HOME or ~/.hermes."""
    return Path(os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"))


def _state_dir() -> Path:
    """Return the state directory under hermes_home."""
    return hermes_home() / "state"


def telemetry_path() -> Path:
    """Path to the round-telemetry JSONL file."""
    return _state_dir() / "round-telemetry.jsonl"


def shadow_path() -> Path:
    """Path to the self-tuning shadow JSONL file."""
    return _state_dir() / "self-tuning-shadow.jsonl"


def digest_path() -> Path:
    """Path to the self-tuning digest markdown file."""
    return _state_dir() / "self-tuning-digest.md"
