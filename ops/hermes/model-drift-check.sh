#!/usr/bin/env bash
# model-drift-check.sh — Verify Hermes config matches the factory model registry.
#
# Usage:
#   ops/hermes/model-drift-check.sh [HERMES_CONFIG_PATH]
#
# When HERMES_CONFIG_PATH is not provided, defaults to ~/.hermes/config.yaml.
# When the factory model_registry flag is off (default), compares against
# the DIRECT endpoint (http://localhost:8000/v1; 127.0.0.1 and localhost
# compare equal).  When on, compares against the registry-resolved endpoint.
#
# Environment:
#   FACTORY_PYTHON — interpreter to use (default ~/.venvs/factory/bin/python).
#
# Exit codes:
#   0 — OK: Hermes config matches the resolved endpoint.
#   1 — Usage error (Hermes config or factory python not found).
#   2 — Drift detected, or the config/registry could not be read
#       (from python -m factory.model.cli check-hermes).
#
# This script does NOT edit ~/.hermes/config.yaml or any live runner scripts.
# It is a read-only verification tool.

set -euo pipefail

R="$(cd "$(dirname "$0")/../../" && pwd)"
HERMES_CONFIG="${1:-$HOME/.hermes/config.yaml}"
PY="${FACTORY_PYTHON:-$HOME/.venvs/factory/bin/python}"

if [ ! -f "$HERMES_CONFIG" ]; then
  echo "Error: Hermes config not found: $HERMES_CONFIG" >&2
  exit 1
fi
if [ ! -x "$PY" ]; then
  echo "Error: factory python not found: $PY (set FACTORY_PYTHON)" >&2
  exit 1
fi
HERMES_CONFIG="$(cd "$(dirname "$HERMES_CONFIG")" && pwd)/$(basename "$HERMES_CONFIG")"

cd "$R"
exec "$PY" -m factory.model.cli check-hermes "$HERMES_CONFIG"
