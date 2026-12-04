#!/usr/bin/env bash
# docs-drift-check.sh — Verify docs↔code alignment.
#
# Usage:
#   ops/hermes/docs-drift-check.sh
#
# Checks (details: docs/docs-code-drift.md, factory/docs/drift.py):
#   (a) config/factory-flags.yaml vs the flags table in
#       docs/design/flags-and-kill-switch.md (rows, allowed values, current).
#   (b) factory-job.sh line refs in docs/design/review-and-merge.md still
#       point at their pinned anchor text (JOB_LINE_PINS).
#   (c) factory-55a material design claims still hold (DESIGN_CLAIMS).
#
# Exit codes:
#   0 — OK: no material drift.
#   1 — Usage error (factory python not found).
#   2 — Material drift detected (or file not found).
#
# This script does NOT edit any files. It is a read-only verification tool.

set -euo pipefail

R="$(cd "$(dirname "$0")/../../" && pwd)"
PY="${FACTORY_PYTHON:-$HOME/.venvs/factory/bin/python}"

if [ ! -x "$PY" ]; then
  echo "Error: factory python not found: $PY (set FACTORY_PYTHON)" >&2
  exit 1
fi

cd "$R"
exec "$PY" -m factory.docs.cli check
