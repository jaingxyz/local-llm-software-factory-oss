#!/usr/bin/env bash
# Install / enable / remove the factory-metrics Hermes dashboard plugin (factory-58).
#
#   ops/hermes/install-factory-metrics-plugin.sh install   [--no-enable] [--no-refresh]
#   ops/hermes/install-factory-metrics-plugin.sh uninstall [--no-disable]
#   ops/hermes/install-factory-metrics-plugin.sh status
#
# install: copies ops/hermes/plugins/factory-metrics/ to $HERMES_HOME/plugins/factory-metrics
#   (default ~/.hermes; the path `hermes plugins install` uses), writes factory-metrics.json
#   (repo dir, factory python, snapshot path), runs one collector refresh, then
#   `hermes plugins enable factory-metrics`.  Reload the dashboard afterwards
#   (launchctl kickstart -k gui/$UID/com.example.hermes-dashboard, or restart `hermes dashboard`);
#   the tab appears at http://127.0.0.1:9120/factory-metrics.
# uninstall: `hermes plugins disable factory-metrics`, then removes only that plugin directory.
#
# Does not touch Hermes core (~/.hermes/hermes-agent), auth, the bind address, or factory flags.
# Env: HERMES_HOME, FACTORY_METRICS_PLUGIN_DEST (override dest dir), FACTORY_PYTHON, HERMES_BIN,
#      HERMES_DASHBOARD_PORT (dashboard URL, default 9120; 9119 is the Hermes web app).
set -euo pipefail

NAME="factory-metrics"
DASHBOARD_PORT="${HERMES_DASHBOARD_PORT:-9120}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
SRC="$HERE/plugins/$NAME"
HH="${HERMES_HOME:-$HOME/.hermes}"
DEST="${FACTORY_METRICS_PLUGIN_DEST:-$HH/plugins/$NAME}"
HERMES_BIN="${HERMES_BIN:-hermes}"
MARKER=".factory-metrics-installed"

py() {
  if [ -n "${FACTORY_PYTHON:-}" ]; then echo "$FACTORY_PYTHON"; return; fi
  for c in "$HOME/.venvs/factory/bin/python" "$(command -v python3 || true)"; do
    [ -n "$c" ] && [ -x "$c" ] && { echo "$c"; return; }
  done
  return 1
}

cmd="${1:-}"; shift || true
enable=1; do_refresh=1; disable=1
for a in "$@"; do
  case "$a" in
    --no-enable) enable=0 ;;
    --no-refresh) do_refresh=0 ;;
    --no-disable) disable=0 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

case "$cmd" in
  install)
    [ -f "$SRC/dashboard/manifest.json" ] || { echo "missing $SRC/dashboard/manifest.json" >&2; exit 1; }
    if [ -e "$DEST" ] && [ ! -f "$DEST/$MARKER" ]; then
      echo "refusing: $DEST exists and was not installed by this helper" >&2; exit 1
    fi
    PY="$(py)" || { echo "no python found (set FACTORY_PYTHON)" >&2; exit 1; }
    STATE="${FACTORY_METRICS_STATE_DIR:-$REPO/state}"
    mkdir -p "$DEST"
    rm -rf "$DEST/dashboard"
    cp -R "$SRC/dashboard" "$DEST/dashboard"
    find "$DEST" -name __pycache__ -type d -prune -exec rm -rf {} +
    cp "$SRC/plugin.yaml" "$SRC/__init__.py" "$DEST/"
    "$PY" - "$DEST/factory-metrics.json" "$REPO" "$PY" "$STATE" <<'PY'
import json, os, sys
dest, repo, py, state = sys.argv[1:5]
cfg = {"repo_dir": repo, "python": py, "state_dir": state,
       "snapshot_path": os.path.join(state, "metrics", "factory-metrics.json"), "refresh_after_s": 300}
with open(dest, "w") as f:
    json.dump(cfg, f, indent=1)
PY
    date -u +%Y-%m-%dT%H:%M:%SZ > "$DEST/$MARKER"
    echo "installed $NAME -> $DEST"
    if [ "$do_refresh" = 1 ]; then
      (cd "$REPO" && FACTORY_METRICS_STATE_DIR="$STATE" PYTHONDONTWRITEBYTECODE=1 "$PY" -m factory.metrics.collector refresh) \
        || echo "warning: initial refresh failed; the dashboard will retry in the background" >&2
    fi
    if [ "$enable" = 1 ]; then
      "$HERMES_BIN" plugins enable "$NAME"
    fi
    echo "next: reload the dashboard, then open http://127.0.0.1:${DASHBOARD_PORT}/$NAME"
    ;;
  uninstall)
    if [ "$disable" = 1 ]; then
      "$HERMES_BIN" plugins disable "$NAME" || true
    fi
    if [ -d "$DEST" ]; then
      [ -f "$DEST/$MARKER" ] || { echo "refusing: $DEST not installed by this helper" >&2; exit 1; }
      rm -rf "$DEST"
      echo "removed $DEST"
    else
      echo "not installed: $DEST"
    fi
    ;;
  status)
    if [ -f "$DEST/dashboard/manifest.json" ]; then echo "installed: $DEST"; else echo "not installed: $DEST"; fi
    [ -f "$DEST/factory-metrics.json" ] && cat "$DEST/factory-metrics.json"
    ;;
  *)
    sed -n '2,20p' "$0"; exit 2 ;;
esac
