#!/bin/sh
# factory-46c-s8 worker Job entrypoint: run ONE card harness round.
#
#   CARD_WORKDIR      card worktree mounted into the pod   (default /work)
#   CARD_PROMPT_FILE  round prompt file                    (default /prompt/prompt.md)
#   STUB_MODEL_WAIT   seconds to wait for $MODEL_HEALTH_URL (default 30; 0 = skip)
#   MODEL_HEALTH_URL  model readiness probe   (default http://127.0.0.1:8000/healthz)
#
# Extra args are passed to strands_session.py (e.g. --dry-run).
# The harness only calls loopback model URLs, so the model must be a sidecar
# in the same pod (factory-stub-model now; vLLM in factory-46e).
set -eu

FACTORY_HOME="${FACTORY_HOME:-/opt/factory}"
WORKDIR="${CARD_WORKDIR:-/work}"
PROMPT="${CARD_PROMPT_FILE:-/prompt/prompt.md}"
WAIT="${STUB_MODEL_WAIT:-30}"
HEALTH="${MODEL_HEALTH_URL:-http://127.0.0.1:8000/healthz}"
PY="${FACTORY_PYTHON:-python}"

if [ ! -d "$WORKDIR" ]; then
    echo "worker-entrypoint: CARD_WORKDIR '$WORKDIR' is not a directory" >&2
    exit 64
fi
if [ ! -f "$PROMPT" ]; then
    echo "worker-entrypoint: CARD_PROMPT_FILE '$PROMPT' not found" >&2
    exit 64
fi

dry=0
for a in "$@"; do [ "$a" = "--dry-run" ] && dry=1; done

if [ "$dry" -eq 0 ] && [ "$WAIT" -gt 0 ]; then
    i=0
    until "$PY" -c "import sys,urllib.request; urllib.request.urlopen(sys.argv[1], timeout=2)" "$HEALTH" 2>/dev/null; do
        i=$((i + 1))
        if [ "$i" -ge "$WAIT" ]; then
            echo "worker-entrypoint: model not ready at $HEALTH after ${WAIT}s" >&2
            exit 69
        fi
        sleep 1
    done
fi

exec "$PY" -P "$FACTORY_HOME/factory/engine/strands_session.py" "$WORKDIR" "$PROMPT" "$@"
