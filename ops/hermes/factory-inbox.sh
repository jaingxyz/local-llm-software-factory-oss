#!/bin/bash
# factory-inbox.sh — Hermes decision inbox (Card 29; see docs/hermes-inbox.md).
# Usage: factory-inbox.sh validate <file> | submit <file> | process | status
#   validate  check a decision file (schema + card names) without applying it
#   submit    validate, then copy it atomically into ~/.hermes/handoffs/inbox/
#   process   process the inbox now (the 5-min orchestrator tick does this anyway)
#   status    show waiting files and the inbox queue
# Decision files are data only (release/hold/order/rebase_to/priority); nothing in them is ever run.
set -u
PY="${PY:-$HOME/.venvs/factory/bin/python}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -d "$SCRIPT_DIR/../../factory" ]; then
  REPO_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
else
  REPO_DIR="${REPO_DIR:-$HOME/code/local-llm-software-factory}"
fi
export PYTHONPATH="$REPO_DIR:${PYTHONPATH:-}"
exec "$PY" -m factory.inbox "$@"
