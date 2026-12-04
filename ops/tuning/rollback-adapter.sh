#!/bin/bash
# ops/tuning/rollback-adapter.sh — Put :8000 back on the base model (one command).
#
# Usage: bash ops/tuning/rollback-adapter.sh [<adapter-id> | --previous]
#
#   (no argument)   serve the base model (the model :8000 served before the
#                   first promotion; default: the configured serve_model)
#   --previous      serve the model :8000 served before the last switch
#   <adapter-id>    serve that adapter's fused copy ($FUSED_MODELS_DIR/<id>)
#
# This script:
#   1. Stops the candidate server (if this tooling started one)
#   2. Validates the target (adapter ID / fused copy / recorded previous model)
#   3. Rewrites the com.example.rapidmlx LaunchAgent model argument (keeping
#      --no-spec-decode, --context-length from the plist (or serve_context_length); any --adapter-path is dropped)
#   4. Reloads via launchctl bootout, wait for teardown, bootstrap
#   5. Waits for health (35B load) and checks the RUNNING server state;
#      on failure the previous plist is restored and reloaded
#   6. Notifies via factory-report.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=serve-lib.sh
. "$SCRIPT_DIR/serve-lib.sh"
REPORT_BIN="${FACTORY_REPORT:-${HOME}/.hermes/bin/factory-report.sh}"
if [ ! -f "$REPORT_BIN" ]; then
    REPORT_BIN="factory-report.sh"
fi

KB_ROOT="${KB_MEMORY_ROOT:-${GARVIS_MEMORY_ROOT:-$HOME/code/garvis-memory}}"
STATE_DIR="$KB_ROOT/reports"
PORT=8000
LA_DIR="${LA_DIR:-${LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}}"
PLIST="$LA_DIR/$LABEL.plist"   # LABEL: serve_launchagent_label in config/lora.yaml

ARG="${1:-}"
ADAPTER_ID=""
case "$ARG" in
    "")
        # The configured base (serve_model in config/lora.yaml), not the model recorded at the first
        # promotion: after a model swap that record would put the old base back on :8000.
        TARGET="$BASE_SERVE_MODEL"
        # Config unreadable and nothing configured: fall back to the model recorded at the first promotion.
        [ -n "$TARGET" ] || TARGET="$(serving_state_get base_model)"
        if [ -z "$TARGET" ]; then
            echo "Error: no base model configured (serve_model / base_model in config/lora.yaml) and none recorded; use --previous or an adapter id." >&2
            exit 1
        fi
        ;;
    --previous)
        TARGET="$(serving_state_get previous_model)"
        if [ -z "$TARGET" ]; then
            echo "Error: no previous model recorded in $STATE_DIR/lora-serving-state.json." >&2
            exit 1
        fi
        ;;
    *)
        if ! echo "$ARG" | grep -qE '^adapter-[0-9]{8}-[0-9]+$'; then
            echo "Error: adapter '$ARG' not found (invalid adapter ID format, expected adapter-YYYYMMDD-N)." >&2
            exit 1
        fi
        ADAPTER_ID="$ARG"
        TARGET="$FUSED_MODELS_DIR/$ADAPTER_ID"
        ;;
esac

# A fused target must be a complete fused copy (rollback never fuses).
case "$TARGET" in
    "$FUSED_MODELS_DIR"/*)
        if [ ! -f "$TARGET/.fused-ok" ]; then
            echo "Error: fused model not found: $TARGET (promote it with ops/tuning/promote-adapter.sh)." >&2
            exit 1
        fi
        ADAPTER_ID="${ADAPTER_ID:-$(basename "$TARGET")}"
        ;;
esac

# Stop the candidate server first; keep going so :8000 is still restored.
CANDIDATE_RC=0
stop_candidate || CANDIDATE_RC=1

OLD_MODEL="$(current_model)"
backup_plist
rewrite_plist "$TARGET"
reload_service || fail_and_restore "reload of the LaunchAgent failed."
wait_healthy || fail_and_restore "server not healthy on :$PORT after rollback."
if [ -n "$ADAPTER_ID" ]; then
    serving_adapter "$ADAPTER_ID" \
        || fail_and_restore "rollback failed; /v1/models and running args do not show adapter $ADAPTER_ID."
else
    if serving_any_adapter; then
        fail_and_restore "rollback failed; the running server still shows an adapter."
    fi
fi
drop_backup
if [ -n "$OLD_MODEL" ] && [ "$OLD_MODEL" != "$TARGET" ]; then
    serving_state_set previous_model "$OLD_MODEL"
fi
serving_state_set current_model "$TARGET"

if [ -n "$ADAPTER_ID" ]; then
    echo "Serving adapter: $ADAPTER_ID on port $PORT (fused model $TARGET, localhost only)."
    "$REPORT_BIN" "factory-38-qwen-lora-tuning" "lora-serve-adapter" \
        "serving adapter: $ADAPTER_ID" 2>/dev/null || true
else
    echo "Serving base model $TARGET on port $PORT (no adapter, localhost only)."
    "$REPORT_BIN" "factory-38-qwen-lora-tuning" "lora-rollback" \
        "rolled back to base model: $TARGET" 2>/dev/null || true
    echo "Rolled back to base model."
fi

if [ "$CANDIDATE_RC" -ne 0 ]; then
    echo "Error: :8000 restored, but the candidate server is still loaded; run: launchctl bootout gui/$(id -u)/$CANDIDATE_LABEL" >&2
    exit 1
fi
