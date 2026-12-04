#!/bin/bash
# ops/controller/install.sh — Install the factory-cell-controller LaunchAgent (shadow mode only).
#
# Usage:  ops/controller/install.sh [--dry-run] [--reload]
#
# The plist points WorkingDirectory/PYTHONPATH/--repo-root at the repo root
# derived from this script's location (not $PWD), so the per-tick wrapper
# (factory.kanban.controller_tick) can import factory/.
#
# What it does (non-dry-run):
#   0. Refuses (exit 3) while a factory-job / local agent is running, and
#      (exit 4) when run from a git worktree (git-dir != git-common-dir) or
#      outside a git checkout: install from the main checkout only.
#   1. Builds the release binary from controller/ (cargo build --release) when
#      it is missing or any crate source (src/, Cargo.toml, Cargo.lock) is
#      newer than it, and backs up the installed binary and plist it is about
#      to replace under ~/.hermes/backups/<ts>-cell-controller/ (only when
#      they change).
#   2. Copies the binary to ~/.hermes/bin/factory-cell-controller.
#   3. On the FIRST install only (no marker yet): records the pre-install state
#      of ~/Library/LaunchAgents/com.example.factory-cell-controller.plist in
#      the marker — either "none" or a timestamped backup under
#      ~/factory-backs/<ts>-controller/.
#   4. Writes the plist (shadow only — never loads it against live launchd),
#      replacing it only if the content changed.
#   5. Writes the marker ~/.hermes/.cell-controller-installed (first install
#      only; later installs leave it untouched).
#   6. --reload only: if the agent is already loaded, bootout + bootstrap it so
#      the new arguments take effect.  An unloaded agent is never loaded.
#
# The plist runs `<FACTORY_PYTHON> -m factory.kanban.controller_tick --binary
# ~/.hermes/bin/factory-cell-controller -- <live --queue/--waiting/--tasks-dir/
# --jobs-dir/--scripts-dir ...>`; the wrapper adds live --active-crons and
# --agent-running and runs the binary as a child (its RSS logged on its own).
#
# Marker format (key=value lines, read by rollback.sh):
#   installed_at=<ts>
#   pre_install=none            # no plist existed before the first install
#   pre_install=<backup path>   # plist existed; restore this on rollback
#
# --dry-run:
#   Prints what would be done (build, copy, plist, backup, marker) without
#   making changes.  Does NOT run cargo build or write anywhere.
#
# Idempotent: re-running with an existing marker makes no new backup and does
# not rewrite the marker; the plist is only rewritten if its content changed.
#
# Test overrides (env): LAUNCH_AGENTS_DIR (plist dir), CELL_CONTROLLER_BIN
# (prebuilt binary to install instead of building), FACTORY_PYTHON (wrapper
# python), PGREP (idle probe), LAUNCHCTL (for --reload),
# CELL_CONTROLLER_ALLOW_WORKTREE=1 (skip the worktree refusal; tests only).
#
# Safety:
#   - Never loads an unloaded agent; --reload only reloads a loaded one.
#   - Never sets or enables controller=rust.
#   - Backs up a pre-existing plist before overwriting it.
#   - Does not modify factory-flags.yaml (that is rollback's job).

set -euo pipefail

DRY_RUN=0
RELOAD=0
for arg in "$@"; do
  case "$arg" in
    --dry-run)  DRY_RUN=1 ;;
    --reload)   RELOAD=1 ;;
    -h|--help)  echo "Usage: ops/controller/install.sh [--dry-run] [--reload]"; exit 0 ;;
    *)          echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

# Resolved from this script's own location (symlinks resolved), never $PWD.
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd -P)"
CONTROLLER_DIR="$REPO_ROOT/controller"
BINARY_NAME="factory-cell-controller"
RELEASE_BIN="${CELL_CONTROLLER_BIN:-$CONTROLLER_DIR/target/release/$BINARY_NAME}"
HERMES_BIN="$HOME/.hermes/bin"
# Python that runs the per-tick wrapper (factory.kanban.controller_tick).
FACTORY_PY="${FACTORY_PYTHON:-$HOME/.venvs/factory/bin/python}"
LA_DIR="${LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
PLIST_NAME="com.example.factory-cell-controller.plist"
PLIST_PATH="$LA_DIR/$PLIST_NAME"
FLAG_FILE="$HOME/.hermes/.cell-controller-installed"
BACKUP_BASE="$HOME/factory-backs"
# Every later install that changes the binary or plist backs the old one up here.
CHANGE_BACKUP_BASE="$HOME/.hermes/backups"
# Idle guard (same processes as orchestrator.is_local_agent_running).
PGREP_BIN="${PGREP:-pgrep}"
BUSY_PATTERN='factory-job\.sh|strands_session\.py|hermes chat|agy build|agy -p'
TS="$(date +%Y%m%d-%H%M%S)"

