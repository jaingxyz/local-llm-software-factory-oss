#!/bin/bash
# factory-vm-headless.sh [vm] — start a Tart VM headless through the discard-only supervisor
# (ops/vm/offline_vm_supervisor.py), unless it is already running. Never starts a second copy.
#
#   vm   Tart VM name (default factory-isolated-macos).
#
# "Already running" means a process whose argv is `<…/>tart run … <vm>` with <vm> as the whole last
# token, or a supervisor started with `--vm <vm>`. Exact token match only: a clone such as
# factory-isolated-macos-initialized or factory-isolated-macos-test does NOT count as the factory VM.
#
# Env: FACTORY_PYTHON (default python3), FACTORY_TART (passed through to the supervisor).
# Exit: 0 already running (or the supervisor's exit code), 2 bad VM name, 127 supervisor missing.
set -euo pipefail

VM="${1-factory-isolated-macos}"
if [ "$#" -gt 1 ]; then
  echo "usage: factory-vm-headless.sh [vm]" >&2
  exit 2
fi
if ! [[ "$VM" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]; then
  echo "factory-vm-headless: invalid VM name" >&2
  exit 2
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SUPERVISOR="$HERE/offline_vm_supervisor.py"
PY="${FACTORY_PYTHON:-python3}"

vm_running() {
  # One argv per line; split on whitespace (VM names never contain spaces).
  ps -axo args= 2>/dev/null | awk -v vm="$1" '
    {
      hit = 0
      if ($NF == vm) {
        for (i = 2; i < NF; i++) if ($i == "run" && $(i-1) ~ /(^|\/)tart$/) hit = 1
      }
      for (i = 1; i < NF; i++) {
        if ($i ~ /(^|\/)offline_vm_supervisor\.py$/) {
          for (j = i + 1; j < NF; j++) if ($j == "--vm" && $(j+1) == vm) hit = 1
        }
      }
      if (hit) found = 1
    }
    END { exit found ? 0 : 1 }'
}

if vm_running "$VM"; then
  echo "factory-vm-headless: $VM already running; not starting a second copy"
  exit 0
fi
if [ ! -f "$SUPERVISOR" ]; then
  echo "factory-vm-headless: supervisor missing: $SUPERVISOR" >&2
  exit 127
fi
exec "$PY" "$SUPERVISOR" --vm "$VM"
