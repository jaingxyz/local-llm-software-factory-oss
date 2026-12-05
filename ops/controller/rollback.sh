#!/bin/bash
# ops/controller/rollback.sh — Unload and remove the factory-cell-controller LaunchAgent.
#
# Usage:  ops/controller/rollback.sh [--dry-run] [--no-set-flag]
#
# What it does (non-dry-run):
#   1. Unloads the LaunchAgent from launchd (if loaded) via `launchctl bootout`.
#   2. Restores the plist to its pre-install state as recorded by install.sh in
#      the marker ~/.hermes/.cell-controller-installed:
#        pre_install=none    -> removes the controller plist
#        pre_install=<path>  -> restores that backup
#      With no marker (or a marker without pre_install), removes the plist.
#      Other backups under ~/factory-backs/ are never consulted.
#   3. Removes the cell-controller binary from ~/.hermes/bin.
#   4. Removes the marker, so the next install records a fresh pre-install state.
#   5. Sets `controller: launchd` in config/factory-flags.yaml (keeping any
#      trailing comment).  Skip with --no-set-flag.  --set-flag is accepted for
#      compatibility and is the default.
#
# --dry-run:
#   Prints what would be done without making any changes.
#
# Test overrides (env): LAUNCH_AGENTS_DIR (plist dir), FACTORY_FLAGS_FILE
# (flags file), LAUNCHCTL (launchctl binary).
#
# Safety:
#   - Never loads the agent.
#   - Never sets controller=rust; only ever writes `launchd`.

set -euo pipefail

DRY_RUN=0
SET_FLAG=1
for arg in "$@"; do
  case "$arg" in
    --dry-run)     DRY_RUN=1 ;;
    --set-flag)    SET_FLAG=1 ;;
    --no-set-flag) SET_FLAG=0 ;;
    -h|--help)     echo "Usage: ops/controller/rollback.sh [--dry-run] [--no-set-flag]"; exit 0 ;;
    *)          echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
BINARY_NAME="factory-cell-controller"
HERMES_BIN="$HOME/.hermes/bin"
LA_DIR="${LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
PLIST_NAME="com.example.factory-cell-controller.plist"
PLIST_PATH="$LA_DIR/$PLIST_NAME"
FLAG_FILE="$HOME/.hermes/.cell-controller-installed"
FLAGS_FILE="${FACTORY_FLAGS_FILE:-$REPO_ROOT/config/factory-flags.yaml}"

# --- helpers ---

marker_pre_install() {
  # Prints the recorded pre-install state from the marker, or nothing.
  [ -f "$FLAG_FILE" ] && sed -n 's/^pre_install=//p' "$FLAG_FILE" | head -n 1
  return 0
}

unload_agent() {
  local uid
  uid="$(id -u)"
  if [ -z "${LAUNCHCTL:-}" ]; then
    LAUNCHCTL=launchctl
  fi
  # The service label is com.example.factory-cell-controller (no .plist suffix).
  # Check if loaded using the label directly.
  if "$LAUNCHCTL" print "gui/$uid/com.example.factory-cell-controller" >/dev/null 2>&1; then
    echo "Unloading agent: $PLIST_NAME (gui/$uid)"
    "$LAUNCHCTL" bootout "gui/$uid/com.example.factory-cell-controller" 2>&1 || true
    echo "Agent unloaded (or was not loaded)."
  else
    echo "Agent $PLIST_NAME not loaded — nothing to unload."
  fi
}

restore_plist() {
  local pre
  pre="$(marker_pre_install)"
  if [ -n "$pre" ] && [ "$pre" != "none" ] && [ -f "$pre" ]; then
    echo "Restoring pre-install plist from backup: $pre"
    mkdir -p "$LA_DIR"
    cp -p "$pre" "$PLIST_PATH"
    echo "Restored: $PLIST_PATH"
  else
    if [ -n "$pre" ] && [ "$pre" != "none" ]; then
      echo "WARNING: recorded backup $pre is missing — removing plist instead." >&2
    fi
    rm -f "$PLIST_PATH"
    echo "Removed: $PLIST_PATH"
  fi
}

remove_binary() {
  local bin_path="$HERMES_BIN/$BINARY_NAME"
  if [ -f "$bin_path" ]; then
    echo "Removing binary: $bin_path"
    rm -f "$bin_path"
  else
    echo "Binary not found at $bin_path — nothing to remove."
  fi
}

remove_flag() {
  if [ -f "$FLAG_FILE" ]; then
    echo "Removing flag file: $FLAG_FILE"
    rm -f "$FLAG_FILE"
  else
    echo "Flag file not found — nothing to remove."
  fi
}

set_controller_flag_to_launchd() {
  if [ ! -f "$FLAGS_FILE" ]; then
    echo "No flags file at $FLAGS_FILE — skipping flag update."
    return 0
  fi
  # Replace only the value token; spacing and any trailing comment are kept.
  if grep -q "^controller:" "$FLAGS_FILE"; then
    echo "Updating controller flag to 'launchd' in $FLAGS_FILE"
    # -i.bak (no separate suffix argument) works with both BSD and GNU sed.
    sed -i.bak 's/^controller:[[:space:]]*[^#[:space:]]*/controller: launchd/' "$FLAGS_FILE" && rm -f "$FLAGS_FILE.bak"
  else
    echo "No 'controller:' line in $FLAGS_FILE — adding one."
    echo "controller: launchd" >> "$FLAGS_FILE"
  fi
}

# --- main ---

if [ "$DRY_RUN" -eq 1 ]; then
  echo "=== [DRY RUN] Cell Controller Rollback ==="

  # Check if plist exists.
  if [ -f "$PLIST_PATH" ]; then
    echo "Would unload agent: $PLIST_NAME"
  else
    echo "No plist at $PLIST_PATH — nothing to restore."
  fi

  pre="$(marker_pre_install)"
  if [ -n "$pre" ] && [ "$pre" != "none" ]; then
    echo "Would restore pre-install plist from backup: $pre"
  else
    echo "Would remove plist (pre_install=${pre:-unrecorded}): $PLIST_PATH"
  fi

  # DRY RUN: do NOT call real remove/flag functions.
  echo "Would remove binary: $HERMES_BIN/$BINARY_NAME"
  echo "Would remove flag file: $FLAG_FILE"

  if [ "$SET_FLAG" -eq 1 ]; then
    echo "Would update controller flag to 'launchd' in $FLAGS_FILE"
  fi

  echo "=== [DRY RUN] Complete (no changes made) ==="
  exit 0
fi

echo "=== Rolling back Cell Controller LaunchAgent ==="

# 1. Unload the agent (if loaded).
unload_agent

# 2. Restore or remove the plist (pre-install state from the marker).
restore_plist

# 3. Remove the binary.
remove_binary

# 4. Remove the marker.
remove_flag

# 5. Set the controller flag back to launchd (unless --no-set-flag).
if [ "$SET_FLAG" -eq 1 ]; then
  set_controller_flag_to_launchd
fi

echo "=== Cell Controller Rollback Complete ==="
