#!/bin/bash
# ops/tuning/promote-adapter.sh — Promote a LoRA adapter.
#
# Usage: bash ops/tuning/promote-adapter.sh [--force] <adapter-id>
#
# Rapid-MLX has no --adapter-path, so promotion swaps :8000 to the adapter's
# fused model copy ($FUSED_MODELS_DIR/<adapter-id>, built by mlx_lm.fuse; the
# base model is never modified).  This script:
#   1. Verifies the adapter exists and is valid
#   2. Stops at "candidate ready" on the first promotion unless --force
#   3. Checks the rapid-mlx binary the LaunchAgent runs (fails closed, plist
#      untouched)
#   4. Uses the fused copy the LoRA job evaluated, or fuses one now (fails
#      closed on a failed fuse, plist untouched)
#   5. Stops any candidate server, records the model :8000 serves now (for
#      rollback), switches the configured LaunchAgent (serve_launchagent_label) to the
#      fused copy and reloads it (bootout, wait for teardown, bootstrap)
#   6. Checks health and that the RUNNING server shows the adapter; on any
#      failure the previous plist is restored and reloaded
#   7. Records the promotion and notifies the maintainer via factory-report.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../../" && pwd)"
# shellcheck source=serve-lib.sh
. "$SCRIPT_DIR/serve-lib.sh"
KB_ROOT="${KB_MEMORY_ROOT:-${GARVIS_MEMORY_ROOT:-$HOME/code/garvis-memory}}"
REPORTS_DIR="$KB_ROOT/reports"
STATE_DIR="$REPORTS_DIR"
STATE_FILE="$REPORTS_DIR/lora-promotion-state.json"
PORT=8000

REPORT_BIN="${FACTORY_REPORT:-${HOME}/.hermes/bin/factory-report.sh}"
if [ ! -f "$REPORT_BIN" ]; then
    REPORT_BIN="factory-report.sh"
fi

PY="$(factory_python)" || { echo "Error: no usable Python (set FACTORY_PYTHON or GARVIS_VENV_PYTHON)" >&2; exit 1; }

# Parse --force flag (first positional arg may be --force)
FORCE=0
ADAPTER_ID=""
for arg in "$@"; do
    if [ "$arg" = "--force" ]; then
        FORCE=1
    else
        ADAPTER_ID="$arg"
    fi
done

if [ -z "$ADAPTER_ID" ]; then
    echo "Usage: $0 [--force] <adapter-id>" >&2
    exit 1
fi

# Validate adapter ID against expected pattern (prevents injection)
if ! echo "$ADAPTER_ID" | grep -qE '^adapter-[0-9]{8}-[0-9]+$'; then
    echo "Error: adapter '$ADAPTER_ID' not found (invalid adapter ID format, expected adapter-YYYYMMDD-N)." >&2
    exit 1
fi

# Check if the adapter exists
# Adapters live under <adapters>/<base slug>/<id> (older ones flat in <adapters>/<id>).
ADAPTERS_BASE="${FACTORY_LORA_ADAPTERS_DIR:-$HOME/.cache/factory-lora/adapters}"
if ! ADAPTER_DIR="$(cd "$REPO_ROOT" && PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}" \
    "$PY" -m factory.tuning.job adapter-path "$ADAPTER_ID" 2>/dev/null)" || [ ! -d "$ADAPTER_DIR" ]; then
    echo "Error: adapter directory not found for $ADAPTER_ID under $ADAPTERS_BASE" >&2
    exit 1
fi
# An adapter is only served on the base it was trained on.
if ! BASE_WHY="$(cd "$REPO_ROOT" && PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}" \
    "$PY" -m factory.tuning.job base-ok "$ADAPTER_ID" 2>/dev/null)"; then
    echo "Error: refusing to promote $ADAPTER_ID: $BASE_WHY" >&2
    exit 1
fi
echo "Base gate: $BASE_WHY"
FUSED_DIR="$FUSED_MODELS_DIR/$ADAPTER_ID"

# factory-66: never serve an adapter as the default unless its recorded eval
# beat the baseline (and it was never rolled back).  --force does not bypass.
if ! EVAL_WHY="$(cd "$REPO_ROOT" && KB_MEMORY_ROOT="$KB_ROOT" GARVIS_MEMORY_ROOT="$KB_ROOT" \
    PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}" "$PY" -m factory.tuning.job eval-ok "$ADAPTER_ID" 2>/dev/null)"; then
    echo "Error: refusing to promote $ADAPTER_ID: ${EVAL_WHY:-no recorded eval beats the baseline}" >&2
    exit 1
