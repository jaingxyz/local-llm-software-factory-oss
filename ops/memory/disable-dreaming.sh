#!/usr/bin/env bash
# disable-dreaming.sh — roll back enable-dreaming.sh.
#
# Usage: ops/memory/disable-dreaming.sh [--pause]
#
#   1. Removes the Hermes cron job `garvis-dreaming` (--pause: pause it instead).
#   2. Restores the curator keys enable-dreaming.sh changed (from its saved
#      previous values); if those are missing, restores the newest
#      config.yaml.bak-before-dreaming-* backup.  The current config is
#      backed up first.
#   3. Never deletes KB data (~/code/garvis-memory is not touched).
#
# Env overrides (tests): HERMES_HOME, HERMES_BIN, GARVIS_VENV_PYTHON.

set -euo pipefail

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

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd -P)"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
HERMES_BIN="${HERMES_BIN:-$HOME/.local/bin/hermes}"
PY="$(factory_python)" || { echo "[disable-dreaming] ERROR: no usable Python (set FACTORY_PYTHON or GARVIS_VENV_PYTHON)" >&2; exit 1; }
CONFIG_YAML="$HERMES_HOME/config.yaml"
CURATOR_STATE="$HERMES_HOME/.dreaming-curator-prev.json"
JOB_NAME="garvis-dreaming"

ACTION=remove
case "${1:-}" in
  --pause) ACTION=pause ;;
  "") ;;
  *) echo "usage: $0 [--pause]" >&2; exit 2 ;;
esac

log() { echo "[disable-dreaming] $*"; }
die() { echo "[disable-dreaming] ERROR: $*" >&2; exit 1; }

# ── 1. cron job ──────────────────────────────────────────────────────────────
if [ -x "$HERMES_BIN" ]; then
  LIST="$("$HERMES_BIN" cron list --all 2>&1)" || die "hermes cron list failed: $LIST"
  if printf '%s\n' "$LIST" | grep -Eq "(Name:[[:space:]]*|[[:space:]]|^)$JOB_NAME([[:space:]]|$)"; then
    OUT="$("$HERMES_BIN" cron "$ACTION" "$JOB_NAME" 2>&1)" || die "hermes cron $ACTION failed: $OUT"
    log "cron job '$JOB_NAME': $ACTION ok"
  else
    log "cron job '$JOB_NAME' not found; nothing to $ACTION"
  fi
else
  log "hermes CLI not found at $HERMES_BIN; cron job left as is"
fi

# ── 2. curator settings ──────────────────────────────────────────────────────
if [ -f "$CONFIG_YAML" ]; then
  if [ -f "$CURATOR_STATE" ]; then
    cp -p "$CONFIG_YAML" "$CONFIG_YAML.bak-before-disable-dreaming-$(date +%Y%m%d-%H%M%S)-$$"
    OUT="$(PYTHONPATH="$REPO_ROOT" "$PY" -m factory.memory.dreaming.hermes_config restore "$CONFIG_YAML" "$CURATOR_STATE")" \
      || die "curator restore failed"
    log "$OUT"
  else
    NEWEST="$(ls -1 "$CONFIG_YAML".bak-before-dreaming-* 2>/dev/null | sort | tail -1 || true)"
    if [ -n "$NEWEST" ]; then
      cp -p "$CONFIG_YAML" "$CONFIG_YAML.bak-before-disable-dreaming-$(date +%Y%m%d-%H%M%S)-$$"
      cp -p "$NEWEST" "$CONFIG_YAML"
      log "no saved curator values; restored newest backup $NEWEST"
    else
      log "no saved curator values and no backup; config left unchanged"
    fi
  fi
else
  log "$CONFIG_YAML not found; nothing to restore"
fi

log "done. KB data untouched. Restart the gateway yourself: $HERMES_BIN gateway restart"
