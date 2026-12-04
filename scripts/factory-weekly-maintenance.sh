#!/bin/bash
# factory-weekly-maintenance.sh — Hermes cron (0 4 * * 0, Sunday 04:00, no agent) for the factory-139 weekly
# branch/worktree maintenance (factory/maintenance/weekly.py). Runs as a Hermes cron so gh/git get the desktop
# keychain credentials, like factory-publish-retry.sh.
# REPORT ONLY: the cron runs a dry-run (it writes a backup list and prints what would be pruned; it deletes
# nothing). Pruning needs a manual run:  python -m factory.maintenance.weekly --apply
# The same run (-b, factory/maintenance/housekeeping.py) also reports which old logs/backups it would archive,
# runs the read-only dependency audit, and writes jobs/weekly-maintenance-status.json plus a factory-report line.
# TODO(factory-139-weekly-maintenance-b or a follow-up): decide whether the cron itself may prune.
# The module takes its own lock (jobs/weekly-maintenance.lock.d). Always exits 0.
# Rollback: hermes cron remove factory-weekly-maintenance; delete ~/.hermes/scripts/factory-weekly-maintenance.sh.
set -u
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH" GH_PROMPT_DISABLED=1 GIT_TERMINAL_PROMPT=0
PY="${PY:-$HOME/.venvs/factory/bin/python}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -d "$SCRIPT_DIR/../factory" ]; then
  REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
else
  REPO_DIR="${REPO_DIR:-$HOME/code/local-llm-software-factory}"
fi
export PYTHONPATH="$REPO_DIR:${PYTHONPATH:-}"
LOG="$HOME/.hermes/handoffs/jobs/weekly-maintenance.log"
mkdir -p "$(dirname "$LOG")"
"$PY" -m factory.maintenance.weekly >>"$LOG" 2>&1
exit 0
