#!/bin/bash
# factory-kanban-orchestrator.sh — thin wrapper for factory kanban orchestrator.
# Uses atomic mkdir locking, always exits 0.
set -u

LOCK="${TMPDIR:-/tmp}/factory-kanban-orchestrator.lock"

PY="${PY:-$HOME/.venvs/factory/bin/python}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -d "$SCRIPT_DIR/../factory" ]; then
  REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
else
  REPO_DIR="${REPO_DIR:-$HOME/code/local-llm-software-factory}"
fi

export PYTHONPATH="$REPO_DIR:${PYTHONPATH:-}"

# A tick that finds the lock held (e.g. an intake plan gate pass running) still applies waiting
# inbox decisions, so the inbox never waits on a gate pass. process_inbox has its own lock.
inbox_only() {
  "$PY" -m factory.inbox process >/dev/null 2>&1 || true
  exit 0
}

# Atomic lock acquisition using mkdir
if ! mkdir "$LOCK.d" 2>/dev/null; then
  # Check for stale lock. The window must outlast one intake plan_gate tick: up to
  # DEFAULT_PLAN_ROUND_CAP (6) rounds, each one local plan write (PLAN_WRITER_TIMEOUT_S, 300s)
  # plus one Claude grill (CLAUDE_TIMEOUT_S, 120s) = 6 x 420s = 42 min. 60 min leaves margin.
  # tests/test_plan_gate.py checks this window against those constants.
  if [ -n "$(find "$LOCK.d" -maxdepth 0 -mmin +60 2>/dev/null)" ]; then
    rmdir "$LOCK.d" 2>/dev/null && mkdir "$LOCK.d" 2>/dev/null || inbox_only
  else
    inbox_only
  fi
fi

trap 'rmdir "$LOCK.d" 2>/dev/null' EXIT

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
