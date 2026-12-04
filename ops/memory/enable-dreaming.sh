#!/usr/bin/env bash
# enable-dreaming.sh — idempotent enablement of nightly garvis dreaming.
#
# Usage: ops/memory/enable-dreaming.sh [--force]
#
#   1. Refuses while a factory round is running (round status file
#      running/started, or an fj- Hermes cron scheduled) unless --force.
#   2. Backs up $HERMES_HOME/config.yaml (cp -p, config.yaml.bak-before-dreaming-<ts>).
#   3. YAML-aware edit: curator.enabled=true, curator.consolidate=true,
#      curator.interval_hours=24 (previous values saved for disable-dreaming.sh).
#      Only those keys are printed — never other config values.
#   4. Writes $HERMES_HOME/scripts/garvis-dreaming.sh and creates the Hermes
#      cron job `garvis-dreaming` ("0,30 3-5 * * *", --no-agent) only if no
#      job with that name exists.
#   5. Prints the gateway restart command; never restarts inline.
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
PY="$(factory_python)" || { echo "[enable-dreaming] ERROR: no usable Python (set FACTORY_PYTHON or GARVIS_VENV_PYTHON)" >&2; exit 1; }
CONFIG_YAML="$HERMES_HOME/config.yaml"
CURATOR_STATE="$HERMES_HOME/.dreaming-curator-prev.json"
JOB_NAME="garvis-dreaming"
SCHEDULE="0,30 3-5 * * *"
WRAPPER="$HERMES_HOME/scripts/$JOB_NAME.sh"

FORCE=0
case "${1:-}" in
  --force) FORCE=1 ;;
  "") ;;
  *) echo "usage: $0 [--force]" >&2; exit 2 ;;
esac

log() { echo "[enable-dreaming] $*"; }
die() { echo "[enable-dreaming] ERROR: $*" >&2; exit 1; }

[ -x "$HERMES_BIN" ] || die "hermes CLI not found at $HERMES_BIN (set HERMES_BIN)"

# ── 0. round-in-progress guard ──────────────────────────────────────────────
round_running() {
  local S="$HERMES_HOME/handoffs/jobs" f st
  if [ -d "$S" ]; then
    for f in "$S"/*.status; do
      [ -f "$f" ] || continue
      st="$(cat "$f" 2>/dev/null || true)"
      case "$st" in running*|started*|"failed engine="*) echo "round lock $(basename "$f")"; return 0 ;; esac
    done
  fi
  if "$HERMES_BIN" cron list 2>/dev/null | grep -Eq '(^|[^A-Za-z0-9_-])fj-[A-Za-z0-9_.-]+'; then
    echo "fj- cron scheduled"; return 0
  fi
  return 1
}

if [ "$FORCE" -eq 0 ] && WHY="$(round_running)"; then
  die "a factory round is running ($WHY); wait for it or re-run with --force"
fi

# ── 1. backup config ─────────────────────────────────────────────────────────
if [ -f "$CONFIG_YAML" ]; then
  BACKUP="$CONFIG_YAML.bak-before-dreaming-$(date +%Y%m%d-%H%M%S)"
  [ -e "$BACKUP" ] && BACKUP="$BACKUP-$$"
  cp -p "$CONFIG_YAML" "$BACKUP"
  log "backed up config -> $BACKUP"
else
  die "$CONFIG_YAML not found"
fi

# ── 2. curator LLM consolidation every 24h ───────────────────────────────────
OUT="$(PYTHONPATH="$REPO_ROOT" "$PY" -m factory.memory.dreaming.hermes_config enable "$CONFIG_YAML" "$CURATOR_STATE")" \
  || die "curator config edit failed (backup: $BACKUP)"
log "$OUT"

# ── 3. Hermes cron job (create only if absent) ───────────────────────────────
mkdir -p "$HERMES_HOME/scripts" "$HERMES_HOME/logs"
cat > "$WRAPPER" <<EOF
#!/bin/bash
exec bash '$SCRIPT_DIR/dreaming-cron.sh'
EOF
chmod 755 "$WRAPPER"

LIST="$("$HERMES_BIN" cron list --all 2>&1)" || die "hermes cron list failed: $LIST"
if printf '%s\n' "$LIST" | grep -Eq "(Name:[[:space:]]*|[[:space:]]|^)$JOB_NAME([[:space:]]|$)"; then
  log "cron job '$JOB_NAME' already exists; not creating another"
else
  CREATE_OUT="$("$HERMES_BIN" cron create "$SCHEDULE" --name "$JOB_NAME" --no-agent \
      --script "$JOB_NAME.sh" --deliver local 2>&1)" \
    || die "hermes cron create failed: $CREATE_OUT"
  log "created cron job '$JOB_NAME' ($SCHEDULE, Hermes timezone — must be America/Los_Angeles)"
fi

# ── 4. restart hint ──────────────────────────────────────────────────────────
log "done. To load the curator change, restart the gateway yourself:"
log "  $HERMES_BIN gateway restart"
