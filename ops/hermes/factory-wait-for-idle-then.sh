#!/bin/bash
# Repo source of truth since factory-62 (installed to ~/.hermes/bin by ops/install.sh, which backs up the old copy).
# Host stall/job-cap override (t-ref). Safe: only exports env; does not edit factory-job.sh.
if [ -f "$HOME/.hermes/config/factory-stall.env" ]; then
  set -a
  # shellcheck source=/dev/null
  . "$HOME/.hermes/config/factory-stall.env"
  set +a
fi
# Wait until no factory-job is running, no status file is "running",
# and predecessor cards (if any) are terminal, then exec the remaining args.
# Used so requeued Claude rounds do not compete with an in-flight card.
# Rollback: delete this helper and the 49/50 wrappers/crons.
set -eu
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:$PATH"
J="${FACTORY_JOBS_DIR:-$HOME/.hermes/handoffs/jobs}"
PRED="${1:-}"
shift
# remaining: optional more PRED= cards, then --, then command
PREDS=()
if [ -n "$PRED" ] && [ "$PRED" != "--" ]; then
  PREDS+=("$PRED")
  while [ $# -gt 0 ] && [ "$1" != "--" ]; do
    PREDS+=("$1"); shift
  done
fi
if [ "${1:-}" = "--" ]; then shift; fi
if [ $# -lt 1 ]; then
  echo "usage: factory-wait-for-idle-then.sh [pred-card ...] -- cmd..." >&2
  exit 2
fi

cron_busy_for() {
  local card="$1"
  python3 -c '
import json,sys
from pathlib import Path
card=sys.argv[1]
p=Path.home()/".hermes/cron/jobs.json"
try:
    data=json.loads(p.read_text())
except Exception:
    sys.exit(0)
jobs=data if isinstance(data,list) else data.get("jobs") or data
if isinstance(jobs, dict):
    jobs=list(jobs.values())
for j in jobs:
    if not isinstance(j, dict):
        continue
    name=str(j.get("name") or "")
    if not name.startswith("fj-"+card+"-r"):
        continue
    if j.get("enabled") is False:
        continue
    state=str(j.get("state") or "").lower()
    if state in ("paused","completed"):
        continue
    # enabled and not completed/paused
    sys.exit(1)
sys.exit(0)
' "$card"
}

card_terminal() {
  local card="$1"
  # merged or latest status is done/aborted/failed, and no running, and no pending next wrapper
  [ -f "$J/${card}.merged" ] && return 0
  local latest=""
  local n=0
  local f
  for f in "$J/${card}".r*.status; do
    [ -f "$f" ] || continue
    bn=$(basename "$f")
    rn=${bn##*.r}; rn=${rn%.status}
    if [ "$rn" -ge "$n" ] 2>/dev/null; then n=$rn; latest=$f; fi
  done
  [ -n "$latest" ] || return 1
  local st
  st=$(head -1 "$latest" || true)
  case "$st" in
    running*|failed\ engine=*) return 1 ;;
    done*|aborted*|failed*) ;;
    *) return 1 ;;
  esac
  # a next-round wrapper with no status means a cron is about to start
  if ls "$HOME/.hermes/scripts/fj-${card}-"*-r$((n+1)).sh >/dev/null 2>&1; then
    if [ ! -f "$J/${card}.r$((n+1)).status" ]; then
      return 1
    fi
  fi
  cron_busy_for "$card" || return 1
  return 0
}

idle() {
  # Wait wrappers mention factory-job.sh as the command they will exec, so a
  # raw pgrep -f 'factory-job.sh ' matches the wrappers and would deadlock.
  # Only treat an actual factory-job.sh process as busy.
  if ps -ax -o command= | awk '
    /factory-wait-for-idle-then\.sh/ { next }
    /\/factory-job\.sh / || /^factory-job\.sh / { found=1; exit }
    END { exit found ? 0 : 1 }
  '; then
    return 1
  fi
  local f
  for f in "$J"/*.r*.status; do
    [ -f "$f" ] || continue
    case "$(head -1 "$f" 2>/dev/null)" in
      running*) return 1 ;;
    esac
  done
  return 0
}

# factory-62 (docs/parallel-slots.md): slot-aware idle. parallel_slots=on => the repo's Python check decides
# (rc 0 a slot is free for this factory-job.sh round, 1 busy: two rounds running, local-model limit, dependency
# chain or memgate). rc 2 (flag off/shadow), a missing python/repo or any other rc => the single-slot idle() above.
R="${FACTORY_REPO:-$HOME/code/local-llm-software-factory}"
SLOT_PY="${FACTORY_PYTHON:-$HOME/.venvs/factory/bin/python}"
slot_idle() {
  local rc=2
  if [ -x "$SLOT_PY" ] && [ -d "$R/factory" ]; then
    rc=0; (cd "$R" && "$SLOT_PY" -m factory.kanban.parallel_slots idle --jobs-dir "$J" -- "$@") >/dev/null 2>&1 || rc=$?
  fi
  case "$rc" in 0) return 0;; 1) return 1;; esac
  idle
}

echo "$(date '+%F %T %Z') wait-for-idle preds=${PREDS[*]:-none} cmd=$*"
while true; do
  ready=1
  if ! slot_idle "$@"; then ready=0; fi
  for c in "${PREDS[@]:-}"; do
    [ -n "$c" ] || continue
    if ! card_terminal "$c"; then ready=0; break; fi
  done
  if [ "$ready" -eq 1 ]; then
    echo "$(date '+%F %T %Z') predecessors terminal and factory idle; starting $*"
    exec "$@"
  fi
  sleep 60
done
