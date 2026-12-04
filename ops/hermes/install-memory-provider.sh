#!/usr/bin/env bash
# install-memory-provider.sh — install/uninstall the garvis Hermes MemoryProvider plugin.
#
# Usage:
#   install-memory-provider.sh install   [--dry-run]
#   install-memory-provider.sh uninstall [--dry-run]
#   install-memory-provider.sh status
#
# What install does (idempotent; a re-run with the same plugin source is a no-op):
#   1. Copies ops/hermes/memory-provider/ to $HERMES_HOME/plugins/garvis/ (staged, then
#      swapped in; copy errors abort before anything else changes).
#   2. Backs up $HERMES_HOME/config.yaml and records the backup path + md5 (pre-install)
#      and the md5 of the patched file (post-install) in the marker file.
#   3. Sets memory.provider: garvis with a targeted line edit (comments and key order
#      are preserved; memory.memory_enabled / user_profile_enabled are left alone, so the
#      built-in MEMORY.md / USER.md stay on).
#   4. Writes GARVIS_FACTORY_ROOT / GARVIS_KB_ROOT / GARVIS_FLAGS_PATH / GARVIS_EXTRA_SITE
#      (factory venv site-packages; the gateway runtime has no PyYAML) as a delimited
#      managed block in $HERMES_HOME/.env, which the Hermes gateway and CLI load at
#      startup (hermes_cli/env_loader.py). The .env is backed up first (mode 600).
#      GARVIS_FACTORY_ROOT is the *main* checkout (not a disposable worktree) unless
#      GARVIS_FACTORY_ROOT is already set in the caller's environment.
#   5. Writes the marker file $HERMES_HOME/plugins/garvis/.garvis-installed LAST.
#
# Uninstall:
#   - config.yaml: if the live file still has the post-install md5 (nobody edited it
#     since), restore the recorded pre-install backup (after verifying its md5).
#     Otherwise do a targeted revert of just the memory.provider line, keeping the
#     operator's later edits.
#   - .env: remove only the managed block.
#   - Remove $HERMES_HOME/plugins/garvis.
#
# $0. Never prints .env values (only variable names). No factory flags flipped.
# No Hermes agent core edited. Restart the gateway yourself, when idle and drained.

set -euo pipefail

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
PLUGIN_DST="$HERMES_HOME/plugins/garvis"
MARKER_FILE="$PLUGIN_DST/.garvis-installed"
BACKUP_DIR="$HERMES_HOME/plugins/.garvis-backup"
CONFIG_FILE="$HERMES_HOME/config.yaml"
ENV_FILE="$HERMES_HOME/.env"
LEGACY_ENV_SH="$HERMES_HOME/.garvis-env.sh"
ENV_BEGIN="# >>> garvis memory provider (install-memory-provider.sh) >>>"
ENV_END="# <<< garvis memory provider <<<"
DRY_RUN=0

die() { echo "ERROR: $*" >&2; exit 1; }
info() { echo "[install] $*"; }

md5_file() {
    python3 -c 'import hashlib,sys; print(hashlib.md5(open(sys.argv[1],"rb").read()).hexdigest())' "$1"
}

# Hash of the plugin source tree (relative paths + contents; caches excluded).
src_hash() {
    python3 - "$PLUGIN_SRC" <<'PYEOF'
import hashlib, os, sys
root = sys.argv[1]
h = hashlib.md5()
for dp, dns, fns in os.walk(root):
    dns[:] = sorted(d for d in dns if d != "__pycache__")
    for fn in sorted(fns):
        if fn.endswith(".pyc"):
            continue
        p = os.path.join(dp, fn)
        h.update(os.path.relpath(p, root).encode() + b"\0")
        h.update(open(p, "rb").read() + b"\0")
print(h.hexdigest())
PYEOF
}

marker_get() {
    [ -f "$MARKER_FILE" ] || return 0
    { grep "^$1=" "$MARKER_FILE" || true; } | head -1 | cut -d= -f2-
}

# Main checkout of this repo (first entry of `git worktree list`), so the gateway
# never points at a worktree that is deleted after merge.
resolve_factory_root() {
    if [ -n "${GARVIS_FACTORY_ROOT:-}" ]; then
        echo "$GARVIS_FACTORY_ROOT"; return
    fi
    local main
    main=$(git -C "$REPO_ROOT" worktree list --porcelain 2>/dev/null | awk '/^worktree /{print substr($0,10); exit}') || true
    if [ -n "$main" ] && [ -d "$main/factory" ]; then
        echo "$main"
    else
        echo "$REPO_ROOT"
    fi
}