# --- helpers ---

sources_newer_than() {  # <binary>: prints the first crate source newer than it
  find "$CONTROLLER_DIR/src" "$CONTROLLER_DIR/Cargo.toml" "$CONTROLLER_DIR/Cargo.lock" \
    -type f -newer "$1" -print 2>/dev/null | head -n 1 || true  # a missing path is not an error
}

build_binary() {
  # factory-96: rebuild when any crate source is newer than the binary (an
  # executable but stale binary used to be reused).  A prebuilt
  # CELL_CONTROLLER_BIN (tests) is used as given.
  if [ -z "${CELL_CONTROLLER_BIN:-}" ]; then
    if [ ! -x "$RELEASE_BIN" ]; then
      echo "Building factory-cell-controller release binary..."
      (cd "$CONTROLLER_DIR" && cargo build --release)
    else
      newer="$(sources_newer_than "$RELEASE_BIN")"
      if [ -n "$newer" ]; then
        echo "Rebuilding factory-cell-controller: $newer is newer than $RELEASE_BIN"
        (cd "$CONTROLLER_DIR" && cargo build --release)
        # cargo may leave the file untouched when nothing it tracks changed (e.g. a touched file).
        touch "$RELEASE_BIN"
      fi
    fi
  fi
  if [ ! -x "$RELEASE_BIN" ]; then
    echo "ERROR: binary not found at $RELEASE_BIN" >&2
    return 1
  fi
  echo "Binary ready: $RELEASE_BIN ($(wc -c < "$RELEASE_BIN") bytes)"
}

check_main_checkout() {
  # factory-96: the plist pins WorkingDirectory/PYTHONPATH/--repo-root to this
  # checkout, so it must be the long-lived main checkout, never a card worktree
  # (git-dir must equal git-common-dir).  CELL_CONTROLLER_ALLOW_WORKTREE=1 is a
  # test override only.
  local git_dir common_dir
  if ! git_dir="$(git -C "$REPO_ROOT" rev-parse --absolute-git-dir 2>/dev/null)" ||
     ! common_dir="$(cd "$REPO_ROOT" && cd "$(git rev-parse --git-common-dir)" 2>/dev/null && pwd -P)"; then
    echo "ERROR: $REPO_ROOT is not a git checkout; install from the main checkout." >&2
    return 4
  fi
  git_dir="$(cd "$git_dir" && pwd -P)"
  if [ "$git_dir" != "$common_dir" ] && [ "${CELL_CONTROLLER_ALLOW_WORKTREE:-0}" != "1" ]; then
    echo "ERROR: $REPO_ROOT is a git worktree (git-dir $git_dir != git-common-dir $common_dir);" >&2
    echo "       install from the main checkout so the LaunchAgent does not point at a card worktree." >&2
    return 4
  fi
  return 0
}

