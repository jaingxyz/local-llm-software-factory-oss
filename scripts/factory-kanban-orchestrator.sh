#!/bin/bash
# factory-kanban-orchestrator.sh — thin wrapper for factory kanban orchestrator.
# Uses atomic mkdir locking, always exits 0.
set -u

LOCK="${TMPDIR:-/tmp}/factory-kanban-orchestrator.lock"

# Atomic lock acquisition using mkdir
if ! mkdir "$LOCK.d" 2>/dev/null; then
  # Check for stale lock. The window must outlast one intake plan_gate tick
  # (up to three local plan writes at PLAN_WRITER_TIMEOUT_S plus Claude grills).
  if [ -n "$(find "$LOCK.d" -maxdepth 0 -mmin +25 2>/dev/null)" ]; then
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

# Memory-pressure detector (docs/oom-guard.md): logs pressure, posts one de-duplicated check-in and
# runs the guarded model-server restart when it is due. Never fails the tick (rc 0 always).
"$PY" -m factory.memory_pressure tick

# Hermes maintenance pause (docs/oom-guard.md): rc 6 = a maintenance job holds the lock, so this
# tick starts nothing. Once it is released, rounds deferred meanwhile are re-queued here.
"$PY" -m factory.maintenance.lock check
if [ $? -eq 6 ]; then
  echo "factory-kanban-orchestrator: Hermes maintenance running; tick skipped" >&2
  exit 0
fi

# factory-91 (docs/oom-guard.md): memory pause/resume check first. rc 6 = the factory is paused for
# low memory: this tick starts nothing (it resumes by itself and re-queues pending rounds once
# headroom returns). Any other rc (flag off, error) => the orchestrator runs as before.
"$PY" -m factory.runner.memory_degrade tick
if [ $? -eq 6 ]; then
  echo "factory-kanban-orchestrator: memory pause active; tick skipped" >&2
  exit 0
fi

"$PY" -m factory.kanban.orchestrator "$@"

exit 0
