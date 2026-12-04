#!/usr/bin/env bash
# factory-91 idle install: memory admission + graceful degrade (docs/oom-guard.md "Install").
#
#   ops/hermes/install-memory-admission.sh status
#   ops/hermes/install-memory-admission.sh install [--dry-run] [--no-chat]
#   ops/hermes/install-memory-admission.sh rollback-chat
#
# install (refused unless the factory is idle: no factory-job.sh process, no round status "running"):
#   1. factory-job.sh: bash -n, back up ~/.hermes/scripts/factory-job.sh to ~/.hermes/backups/ (md5 before/after),
#      copy the repo copy over it.
#   2. restart the token proxy LaunchAgent (com.example.factory-token-proxy, installed by install-token-proxy.sh)
#      so :18000 runs the admission code; wait until it answers.
#   3. Hermes chat route (skipped with --no-chat, or when :18000 does not answer): back up ~/.hermes/config.yaml
#      (md5 before/after) and point model base_url lines that name Rapid-MLX :8000 at the proxy
#      http://127.0.0.1:18000/tag/chat/-/-/v1, then check the YAML still parses. Only base_url lines change;
#      nothing else in the file is read out or printed.
# rollback-chat: restore the newest ~/.hermes/backups/config.yaml.factory91-* (current file backed up first).
# Never stops Rapid-MLX or a VM; never prints secrets. Rollback of the job script: copy the printed backup back.
set -euo pipefail
HH="${HERMES_HOME:-$HOME/.hermes}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BACKUPS="$HH/backups"
CFG="$HH/config.yaml"
JOB_SRC="$REPO/ops/hermes/factory-job.sh"
JOB_DST="$HH/scripts/factory-job.sh"
JOBS="$HH/handoffs/jobs"
LABEL="com.example.factory-token-proxy"
LAUNCHCTL="${LAUNCHCTL:-launchctl}"
PROXY="http://127.0.0.1:18000"
CHAT_URL="$PROXY/tag/chat/-/-/v1"
STAMP="$(date +%Y%m%d-%H%M%S)"
PY="${PY:-$HOME/.venvs/factory/bin/python}"
DRY=""; CHAT=1
cmd="${1:-status}"; shift || true
for a in "$@"; do case "$a" in --dry-run) DRY=1;; --no-chat) CHAT="";; *) echo "unknown option $a" >&2; exit 2;; esac; done

md5of() { [ -f "$1" ] && md5 -q "$1" 2>/dev/null || md5sum "$1" 2>/dev/null | awk '{print $1}'; }
run() { if [ -n "$DRY" ]; then echo "DRY-RUN: $*"; else "$@"; fi; }
proxy_up() { curl -s -m 3 -o /dev/null "$PROXY/v1/models"; }

idle() {
  if pgrep -f "factory-job.sh" >/dev/null 2>&1; then echo "busy: a factory-job.sh round is running"; return 1; fi
  local f
  for f in "$JOBS"/*.status; do
    [ -f "$f" ] || continue
    case "$(head -c 40 "$f")" in running*|"failed engine="*) echo "busy: $(basename "$f") is $(head -c 40 "$f")"; return 1;; esac
  done
  return 0
}

chat_lines() { grep -nE '^[[:space:]]*(base_url|api):[[:space:]]*http://(127\.0\.0\.1|localhost):(8000|18000)' "$CFG" 2>/dev/null || true; }

case "$cmd" in
status)
  echo "repo=$REPO"
  echo "proxy :18000 $(proxy_up && echo answers || echo 'not answering')"
  echo "hermes config model URLs (local only):"; chat_lines | sed 's/^/  /'
  (cd "$REPO" && PYTHONPATH="$REPO" "$PY" -m factory.runner.memory_degrade status) || true
  ;;
install)
  idle || { echo "refused: install only when the factory is idle (re-run later)"; exit 3; }
  bash -n "$JOB_SRC" || { echo "refused: bash -n failed for $JOB_SRC"; exit 4; }
  mkdir -p "$BACKUPS"
  if [ -f "$JOB_DST" ] && cmp -s "$JOB_SRC" "$JOB_DST"; then
    echo "factory-job.sh up to date ($(md5of "$JOB_DST"))"
  else
    echo "factory-job.sh md5 before=$(md5of "$JOB_DST" || echo none) repo=$(md5of "$JOB_SRC")"
    [ -f "$JOB_DST" ] && run cp -p "$JOB_DST" "$BACKUPS/factory-job.sh.factory91-$STAMP" && echo "backup -> $BACKUPS/factory-job.sh.factory91-$STAMP"
    run cp "$JOB_SRC" "$JOB_DST"; run chmod +x "$JOB_DST"
    echo "factory-job.sh md5 after=$(md5of "$JOB_DST")"
  fi
  if "$LAUNCHCTL" print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
    run "$LAUNCHCTL" kickstart -k "gui/$(id -u)/$LABEL"
    for _ in $(seq 1 20); do proxy_up && break; sleep 1; done
  else
    echo "token proxy LaunchAgent not loaded: run ops/hermes/install-token-proxy.sh install first"
  fi
  if [ -z "$CHAT" ]; then echo "chat route: skipped (--no-chat)"; exit 0; fi
  if ! proxy_up && [ -z "$DRY" ]; then echo "chat route: NOT changed (proxy :18000 does not answer)"; exit 5; fi
  [ -f "$CFG" ] || { echo "chat route: $CFG missing"; exit 5; }
  if ! grep -qE '^[[:space:]]*base_url:[[:space:]]*http://(127\.0\.0\.1|localhost):8000/v1[[:space:]]*$' "$CFG"; then
    echo "chat route: no base_url line pointing at :8000/v1 (already routed, or a different setup) - unchanged"; chat_lines; exit 0
  fi
  echo "config.yaml md5 before=$(md5of "$CFG")"
  run cp -p "$CFG" "$BACKUPS/config.yaml.factory91-$STAMP"; echo "backup -> $BACKUPS/config.yaml.factory91-$STAMP"
  if [ -z "$DRY" ]; then
    tmp="$CFG.factory91.tmp"
    sed -E "s#^([[:space:]]*base_url:[[:space:]]*)http://(127\.0\.0\.1|localhost):8000/v1[[:space:]]*\$#\1$CHAT_URL#" "$CFG" > "$tmp"
    if ! "$PY" -I -c 'import sys, yaml; yaml.safe_load(open(sys.argv[1]))' "$tmp"; then
      rm -f "$tmp"; echo "chat route: rewritten YAML does not parse - unchanged"; exit 6
    fi
    cat "$tmp" > "$CFG"; rm -f "$tmp"   # in place: mode and owner of config.yaml stay as they were
  fi
  echo "config.yaml md5 after=$(md5of "$CFG")"; chat_lines
  echo "chat route: Hermes chat now goes through the admission proxy; new chat sessions pick it up (restart the gateway to apply at once)."
  echo "rollback: $0 rollback-chat"
  ;;
rollback-chat)
  last=$(ls -1t "$BACKUPS"/config.yaml.factory91-* 2>/dev/null | head -1 || true)
  [ -n "$last" ] || { echo "no factory91 config backup in $BACKUPS"; exit 1; }
  run cp -p "$CFG" "$BACKUPS/config.yaml.pre-rollback-$STAMP"
  run cp -p "$last" "$CFG"
  echo "restored $last -> $CFG (md5 $(md5of "$CFG"))"; chat_lines
  ;;
*) echo "usage: $0 status | install [--dry-run] [--no-chat] | rollback-chat" >&2; exit 2;;
esac
