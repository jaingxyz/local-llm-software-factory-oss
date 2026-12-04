#!/usr/bin/env bash
# Daily OSS export sync (Hermes cron factory-oss-sync).
#
# Fetches private main, rebuilds the cleaned export when it changed, runs the
# leak scanners, runs the fresh-install e2e only when the factory and :8000 are
# free, and — after those gates pass — adds one new commit on the local clone
# of the future public repo (~/code/local-llm-software-factory-oss). Pushing is
# refused unless ~/.hermes/state/oss-publish-approved exists. This script never
# creates that file, never creates the public GitHub repo, never force-pushes,
# and never starts, stops or reconfigures :8000.
#
# Usage:
#   scripts/factory-oss-sync.sh [--skip-e2e] [--no-push] [...]
#   OSS_SYNC_SKIP_E2E=1 scripts/factory-oss-sync.sh
#   OSS_SYNC_NO_PUSH=1  scripts/factory-oss-sync.sh
#
# Hermes cron: copy a one-line wrapper to ~/.hermes/scripts/factory-oss-sync.sh
# (see ops/install.sh). With --no-agent, Hermes delivers this script's stdout.
set -euo pipefail

_d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _c in "$_d/../ops/lib/toolchain.sh" \
  "${HOME:-}/code/local-llm-software-factory/ops/lib/toolchain.sh"; do
  [ -f "$_c" ] && . "$_c" && break
done
unset _c
if [ -z "${_FACTORY_TOOLCHAIN_LOADED:-}" ]; then
  echo "$0: toolchain.sh not found" >&2
  exit 1
fi

_repo_ok() { [ -n "${1:-}" ] && [ -f "$1/factory/oss_sync.py" ]; }
REPO_ROOT=""
for _r in "$(cd "$_d/.." 2>/dev/null && pwd)" "${FACTORY_ROOT:-}" \
  "${HOME:-}/code/local-llm-software-factory"; do
  if _repo_ok "$_r"; then REPO_ROOT="$_r"; break; fi
done
unset _d _r
if [ -z "$REPO_ROOT" ]; then
  echo "Error: factory repo with factory.oss_sync not found (set FACTORY_ROOT)" >&2
  exit 1
fi
cd "$REPO_ROOT"
export PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}"
export FACTORY_ROOT="$REPO_ROOT"

# Argument-less Hermes wrapper: honour env flags.
case "${OSS_SYNC_SKIP_E2E:-}" in
  1|true|yes|on) set -- --skip-e2e "$@" ;;
esac
case "${OSS_SYNC_NO_PUSH:-}" in
  1|true|yes|on) set -- --no-push "$@" ;;
esac

PY="$(factory_python)" || { echo "factory-oss-sync: no usable python (set FACTORY_PYTHON)" >&2; exit 1; }
exec "$PY" -m factory.oss_sync "$@"
