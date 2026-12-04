#!/usr/bin/env bash
# disable-memory.sh — Rollback garvis memory enablement (S6: M2..M5).
#
# Usage:
#   ops/memory/disable-memory.sh [--restore-backup <path>]
#
# What it does:
#   1. Restores memory.provider: builtin in ~/.hermes/config.yaml.
#   2. Removes mcp_servers.garvis from config.
#   3. Removes/pauses the garvis-sweep cron job.
#   4. Moves ~/.hermes/plugins/garvis to a backup dir (never deletes).
#   5. Prints instructions to set the five flags back to off/default.
#   6. Never deletes ~/code/garvis-memory.
#
# Personal data: class P — local engines only (strands, hermes).
# No personal data is committed to this repository.

set -euo pipefail

export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"

# Python/Git resolution: ops/lib/toolchain.sh (FACTORY_PYTHON, GARVIS_VENV_PYTHON, FACTORY_GIT).
_d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _c in "$_d/../lib/toolchain.sh" "$_d/lib/toolchain.sh" "$_d/../ops/lib/toolchain.sh" \
  "${HOME:-}/.hermes/lib/toolchain.sh" "${HOME:-}/code/local-llm-software-factory/ops/lib/toolchain.sh"; do
  [ -f "$_c" ] && . "$_c" && break
done
unset _d _c
if [ -z "${_FACTORY_TOOLCHAIN_LOADED:-}" ]; then
  echo "$0: toolchain.sh not found" >&2
  exit 1
fi

# ── Resolve paths ───────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd -P)"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
CONFIG_YAML="$HERMES_HOME/config.yaml"
KB_ROOT="${GARVIS_MEMORY_ROOT:-$HOME/code/garvis-memory}"
PLUGIN_DIR="$HERMES_HOME/plugins/garvis"
SKILLS_DIR="$HERMES_HOME/skills"
SCRIPTS_DIR="$HERMES_HOME/scripts"
VENV_PYTHON="$(factory_python)" || { echo "[disable-memory] ERROR: no usable Python (set FACTORY_PYTHON or GARVIS_VENV_PYTHON)" >&2; exit 1; }

# ── Helpers (must be defined before argument parsing) ────────────────────────
log()  { echo "[disable-memory] $*"; }
die()  { echo "[disable-memory] ERROR: $*" >&2; exit 1; }

# ── Argument parsing ─────────────────────────────────────────────────────────
RESTORE_BACKUP=""
if [ "${1:-}" = "--restore-backup" ]; then
  RESTORE_BACKUP="${2:-}"
  if [ -z "$RESTORE_BACKUP" ]; then
    # Sort by filename timestamp (more reliable than ls -t with cp -p).
    RESTORE_BACKUP="$(ls "$HERMES_HOME"/config.yaml.bak-before-memory-on-* 2>/dev/null | sort -r | head -1 || true)"
    if [ -z "$RESTORE_BACKUP" ]; then
      die "No backup found for --restore-backup.  Run enable-memory.sh first, or specify a path."
    fi
    log "Auto-detected newest backup: $RESTORE_BACKUP"
  elif [ ! -f "$RESTORE_BACKUP" ]; then
    die "Specified backup path '$RESTORE_BACKUP' does not exist."
  fi
fi

# ── Step 1: restore config.yaml ─────────────────────────────────────────────
log "Restoring $CONFIG_YAML ..."

if [ -n "$RESTORE_BACKUP" ] && [ -f "$RESTORE_BACKUP" ]; then
  # Restore from the specified backup (back up current config first)
  if [ -f "$CONFIG_YAML" ]; then
    RESTORE_TS="$(date +%Y%m%d-%H%M%S)-$$"
    CURRENT_BAK="$HERMES_HOME/config.yaml.bak-before-restore-${RESTORE_TS}"
    cp -p "$CONFIG_YAML" "$CURRENT_BAK"
    log "Backed up current $CONFIG_YAML -> $CURRENT_BAK before restore."
  fi
  cp -p "$RESTORE_BACKUP" "$CONFIG_YAML"
  log "Restored $CONFIG_YAML from backup $RESTORE_BACKUP."
