#!/usr/bin/env bash
# Install / enable / remove the garvis-memory Hermes dashboard plugin (factory-93). Read-only page.
#
#   ops/hermes/install-garvis-memory-plugin.sh install   [--no-enable]
#   ops/hermes/install-garvis-memory-plugin.sh uninstall [--no-disable]
#   ops/hermes/install-garvis-memory-plugin.sh status
#
# install: backs up any previous install to $HERMES_HOME/backups/garvis-memory-plugin-<ts>/,
#   copies ops/hermes/plugins/garvis-memory-dashboard/ to $HERMES_HOME/plugins/garvis-memory, writes
#   garvis-memory.json (KB root, flags path, activity journal, hermes home), then
#   `hermes plugins enable garvis-memory`.  Run it when the factory is idle:
#     ops/hermes/factory-wait-for-idle-then.sh -- ops/hermes/install-garvis-memory-plugin.sh install
#   then reload ONLY the dashboard: launchctl kickstart -k gui/$UID/com.example.hermes-dashboard
#   The tab appears at http://127.0.0.1:9120/garvis-memory.
#   Recalls / writes / refusals appear once the garvis provider with the activity journal
#   (ops/hermes/memory-provider, factory-93) is installed via install-memory-provider.sh.
# uninstall: `hermes plugins disable garvis-memory`, then removes only that plugin directory.
#
# Never touches ~/.hermes/config.yaml, Hermes core, auth, the bind address, the KB or factory flags.
# Env: HERMES_HOME, GARVIS_MEMORY_PLUGIN_DEST, GARVIS_KB_ROOT, GARVIS_FLAGS_PATH, GARVIS_ACTIVITY_LOG,
#      GARVIS_FACTORY_ROOT (checkout whose config/factory-flags.yaml is read), HERMES_BIN,
#      HERMES_DASHBOARD_PORT (dashboard URL, default 9120; 9119 is the Hermes web app).
set -euo pipefail

NAME="garvis-memory"
DASHBOARD_PORT="${HERMES_DASHBOARD_PORT:-9120}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
SRC="$HERE/plugins/garvis-memory-dashboard"  # repo dir: .gitignore refuses any garvis-memory/ dir
HH="${HERMES_HOME:-$HOME/.hermes}"
DEST="${GARVIS_MEMORY_PLUGIN_DEST:-$HH/plugins/$NAME}"
HERMES_BIN="${HERMES_BIN:-hermes}"
MARKER=".garvis-memory-installed"

main_checkout() {
  # The flags file of the MAIN checkout (first `git worktree list` entry), never a worktree.
  if [ -n "${GARVIS_FACTORY_ROOT:-}" ]; then echo "$GARVIS_FACTORY_ROOT"; return; fi
  local first
  first="$(git -C "$REPO" worktree list --porcelain 2>/dev/null | awk '/^worktree /{print substr($0,10); exit}')"
  echo "${first:-$REPO}"
}

cmd="${1:-}"; shift || true
enable=1; disable=1
for a in "$@"; do
  case "$a" in
    --no-enable) enable=0 ;;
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
    if [ -d "$DEST" ]; then
      backup="$HH/backups/garvis-memory-plugin-$(date +%Y%m%d-%H%M%S)"
      mkdir -p "$HH/backups"
      cp -R "$DEST" "$backup"
      echo "backed up previous install -> $backup"
    fi
    FLAGS="${GARVIS_FLAGS_PATH:-$(main_checkout)/config/factory-flags.yaml}"
    KB="${GARVIS_KB_ROOT:-$HOME/code/garvis-memory}"
    JOURNAL="${GARVIS_ACTIVITY_LOG:-$HH/garvis-memory/activity.jsonl}"
    mkdir -p "$DEST"
    rm -rf "$DEST/dashboard"
    cp -R "$SRC/dashboard" "$DEST/dashboard"
    find "$DEST" -name __pycache__ -type d -prune -exec rm -rf {} +
    cp "$SRC/plugin.yaml" "$SRC/__init__.py" "$DEST/"
    python3 - "$DEST/garvis-memory.json" "$KB" "$FLAGS" "$JOURNAL" "$HH" <<'PY'
import json, sys
dest, kb, flags, journal, hh = sys.argv[1:6]
cfg = {"kb_root": kb, "flags_path": flags, "activity_log": journal, "hermes_home": hh,
       "shared_authors": ["dreaming"]}
with open(dest, "w") as f:
    json.dump(cfg, f, indent=1)
PY
    chmod 600 "$DEST/garvis-memory.json"
    date -u +%Y-%m-%dT%H:%M:%SZ > "$DEST/$MARKER"
    echo "installed $NAME -> $DEST"
    if [ "$enable" = 1 ]; then
      "$HERMES_BIN" plugins enable "$NAME"
    fi
    echo "next: launchctl kickstart -k gui/\$UID/com.example.hermes-dashboard, then open http://127.0.0.1:${DASHBOARD_PORT}/$NAME"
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
    [ -f "$DEST/garvis-memory.json" ] && cat "$DEST/garvis-memory.json"
    ;;
  *)
    sed -n '2,22p' "$0"; exit 2 ;;
esac