fi
echo "Eval gate: $EVAL_WHY"

# Check if this is the first promotion using argv passing
HAS_PRIOR=$("$PY" -c '
import json, os, sys
state_path = sys.argv[1]
if os.path.exists(state_path):
    try:
        data = json.loads(open(state_path, encoding="utf-8").read())
        print("yes" if data.get("promotions") else "no")
    except Exception:
        print("no")
else:
    print("no")
' "$STATE_FILE")

if [ "$HAS_PRIOR" = "no" ]; then
    echo "First promotion: candidate ready for approval."
    echo "Adapter: $ADAPTER_ID"
    echo "Review the adapter at: $ADAPTER_DIR"
    if [ "$FORCE" -eq 1 ]; then
        echo "Force-approved by operator. Recording promotion."
    else
        echo "To approve, run: $0 --force $ADAPTER_ID"
        # Notify the maintainer
        "$REPORT_BIN" "factory-38-qwen-lora-tuning" "lora-candidate-ready" \
            "adapter=$ADAPTER_ID candidate ready for approval" 2>/dev/null || true
        exit 0
    fi
fi

# Update LaunchAgent plist args and reload via launchctl (no nohup / no second server)
LA_DIR="${LA_DIR:-${LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}}"
PLIST="$LA_DIR/$LABEL.plist"   # LABEL: serve_launchagent_label in config/lora.yaml

# Fail closed before touching the plist.
require_rapid_mlx_bin
if [ ! -f "$FUSED_DIR/.fused-ok" ]; then
    echo "No fused copy at $FUSED_DIR; fusing $ADAPTER_ID (mlx_lm.fuse)."
    if ! (cd "$REPO_ROOT" && "$PY" -m factory.tuning.job fuse "$ADAPTER_ID"); then
        echo "Error: fusing the adapter failed; the plist is left unchanged." >&2
        exit 1
    fi
    if [ ! -f "$FUSED_DIR/.fused-ok" ]; then
        echo "Error: fusing the adapter failed (no fused copy at $FUSED_DIR); the plist is left unchanged." >&2
        exit 1
    fi
fi

# Free the candidate's memory before reloading :8000.
stop_candidate || exit 1

OLD_MODEL="$(current_model)"
case "$OLD_MODEL" in
    "$FUSED_MODELS_DIR"/*) ;;
    *) [ -n "$(serving_state_get base_model)" ] || serving_state_set base_model "${OLD_MODEL:-$BASE_SERVE_MODEL}" ;;
esac

backup_plist
rewrite_plist "$FUSED_DIR"
reload_service || fail_and_restore "reload of the LaunchAgent failed."
wait_healthy || fail_and_restore "server not healthy on :$PORT after promoting $ADAPTER_ID."
serving_adapter "$ADAPTER_ID" \
    || fail_and_restore "server healthy on :$PORT but /v1/models and running args do not show adapter $ADAPTER_ID."
drop_backup
if [ -n "$OLD_MODEL" ] && [ "$OLD_MODEL" != "$FUSED_DIR" ]; then
    serving_state_set previous_model "$OLD_MODEL"
fi
serving_state_set current_model "$FUSED_DIR"
(cd "$REPO_ROOT" && PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}" "$PY" -m factory.tuning.job record-base) || true

# Record the promotion ONLY after healthy serve and verification
"$PY" -c '
import json, os, sys
from datetime import datetime, timezone

state_path = sys.argv[1]
adapter_id = sys.argv[2]

data = {}
if os.path.exists(state_path):
    try:
        data = json.loads(open(state_path, encoding="utf-8").read())
    except Exception as e:
        sys.stderr.write(f"Warning: reading existing state file failed: {e}\n")

if "promotions" not in data:
    data["promotions"] = []

data["promotions"].append({
    "adapter_id": adapter_id,
    "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
})

os.makedirs(os.path.dirname(state_path), exist_ok=True)
with open(state_path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
print(f"Promoted: {adapter_id}")
' "$STATE_FILE" "$ADAPTER_ID"

echo "Adapter $ADAPTER_ID serving on :$PORT (fused model $FUSED_DIR; previous: ${OLD_MODEL:-none})."

# Notify
"$REPORT_BIN" "factory-38-qwen-lora-tuning" "lora-promoted" \
    "adapter=$ADAPTER_ID promoted" 2>/dev/null || true

echo "Adapter $ADAPTER_ID promoted successfully."
