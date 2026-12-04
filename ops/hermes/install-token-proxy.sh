#!/usr/bin/env bash
# Install / remove the factory-59 token-ledger proxy as a LaunchAgent (factory-82).
#
#   ops/hermes/install-token-proxy.sh install   [--no-load]
#   ops/hermes/install-token-proxy.sh uninstall
#   ops/hermes/install-token-proxy.sh status
#
# install: renders ~/Library/LaunchAgents/com.example.factory-token-proxy.plist running
#   <factory python> -m factory.metrics.proxy --host 127.0.0.1 --port 18000 --upstream http://127.0.0.1:8000
#   (loopback only; the proxy itself refuses anything else), KeepAlive + RunAtLoad, logs in
#   ~/.hermes/logs/factory-token-proxy.{out,err}.log, ledger rows in <repo>/state/engine-token-ledger.jsonl.
#   Idempotent: an unchanged plist that is already loaded is left alone; a changed plist is backed up to
#   ~/.hermes/backups/ first (with md5), then reloaded (bootout + bootstrap).
# uninstall: bootout, then moves the plist to ~/.hermes/backups/ (never deletes it).
# status: plist path, launchctl state, and whether 127.0.0.1:18000 accepts connections.
#
# Strands falls back to :8000 by itself when the proxy is down (factory-82), so this never blocks a round.
# Env: HERMES_HOME, LAUNCH_AGENTS_DIR, LAUNCHCTL, FACTORY_PYTHON, FACTORY_METRICS_STATE_DIR,
#      FACTORY_PROXY_PORT, FACTORY_PROXY_UPSTREAM (all for tests / unusual setups).
set -euo pipefail

LABEL="com.example.factory-token-proxy"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
HH="${HERMES_HOME:-$HOME/.hermes}"
LA="${LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
PLIST="$LA/$LABEL.plist"
LOGS="$HH/logs"
BACKUPS="$HH/backups"
LAUNCHCTL="${LAUNCHCTL:-launchctl}"
PORT="${FACTORY_PROXY_PORT:-18000}"
UPSTREAM="${FACTORY_PROXY_UPSTREAM:-http://127.0.0.1:8000}"
STATE="${FACTORY_METRICS_STATE_DIR:-$REPO/state}"
DOMAIN="gui/$(id -u)"

py() {
  if [ -n "${FACTORY_PYTHON:-}" ]; then echo "$FACTORY_PYTHON"; return; fi
  for c in "$HOME/.venvs/factory/bin/python" "$(command -v python3 || true)"; do
    [ -n "$c" ] && [ -x "$c" ] && { echo "$c"; return; }
  done
  return 1
}

md5of() { md5 -q "$1" 2>/dev/null || md5sum "$1" | cut -d' ' -f1; }
loaded() { "$LAUNCHCTL" print "$DOMAIN/$LABEL" >/dev/null 2>&1; }
backup() {
  mkdir -p "$BACKUPS"
  local b; b="$BACKUPS/$LABEL.plist.bak-$(date +%Y%m%d-%H%M%S)"
  cp -p "$1" "$b"
  echo "backup: $b md5=$(md5of "$b")"
}

render() {
  "$1" - "$2" "$LABEL" "$1" "$REPO" "$STATE" "$PORT" "$UPSTREAM" "$LOGS" <<'PY'
import plistlib, sys
out, label, py, repo, state, port, upstream, logs = sys.argv[1:9]
doc = {
    "Label": label,
    "ProgramArguments": [py, "-m", "factory.metrics.proxy", "--host", "127.0.0.1", "--port", port,
                         "--upstream", upstream],
    "WorkingDirectory": repo,
    "EnvironmentVariables": {"PYTHONPATH": repo, "PYTHONDONTWRITEBYTECODE": "1",
                             "FACTORY_METRICS_STATE_DIR": state},
    "RunAtLoad": True,
    "KeepAlive": True,
    "ThrottleInterval": 10,
    "ProcessType": "Background",
    "StandardOutPath": f"{logs}/factory-token-proxy.out.log",
    "StandardErrorPath": f"{logs}/factory-token-proxy.err.log",
}
with open(out, "wb") as f:
    plistlib.dump(doc, f, sort_keys=True)
PY
}

cmd="${1:-}"; shift || true
load=1
for a in "$@"; do
  case "$a" in
    --no-load) load=0 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

case "$cmd" in
  install)
    case "$UPSTREAM" in http://127.0.0.1:*|http://localhost:*|http://\[::1\]:*) ;; *)
      echo "refusing: upstream $UPSTREAM is not loopback" >&2; exit 1 ;; esac
    PY="$(py)" || { echo "no python found (set FACTORY_PYTHON)" >&2; exit 1; }
    mkdir -p "$LA" "$LOGS" "$STATE"
    tmp="$(mktemp "${TMPDIR:-/tmp}/factory-token-proxy.XXXXXX")"
    trap 'rm -f "$tmp"' EXIT
    render "$PY" "$tmp"
    command -v plutil >/dev/null 2>&1 && plutil -lint "$tmp" >/dev/null
    changed=1
    if [ -f "$PLIST" ] && cmp -s "$tmp" "$PLIST"; then
      changed=0; echo "unchanged: $PLIST"
    else
      [ -f "$PLIST" ] && backup "$PLIST"
      cp "$tmp" "$PLIST"; chmod 644 "$PLIST"
      echo "wrote $PLIST md5=$(md5of "$PLIST")"
    fi
    if [ "$load" = 1 ]; then
      if [ "$changed" = 1 ] && loaded; then "$LAUNCHCTL" bootout "$DOMAIN/$LABEL" || true; fi
      if ! loaded; then "$LAUNCHCTL" bootstrap "$DOMAIN" "$PLIST"; echo "loaded $LABEL"; else echo "already loaded: $LABEL"; fi
    fi
    echo "next: set the Hermes local model base_url to http://127.0.0.1:$PORT/tag/hermes/-/-/v1 (docs/token-ledger.md)"
    ;;
  uninstall)
    if loaded; then "$LAUNCHCTL" bootout "$DOMAIN/$LABEL" || true; echo "unloaded $LABEL"; fi
    if [ -f "$PLIST" ]; then
      mkdir -p "$BACKUPS"; b="$BACKUPS/$LABEL.plist.removed-$(date +%Y%m%d-%H%M%S)"
      mv "$PLIST" "$b"; echo "moved $PLIST -> $b"
    else
      echo "not installed: $PLIST"
    fi
    ;;
  status)
    if [ -f "$PLIST" ]; then echo "plist: $PLIST md5=$(md5of "$PLIST")"; else echo "plist: not installed ($PLIST)"; fi
    if loaded; then echo "launchd: loaded ($DOMAIN/$LABEL)"; else echo "launchd: not loaded"; fi
    PY="$(py)" || PY=python3
    if "$PY" -c "import socket,sys; socket.create_connection(('127.0.0.1', int(sys.argv[1])), 1).close()" "$PORT" 2>/dev/null; then
      echo "proxy: listening on 127.0.0.1:$PORT"
    else
      echo "proxy: NOT listening on 127.0.0.1:$PORT (Strands falls back to :8000)"
    fi
    ;;
  *)
    sed -n '2,19p' "$0"; exit 2 ;;
esac
