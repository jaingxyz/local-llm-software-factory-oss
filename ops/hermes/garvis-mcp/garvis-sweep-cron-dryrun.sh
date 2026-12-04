#!/bin/bash
# garvis-sweep-cron-dryrun.sh — Hermes cron entry point for garvis-sweep.sh.
# Mode: DRY-RUN (first deployment: logs what would be deleted; no queue, no deletes)
#
# PROPOSED — not installed.  `hermes cron create --script` only accepts
# scripts under ~/.hermes/scripts/ and passes no arguments, so the sweep
# mode is fixed by which wrapper is copied there:
#
#   cp ops/hermes/garvis-mcp/garvis-sweep-cron-dryrun.sh ~/.hermes/scripts/
#
# With --no-agent, Hermes delivers this script's stdout (the sweep digest)
# verbatim; empty stdout = silent.
set -euo pipefail
FACTORY_ROOT="${GARVIS_FACTORY_ROOT:-$HOME/code/local-llm-software-factory}"
exec bash "$FACTORY_ROOT/ops/hermes/garvis-sweep.sh" --dry-run
