#!/usr/bin/env bash
# factory-status: plain-language factory status lines (memory pressure, the last automatic model-server
# restart, a Hermes maintenance pause). Read-only; see docs/oom-guard.md.
set -euo pipefail
PY="${PY:-$HOME/.venvs/factory/bin/python}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
export PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}"
"$PY" -m factory.memory_pressure status "$@"
# Installed vs main: in sync, pending (waiting for idle) or drift, plus any needs-manual-install components.
"$PY" -m factory.self_install status --repo "$REPO_DIR" || echo "Installed vs main: unknown."
# Local rounds of the last 7 days: productive vs empty by cause (status files), and whether the :18000 proxy
# still runs memory-admission code older than the pressure-aware swap rule (needs a manual reload; never automatic).
"$PY" -m factory.runner.memory_degrade local-rounds || echo "local rounds 7d: unknown."
"$PY" -m factory.runner.memory_admission status-line || true
# The one global run line across every board: what runs now, each queued card's place and why it waits.
"$PY" -m factory.kanban.board_order status || echo "run line: unknown."