render_plist() {
  # Minimal LaunchAgent plist for the cell controller (shadow mode).
  # Runs the factory-95 wrapper (factory.kanban.controller_tick, no bash -c pipe)
  # so launchd handles stdout.  Each tick the wrapper probes the live hermes
  # crons and whether a factory-job is running, then execs the binary with
  # --active-crons and --agent-running added (a static plist cannot pin them).
  # Uses StartInterval (no tight loop) and KeepAlive false.
  # Pass the live inbox queue/waiting, tasks dir, jobs dir and scripts dir so
  # rust-shadow ticks see the same card specs, holds, .failed/.done markers,
  # in-flight rounds and leftover fj- wrappers as the Python dispatcher (repo
  # state/queue.json is empty).  The merged set comes from `git log --merges
  # main` in --repo-root, as in the dispatcher.
  cat <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.factory-cell-controller</string>
  <key>WorkingDirectory</key><string>$REPO_ROOT</string>
  <key>ProgramArguments</key>
  <array>
    <string>$FACTORY_PY</string>
    <string>-m</string>
    <string>factory.kanban.controller_tick</string>
    <string>--binary</string>
    <string>$HERMES_BIN/$BINARY_NAME</string>
    <string>--</string>
    <string>--repo-root</string>
    <string>$REPO_ROOT</string>
    <string>--flags</string>
    <string>$REPO_ROOT/config/factory-flags.yaml</string>
    <string>--shadow</string>
    <string>$REPO_ROOT/state/controller/shadow.jsonl</string>
    <string>--queue</string>
    <string>$HOME/.hermes/handoffs/inbox/state/queue.json</string>
    <string>--waiting</string>
    <string>$HOME/.hermes/handoffs/inbox/state/waiting.json</string>
    <string>--tasks-dir</string>
    <string>$HOME/.hermes/handoffs/tasks</string>
    <string>--jobs-dir</string>
    <string>$HOME/.hermes/handoffs/jobs</string>
    <string>--scripts-dir</string>
    <string>$HOME/.hermes/scripts</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><false/>
  <key>StartInterval</key><integer>60</integer>
  <key>ProcessType</key><string>Background</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$HOME/.local/bin:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONPATH</key><string>$REPO_ROOT</string>
    <key>PYTHONDONTWRITEBYTECODE</key><string>1</string>
  </dict>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/factory-cell-controller.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/factory-cell-controller.log</string>
</dict>
</plist>
PLIST
}

marker_pre_install() {
  # Prints the recorded pre-install state from the marker, or nothing.
  [ -f "$FLAG_FILE" ] && sed -n 's/^pre_install=//p' "$FLAG_FILE" | head -n 1
  return 0
}

# --- main ---

if [ "$DRY_RUN" -eq 1 ]; then
  echo "=== [DRY RUN] Cell Controller Install ==="

  # Print the build step without running it.
  echo "Would build: cargo build --release (in $CONTROLLER_DIR) if the binary is missing or older than the crate sources"
  if ! check_main_checkout 2>&1; then
    echo "NOTE: a real install from here would be refused (exit 4)."
  fi

  # Show what the plist would look like.
  echo "--- Generated plist (would write $PLIST_PATH) ---"
  render_plist

  # Show diff against existing.
  if [ -f "$PLIST_PATH" ]; then
    echo "--- Diff vs existing ---"
    diff -u "$PLIST_PATH" <(render_plist) || true
  else
    echo "NEW FILE (not yet present at $PLIST_PATH)"
  fi

  echo "Would copy binary: $RELEASE_BIN -> $HERMES_BIN/$BINARY_NAME"

  # Show backup / marker plan.
  if [ -f "$FLAG_FILE" ]; then
    echo "Marker $FLAG_FILE already exists (pre_install=$(marker_pre_install)); no new backup, marker kept."
  elif [ -f "$PLIST_PATH" ]; then
    echo "Would backup: $PLIST_PATH -> $BACKUP_BASE/${TS}-controller/$PLIST_NAME"
    echo "Would create marker: $FLAG_FILE (pre_install=$BACKUP_BASE/${TS}-controller/$PLIST_NAME)"
  else
    echo "No existing plist to back up."
    echo "Would create marker: $FLAG_FILE (pre_install=none)"
  fi

  echo "=== [DRY RUN] Complete (no changes made) ==="
  exit 0
fi

# --- Real installation ---

echo "=== Installing Cell Controller LaunchAgent ==="

# 0. Only when idle: never swap the binary/plist under a running factory-job.
if "$PGREP_BIN" -f "$BUSY_PATTERN" >/dev/null 2>&1; then
  echo "ERROR: a factory-job / local agent is running; install only when idle." >&2
  exit 3
fi

# 0b. Only from the main checkout (never a card worktree).
check_main_checkout || exit 4

# 1. Build binary (rebuilt when the crate sources are newer).
build_binary

