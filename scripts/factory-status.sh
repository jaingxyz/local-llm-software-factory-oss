#!/usr/bin/env bash
# factory-status: plain-language factory status lines (memory pressure, the last automatic model-server
# restart, a Hermes maintenance pause). Read-only; see docs/oom-guard.md.
set -euo pipefail
PY="${PY:-$HOME/.venvs/factory/bin/python}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
export PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}"
exec "$PY" -m factory.memory_pressure status "$@"
