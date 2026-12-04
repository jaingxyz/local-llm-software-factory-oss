#!/usr/bin/env bash
# ops/vm/stage-guest.sh — stage this repo into the isolated Tart VM, offline (factory-102).
#
# Usage:
#   bash ops/vm/stage-guest.sh --dry-run <vm> [--wheels] [--dest DIR] [--guest-python-version X.Y]
#   bash ops/vm/stage-guest.sh run       <vm> [--wheels] [--dest DIR] [--guest-python-version X.Y]
#
# The host builds a git bundle of HEAD (and, with --wheels, a pip wheelhouse for
# the guest's Python) and pipes it into the guest over `tart exec -i` stdin.
# Nothing is shared or mounted; the VM is never booted, stopped or changed.
# Refuses (exit 3) unless the running `tart run` for <vm> has exactly the
# discard-only argument set. --dry-run reads `ps` and `git rev-parse` only and
# prints the plan. See docs/SETUP.md section 7.4 and factory/stage_guest.py.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$HERE/../.." && pwd)"
# shellcheck source=../lib/toolchain.sh
. "$REPO_ROOT/ops/lib/toolchain.sh"

usage() {
  sed -n '4,6p' "$0" | sed 's/^# \{0,1\}//' >&2
  exit 2
}

[ $# -ge 2 ] || usage
case "$1" in
  --dry-run|dry-run) mode=dry-run ;;
  run) mode=run ;;
  *) usage ;;
esac
shift

PY="$(factory_python)" || { echo "stage-guest: no working python" >&2; exit 2; }
cd "$REPO_ROOT"
exec env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$REPO_ROOT" "$PY" -m factory.stage_guest "$mode" "$@"
