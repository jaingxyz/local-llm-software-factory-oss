#!/usr/bin/env bash
# enable-memory.sh — Idempotent enablement of garvis memory (S6: M2..M5).
#
# Usage:
#   ops/memory/enable-memory.sh [--force]
#
# What it does (idempotent, safe to rerun):
#   1. Refuses to run if a factory round is running (unless --force).
#   2. Backs up ~/.hermes/config.yaml before any edit.
#   3. Runs ops/setup/kb-init.sh to initialise ~/code/garvis-memory (local git repo).
#   4. Installs the garvis memory-provider plugin into ~/.hermes/plugins/garvis.
#   5. Edits ~/.hermes/config.yaml (YAML-aware via ruamel.yaml) to set
#      memory.provider: garvis and register mcp_servers.garvis.
#   6. Registers the garvis skill (ops/hermes/skills/garvis).
#   7. Installs the garvis-sweep cron (dry-run wrapper).
#   8. Prints the exact Hermes restart command (never restarts inline).
#   9. Prints a short summary.  Exits non-zero on any failure.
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
VENV_PYTHON="$(factory_python)" || { echo "[enable-memory] ERROR: no usable Python (set FACTORY_PYTHON or GARVIS_VENV_PYTHON)" >&2; exit 1; }
factory_install_git || { echo "[enable-memory] ERROR: no usable git (set FACTORY_GIT)" >&2; exit 1; }

FORCE=0
if [ "${1:-}" = "--force" ]; then
  FORCE=1
fi

# ── Helpers ──────────────────────────────────────────────────────────────────
log()  { echo "[enable-memory] $*"; }
die()  { echo "[enable-memory] ERROR: $*" >&2; exit 1; }

