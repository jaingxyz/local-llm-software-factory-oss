#!/usr/bin/env bash
# dreaming-cron.sh — one attempt of the nightly garvis-dreaming job.
#
# Scheduled by enable-dreaming.sh as the Hermes cron job `garvis-dreaming`
# with schedule "0,30 3-5 * * *" (Hermes timezone, America/Los_Angeles):
# an attempt every 30 min from 03:00 to 05:30.  That is the bounded retry —
# no attempt sleeps (Hermes caps a script at 3600s).
#
# Each attempt runs `python -m factory.memory.dreaming.job`, which applies the
# idle gate (same checks as the orchestrator tick + round locks) and the
# class-P local-endpoint check.  Its exit code drives this script:
#   0 ran            -> mark tonight done, ack "dreaming-done"
#   2 busy           -> retry at the next slot; on the last slot log
#                       "skipped: busy", mark done, ack "dreaming-skipped"
#   3 skipped other  -> mark done, ack "dreaming-skipped" (no retry)
#   * error          -> ack "dreaming-failed", exit 1 (next slot retries)
# Never kills anything.
#
# Env overrides (tests): HERMES_HOME, GARVIS_MEMORY_ROOT, GARVIS_VENV_PYTHON,
#   FACTORY_REPORT, DREAMING_CLOCK (HH:MM, LA time).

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
PY="$(factory_python)" || { echo "dreaming-cron: no usable Python (set FACTORY_PYTHON or GARVIS_VENV_PYTHON)" >&2; exit 1; }
FACTORY_REPORT="${FACTORY_REPORT:-$HERMES_HOME/bin/factory-report.sh}"
LOG_FILE="$HERMES_HOME/logs/dreaming.log"
ERR_FILE="$HERMES_HOME/logs/dreaming-err.log"
STATE_DIR="$HERMES_HOME/logs/dreaming-state"
LAST_SLOT_MIN=$((5 * 60 + 30))   # 05:30 LA is the last attempt
FIRST_SLOT_MIN=$((3 * 60))

mkdir -p "$HERMES_HOME/logs" "$STATE_DIR"

log() { echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] $*" >> "$LOG_FILE"; }
ack() {
  # ack <event> <summary>; best effort, never fails the job
  if [ -x "$FACTORY_REPORT" ]; then
    "$FACTORY_REPORT" garvis-dreaming "$1" "$2" >/dev/null 2>&1 || true
  else
    log "factory-report.sh not found at $FACTORY_REPORT; ack skipped ($1)"
  fi
}

TODAY="$(TZ=America/Los_Angeles date +%F)"
CLOCK="${DREAMING_CLOCK:-$(TZ=America/Los_Angeles date +%H:%M)}"
NOW_MIN=$((10#${CLOCK%%:*} * 60 + 10#${CLOCK##*:}))
DONE="$STATE_DIR/$TODAY.done"

if [ -f "$DONE" ]; then
  exit 0   # tonight already ran or was given up; later slots are no-ops
fi

log "attempt at $CLOCK LA"
OUT="$(cd "$REPO_ROOT" && PYTHONPATH="$REPO_ROOT" "$PY" -m factory.memory.dreaming.job 2>>"$ERR_FILE")" && RC=0 || RC=$?
log "job rc=$RC: $OUT"

case "$RC" in
  0)
    echo "$OUT" > "$DONE"
    log "completed"
    ack dreaming-done "$OUT"
    echo "$OUT"
    ;;
  2)
    if [ "$NOW_MIN" -ge "$LAST_SLOT_MIN" ] || [ "$NOW_MIN" -lt "$FIRST_SLOT_MIN" ]; then
      echo "skipped: busy" > "$DONE"
      log "skipped: busy"
      ack dreaming-skipped "skipped: busy ($OUT)"
      echo "skipped: busy"
    else
      log "busy; retrying at the next 30-min slot"
    fi
    ;;
  3)
    echo "$OUT" > "$DONE"
    log "skipped: $OUT"
    ack dreaming-skipped "$OUT"
    echo "$OUT"
    ;;
  *)
    log "failed rc=$RC"
    ack dreaming-failed "rc=$RC $OUT (see $ERR_FILE)"
    echo "dreaming failed rc=$RC"
    exit 1
    ;;
esac
exit 0