elif [ -f "$CONFIG_YAML" ]; then
  # In-place rollback: set memory.provider: builtin, remove mcp_servers.garvis
  # Back up current config before editing
  RESTORE_TS="$(date +%Y%m%d-%H%M%S)-$$"
  CURRENT_BAK="$HERMES_HOME/config.yaml.bak-before-restore-${RESTORE_TS}"
  cp -p "$CONFIG_YAML" "$CURRENT_BAK"
  log "Backed up current $CONFIG_YAML -> $CURRENT_BAK."

  "$VENV_PYTHON" - "$CONFIG_YAML" <<'PYEOF'
"""Rollback: restore memory.provider: builtin, remove mcp_servers.garvis."""
from __future__ import annotations
import sys
from pathlib import Path

try:
    from ruamel.yaml import YAML
except ImportError:
    print("ERROR: ruamel.yaml not installed.", file=sys.stderr)
    sys.exit(1)

config_path = Path(sys.argv[1])
yaml = YAML()
yaml.preserve_quotes = True
yaml.width = 4096

with open(config_path) as f:
    data = yaml.load(f)

if data is None:
    data = {}

# Restore memory.provider to builtin
if "memory" not in data:
    data["memory"] = {}
data["memory"]["provider"] = "builtin"

# Remove mcp_servers.garvis (if present)
if "mcp_servers" in data and "garvis" in data["mcp_servers"]:
    del data["mcp_servers"]["garvis"]
    # Clean up empty mcp_servers block
    if not data["mcp_servers"]:
        del data["mcp_servers"]

with open(config_path, "w") as f:
    yaml.dump(data, f)

print("OK")
PYEOF
  log "Rolled back $CONFIG_YAML (memory.provider: builtin, mcp_servers.garvis removed)."
else
  log "No $CONFIG_YAML to restore."
fi

# ── Step 2: remove garvis-sweep cron job ─────────────────────────────────────
log "Removing garvis-sweep cron job ..."
if command -v hermes >/dev/null 2>&1; then
  if hermes cron delete garvis-sweep 2>/dev/null; then
    log "garvis-sweep cron job removed."
  else
    log "Warning: could not delete garvis-sweep cron job (may not exist or needs job ID)."
  fi
else
  log "hermes CLI not found; cron job not removed (manual step required)."
fi

# ── Step 3: move plugin to backup (never delete) ─────────────────────────────
log "Backing up garvis plugin ..."
if [ -d "$PLUGIN_DIR" ]; then
  PLUGIN_BACKUP="$HERMES_HOME/plugins/garvis.bak-disabled-$(date +%Y%m%d-%H%M%S)-$$"
  mv "$PLUGIN_DIR" "$PLUGIN_BACKUP"
  log "Plugin moved to $PLUGIN_BACKUP (never deleted)."
else
  log "No plugin directory at $PLUGIN_DIR; skipping."
fi

# ── Step 4: remove skill link ────────────────────────────────────────────────
log "Removing garvis skill link ..."
if [ -L "$SKILLS_DIR/garvis" ] || [ -d "$SKILLS_DIR/garvis" ]; then
  SKILL_BAK="$SKILLS_DIR/garvis.bak-disabled-$(date +%Y%m%d-%H%M%S)-$$"
  mv "$SKILLS_DIR/garvis" "$SKILL_BAK"
  log "Skill link moved to $SKILL_BAK (never deleted)."
else
  log "No skill link at $SKILLS_DIR/garvis; skipping."
fi

# ── Step 5: remove cron script ───────────────────────────────────────────────
if [ -f "$SCRIPTS_DIR/garvis-sweep-cron-dryrun.sh" ]; then
  mv "$SCRIPTS_DIR/garvis-sweep-cron-dryrun.sh" \
     "$SCRIPTS_DIR/garvis-sweep-cron-dryrun.sh.bak-disabled-$(date +%Y%m%d-%H%M%S)-$$" 2>/dev/null || true
  log "Cron script moved to backup."
fi

# ── Step 6: print flag rollback instructions ─────────────────────────────────
log ""
log "═══════════════════════════════════════════════════════════"
log "  Garvis memory DISABLED successfully."
log "═══════════════════════════════════════════════════════════"
log ""
log "To complete the rollback, set the following flags back to their"
log "default (off) values via a card:"
log ""
log "  personal_memory: off"
log "  kb_sweep:      off"
log "  kb_mcp:        off"
log "  memory_provider: builtin"
log "  worker_kb:     off"
log ""
log "KB repo at $KB_ROOT is untouched (never deleted)."
log ""
log "To restart the Hermes gateway after rollback:"
log "  hermes gateway restart"
log ""

exit 0
