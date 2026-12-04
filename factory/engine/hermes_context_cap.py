"""Hermes context-cap install helper (factory-43d).

Keeps Hermes agent prompts under the Rapid-MLX :8000 limit by writing two settings
that Hermes actually reads into $HERMES_HOME/config.yaml (default ~/.hermes):

    model.context_length:         131072  (the real Rapid-MLX :8000 window)
    compression.threshold_tokens: 98304   (~96k: absolute compaction trigger)

Hermes resolves the window from ``model.context_length`` (an explicit value wins over
provider probing) and starts compaction at the LOWER of ``compression.threshold`` (a
fraction of the window) and ``compression.threshold_tokens`` (absolute tokens). With a
131072 window, 131072 minus max output tokens (up to ~32k on :8000) leaves ~96k for the
prompt, so 98304 caps the trigger there whatever the ratio is. The ratio
(``compression.threshold``) is left alone: at 0.5 it already fires at 65536.

The keys ``agent.context_length`` / ``agent.compression_threshold`` written by the
factory-43d r1 install are not read by Hermes; install removes them when they still hold
the r1 values (131072 / 32768).

Run by ops/install.sh (step 6), or by hand:

    python -m factory.engine.hermes_context_cap install  [--dry-run]
    python -m factory.engine.hermes_context_cap rollback

install makes a timestamped byte-for-byte backup (config.yaml-<ts>.factory-43d-backup)
only when it is about to change the file, so a repeat install that changes nothing adds
no backup. rollback restores the newest backup, i.e. the file as it was before the last
install that changed it. No Hermes rewrite; nothing is deleted.
"""
from __future__ import annotations

import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict

from ruamel.yaml import YAML

# Rapid-MLX :8000 context window (tokens).
_CONTEXT_LENGTH = 131072
# Absolute compaction trigger: 131072 - ~32k max output ≈ 96k prompt tokens.
_THRESHOLD_TOKENS = 98304
# Inert keys from the r1 install, removed only when they still hold these values.
_LEGACY_AGENT_KEYS = {"context_length": 131072, "compression_threshold": 32768}
_BACKUP_SUFFIX = ".factory-43d-backup"


def _yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096
    return y


def _config_path() -> Path:
    """Return $HERMES_HOME/config.yaml (default ~/.hermes/config.yaml)."""
    return Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "config.yaml"


def _backups(config_path: Path) -> list[Path]:
    """Existing factory-43d backups, oldest first (timestamped names sort chronologically)."""
    return sorted(config_path.parent.glob(f"{config_path.name}-*{_BACKUP_SUFFIX}"))


def _new_backup_path(config_path: Path) -> Path:
    ts = time.strftime("%Y%m%d-%H%M%S")
    path = config_path.parent / f"{config_path.name}-{ts}{_BACKUP_SUFFIX}"
    n = 1
    while path.exists():  # same-second repeat: keep names unique and sortable
        path = config_path.parent / f"{config_path.name}-{ts}-{n:02d}{_BACKUP_SUFFIX}"
        n += 1
    return path


def _planned_changes(data: Dict[str, Any]) -> Dict[str, Any]:
    """Return {dotted_key: new_value, or None to remove} needed to reach the target."""
    changes: Dict[str, Any] = {}
    model = data.get("model") or {}
    compression = data.get("compression") or {}
    agent = data.get("agent") or {}
    if model.get("context_length") != _CONTEXT_LENGTH:
        changes["model.context_length"] = _CONTEXT_LENGTH
    if compression.get("threshold_tokens") != _THRESHOLD_TOKENS:
        changes["compression.threshold_tokens"] = _THRESHOLD_TOKENS
    for key, legacy in _LEGACY_AGENT_KEYS.items():
        if key in agent and agent[key] == legacy:
            changes[f"agent.{key}"] = None
    return changes


def install(dry_run: bool = False) -> Dict[str, Any]:
    """Write the context-cap settings idempotently.

    Returns {dotted_key: new_value} for what changed (None = key removed); empty if the
    file already holds the target settings (then nothing is written or backed up).
    """
    config_path = _config_path()
    if not config_path.exists():
        print(f"Hermes context cap: {config_path} not found; nothing to do")
        return {}

    data = _yaml().load(config_path.read_text(encoding="utf-8")) or {}
    changes = _planned_changes(data)
    if not changes:
        print("Hermes context cap: already set; no changes")
        return {}
    summary = ", ".join(f"{k}={'<removed>' if v is None else v}" for k, v in changes.items())
    if dry_run:
        print(f"Hermes context cap [DRY RUN]: would set {summary}")
        return changes

    backup = _new_backup_path(config_path)
    shutil.copy2(config_path, backup)
    print(f"Hermes context cap: backed up {config_path} -> {backup}")

    for dotted, value in changes.items():
        section, key = dotted.split(".", 1)
        if value is None:
            del data[section][key]
        else:
            if data.get(section) is None:
                data[section] = {}
            data[section][key] = value
    with open(config_path, "w", encoding="utf-8") as f:
        _yaml().dump(data, f)
    print(f"Hermes context cap: set {summary}")
    print("Hermes context cap: undo with: python -m factory.engine.hermes_context_cap rollback")
    return changes


def rollback() -> bool:
    """Restore config.yaml byte-for-byte from the newest backup. True if restored."""
    config_path = _config_path()
    backups = _backups(config_path)
    if not backups:
        print(f"Hermes context cap: no {_BACKUP_SUFFIX} backup next to {config_path}; nothing to restore")
        return False
    shutil.copy2(backups[-1], config_path)
    print(f"Hermes context cap: restored {config_path} from {backups[-1]}")
    return True


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: install [--dry-run] | rollback."""
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] not in ("install", "rollback"):
        print(__doc__, file=sys.stderr)
        return 2
    if args[0] == "install":
        install(dry_run="--dry-run" in args[1:])
        return 0
    return 0 if rollback() else 1


if __name__ == "__main__":
    raise SystemExit(main())