needs_install() {
    [ -f "$MARKER_FILE" ] || return 0
    local stored
    stored=$(marker_get src_hash)
    [ -z "$stored" ] && return 0          # marker without a hash: reinstall
    [ "$stored" != "$(src_hash)" ]
}

# ---------------------------------------------------------------------------
# config.yaml targeted edits (stdlib only; preserves comments and ordering)
# ---------------------------------------------------------------------------

# set: prints the previous provider line ("" when absent), writes the file.
# revert <prev_line>: restores prev_line (or deletes the line when prev_line is empty),
#   only if the current provider is garvis. Prints "reverted" / "unchanged".
config_edit() {
    python3 - "$CONFIG_FILE" "$@" <<'PYEOF'
import re, sys
path, op = sys.argv[1], sys.argv[2]
arg = sys.argv[3] if len(sys.argv) > 3 else ""
try:
    lines = open(path).read().splitlines(keepends=True)
except FileNotFoundError:
    lines = []

def block():
    for i, l in enumerate(lines):
        m = re.match(r"^memory:\s*(#.*)?$", l.rstrip("\n"))
        if m:
            j = i + 1
            while j < len(lines) and (lines[j].strip() == "" or lines[j][0] in " \t#"):
                j += 1
            return i, j
        if re.match(r"^memory:", l):
            sys.exit("memory: has an inline value; edit config.yaml by hand")
    return None, None

start, end = block()
prov = None
indent = "  "
if start is not None:
    for k in range(start + 1, end):
        s = lines[k]
        if s.strip() and not s.lstrip().startswith("#"):
            indent = s[: len(s) - len(s.lstrip())]
            break
    for k in range(start + 1, end):
        if re.match(r"^" + re.escape(indent) + r"provider:", lines[k]):
            prov = k
            break

if op == "set":
    prev = lines[prov].rstrip("\n") if prov is not None else ""
    new = f"{indent}provider: garvis\n"
    if prov is not None:
        lines[prov] = new
    elif start is not None:
        lines.insert(start + 1, new)
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines += ["memory:\n", new]
    open(path, "w").write("".join(lines))
    print(prev)
elif op == "revert":
    if prov is None or not re.match(r"^\s*provider:\s*['\"]?garvis['\"]?\s*(#.*)?$", lines[prov]):
        print("unchanged")
        sys.exit(0)
    if arg:
        lines[prov] = arg + "\n"
    else:
        del lines[prov]
        # drop a `memory:` header we left with no children
        rest = lines[start + 1:end - 1]
        if not any(l.strip() and not l.lstrip().startswith("#") for l in rest):
            del lines[start]
    open(path, "w").write("".join(lines))
    print("reverted")
PYEOF
}

# ---------------------------------------------------------------------------
# .env managed block (never prints values)
# ---------------------------------------------------------------------------

env_block_edit() {  # env_block_edit remove | env_block_edit write <file-with-block>
    python3 - "$ENV_FILE" "$ENV_BEGIN" "$ENV_END" "$@" <<'PYEOF'
import os, sys
path, begin, end, op = sys.argv[1:5]
try:
    lines = open(path).read().splitlines(keepends=True)
except FileNotFoundError:
    lines = []
out, inside = [], False
for l in lines:
    s = l.rstrip("\n")
    if s == begin:
        inside = True
        continue
    if inside and s == end:
        inside = False
        continue
    if not inside:
        out.append(l)
if op == "write":
    if out and not out[-1].endswith("\n"):
        out[-1] += "\n"
    out.append(open(sys.argv[5]).read())
old = os.umask(0o077)
try:
    with open(path, "w") as f:
        f.write("".join(out))
finally:
    os.umask(old)
PYEOF
}

# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------