# 1b. Back up what this install replaces (binary, plist) under ~/.hermes/backups.
CHANGE_BACKUP="$CHANGE_BACKUP_BASE/${TS}-cell-controller"
backup_if_changed() {  # <installed path> <new path>
  if [ -f "$1" ] && ! cmp -s "$1" "$2"; then
    mkdir -p "$CHANGE_BACKUP"
    cp -p "$1" "$CHANGE_BACKUP/$(basename "$1")"
    echo "Backed up $1 -> $CHANGE_BACKUP/ (md5 $(md5 -q "$1" 2>/dev/null || md5sum "$1" | cut -d' ' -f1))"
  fi
  return 0
}
backup_if_changed "$HERMES_BIN/$BINARY_NAME" "$RELEASE_BIN"
if [ -f "$PLIST_PATH" ]; then
  render_plist > "${PLIST_PATH}.new"
  backup_if_changed "$PLIST_PATH" "${PLIST_PATH}.new"
  rm -f "${PLIST_PATH}.new"
fi

# 2. Copy binary into ~/.hermes/bin.
mkdir -p "$HERMES_BIN"
cp -p "$RELEASE_BIN" "$HERMES_BIN/$BINARY_NAME"
chmod +x "$HERMES_BIN/$BINARY_NAME"
echo "Installed binary: $HERMES_BIN/$BINARY_NAME"

# 3. Record the pre-install state once (first install only).
PRE_INSTALL=""
if [ -f "$FLAG_FILE" ]; then
  echo "Marker $FLAG_FILE exists (pre_install=$(marker_pre_install)); skipping backup."
elif [ -f "$PLIST_PATH" ]; then
  backup_dir="$BACKUP_BASE/${TS}-controller"
  mkdir -p "$backup_dir"
  cp -p "$PLIST_PATH" "$backup_dir/$PLIST_NAME"
  PRE_INSTALL="$backup_dir/$PLIST_NAME"
  echo "Backed up existing plist to $PRE_INSTALL"
else
  PRE_INSTALL="none"
  echo "No existing plist; pre-install state recorded as none."
fi

# 4. Write the LaunchAgent plist.
mkdir -p "$LA_DIR"
render_plist > "${PLIST_PATH}.tmp"
if [ -f "$PLIST_PATH" ]; then
  # Only replace if content actually changed.
  if diff -q "$PLIST_PATH" "${PLIST_PATH}.tmp" >/dev/null 2>&1; then
    rm -f "${PLIST_PATH}.tmp"
    echo "Plist $PLIST_PATH unchanged."
  else
    mv "${PLIST_PATH}.tmp" "$PLIST_PATH"
    echo "Updated plist: $PLIST_PATH"
  fi
else
  mv "${PLIST_PATH}.tmp" "$PLIST_PATH"
  echo "Created plist: $PLIST_PATH"
fi

# 5. Write the marker (first install only).
if [ -n "$PRE_INSTALL" ]; then
  mkdir -p "$(dirname "$FLAG_FILE")"
  printf 'installed_at=%s\npre_install=%s\n' "$TS" "$PRE_INSTALL" > "$FLAG_FILE"
  echo "Marker: $FLAG_FILE (installed_at=$TS, pre_install=$PRE_INSTALL)"
fi

# 6. --reload: an agent that is ALREADY loaded is reloaded so launchd picks up
#    the new ProgramArguments.  Never loads an agent that was not loaded.
LAUNCHCTL_BIN="${LAUNCHCTL:-launchctl}"
LABEL_TARGET="gui/$(id -u)/com.example.factory-cell-controller"
if [ "$RELOAD" -eq 1 ]; then
  if "$LAUNCHCTL_BIN" print "$LABEL_TARGET" >/dev/null 2>&1; then
    "$LAUNCHCTL_BIN" bootout "$LABEL_TARGET" || true
    "$LAUNCHCTL_BIN" bootstrap "gui/$(id -u)" "$PLIST_PATH"
    echo "Reloaded $LABEL_TARGET"
  else
    echo "--reload: $LABEL_TARGET is not loaded; leaving it unloaded."
  fi
fi

echo "=== Cell Controller Install Complete ==="
if [ "$RELOAD" -eq 0 ]; then
  echo "NOTE: launchd was not touched.  A loaded agent keeps its old arguments until reloaded"
  echo "(re-run with --reload when idle, or: launchctl bootout $LABEL_TARGET && launchctl bootstrap gui/\$UID $PLIST_PATH)."
fi
