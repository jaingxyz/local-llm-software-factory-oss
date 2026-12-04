#!/bin/bash
# factory-run-round.sh <card> <engine> <round> [mode] — the detached half of an fj-*.sh round wrapper (factory-63).
# The cron wrapper runs `factory-detach.sh fj-<card>-<engine>-rN /bin/bash factory-run-round.sh ...` and exits in ~1s;
# this script then runs in its own session (outside the Hermes 3600s cron kill), sources the host stall/job-cap
# overrides and execs factory-job.sh, so `ps` shows `.../factory-job.sh <card> ...` (factory-status-reaper,
# parallel_slots and the idle checks match that). Its own command line never contains "factory-job.sh ".
# Installed to ~/.hermes/bin by ops/install.sh. See docs/runner-wrappers.md.
[ $# -ge 3 ] || { echo "usage: factory-run-round.sh <card> <engine> <round> [mode]" >&2; exit 2; }
if [ -f "$HOME/.hermes/config/factory-stall.env" ]; then
  set -a
  # shellcheck source=/dev/null
  . "$HOME/.hermes/config/factory-stall.env"
  set +a
fi
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"
exec /bin/bash "${FACTORY_JOB_SH:-$HOME/.hermes/scripts/factory-job.sh}" "$@"