do_install() {
    [ -d "$PLUGIN_SRC" ] || die "Source directory $PLUGIN_SRC not found"

    if ! needs_install; then
        info "Plugin already installed and up-to-date. Nothing to do."
        return 0
    fi

    local factory_root kb_root flags_path hash
    factory_root=$(resolve_factory_root)
    kb_root="${GARVIS_KB_ROOT:-$HOME/code/garvis-memory}"
    flags_path="${GARVIS_FLAGS_PATH:-$factory_root/config/factory-flags.yaml}"
    hash=$(src_hash)
    # Factory venv site-packages, appended (not prepended) to sys.path by the plugin:
    # the gateway runtime lacks PyYAML, which factory/flags.py imports.
    local fpy extra_site=""
    fpy="${GARVIS_FACTORY_PYTHON:-$HOME/.venvs/factory/bin/python}"
    if [ -n "${GARVIS_EXTRA_SITE:-}" ]; then
        extra_site="$GARVIS_EXTRA_SITE"
    elif [ -x "$fpy" ]; then
        extra_site=$("$fpy" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])' 2>/dev/null) || extra_site=""
    fi

    if [ "$DRY_RUN" -eq 1 ]; then
        info "[dry-run] Would copy $PLUGIN_SRC -> $PLUGIN_DST"
        info "[dry-run] Would back up $CONFIG_FILE and set memory.provider: garvis"
        info "[dry-run] Would write GARVIS_FACTORY_ROOT=$factory_root, GARVIS_KB_ROOT=$kb_root,"
        info "[dry-run]   GARVIS_FLAGS_PATH=$flags_path, GARVIS_EXTRA_SITE=$extra_site"
        info "[dry-run]   as a managed block in $ENV_FILE"
        return 0
    fi

    # Previous install state survives a re-install (source changed): the
    # pre-install backup stays the one recorded at the FIRST install.
    local prev_backup prev_backup_md5 prev_post_md5 prev_line prev_env_backup
    prev_backup=$(marker_get config_backup)
    prev_backup_md5=$(marker_get config_backup_md5)
    prev_post_md5=$(marker_get config_post_md5)
    prev_line=$(marker_get config_prev_provider_line)
    prev_env_backup=$(marker_get env_backup)
    local first_install=1
    [ -f "$MARKER_FILE" ] && first_install=0

    info "Installing garvis MemoryProvider plugin..."
    mkdir -p "$HERMES_HOME/plugins"
    (umask 077; mkdir -p "$BACKUP_DIR")

    # 1. Plugin copy: stage, then swap. Any cp failure aborts (set -e).
    local stage="$PLUGIN_DST.staging.$$"
    rm -rf "$stage"
    cp -R "$PLUGIN_SRC" "$stage"
    find "$stage" -name __pycache__ -type d -prune -exec rm -rf {} +
    [ -f "$stage/__init__.py" ] && [ -f "$stage/plugin.yaml" ] || { rm -rf "$stage"; die "plugin copy incomplete"; }
    rm -rf "$PLUGIN_DST"
    mv "$stage" "$PLUGIN_DST"
    info "Copied plugin -> $PLUGIN_DST"

    # 2-3. config.yaml backup + targeted edit.
    local ts backup="" backup_md5="" line post_md5
    ts=$(date +%Y%m%d%H%M%S)
    if [ "$first_install" -eq 1 ]; then
        if [ -f "$CONFIG_FILE" ]; then
            backup="$BACKUP_DIR/config.yaml.$ts.bak"
            cp -p "$CONFIG_FILE" "$backup"
            backup_md5=$(md5_file "$backup")
            info "Backed up $CONFIG_FILE -> $backup (md5 $backup_md5)"
        fi
        line=$(config_edit set)
        post_md5=$(md5_file "$CONFIG_FILE")
    else
        backup="$prev_backup"; backup_md5="$prev_backup_md5"; line="$prev_line"
        if [ -f "$CONFIG_FILE" ] && [ "$(md5_file "$CONFIG_FILE")" = "$prev_post_md5" ]; then
            post_md5="$prev_post_md5"           # untouched since first install
        else
            config_edit set >/dev/null          # idempotent; operator edits kept
            post_md5="none"                     # operator edited: uninstall does a targeted revert
        fi
    fi
    info "Set memory.provider: garvis in $CONFIG_FILE"

    # 4. .env managed block.
    local env_backup="$prev_env_backup"
    if [ -f "$ENV_FILE" ] && [ "$first_install" -eq 1 ]; then
        env_backup="$BACKUP_DIR/env.$ts.bak"
        (umask 077; cp -p "$ENV_FILE" "$env_backup")
        info "Backed up $ENV_FILE -> $env_backup"
    fi
    local blk
    blk=$(mktemp)
    printf '%s\nGARVIS_FACTORY_ROOT="%s"\nGARVIS_KB_ROOT="%s"\nGARVIS_FLAGS_PATH="%s"\nGARVIS_EXTRA_SITE="%s"\n%s\n' \
        "$ENV_BEGIN" "$factory_root" "$kb_root" "$flags_path" "$extra_site" "$ENV_END" > "$blk"
    env_block_edit write "$blk"
    rm -f "$blk"
    rm -f "$LEGACY_ENV_SH"
    info "Wrote GARVIS_FACTORY_ROOT / GARVIS_KB_ROOT / GARVIS_FLAGS_PATH / GARVIS_EXTRA_SITE block to $ENV_FILE"
    info "  GARVIS_FACTORY_ROOT=$factory_root"

    # 5. Marker LAST.
    cat > "$MARKER_FILE" <<EOF