# ── Step 0: round-in-progress guard ─────────────────────────────────────────
# Detect a running round via the same state file factory-job.sh uses.
# Uses HERMES_HOME (default ~/.hermes) so tests can override.
is_round_running() {
  local S="$HERMES_HOME/handoffs/jobs"
  [ -d "$S" ] || return 1
  for status_file in "$S"/*.status; do
    [ -f "$status_file" ] || continue
    local st
    st="$(cat "$status_file" 2>/dev/null || true)"
    case "$st" in
      running*|started*|"failed engine="*)
        return 0  # a round is actually running
        ;;
    esac
  done
  return 1  # no running round
}

if [ "$FORCE" -eq 0 ] && is_round_running; then
  die "A factory round appears to be running.  Re-run with --force, or wait for it to finish."
fi

# ── Step 1: backup ~/.hermes/config.yaml ─────────────────────────────────────
# Take a new backup only when the file differs from the newest backup
# (avoids piling up identical backups, but still captures real changes).
BACKUP_PATH=""
if [ -f "$CONFIG_YAML" ]; then
  LATEST_BAK="$(ls "$HERMES_HOME"/config.yaml.bak-before-memory-on-* 2>/dev/null | sort -r | head -1 || true)"
  if [ -n "$LATEST_BAK" ] && cmp -s "$CONFIG_YAML" "$LATEST_BAK"; then
    # Content is identical to the latest backup — reuse it.
    BACKUP_PATH="$LATEST_BAK"
    log "Config unchanged since last backup ($BACKUP_PATH); reusing."
  else
    TIMESTAMP="$(date +%Y%m%d-%H%M%S)-$$"
    BACKUP_PATH="$HERMES_HOME/config.yaml.bak-before-memory-on-${TIMESTAMP}"
    cp -p "$CONFIG_YAML" "$BACKUP_PATH"
    log "Backed up $CONFIG_YAML -> $BACKUP_PATH"
  fi
else
  log "No existing $CONFIG_YAML; nothing to back up."
  BACKUP_PATH="(none)"
fi

# ── Step 2: kb-init (local KB repo) ──────────────────────────────────────────
log "Initialising KB repo at $KB_ROOT ..."
if [ -d "$KB_ROOT/.git" ]; then
  # Verify NO remote is configured (spec: no remote at all)
  REMOTES="$(git -C "$KB_ROOT" remote 2>/dev/null || true)"
  if [ -n "$REMOTES" ]; then
    die "KB repo $KB_ROOT has remotes ($REMOTES).  Refusing to push personal data."
  fi
  log "KB repo already exists at $KB_ROOT (no remotes configured)."
else
  bash "$REPO_ROOT/ops/setup/kb-init.sh" "$KB_ROOT"
  # Post-init check: no remotes (git remote exits 0 even with no remotes,
  # so we check the output, not the exit status)
  if [ -n "$(git -C "$KB_ROOT" remote 2>/dev/null)" ]; then
    die "KB repo $KB_ROOT unexpectedly has a remote after init."
  fi
  log "KB repo created at $KB_ROOT."
fi

# ── Step 3: install memory-provider plugin ───────────────────────────────────
log "Installing garvis memory-provider plugin ..."
if [ -d "$PLUGIN_DIR" ]; then
  # Back up existing plugin — always create a new backup dir (never nest).
  PLUGIN_BACKUP="$HERMES_HOME/plugins/garvis.bak-before-memory-on-$(date +%Y%m%d-%H%M%S)-$$"
  mv "$PLUGIN_DIR" "$PLUGIN_BACKUP"
  log "Backed up existing plugin dir -> $PLUGIN_BACKUP."
fi
mkdir -p "$HERMES_HOME/plugins"
cp -R "$REPO_ROOT/ops/hermes/memory-provider/." "$PLUGIN_DIR"
log "Plugin installed at $PLUGIN_DIR."
# Note: Hermes loads memory providers by directory presence under
# ~/.hermes/plugins/garvis/ — no plugins.enabled list update needed.
# The loader (plugins/memory/__init__.py) calls register(ctx) when
# it finds the directory, so installing the directory is sufficient.

# ── Step 4: edit ~/.hermes/config.yaml (YAML-aware) ──────────────────────────
log "Updating $CONFIG_YAML ..."

# Always use Python + ruamel.yaml for safe editing (works whether file exists or not)
"$VENV_PYTHON" - "$CONFIG_YAML" "$KB_ROOT" "$REPO_ROOT" "$VENV_PYTHON" <<'PYEOF'
"""YAML-aware edit of ~/.hermes/config.yaml for garvis memory enablement."""
from __future__ import annotations
import os
import sys
from pathlib import Path

try:
    from ruamel.yaml import YAML
except ImportError:
    print("ERROR: ruamel.yaml not installed.  Cannot edit config.yaml safely.", file=sys.stderr)
    sys.exit(1)

config_path = Path(sys.argv[1])
kb_root = sys.argv[2]
repo_root = sys.argv[3]
venv_python = sys.argv[4]

yaml = YAML()
yaml.preserve_quotes = True
yaml.width = 4096  # avoid line wrapping

# Read existing config (or start from empty mapping)
if config_path.exists():
    with open(config_path) as f:
        data = yaml.load(f)
else:
    data = {}

if data is None:
    data = {}

# Ensure memory block exists
if "memory" not in data:
    data["memory"] = {}
data["memory"]["provider"] = "garvis"

# Ensure mcp_servers block exists
if "mcp_servers" not in data:
    data["mcp_servers"] = {}

# Register the garvis KB server under mcp_servers.garvis
# (factory.memory.garvis_mcp does not exist; we register the KB server instead)
garvis_mcp = data["mcp_servers"].get("garvis")
if garvis_mcp is None or not isinstance(garvis_mcp, dict):
    garvis_mcp = {}
    data["mcp_servers"]["garvis"] = garvis_mcp

garvis_mcp["command"] = venv_python
garvis_mcp["args"] = ["-m", "factory.kb.server"]

# Set env vars (expand ~ in KB_MEMORY_ROOT)
env = garvis_mcp.get("env", {})
if env is None:
    env = {}
    garvis_mcp["env"] = env
env["KB_MEMORY_ROOT"] = str(Path(kb_root).expanduser().resolve())
env["KB_FLAGS_PATH"] = str(Path(repo_root) / "config" / "factory-flags.yaml")
env["GARVIS_FACTORY_ROOT"] = str(Path(repo_root).expanduser().resolve())
env["GARVIS_KB_ROOT"] = str(Path(kb_root).expanduser().resolve())

# Write back (round-trip preserving other keys)
with open(config_path, "w") as f:
    yaml.dump(data, f)

print("OK")
PYEOF
  log "Updated $CONFIG_YAML (memory.provider: garvis, mcp_servers.garvis registered)."

# ── Step 5: register garvis skill ────────────────────────────────────────────
log "Registering garvis skill ..."
if [ -d "$SKILLS_DIR/garvis" ]; then
  log "Skill directory $SKILLS_DIR/garvis already exists; skipping."
else
  mkdir -p "$SKILLS_DIR"
  # Link the SKILL.md (not copy — keep it in the repo)
  ln -sf "$REPO_ROOT/ops/hermes/skills/garvis" "$SKILLS_DIR/garvis" 2>/dev/null || \
    cp -R "$REPO_ROOT/ops/hermes/skills/garvis" "$SKILLS_DIR/garvis"
  log "Skill registered at $SKILLS_DIR/garvis."
fi

# ── Step 6: install garvis-sweep cron (dry-run) ──────────────────────────────
log "Installing garvis-sweep cron (dry-run) ..."
mkdir -p "$SCRIPTS_DIR"
cp -p "$REPO_ROOT/ops/hermes/garvis-mcp/garvis-sweep-cron-dryrun.sh" \
     "$SCRIPTS_DIR/garvis-sweep-cron-dryrun.sh"

# Only create the cron job if no job named garvis-sweep exists yet.
# Match the exact name field (after "name:" in the list output).
# \b treats '-' as a word boundary, so 'garvis-sweep-live' would match.
# Use a pattern that matches the name followed by whitespace or EOL.
if command -v hermes >/dev/null 2>&1; then
  # Check for exact name match: "name: garvis-sweep" followed by whitespace or EOL
  EXISTING="$(hermes cron list 2>/dev/null | grep -q 'name: garvis-sweep[[:space:]]*$' && echo found || true)"
  if [ -z "$EXISTING" ]; then
    if hermes cron create 1h \
      --name garvis-sweep \
      --no-agent \
      --script garvis-sweep-cron-dryrun.sh \
      --deliver local 2>/dev/null; then
      log "Cron job 'garvis-sweep' created."
    else
      log "Warning: hermes cron create failed (hermes may not be configured yet)."
    fi
  else
    log "Cron job 'garvis-sweep' already exists; skipping creation."
  fi
else
  log "hermes CLI not found; cron job not created (manual step required)."
  log "To create it manually:"
  log "  hermes cron create 1h --name garvis-sweep --no-agent --script garvis-sweep-cron-dryrun.sh --deliver local"
fi

# ── Step 7: restart instructions ─────────────────────────────────────────────
log ""
log "═══════════════════════════════════════════════════════════"
log "  Garvis memory ENABLED successfully."
log "═══════════════════════════════════════════════════════════"
log ""
log "Summary of changes:"
log "  KB root:          $KB_ROOT"
log "  Backup path:      $BACKUP_PATH"
log "  Plugin installed: $PLUGIN_DIR"
log "  Config updated:   $CONFIG_YAML"
log "  Skill registered: $SKILLS_DIR/garvis"
log ""
log "To apply changes, restart the Hermes gateway (operator runs this):"
log "  hermes gateway restart"
log ""
log "If a factory round is running, schedule the restart as a one-shot"
log "after the round completes, or run it manually when ready."
log ""

exit 0
