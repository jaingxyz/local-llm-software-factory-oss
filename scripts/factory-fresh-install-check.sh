#!/usr/bin/env bash
# Fresh-install e2e gate for the OSS export (live; talks to the already-running local model server).
#
# Exports the tree with the OSS export pipeline (dry-run artifact, never pushed), clones it into an
# isolated directory with no private host config, secrets or repos.yaml, runs that tree's own
# ops/install.sh under a throw-away HOME (stub hermes/brew/launchctl), then lets the fresh install
# plan, build, review and merge a tiny to-do web app on the local model. It passes only when the app's
# own tests pass AND an HTTP smoke check loads its pages. The result is recorded against the exported
# tree hash; the export pipeline refuses an export whose tree failed, and treats it as
# publication-ready only after a pass recorded in the last 7 days (python -m factory.fresh_install).
#
# Usage: scripts/factory-fresh-install-check.sh [--work DIR] [--repo PATH] [--base REF] [--dry-run]
#   FACTORY_MODEL_BASE (default http://127.0.0.1:8000/v1, loopback only), FACTORY_MODEL_ID (default: what the server lists)
#
# Model server invariant: this check only reads GET /v1/models and POSTs chat completions. It never
# kills, starts, restarts or reconfigures :8000 or any co-host model, and never calls launchctl.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK=""
REPO="$REPO_ROOT"
BASE="main"
DRY_RUN=0
usage() { sed -n '12,13p' "$0" | sed 's/^# \{0,1\}//'; }
while [ $# -gt 0 ]; do
  case "$1" in
    --work) [ $# -ge 2 ] || { usage >&2; exit 2; }; WORK="$2"; shift 2 ;;
    --repo) [ $# -ge 2 ] || { usage >&2; exit 2; }; REPO="$2"; shift 2 ;;
    --base) [ $# -ge 2 ] || { usage >&2; exit 2; }; BASE="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "fresh-install check: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

. "$REPO_ROOT/ops/lib/toolchain.sh"
PY="$(factory_python)" || { echo "fresh-install check: no usable python (set FACTORY_PYTHON)" >&2; exit 1; }

if [ "$DRY_RUN" -eq 1 ]; then
  echo "fresh-install check [DRY RUN]: would export $REPO at $BASE (no push), install it in an isolated dir"
  echo "fresh-install check [DRY RUN]: would run the to-do app job against ${FACTORY_MODEL_BASE:-http://127.0.0.1:8000/v1}"
  echo "fresh-install check [DRY RUN]: nothing was created and the model server was not contacted"
  exit 0
fi

args=(run --repo "$REPO" --base "$BASE")
if [ -n "$WORK" ]; then args+=(--work "$WORK"); fi
cd "$REPO_ROOT"
PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}" exec "$PY" -m factory.fresh_install "${args[@]}"
