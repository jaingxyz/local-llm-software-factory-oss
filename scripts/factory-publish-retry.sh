#!/bin/bash
# factory-publish-retry.sh — Hermes cron (every 10m, no agent) for the factory-94 publish retrier
# (docs/github-outage.md). Runs as a Hermes cron so gh/git get the desktop keychain credentials, like
# factory-merge-pr.sh. One pass: probe GitHub; if reachable, push / open PRs / run factory-merge-pr.sh for
# <card>.pending-publish cards in queue order; if not, record the outage (one needs-action per outage).
# Idempotent; its own lock (jobs/publish-retry.lock.d) keeps passes from overlapping. Always exits 0.
# Rollback: cancel the Hermes cron "factory-publish-retry" and delete ~/.hermes/scripts/factory-publish-retry.sh.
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
LOG="$HOME/.hermes/handoffs/jobs/publish-retry.log"
mkdir -p "$(dirname "$LOG")"
"$PY" -m factory.publish retry "$@" >>"$LOG" 2>&1
exit 0
