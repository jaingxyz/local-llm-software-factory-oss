#!/bin/bash
# factory-status-reaper.sh — Hermes cron (every 5m, no agent). Exits in seconds.
# A round whose factory-job.sh was killed from outside (e.g. Hermes 3600s script timeout kills the
# whole tree, including factory-job.sh's own watchdog/trap) can leave jobs/<card>.rN.status = running
# (or the non-terminal "failed engine=..."). If no factory-job.sh process for that card exists and
# the status file is >120s old (and <72h old), back it up and mark it
#   aborted orphaned (no factory-job process; reaped by factory-status-reaper <ts>)
# then send one needs-action report. Prints nothing when there is nothing to do (silent cron).
# Repo source of truth since factory-63 (ops/hermes; ops/install.sh installs it to ~/.hermes/scripts and
# creates the 5-minute Hermes cron idempotently). Test overrides: FACTORY_JOBS_DIR, REAPER_PS (process lister),
# FACTORY_REPO / FACTORY_PY (factory-85 re-review drain).
# Rollback: cancel the cron "factory-status-reaper" and delete this file; restore any
# jobs/<card>.rN.status from its .bak-before-reap-<ts> sibling.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"
J="${FACTORY_JOBS_DIR:-$HOME/.hermes/handoffs/jobs}"
now=$(date +%s); TS=$(date +%Y%m%d-%H%M%S)
# Fail closed: if the process list cannot be read, reap nothing.
procs=$(${REAPER_PS:-ps -axo command=}) || exit 0
procs=$(printf '%s\n' "$procs" | grep -E '/factory-job\.sh ' | grep -v -E 'factory-wait-for-idle-then|grep ')
for f in "$J"/*.r[0-9]*.status; do
  [ -f "$f" ] || continue
  st=$(head -1 "$f" 2>/dev/null)
  case "$st" in running*|failed\ engine=*) ;; *) continue;; esac
  m=$(stat -c %Y "$f" 2>/dev/null || stat -f %m "$f" 2>/dev/null || echo "$now"); age=$((now - m))
  [ $age -gt 120 ] && [ $age -lt 259200 ] || continue
  bn=$(basename "$f" .status); card=${bn%.r*}; rn=${bn##*.r}
  if printf '%s\n' "$procs" | grep -qF "/factory-job.sh $card "; then continue; fi
  cp -p "$f" "$f.bak-before-reap-$TS"
  echo "aborted orphaned (no factory-job process; last_status=$st; reaped by factory-status-reaper $TS)" > "$f"
  echo "reaped $card r$rn (was '$st', age ${age}s)"
  "$HOME/.hermes/bin/factory-report.sh" "$card" needs-action "r$rn status was '$st' with no factory-job process (killed from outside, e.g. cron timeout); marked aborted by factory-status-reaper" >/dev/null 2>&1 || true
done
# factory-85 (docs/engine-fallback.md "Claude quota window"): drain the Claude re-review queue of agy-approved PRs
# every tick, not only when some factory job ends. engine_quota itself skips while the window is active and holds a
# run lock, so this is a cheap no-op until Claude is back. Silent: output goes to $J/claude-rereview.log.
QF="${HERMES_HOME:-$HOME/.hermes}/state/engines/claude-rereview.jsonl"
if grep -q '"status": "pending"' "$QF" 2>/dev/null; then
  RR="${FACTORY_REPO:-$HOME/code/local-llm-software-factory}"; RPY="${FACTORY_PY:-$HOME/.venvs/factory/bin/python}"
  # factory-107: no nohup. macOS nohup calls _vprocmgr_detach_from_console() and exits "can't detach from
  # console" *before* exec when there is no per-user console session (tart exec guest agent, launchd daemons),
  # so the drain never ran there. Instead the factory-detach.sh pattern, synchronously: perl forks, the child
  # setsid()s and forks the drain, then exits; perl waits for it, so the drain is already in its own session
  # (and reparented to launchd) before this script exits, and a process-group/session teardown of the cron or
  # exec caller cannot kill it. SIGHUP ignored; stdin /dev/null; all output to the log (silent cron).
  # Without perl: plain background double fork (no setsid). That fallback is NOT protected from a
  # process-group/session teardown of the caller (the drain stays in the caller's group); it only avoids
  # nohup's console failure. Acceptable because perl ships with macOS (host and guest).
  DL="$J/claude-rereview.log"; DCMD=("$RPY" -m factory.runner.engine_quota rereview run --jobs-dir "$J")
  if [ -x "$RPY" ] && [ -d "$RR/factory" ]; then
    if command -v perl >/dev/null 2>&1; then
      (cd "$RR" && trap '' HUP && exec perl -MPOSIX -e '
        defined(my $p = fork) or die "factory-status-reaper: fork: $!\n";
        if ($p) { waitpid($p, 0); exit 0 }
        POSIX::setsid();
        defined(my $q = fork) or die "factory-status-reaper: fork: $!\n";
        POSIX::_exit(0) if $q;
        exec { $ARGV[0] } @ARGV or die "factory-status-reaper: exec $ARGV[0]: $!\n";' -- "${DCMD[@]}" >>"$DL" 2>&1 </dev/null)
    else
      (cd "$RR" && trap '' HUP && exec "${DCMD[@]}" >>"$DL" 2>&1 </dev/null &)
    fi
  fi
fi
# factory-143 post-merge health watch (docs/design/review-and-merge.md "Post-merge health watch"): once a card
# has merged, check every tick for 30 min idle with live cards queued, or the same merged-path failure twice;
# either opens and merges a revert PR, holds the offending card with the reason and resumes the rest of the
# queue. Silent: output goes to $J/health-watch.log; a revert or a failed revert sends one needs-action.
if ls "$J"/*.merged >/dev/null 2>&1; then
  RR="${FACTORY_REPO:-$HOME/code/local-llm-software-factory}"; RPY="${FACTORY_PY:-$HOME/.venvs/factory/bin/python}"
  HT="${FACTORY_TASKS_DIR:-$HOME/.hermes/handoffs/tasks}"; HL="$J/health-watch.log"
  if [ -x "$RPY" ] && [ -d "$RR/factory" ]; then
    (cd "$RR" && "$RPY" -m factory.health_watch --jobs-dir "$J" --tasks-dir "$HT" \
      --inbox-dir "$(dirname "$HT")/inbox" --repo "$RR") >>"$HL" 2>&1 </dev/null; hrc=$?
    [ $hrc -eq 0 ] || "$HOME/.hermes/bin/factory-report.sh" health-watch needs-action \
      "post-merge health watch rc=$hrc: $(tail -1 "$HL" 2>/dev/null)" >/dev/null 2>&1 || true
  fi
fi
# Merge-progress watch (docs/design/review-and-merge.md "Merge-progress watch"): activity is not progress. When nothing has
# merged for FACTORY_NO_PROGRESS_HOURS (default 3) while cards are queued or running, send one escalation naming the
# card family that keeps splitting or retrying. At most one ping per hour (marker $J/.no-progress-reported). Never fails the tick.
RR="${FACTORY_REPO:-$HOME/code/local-llm-software-factory}"; RPY="${FACTORY_PY:-$HOME/.venvs/factory/bin/python}"
HT="${FACTORY_TASKS_DIR:-$HOME/.hermes/handoffs/tasks}"; NPM="$J/.no-progress-reported"
if [ -x "$RPY" ] && [ -d "$RR/factory" ] && [ -f "$RR/factory/progress_watch.py" ]; then
  npo=$(cd "$RR" && "$RPY" -m factory.progress_watch --jobs-dir "$J" --tasks-dir "$HT" --repo "$RR" \
    --queue-file "${FACTORY_QUEUE_FILE:-$(dirname "$HT")/inbox/state/queue.json}" --hours "${FACTORY_NO_PROGRESS_HOURS:-3}" 2>/dev/null </dev/null); nprc=$?
  if [ $nprc -eq 3 ]; then
    npm=$(stat -f %m "$NPM" 2>/dev/null || stat -c %Y "$NPM" 2>/dev/null || echo 0)
    if [ $((now - npm)) -ge 3600 ]; then
      touch "$NPM"; "$HOME/.hermes/bin/factory-report.sh" factory escalation "$npo" >/dev/null 2>&1 || true
    fi
  fi
fi
# Post-merge self-install (docs/design/review-and-merge.md "Post-merge self-install"): every tick, install any
# component in ops/hermes/installed-components.json whose installed copy drifted from origin/main, only when
# the installer's busy guard says idle (pending otherwise). Failures alert and roll back inside the module.
if [ -x "${RPY:-}" ] && [ -f "${RR:-}/factory/self_install.py" ]; then
  (cd "$RR" && "$RPY" -m factory.self_install run --repo "$RR") >>"$J/self-install-run.log" 2>&1 </dev/null || true
fi
# Merge check-in retry: a merged card whose check-in ping failed is retried here (3 attempts total,
# then "giving up" is logged once). Never pings old merges that were never tried. Silent; best-effort.
if [ -x "${RPY:-}" ] && [ -f "${RR:-}/factory/kanban/merge_checkin.py" ] && ls "$J"/*.merged.ping-attempts >/dev/null 2>&1; then
  (cd "$RR" && "$RPY" -m factory.kanban.merge_checkin sweep --jobs-dir "$J" \
    --tasks-dir "${FACTORY_TASKS_DIR:-$HOME/.hermes/handoffs/tasks}") >/dev/null 2>>"$J/merge-checkin.log" </dev/null || true
fi
# Finished-card branch cleanup: leftover wip/timeout-split snapshots and the
# merged card branch of any card that is .done. Never deletes a branch for a
# queued, running, or held-unfinished card. SHA logged first. Best-effort.
if [ -x "${RPY:-}" ] && [ -d "${RR:-}/factory/runner" ] && [ -f "$RR/factory/runner/branch_cleanup.py" ]; then
  HT="${FACTORY_TASKS_DIR:-$HOME/.hermes/handoffs/tasks}"
  (cd "$RR" && "$RPY" -m factory.runner.branch_cleanup --sweep --repo "$RR" \
    --jobs-dir "$J" --tasks-dir "$HT" --inbox-dir "$(dirname "$HT")/inbox") \
    >>"$J/branch-cleanup-run.log" 2>&1 || true
fi
exit 0
