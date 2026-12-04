#!/usr/bin/env bash
# Thin wrapper for factory-auto-recover (card 21).
# Usage: scripts/factory-auto-recover.sh [--card ID] [--round N]
#        [--engine hermes] [--status STATUS] [--jobs-dir J] ...
#
# Called by orchestrator (factory-job.sh) in stall/fin paths.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

PY="${PY:-$HOME/.venvs/factory/bin/python}"
export PYTHONPATH="$REPO_ROOT:${PYTHONPATH:-}"

cd "$REPO_ROOT"
exec "$PY" -m factory.runner.auto_recovery "$@"
