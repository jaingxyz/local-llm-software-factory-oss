#!/bin/bash
# garvis-sweep-cron-live.sh — Hermes cron entry point for garvis-sweep.sh.
# Mode: LIVE (deletes approved entries; run only after the dry-run job was validated)
#
# PROPOSED — not installed.  `hermes cron create --script` only accepts
# scripts under ~/.hermes/scripts/ and passes no arguments, so the sweep
# mode is fixed by which wrapper is copied there:
#
#   cp ops/hermes/garvis-mcp/garvis-sweep-cron-live.sh ~/.hermes/scripts/
#
# With --no-agent, Hermes delivers this script's stdout (the sweep digest)
# verbatim; empty stdout = silent.
set -euo pipefail
FACTORY_ROOT="${GARVIS_FACTORY_ROOT:-$HOME/code/local-llm-software-factory}"
exec bash "$FACTORY_ROOT/ops/hermes/garvis-sweep.sh"
