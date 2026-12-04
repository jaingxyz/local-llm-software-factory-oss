#!/bin/bash
# factory-stall-escalate.sh — Hermes cron (every 5m, no agent) for the factory-86 stall escalation.
# Read-only: posts one "escalation" (factory-report.sh) per stall reason per 60 min once the factory has
# made no progress for stall_escalation_minutes (15), and "escalation-resolved" when it clears.
# Never starts, kills or requeues anything. Silent unless it posts. docs/stall-escalation.md
# Rollback: cancel the Hermes cron "factory-stall-escalate" and delete ~/.hermes/scripts/factory-stall-escalate.sh.
set -u

LOCK="${TMPDIR:-/tmp}/factory-stall-escalate.lock"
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

"$PY" -m factory.runner.stall_escalate "$@"
exit 0
