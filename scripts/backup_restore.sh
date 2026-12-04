#!/bin/bash
# Backup + restore drill (plan v3 Step 0 guardrails). Never touches real dirs on restore.
#   backup_restore.sh backup  <repo> <hermes_dir> <out_dir>   -> repo.bundle + hermes.tar.gz + manifest
#   backup_restore.sh restore <out_dir> <scratch_dir>           -> clones bundle, untars hermes into scratch
#   backup_restore.sh verify  <out_dir> <scratch_dir>           -> compares restored HEAD and file list to backup
# Hermes excludes: big caches/model files, venvs, and backups. Secrets ARE included in the archive (it is a backup);
# keep out_dir private (chmod 700) and never commit/upload it.
set -euo pipefail
# Python/Git resolution: ops/lib/toolchain.sh (FACTORY_PYTHON, GARVIS_VENV_PYTHON, FACTORY_GIT).
_d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _c in "$_d/../lib/toolchain.sh" "$_d/lib/toolchain.sh" "$_d/../ops/lib/toolchain.sh" \
  "${HOME:-}/.hermes/lib/toolchain.sh" "${HOME:-}/code/local-llm-software-factory/ops/lib/toolchain.sh"; do
  [ -f "$_c" ] && . "$_c" && break
done
unset _d _c
if [ -z "${_FACTORY_TOOLCHAIN_LOADED:-}" ]; then
  echo "$0: toolchain.sh not found" >&2
  exit 1
fi
PY="$(factory_python)" || { echo "backup_restore: no usable python3 (set FACTORY_PYTHON or GARVIS_VENV_PYTHON)" >&2; exit 1; }
factory_install_git || { echo "backup_restore: no usable git (set FACTORY_GIT)" >&2; exit 1; }
EXCLUDES=(--exclude=./cache --exclude=./audio_cache --exclude=./tools --exclude=./hermes-agent --exclude=./installs --exclude='*.lock' --exclude='*.sock' --exclude='*.pid' --exclude=./backups)

is_inside_or_same() {
  "$PY" -c '
import os, sys
try:
    target = os.path.realpath(sys.argv[1])
    base = os.path.realpath(sys.argv[2])
    rel = os.path.relpath(target, base)
    sys.exit(0 if rel == "." or (rel != ".." and not rel.startswith(".." + os.sep) and not rel.startswith(os.sep)) else 1)
except Exception:
    sys.exit(1)
' "$1" "$2"
}

cmd=${1:?cmd}; shift
case "$cmd" in
  backup)
    repo=$1 h=$2 out=$3
    [ -n "$out" ] || { echo "out dir required" >&2; exit 2; }
    if is_inside_or_same "$out" "$repo"; then
      echo "out dir must not be inside repo: $out" >&2; exit 2
    fi
    if is_inside_or_same "$out" "$h"; then
      echo "out dir must not be inside hermes dir: $out" >&2; exit 2
    fi
    mkdir -p "$out"; chmod 700 "$out"
    git -C "$repo" bundle create "$out/repo.bundle" --all
    git -C "$repo" rev-parse HEAD > "$out/repo.HEAD"
    "$PY" -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$repo" > "$out/repo.orig"
    "$PY" -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$h" > "$out/hermes.orig"
    tar -C "$h" "${EXCLUDES[@]}" -czf "$out/hermes.tar.gz" .
    tar -tzf "$out/hermes.tar.gz" | grep -v '/$' | sort > "$out/hermes.manifest"
    echo "backup ok: $out";;
  restore)
    out=$1 s=${2:-}
    [ -n "$s" ] || { echo "scratch dir required" >&2; exit 2; }
    orig_h=$(cat "$out/hermes.orig" 2>/dev/null || echo "$HOME/.hermes")
    orig_repo=$(cat "$out/repo.orig" 2>/dev/null || true)
    if [ -n "$orig_h" ] && [ -d "$orig_h" ] && is_inside_or_same "$s" "$orig_h"; then
      echo "scratch dir must not be inside hermes dir: $s" >&2; exit 2
    fi
    if [ -d "$HOME/.hermes" ] && is_inside_or_same "$s" "$HOME/.hermes"; then
      echo "scratch dir must not be inside real ~/.hermes: $s" >&2; exit 2
    fi
    if [ -n "$orig_repo" ] && [ -d "$orig_repo" ] && is_inside_or_same "$s" "$orig_repo"; then
      echo "scratch dir must not be inside repo: $s" >&2; exit 2
    fi
    git_root=$(git rev-parse --show-toplevel 2>/dev/null || true)
    if [ -n "$git_root" ] && is_inside_or_same "$s" "$git_root"; then
      echo "scratch dir must not be inside repo: $s" >&2; exit 2
    fi
    if is_inside_or_same "$s" "$out"; then
      echo "scratch dir must not be inside out dir: $s" >&2; exit 2
    fi
    mkdir -p "$s"
    [ -z "$(ls -A "$s")" ] || { echo "scratch not empty: $s" >&2; exit 2; }
    bundle_err=$(git bundle verify "$out/repo.bundle" 2>&1 >/dev/null) || {
      echo "bundle verify failed: $bundle_err" >&2
      exit 2
    }
    git clone -q "$out/repo.bundle" "$s/repo"
    mkdir "$s/hermes"; tar -C "$s/hermes" -xzf "$out/hermes.tar.gz"
    echo "restore ok: $s";;
  verify)
    out=$1 s=$2
    [ "$(git -C "$s/repo" rev-parse HEAD)" = "$(cat "$out/repo.HEAD")" ] || { echo "HEAD mismatch" >&2; exit 3; }
    (cd "$s/hermes" && find . ! -type d | sort) | diff - "$out/hermes.manifest" >/dev/null || { echo "manifest mismatch" >&2; exit 4; }
    echo "verify ok";;
  *) echo "unknown $cmd" >&2; exit 1;;
esac
