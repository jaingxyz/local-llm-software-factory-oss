#!/bin/bash
# factory-idle-watchdog.sh — Hermes cron (every 5m, no agent) for the factory-74 idle-queue watchdog.
# Read-only: pings once per idle episode (factory-report.sh needs-action) when the inbox queue has
# cards but nothing has run for >20 min. Never starts or kills a card. Silent unless it pings.
# Rollback: cancel the Hermes cron "factory-idle-watchdog" and delete ~/.hermes/scripts/factory-idle-watchdog.sh.
set -u

LOCK="${TMPDIR:-/tmp}/factory-idle-watchdog.lock"
if ! mkdir "$LOCK.d" 2>/dev/null; then
  if [ -n "$(find "$LOCK.d" -maxdepth 0 -mmin +10 2>/dev/null)" ]; then
    rmdir "$LOCK.d" 2>/dev/null && mkdir "$LOCK.d" 2>/dev/null || exit 0
  else
    exit 0
  fi
fi
trap 'rmdir "$LOCK.d" 2>/dev/null' EXIT

PY="${PY:-$HOME/.venvs/factory/bin/python}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -d "$SCRIPT_DIR/../factory" ]; then
  REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
else
  REPO_DIR="${REPO_DIR:-$HOME/code/local-llm-software-factory}"
fi
export PYTHONPATH="$REPO_DIR:${PYTHONPATH:-}"

"$PY" -m factory.kanban.idle_watchdog "$@"
exit 0