installed_by=install-memory-provider.sh
installed_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
src_hash=$hash
plugin_version=$({ grep '^version:' "$PLUGIN_DST/plugin.yaml" || true; } | awk '{print $2}')
factory_root=$factory_root
config_backup=$backup
config_backup_md5=$backup_md5
config_post_md5=$post_md5
config_prev_provider_line=$line
env_backup=$env_backup
EOF
    info "Wrote marker file: $MARKER_FILE"
    info "Install complete. Restart the Hermes gateway when idle and drained, then check:"
    info "  hermes memory status   # expect Provider: garvis"
}

# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------

do_uninstall() {
    if [ ! -f "$MARKER_FILE" ]; then
        info "Plugin not installed (no marker file). Nothing to do."
        return 0
    fi
    local backup backup_md5 post_md5 line
    backup=$(marker_get config_backup)
    backup_md5=$(marker_get config_backup_md5)
    post_md5=$(marker_get config_post_md5)
    line=$(marker_get config_prev_provider_line)

    if [ "$DRY_RUN" -eq 1 ]; then
        info "[dry-run] Would remove $PLUGIN_DST, the managed block in $ENV_FILE,"
        info "[dry-run]   and revert memory.provider in $CONFIG_FILE"
        return 0
    fi

    info "Uninstalling garvis MemoryProvider plugin..."

    if [ -f "$CONFIG_FILE" ]; then
        local live_md5
        live_md5=$(md5_file "$CONFIG_FILE")
        if [ -n "$backup" ] && [ -f "$backup" ] && [ "$live_md5" = "$post_md5" ] \
           && [ "$(md5_file "$backup")" = "$backup_md5" ]; then
            cp -p "$backup" "$CONFIG_FILE"
            info "Restored $CONFIG_FILE from pre-install backup $backup (md5 verified)"
        else
            local r
            r=$(config_edit revert "$line")
            if [ "$r" = "reverted" ]; then
                info "Reverted memory.provider in $CONFIG_FILE (config changed since install; other edits kept)"
            else
                info "memory.provider in $CONFIG_FILE is not garvis; left unchanged"
            fi
        fi
    fi

    if [ -f "$ENV_FILE" ]; then
        env_block_edit remove
        info "Removed the garvis block from $ENV_FILE"
    fi
    rm -f "$LEGACY_ENV_SH"

    rm -rf "$PLUGIN_DST"
    info "Removed $PLUGIN_DST"
    info "Uninstall complete. Restart the Hermes gateway when idle and drained, then check:"
    info "  hermes memory status   # expect Provider: (none — built-in only)"
}

do_status() {
    if [ -f "$MARKER_FILE" ]; then
        info "installed: $(marker_get installed_at) src_hash=$(marker_get src_hash)"
        needs_install && info "plugin source changed since install (re-run install)"
    else
        info "not installed"
    fi
    if [ -f "$ENV_FILE" ] && grep -qxF "$ENV_BEGIN" "$ENV_FILE"; then
        info "env block present in $ENV_FILE"
    else
        info "env block absent"
    fi
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

ACTION=""
while [ $# -gt 0 ]; do
    case "$1" in
        install|uninstall|status) ACTION="$1"; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        *) die "Unknown argument: $1. Usage: $0 install|uninstall|status [--dry-run]" ;;
    esac
done
[ -n "$ACTION" ] || die "Usage: $0 install|uninstall|status [--dry-run]"

REPO_ROOT=$(cd "$(dirname "$0")/../.." && pwd)
PLUGIN_SRC="$REPO_ROOT/ops/hermes/memory-provider"

case "$ACTION" in
    install)   do_install ;;
    uninstall) do_uninstall ;;
    status)    do_status ;;
esac
