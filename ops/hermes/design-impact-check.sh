#!/usr/bin/env bash
# design-impact-check.sh — factory-97 per-PR design-impact gate.
#
# Usage:
#   bash ops/hermes/design-impact-check.sh [--base REF] [--head REF]
#       [--files-file F] [--messages-file F] [--body-file F]
#       [--diff-file F] [--plan-file F] [--plan-mode enforce|advisory]
#
# A PR passes when it either touches a file under docs/design/ or carries a
# one-line `Design impact: none — <reason>` in its PR body (--body-file) or in
# a commit message being merged (BASE..HEAD, or --messages-file).
# A design-doc change must also update the Current plan section in
# docs/design/factory-design-consolidated.md, or carry
# `Plan update: none — <reason>`. --plan-mode advisory (the CLI default, also
# FACTORY_PLAN_UPDATE_GATE) warns on a plan miss and exits 0; enforce refuses.
# Details: docs/docs-code-drift.md, factory/docs/design_impact.py.
#
# Exit codes:
#   0 — OK: docs/design/ touched (and plan section or exemption, or advisory
#       warning), or a valid Design-impact exemption line is present.
#   1 — Usage error (factory python not found, bad args, git failed).
#   2 — No docs/design/ change and no valid exemption line, or (enforce mode)
#       a design touch with no Current plan update and no plan exemption.
#
# This script does NOT edit any files and makes no network calls. It
# complements ops/hermes/docs-drift-check.sh (factory-55b); it does not
# replace it.

set -euo pipefail

R="$(cd "$(dirname "$0")/../../" && pwd)"
PY="${FACTORY_PYTHON:-$HOME/.venvs/factory/bin/python}"

if [ ! -x "$PY" ]; then
  echo "Error: factory python not found: $PY (set FACTORY_PYTHON)" >&2
  exit 1
fi

# Run in the caller's cwd (the git range is resolved there); load factory from this checkout.
PYTHONPATH="$R${PYTHONPATH:+:$PYTHONPATH}" exec "$PY" -m factory.docs.cli design-impact "$@"
