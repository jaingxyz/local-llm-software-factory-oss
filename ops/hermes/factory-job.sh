#!/bin/bash
# Factory card job, run as a Hermes cron one-shot (--no-agent --script) so agy/claude get the
# gateway's keyring context. Usage (via per-job wrapper): factory-job.sh <card> <engine:agy|claude|hermes|strands> <round> [review-only]
# factory-63: the fj-*.sh cron wrapper only calls factory-detach.sh -> factory-run-round.sh (sources
# factory-stall.env) -> this script, in its own session, so the Hermes 3600s cron kill no longer reaches it
# (docs/runner-wrappers.md). JOB_LIMIT's watchdog still bounds the round.
# Worktree: ~/code/factory-wt/<card> on branch card/<card> (created from $FACTORY_BASE, default main, or from a card Base: wip/timeout-split/* line; PRs still target $FACTORY_BASE).
# A card whose Repo: line names another target in config/targets.yaml uses that target's repo, worktree dir, base, slug and test command (factory-155).
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH" GIT_TERMINAL_PROMPT=0 GH_PROMPT_DISABLED=1  # factory-94: a dead credential fails fast (classified github-unavailable), never hangs the round on a prompt
_d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"  # Python/Git resolution: ops/lib/toolchain.sh (FACTORY_PYTHON, FACTORY_GIT).
for _c in "$_d/../lib/toolchain.sh" "$_d/lib/toolchain.sh" "$_d/../ops/lib/toolchain.sh" \
  "${HOME:-}/.hermes/lib/toolchain.sh" "${HOME:-}/code/local-llm-software-factory/ops/lib/toolchain.sh"; do
  [ -f "$_c" ] && . "$_c" && break
done
unset _d _c
if [ -z "${_FACTORY_TOOLCHAIN_LOADED:-}" ]; then
  echo "$0: toolchain.sh not found" >&2
  exit 1
fi
[ -f "$HOME/.hermes/secrets/langfuse.env" ] && { set -a; . "$HOME/.hermes/secrets/langfuse.env"; set +a; }  # Langfuse keys for postflight scores (2026-10-26; never echoed)
card=$1 engine=$2 round=$3 mode=${4:-build}
T="$HOME/.hermes/handoffs/tasks"; R="$HOME/code/local-llm-software-factory"; WT="$HOME/code/factory-wt/$card"
PY="$(factory_python)" || PY="$HOME/.venvs/factory/bin/python"
# factory-63 runtime round-cap entry gate (docs/runner-wrappers.md): no job/log/worktree side effects before it.
# factory-runtime-cap.py (next to this script, else ~/.hermes/bin) reads "Round cap: N." from the task header
# (none => default 4, like the fix-round cap below); missing task file, ambiguous/malformed cap, round over the
# cap, or no gate script at all => refused, rc 2 (fail closed).
if ! [[ "$card" =~ ^[a-zA-Z0-9_.-]+$ ]]; then echo "$0: invalid card name '$card'" >&2; exit 2; fi
CAPGATE=""; for _c in "$(dirname "${BASH_SOURCE[0]}")/factory-runtime-cap.py" "$HOME/.hermes/bin/factory-runtime-cap.py"; do [ -f "$_c" ] && { CAPGATE=$_c; break; }; done
if [ -z "$CAPGATE" ] || ! "$PY" "$CAPGATE" "$T/$card.md" "$round"; then echo "$0: round cap gate refused $card r$round (gate=${CAPGATE:-missing})" >&2; exit 2; fi
J="$HOME/.hermes/handoffs/jobs"; mkdir -p "$J"; S="$J/$card.r$round"; log="$S.log"
# factory-120 target-repo guard (SETUP §9, docs/design/factory-design.md §3.9; factory-155: docs/design/multi-repo-factory.md).
# A card builds this repo ($R) unless its first "Repo:" line names another target listed in config/targets.yaml of the
# installed checkout (FACTORY_TARGETS_CONFIG overrides the file, for tests). Resolved: GR (git repo the worktree comes
# from), GH_REPO (slug for the private-visibility push guard and the PR), WT, FACTORY_BASE (fetch/start/PR base), TGT_TEST.
# $R itself stays the installed factory checkout (PYTHONPATH, kanban, state) for every card. The resolver runs by path
# from $R with -P (stdlib + yaml only), before the factory-64 exports. The push guard checks the resolved slug, and a
# non-default target also needs the worktree's origin to be that slug (origin_is_target; never an upstream).
GR="$R"; GH_REPO="jaingxyz/local-llm-software-factory"; TGT=""; TGT_TEST=""; TGT_SETUP=""
rep(){ "$HOME/.hermes/bin/factory-report.sh" "$card" "$@"; }  # defined before the guard; the report goes to $log only once the exec below has run, so the guard appends to $log itself.
foreign_repo(){ echo "=== $(date) card=$card engine=$engine round=$round mode=$mode REPO MISMATCH: card targets '$_cfr' but $1" >>"$log" 2>&1
  echo "aborted foreign-repo" > "$S.status"
  rep needs-action "r$round engine=$engine foreign-repo: card targets '$_cfr' but $1; not built, pushed or PR'd (see $log)"; exit 0; }
if [ -f "$T/$card.md" ]; then  # first "Repo:" line; local-llm-software-factory or jaingxyz/local-llm-software-factory or no Repo: line => this repo, exactly as before (no resolver call). Anything else is resolved; unlisted => needs-action before any worktree, engine, git or gh step.
  _cfr=$(grep -E '^Repo:[[:space:]]+[A-Za-z0-9_./-]+' "$T/$card.md" 2>/dev/null | head -1 | sed -E 's#^Repo:[[:space:]]+([A-Za-z0-9_./-]+).*#\1#')
  _cfr="${_cfr%.}"  # a trailing dot is sentence punctuation ("Repo: local-llm-software-factory. Data class: O.")
  if [ -n "$_cfr" ] && [ "$_cfr" != "local-llm-software-factory" ] && [ "$_cfr" != "jaingxyz/local-llm-software-factory" ]; then
    _tgt=$("$PY" -P "$R/factory/targets.py" resolve "$_cfr" --card "$card" --config "${FACTORY_TARGETS_CONFIG:-$R/config/targets.yaml}" 2>/dev/null) || _tgt=""
    [ -n "$_tgt" ] || foreign_repo "it is not a target listed in config/targets.yaml"
    _tv(){ printf '%s\n' "$_tgt" | sed -n "s/^$1: //p" | head -1; }
    if [ "$(_tv name)" != "local-llm-software-factory" ]; then
      TGT=$(_tv name); GR=$(_tv path); GH_REPO=$(_tv gh); WT=$(_tv worktree_dir); FACTORY_BASE=$(_tv base); TGT_TEST=$(_tv test_command); TGT_SETUP=$(_tv setup_command)
      [[ "$TGT" =~ ^[A-Za-z0-9_.-]+$ ]] && [[ "$GH_REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] && [[ "$FACTORY_BASE" =~ ^[A-Za-z0-9_./-]+$ ]] && [[ "$GR" == /* ]] && [[ "$WT" == /* ]] && [ -n "$TGT_TEST" ] \
        || foreign_repo "its config/targets.yaml entry is incomplete or invalid"
    fi
  fi
fi
# factory-64 (docs/engine-scope.md): an engine writes $WT, so no job-side python may import code from it. With
# PYTHONSAFEPATH no cwd/script dir is put on sys.path; PYTHONPATH=$R makes every `$PY -m factory…` helper below
# (also those run with cwd $WT) load the installed checkout; FACTORY_DATA_ROOT keeps their flags/state in $WT as
# before. The sandboxed engine and job steps get the original PYTHONPATH back (scope.scoped_env).
# factory-82 (docs/token-ledger.md): token-ledger rows always go to $R/state (never the worktree); Strands uses the
# :18000 token proxy when it answers and :8000 directly when it does not (FACTORY_TOKEN_PROXY_URL= disables it).
export FACTORY_PYTHONPATH_ORIG="${PYTHONPATH:-}" PYTHONSAFEPATH=1 PYTHONPATH="$R${PYTHONPATH:+:$PYTHONPATH}" FACTORY_DATA_ROOT="$WT" FACTORY_METRICS_STATE_DIR="${FACTORY_METRICS_STATE_DIR:-$R/state}" FACTORY_TOKEN_PROXY_URL="${FACTORY_TOKEN_PROXY_URL-http://127.0.0.1:18000/v1}"
# factory-192: per-job target-repo-settings check (best-effort; never fails the job).
# Uses GH_REPO for --slug; the --default fallback is unreachable here because GH_REPO is always set above.
# Output to /dev/null; failures logged to the jobs dir.
if [ -n "${GH_REPO:-}" ]; then _tr_slug_args=(--slug "$GH_REPO"); else _tr_slug_args=(--default); fi
"$PY" -P "$R/factory/targets_repo_settings.py" ensure "${_tr_slug_args[@]}" --apply --jobs-dir "$J" >/dev/null 2>&1 || true
factory_install_git || true
exec >>"$log" 2>&1
echo "=== $(date) card=$card engine=$engine round=$round mode=$mode"
# factory-61 board hooks (see the block after memgate); defined first so a memgate defer can write back a tick claim.
kanban(){ (cd "$R" && FACTORY_DATA_ROOT="$R" $PY -m factory.kanban.claim_lane "$@" --card "$card" --round "$round" --engine "$engine" --jobs-dir "$J"); }
# factory-84 overlap during review (docs/overlap-during-review.md): state in $J/overlap.json; every call is a no-op
# without an overlap record and never fails the round. OVL=1 => this round is the overlap round the tick started.
ovl(){ (cd "$R" && FACTORY_DATA_ROOT="$R" $PY -m factory.kanban.overlap "$@" --jobs-dir "$J" --tasks-dir "$T") || true; }
OVL=""; (cd "$R" && FACTORY_DATA_ROOT="$R" $PY -m factory.kanban.overlap is-overlap --card "$card" --round "$round" --jobs-dir "$J" 2>/dev/null) && OVL=1
# factory-78: auto-commit respects .gitignore (plain git add -A, never -f) and refuses while backup files are tracked; BAK_RE = tests/test_no_backup_files_tracked.py BACKUP_PATTERNS.
BAK_RE='(\.bak([^a-zA-Z0-9][^/]*)?$|\.orig$|\.moved-[^/]*$)'; auto_commit(){ local bak; [ -n "$(git status --porcelain)" ] || return 0; bak=$(git ls-files | grep -E "$BAK_RE" | head -5 | tr '\n' ' '); if [ -n "$bak" ]; then echo "AUTO-COMMIT REFUSED: backup files tracked: $bak $(date)"; echo "failed backup files tracked engine=$engine" > "$S.status"; rep needs-action "r$round engine=$engine AUTO-COMMIT REFUSED: repo tracks backup files ($bak) - git rm --cached them (copies go to ~/.hermes/backups/); review skipped (see $log)"; exit 0; fi; git add -A -- . ':(exclude)PR_TITLE' ':(exclude)PR_BODY.md' ':(exclude,glob)state/stall/**' && { git diff --cached --quiet || git commit -qm "$card r$round: uncommitted SDE changes (auto-commit by job)"; }; }
# factory-63 memgate defer (host hotfix 2026-11-02, docs/runner-wrappers.md): ~/.hermes/bin/factory-memgate.sh <engine>
# (local hermes/strands need 12 GB free or 25 %, cloud engines 6 GB or 12 %; touch ~/.hermes/memgate.disabled to
# turn it off). Low memory => re-check every MEMGATE_SLEEP s (60) up to MEMGATE_TRIES times (15); still low =>
# status `deferred: low memory`, one needs-action, engine not started. Runs in the detached process, never in cron.
MEMGATE="$HOME/.hermes/bin/factory-memgate.sh"
if [ -x "$MEMGATE" ]; then _mg=0; until "$MEMGATE" "$engine"; do _mg=$((_mg+1))
  [ $_mg -ge "${MEMGATE_TRIES:-15}" ] && { echo "deferred: low memory $(date)"; echo "deferred: low memory" > "$S.status"; kanban end --status "deferred: low memory" || true; rep needs-action "r$round engine=$engine deferred: low memory (not started; requeue when memory frees)"; exit 0; }
  sleep "${MEMGATE_SLEEP:-60}"; done; fi # memgate-end
# factory-91 memory pause gate (docs/oom-guard.md): while memory_degrade has paused the factory (sustained low headroom with
# refused/OOM model requests), a new round waits up to gate_wait_s for headroom; still short => status `deferred: memory paused`,
# recorded as pending and re-queued automatically on resume (no needs-action). Flag memory_degrade off / not paused => rc 0.
(cd "$R" && $PY -m factory.runner.memory_degrade gate --card "$card" --round "$round" --engine "$engine"); _mdg=$?
if [ $_mdg -eq 6 ]; then echo "deferred: memory paused $(date)"; echo "deferred: memory paused" > "$S.status"; kanban end --status "deferred: memory paused" || true
  rep queued "r$round engine=$engine deferred: factory paused for low memory (not started; re-queued automatically when headroom returns)"; exit 0; fi
# Hermes maintenance pause (docs/oom-guard.md): while a maintenance job holds the lock the round does not start; it is
# recorded as pending and re-queued by the orchestrator tick once the lock is released (stale locks are ignored).
(cd "$R" && $PY -m factory.maintenance.lock gate --card "$card" --round "$round" --engine "$engine"); _mtg=$?
if [ $_mtg -eq 6 ]; then echo "deferred: Hermes maintenance $(date)"; echo "deferred: Hermes maintenance" > "$S.status"; kanban end --status "deferred: Hermes maintenance" || true
  rep queued "r$round engine=$engine deferred: Hermes maintenance is running (not started; re-queued automatically when it ends)"; exit 0; fi
# factory-61 (docs/kanban-control-plane.md): Hermes Kanban is the control plane, this job the execution plane.
# With kanban_claim_lane on, `begin` claims the card's board task (ttl >= 3600s) or adopts the tick's claim
# (FACTORY_KANBAN_TASK_ID) and registers this PID as worker_pid; the watchdog heartbeats; fin() writes back
# review (finished round) or block (stall/failure, with the reason). begin rc 10 = human hold on the board
# (round deferred; resumes when the card is back in Ready), 11 = board task done, 12 = another live run holds
# the claim for this same round (double start refused), 13 = a live claim of an earlier round still holds the card
# (this round is marked `aborted kanban-double-start` so the tick/auto-recovery see it). Memgate runs first, so a
# memory-deferred round never claims. Flag off, board down or module missing => no-op (never fails the round).
# Runs from $R (main) so card branches cut before factory-61 still get the lane.
kanban begin --pid $$; krc=$?
case $krc in
  10) echo "held board-hold engine=$engine round=$round" > "$S.status"
      rep queued "r$round engine=$engine deferred: card is held on the kanban board (resumes when moved back to Ready)"; exit 0;;
  11|12) echo "KANBAN begin rc=$krc: round not started $(date)"; exit 0;;
  13) echo "aborted kanban-double-start" > "$S.status"
      rep needs-action "r$round engine=$engine not started: an earlier round's kanban claim is still running (requeue once it is written back)"; exit 0;;
esac
echo running > "$S.status"
rep started "r$round engine=$engine mode=$mode worktree=$WT${OVL:+ overlap=1}"
# Standing coder fallback (factory-39, docs/engine-fallback.md): a failed/stalled/timed-out/EMPTY claude
# build round queues r+1 on agy (Claude stays reviewer) after class-P guard, de-dupe, one-agent check and
# agy headless probe; probe failure => needs-action "agy headless unavailable: <reason>". Runs at most once.
# factory-43c (docs/oom-guard.md): a hermes/strands round whose engine output ends in an OOM crash queues
# r+1 on the next healthy engine in CODER_FALLBACK_CHAIN (Claude stays reviewer); other local failures: no-op.
FB_DONE=""; ME=$$
# factory: a no-change fix round may continue to tests and review when the branch is ahead of base (engine rc 0, round > 1)
# and either the previous review was not CHANGES REQUESTED, or a commit is in the card worktree that is newer than that review (e.g. a fix committed or fetched there from outside the factory; the job does not fetch the card branch itself).
# No new commit since a CHANGES REQUESTED review still fails as an empty round. $1 = commits ahead of base.
nochange_ok(){ [ "${erc:-1}" -eq 0 ] && [ "$round" -gt 1 ] && [ "${1:-0}" -gt 0 ] || return 1
  local _prev="$J/$card.r$((round-1)).review.md" _ct _rt
  if grep -qiE '^[*_ #]*VERDICT[*_ ]*:?[*_ ]*CHANGES REQUESTED' "$_prev" 2>/dev/null; then
    _ct=$(git log -1 --format=%ct HEAD 2>/dev/null); _rt=$($PY -c 'import os,sys; print(int(os.path.getmtime(sys.argv[1])))' "$_prev" 2>/dev/null)
    [ -n "$_ct" ] && [ -n "$_rt" ] && [ "$_ct" -gt "$_rt" ] || return 1
  fi; return 0; }
coder_fallback(){ case "$engine" in claude|agy|hermes|strands) ;; *) return 1;; esac; [ "$mode" = build ] && [ -z "$FB_DONE" ] || return 1; FB_DONE=1
  (cd "$WT" 2>/dev/null || cd "$R"; $PY -m factory.runner.coder_fallback --card "$card" --round "$round" --engine "$engine" --status "$(cat "$S.status" 2>/dev/null)" --jobs-dir "$J" --tasks-dir "$T" --worktree "$WT" --calling-pid "$ME" --flags-path "$R/config/factory-flags.yaml"); }
# factory-50 (docs/engine-escalation.md): engine for the next fix round. After N failed local (hermes/strands)
# rounds (escalate_after_one_round off => 2, on => 1) it is Claude by default (flag escalation_engine; agy is opt-in).
# The reviewer stays claude. Kill switch / allowlist / class-P keep it local. rc 3 = card round cap reached; other errors => same engine.
next_engine(){ local out rc; out=$(cd "$WT" 2>/dev/null || cd "$R"; $PY -m factory.runner.escalation_route --card "$card" --round "$round" --engine "$engine" --status "$(cat "$S.status" 2>/dev/null)" --jobs-dir "$J" --tasks-dir "$T" --worktree "$WT" --flags-path "$R/config/factory-flags.yaml"); rc=$?
  [ $rc -eq 3 ] && return 3; [ $rc -eq 0 ] && [ -n "$out" ] && echo "$out" || echo "$engine"; }
# factory-85 quota helpers (docs/engine-fallback.md "Claude quota window"): one shared state file $HERMES_HOME/state/engines/claude-quota.json.
# quota_route <review|build|fix> <engine> prints the engine, "agy <until>" (only if escalation_engine is agy, class O, agy allowlisted) or "wait <until>" otherwise; errors => engine unchanged.
quota_route(){ $PY -m factory.runner.engine_quota route --use "$1" --engine "$2" --card "$card" --round "$round" --tasks-dir "$T" --worktree "$WT" --flags-path "$R/config/factory-flags.yaml" --log-decision 2>/dev/null || echo "$2"; }
# quota_observe <output-file> <rc> <review|build> [marker]: after every claude -p call; usage-limit error => window (parsed reset, else +1h); success => cleared.
quota_observe(){ $PY -m factory.runner.engine_quota observe --output "$1" --rc "$2" --kind "$3" ${4:+--after-marker "$4"} 2>/dev/null || true; }
quota_rereview_enqueue(){ $PY -m factory.runner.engine_quota rereview enqueue --card "$card" --round "$round" --pr "${PRURL:-}" --until "${QUOTA_WINDOW:-}" 2>/dev/null || true; }
# Detached, single-runner (flock) drain of Claude re-reviews of agy-approved PRs; a no-op while the window is active or nothing is queued.
quota_rereview_kick(){ $PY -m factory.runner.engine_quota rereview list 2>/dev/null | grep -q . || return 0; nohup $PY -m factory.runner.engine_quota rereview run --jobs-dir "$J" --tasks-dir "$T" >>"$S.claude-rereview.log" 2>&1 </dev/null & }
# factory-43a (docs/oom-guard.md): engine exit != 0 marks the round `failed engine=E rc=N` at once (it no
# longer reads `running` while tests/review run); exit 0 leaves the status untouched. Non-terminal: tests,
# review and fix-round queueing still run, the final `done` line carries engine_rc=N, and fin() treats a
# crash while it is set as an abnormal exit (the only non-terminal `failed*`). Status readers treat it like running.
# factory-229: an engine stopped by the hung-engine watchdog keeps its `aborted hung-engine` status; the job waits for
# the watchdog (which queues the retry, then TERMs the job) instead of running the empty-round / fallback path.
ERX=""; mark_engine_exit(){ case "$(cat "$S.status" 2>/dev/null)" in "aborted hung-engine"*) echo "ENGINE STOPPED by the hung-engine watchdog; waiting for it $(date)"; [ -n "${WD:-}" ] && wait "$WD" 2>/dev/null; exit 143;; esac; [ "${1:-0}" -ne 0 ] || return 0; ERX="engine_rc=$1 "; echo "failed engine=$engine rc=$1" > "$S.status"; }
# factory-43b (docs/oom-guard.md): a failed/aborted round's engine output is classified; an OOM crash opens the
# engine's breaker and marks it unhealthy with a cooldown in state/engine_health.json. Runs at most once, never fails the job.
# Local coders only. fin() passes --settle: after a watchdog kill the orphaned engine may flush its OOM line late.
OOM_DONE=""; oom_check(){ [ -z "$OOM_DONE" ] || return 0; OOM_DONE=1; [ "$mode" = build ] || return 0
  (cd "$WT" 2>/dev/null || cd "$R"; $PY -m factory.runner.oom_health --card "$card" --engine "$engine" --log "$log" --flags-path "$R/config/factory-flags.yaml" "$@") || true; }
LEARN_SD="${FACTORY_LEARN_STATE_DIR:-$R/state/learn}"; LEARN_OUTCOME=""; LEARN_RECORDED=""; learn(){ local ph=$1; shift; $PY -m factory.runner.hooks "$ph" --card "$card" --round "$round" --flags-path "$R/config/factory-flags.yaml" --jobs-dir "$J" --tasks-dir "$T" --state-dir "$LEARN_SD" "$@" || true; }; learn_memory(){ local m; m=$(learn card-memory); [ -n "$m" ] || return 0; printf '%s\n\n(card memory: regenerated cache of this card'"'"'s past reviews; GitHub PR review comments are the source of truth)\n' "$m"; }  # factory-53a learning loop (docs/learning-loop.md "factory-job.sh Integration"): Card 23 hooks from $R; learning_loop off => they print nothing (prompts unchanged); never fail the round
learn_lessons(){ local j; j=$(learn advise); [ -n "$j" ] || return 0; printf '%s' "$j" | $PY -I -c 'import json,sys; a=json.load(sys.stdin); print("LEARN ADVISE engine=%s expected_rounds=%s fallback=%s lessons=%d (advisory; routing unchanged)" % (a.get("recommended_engine"), a.get("expected_rounds"), a.get("fallback"), len(a.get("lessons") or [])), file=sys.stderr); sys.stdout.write(a.get("prompt_addition") or "")' || true; }; learn_record(){ case "$(cat "$S.status" 2>/dev/null)" in "aborted stalled"|"aborted watchdog-timeout") LEARN_OUTCOME=${LEARN_OUTCOME:-stuck};; esac; [ -n "$LEARN_OUTCOME" ] && [ -z "$LEARN_RECORDED" ] || return 0; LEARN_RECORDED=1; echo "LEARN record-outcome outcome=$LEARN_OUTCOME (no-op unless learning_loop on) $(date)"; learn record-outcome >/dev/null; }  # learn-end: record-outcome once from fin() after APPROVE+green or a terminal stuck/needs-action; new lessons stay proposed
# Abnormal-exit reporting: EXIT/TERM trap + watchdog that fires before the Hermes 3600s script timeout. factory-172: fin() runs `learn capture-lessons` each round end (no-op unless learning_loop and lesson_levels are on).
fin(){ st=$(cat "$S.status" 2>/dev/null); case "$st" in "failed engine="*) false;; done*|aborted*|failed*) ;; *) false;; esac || { echo "ABNORMAL EXIT rc=$1 status=$st $(date)"; echo "aborted rc=$1 ($2)" > "$S.status"; rep failed "r$round engine=$engine aborted: $2 rc=$1 last_status=$st (see $log)"; }; [ -n "$WD" ] && kill "$WD" 2>/dev/null; [ -n "$WS" ] && kill "$WS" 2>/dev/null
  case "$(cat "$S.status" 2>/dev/null)" in aborted*|failed*) oom_check --settle "${OOM_SETTLE_SECS:-8}"; coder_fallback;; esac; declare -F learn >/dev/null && learn capture-lessons >/dev/null; declare -F learn_record >/dev/null && learn_record; kanban end --status "$(cat "$S.status" 2>/dev/null)" --pr "${PRURL:-}" || true; rm -f "$S.reviewing"; declare -F ovl >/dev/null && ovl round-end --card "$card" --round "$round" --status "$(cat "$S.status" 2>/dev/null)"; telemetry_write; selftune_health; }
# factory-43h1 (docs/self-tuning.md): one schema-v1 row per round in $HERMES_HOME/state/round-telemetry.jsonl.
# Called once at the end of fin() (every exit path); rc args are passed only when set; never fails the job.
telemetry_write(){ (cd "$WT" 2>/dev/null || cd "$R"; $PY -m factory.runner.hooks round-telemetry --card "$card" --engine "$engine" --round "$round" ${erc:+--engine-rc "$erc"} ${trc:+--tests-rc "$trc"} ${tsecs:+--tests-s "$tsecs" --tests-mode "$tmode" --tests-log "$S.tests.log"} $([ -f "$S.overlap.json" ] && printf -- '--overlap-file %s' "$S.overlap.json") --verdict "${v:-NONE}" --wall-s "${SECONDS:-0}" --status "$(cat "$S.status" 2>/dev/null)" --tasks-dir "$T" --log "$log") || true; }
# factory-68 (docs/self-tuning.md): auto-rollback. No-op unless self_tuning is live; a failed round of an engine
# under a tuned cap, or a bad applied state, writes $HERMES_HOME/state/self-tuning.disabled (tuned caps off in every
# worktree), drops the applied caps and reports. Never edits the worktree flags file; never fails the job.
selftune_health(){ (cd "$WT" 2>/dev/null || cd "$R"; $PY -m factory.selftune.flip health --card "$card" --engine "$engine" --round "$round" ${erc:+--engine-rc "$erc"} --status "$(cat "$S.status" 2>/dev/null)" --flags-path "$R/config/factory-flags.yaml") || true; }
# factory-43h2 (docs/self-tuning.md): background wired-memory peak sampler -> $S.wired.json (read-only vm_stat
# every 5s, exits when the job PID is gone); started just before ENGINE START, killed in fin() like $WD.
WS=""; rm -f "$S.wired.json"
start_wired_sampler(){ (cd "$WT" 2>/dev/null || cd "$R"; exec $PY -m factory.selftune.wired_sampler --pid "$ME" --out "$S.wired.json") </dev/null & WS=$!; }
trap 'rc=$?; trap - EXIT; fin $rc exit' EXIT
trap 'trap - EXIT; fin 143 "killed by signal"; pkill -TERM -P $$; exit 143' TERM INT HUP
LIMIT=${JOB_LIMIT:-3480}  # factory-60: 50-min stall + 300s check fits under the 3600s Hermes cap (docs/stall-retry-compaction.md)
ELAPSED=0
# factory-84: an overlap round's paused seconds (PAUSED) do not count toward LIMIT or the stall check; its
# watchdog also runs the overlap guard (kill switch / memgate => pause, hold timeouts => resume).
PAUSED=0; T0=$(date +%s)
(
  while [ $((ELAPSED - PAUSED)) -lt $LIMIT ]; do
    STEP=300; REMAIN=$((LIMIT - ELAPSED + PAUSED)); [ $REMAIN -lt $STEP ] && STEP=$REMAIN
    sleep $STEP; ELAPSED=$((ELAPSED + STEP))
    st=$(cat "$S.status" 2>/dev/null); case "$st" in done*|aborted*) exit 0;; esac
    if [ -n "${OVL:-}" ]; then ovl enforce; _p=$(ovl paused-s --card "$card" --round "$round" --since "$T0"); case "$_p" in ''|*[!0-9]*) ;; *) PAUSED=$_p;; esac; fi
    kanban heartbeat --note "r$round engine=$engine elapsed=${ELAPSED}s${OVL:+ paused=${PAUSED}s} phase=$(cat "$S.phase" 2>/dev/null || echo post-engine)" || true
    # --- S0 Stall Check (stall_detection flag; exit 4 = stalled) ---
    if [ -f "$S.phase" ]; then
      (cd "$WT" && $PY -m factory.runner.hooks stall-check --card "$card" --worktree "$WT" --jobs-dir "$J" --round "$round" --flags-path "$R/config/factory-flags.yaml"); src=$?
      if [ $src -eq 4 ]; then
        echo "WATCHDOG stall detected exit 4 $(date)"; echo "aborted stalled" > "$S.status"
        rep needs-action "r$round engine=$engine STALLED (${FACTORY_STALL_MINUTES:-15}m without progress); worktree $WT (see $log)"
        pkill -TERM -P $ME; kill -TERM $ME; exit 4
      fi
      # --- Hung engine (factory.runner.hung_engine; hung_engine_minutes, default 10): progress = engine output
      # stream growth or a worktree/commit change, never round-log lines. Hung => stop the engine tree (TERM, KILL after
      # a grace), then one automatic same-engine retry per card per hour via a fix_round request (round cap / auto cap
      # policy apply there); a hung retry holds the card and posts one "stalled" check-in. Never touches :8000.
      _hung=$(cd "$WT" && $PY -m factory.runner.hung_engine check --card "$card" --round "$round" --engine "$engine" --jobs-dir "$J" --worktree "$WT" --flags-path "$R/config/factory-flags.yaml"); hgrc=$?
      if [ $hgrc -eq 5 ]; then
        _hwhy=${_hung#hung }; echo "WATCHDOG hung engine: $_hwhy $(date)"; echo "aborted hung-engine engine=$engine: $_hwhy" > "$S.status"
        (cd "$WT" && $PY -m factory.runner.hung_engine stop --pid "$ME" --grace "${HUNG_STOP_GRACE:-15}")
        _hact=$(cd "$WT" && $PY -m factory.runner.hung_engine recover --card "$card" --round "$round" --engine "$engine" --jobs-dir "$J" --tasks-dir "$T" --reason "$_hwhy")
        case "$_hact" in
          retry) rep queued "r$round engine=$engine hung engine ($_hwhy): engine stopped; r$((round+1)) requested on $engine (see $log)";;
          hold) rep needs-action "r$round engine=$engine hung engine again after an automatic retry ($_hwhy): engine stopped, card held (see $log)";;
          *) rep needs-action "r$round engine=$engine hung engine ($_hwhy): engine stopped, no retry queued (see $log)";;
        esac
        kill -TERM $ME; exit 5
      fi
    fi
  done
  st=$(cat "$S.status" 2>/dev/null)
  case "$st" in done*|aborted*) ;; *) echo "WATCHDOG timeout ${LIMIT}s $(date)"; echo "aborted watchdog-timeout" > "$S.status"; rep needs-action "r$round engine=$engine TIMEOUT after ${LIMIT}s (Hermes script limit 3600s); worktree $WT may hold uncommitted edits (see $log)"; pkill -TERM -P $ME; kill -TERM $ME;; esac
) & WD=$!
[ -n "${OVL:-}" ] && ovl register --card "$card" --round "$round" --pid "$ME" --wd-pid "$WD" --worktree "$WT"
FACTORY_BASE=${FACTORY_BASE:-main}; git -C "$GR" fetch -q origin "$FACTORY_BASE" 2>/dev/null  # factory-155: GR/FACTORY_BASE are the card target's (default: $R, main)
# Timeout-split children may set Base: wip/timeout-split/<parent>-rN so this worktree
# starts from the saved parent WIP, not a clean main. PRs still target $FACTORY_BASE. A card branch that already exists (the split seeds it) is reused by factory.runner.branch_reuse, never reset.
# A pre-created worktree is only reused as-is when the card already has rounds, unique
# commits, or a dirty tree; an unused clean tree is reset to $START_REF (usually
# origin/main) so the first round does not start on a stale parent WIP (see
# factory.runner.worktree_refresh).
START_REF=$($PY -m factory.runner.card_base --task "$T/$card.md" --repo "$GR" --factory-base "$FACTORY_BASE" 2>/dev/null) || START_REF=""
[ -n "$START_REF" ] || START_REF="origin/$FACTORY_BASE"
if [ "$START_REF" != "origin/$FACTORY_BASE" ]; then echo "WORKTREE BASE $START_REF (card Base: line; PRs still target $FACTORY_BASE) $(date)"; fi
if [ ! -d "$WT" ]; then $PY -m factory.runner.branch_reuse --repo "$GR" --card "$card" --worktree "$WT" --start-ref "$START_REF" || { echo "worktree failed" > "$S.status"; exit 1; }
else $PY -m factory.runner.worktree_refresh --worktree "$WT" --start-ref "$START_REF" --jobs-dir "$J" --card "$card" --round "$round" || true; fi
cd "$WT" || exit 1
# factory-64 per-card engine scope (docs/engine-scope.md): FACTORY_WORKTREE (from the wrapper) must equal $WT;
# claude/strands/hermes then start only via scope_launch (cwd locked to $WT, Seatbelt profile, claude --settings).
# factory-155: a listed non-default target also accepts the flat ~/code/factory-wt/<card> path the cron wrappers still export.
if [ -n "${FACTORY_WORKTREE:-}" ] && [ "$FACTORY_WORKTREE" != "$WT" ] && { [ -z "$TGT" ] || [ "$FACTORY_WORKTREE" != "$HOME/code/factory-wt/$card" ]; }; then
  echo "SCOPEDENIED: FACTORY_WORKTREE=$FACTORY_WORKTREE does not match worktree $WT $(date)"; echo "aborted scope-denied" > "$S.status"
  rep needs-action "r$round engine=$engine scope-denied: FACTORY_WORKTREE mismatch (see $log)"; exit 2
fi
export FACTORY_WORKTREE="$WT"
# Launcher module from the installed checkout $R first (an engine can't edit it), else this branch; a branch cut
# before factory-64 with an old $R has neither => legacy launch, logged (rollout only, never silent). exec: the
# watchdog's pkill -P reaches the launcher, which forwards TERM/INT/HUP to the engine.
SCOPE_ROOT=""; for _c in "$R" "$WT"; do [ -f "$_c/factory/runner/scope.py" ] && { SCOPE_ROOT=$_c; break; }; done; SCOPE_TGT=(); [ -n "$TGT" ] && SCOPE_TGT=(--target "$TGT" --git-repo "$GR")  # factory-155: a listed non-default target's name (nested canonical worktree) and checkout (the .git it commits through); empty for this repo => launches unchanged
# Job steps that run engine-written code (pytest, docs drift, the reviewer's pytest) run under the no-network
# "job" profile via scope.py exec (stdlib-only, run by path; PYTHONSAFEPATH: nothing is imported from the cwd).
scoped_step(){ local step=$1; shift; if [ -n "$SCOPE_ROOT" ]; then "$PY" -P "$SCOPE_ROOT/factory/runner/scope.py" exec --card "$card" --round "$round" --step "$step" --worktree "$WT" --jobs-dir "$J" --repo "$R" ${SCOPE_TGT[@]+"${SCOPE_TGT[@]}"} --python "$PY" --log "$log" -- "$@"
  else echo "SCOPE UNAVAILABLE: $step step unsandboxed $(date)" >>"$log"; env PYTHONPATH="${FACTORY_PYTHONPATH_ORIG:-}" PYTHONSAFEPATH= "$@"; fi; }
scope_launch(){ local _cwd="$PWD"; (cd "$SCOPE_ROOT" && PYTHONPATH="$SCOPE_ROOT" exec $PY -m factory.runner.scope run --card "$card" --round "$round" --engine "$engine" --prompt-file "$P" --python "$PY" --jobs-dir "$J" --repo "$R" ${SCOPE_TGT[@]+"${SCOPE_TGT[@]}"} --worktree "$WT" --cwd "$_cwd"); }
# Builder token-file fallback (the maintainer-approved 2026-11-22; host hotfix ported to the repo 2026-11-23). Background
# jobs cannot refresh the keychain OAuth session, so a Claude build that exits non-zero with an auth error after
# the last ENGINE START is retried once with the saved factory token file (the same file the Claude reviewer falls back to).
# Host switch: FACTORY_CLAUDE_AUTH=tokenfile (typically in ~/.hermes/config/factory-stall.env) uses the token file
# first when it is non-empty, and retries once with native login only if that call fails with an auth error.
# Unset or any other value keeps the original native-first order. The token only ever goes into the child's
# environment (scope.py keeps CLAUDE_CODE_OAUTH_TOKEN for claude); it is never echoed, logged or written anywhere.
CLAUDE_TOKEN_FILE="${FACTORY_CLAUDE_TOKEN_FILE:-$HOME/.hermes/secrets/claude-token}"
claude_tokenfile_present(){ grep -q "[^[:space:]]" "$CLAUDE_TOKEN_FILE" 2>/dev/null; }
claude_auth_tokenfile_first(){ [ "${FACTORY_CLAUDE_AUTH:-}" = tokenfile ] && claude_tokenfile_present; }
claude_build_auth_failed(){ [ "${engine:-}" = claude ] && [ "${erc:-0}" -ne 0 ] || return 1
  awk '/^ENGINE START engine=claude/{b="";f=1} f{b=b $0 "\n"} END{printf "%s", b}' "$log" 2>/dev/null \
    | grep -qiE 'oauth token (has )?expired|not logged in|invalid api key|please run /login|failed to authenticate|authentication_error' || return 1; }
claude_build_needs_tokenfile(){ claude_build_auth_failed && claude_tokenfile_present || return 1
  echo "BUILDER FALLBACK: claude native auth failed; retrying once with the saved token file $(date)"; }
claude_build_needs_native(){ claude_build_auth_failed || return 1
  echo "BUILDER FALLBACK: token file auth failed; retrying once with native login $(date)"; }
claude_tokenfile_run(){ CLAUDE_CODE_OAUTH_TOKEN="$(tr -d '[:space:]' < "$CLAUDE_TOKEN_FILE")" "$@"; }
target_setup(){ [ -n "$TGT" ] || return 0; $PY -m factory.runner.target_setup --worktree "$WT" --target "$TGT" --setup-command "$TGT_SETUP" --log "$S.setup.log" --cache "${FACTORY_NPM_CACHE:-$HOME/.hermes/npm-cache}" ${1:+--force}; }  # deps for a target worktree (see the call before tests; any argument forces a reinstall)
base=${BASE:-$(git -C "$WT" merge-base HEAD origin/$FACTORY_BASE)}
if [ "$mode" = build ]; then
  target_setup  # target_setup pre-engine: install deps before the builder starts (failure is logged, the round continues; the pre-test call retries and fails the tests)
  P="$J/$card.r$round.prompt"; LMEM=$(learn_memory); LLES=$(learn_lessons); SREM=$($PY -m factory.runner.scope_reminder --worktree "$WT" --card "$card" --round "$round" --jobs-dir "$J" 2>>"$log") || SREM=""  # factory-53a: memory prepended, approved lessons appended (both empty while learning_loop is off); SREM: always-on scope reminder at the top and bottom, stronger after a round with many sandbox denials (docs/engine-scope.md)
  LSKILL=$($PY -m factory.runner.factory_skill_prompt --repo "$R" 2>/dev/null) || LSKILL=""
  # factory skills (docs/design/skills-hub-and-spoke.md): factory-171 full set (config full_set: on) = the hub plus every installed spoke, for this repo and every target (record: $J/$card.r$round.skills.json); with full_set: off, the hub plus up to 2 spokes Hermes picks (rules fallback, path picks). Never fails the round.
  SKB=$($PY -m factory.runner.skill_packs builder --card "$card" --round "$round" --task-file "$T/$card.md" --jobs-dir "$J" --repo "$R" --worktree "$WT" --base "$base" --engine "$engine" --local-factory "$([ -n "$LSKILL" ] && echo yes || echo no)" 2>>"$log") || SKB=""
  # factory-171 skills check: logs the loaded names, or "skills check FAILED (builder): ..." when the expected full set was not loaded (never claims skills that are not in the prompt).
  $PY -m factory.runner.skill_packs check --of builder --card "$card" --round "$round" --jobs-dir "$J" >>"$log" 2>&1 || true
  { [ -n "$SREM" ] && { echo "$SREM"; echo; }; [ -n "$LMEM" ] && { echo "$LMEM"; echo; }; cat "$T/$card.md"; echo; [ -n "$LSKILL" ] && { echo "$LSKILL"; echo; }; [ -n "$SKB" ] && { echo "$SKB"; echo; }; echo "You are working in the git worktree $WT (branch card/$card). Run tests with: PYTHONDONTWRITEBYTECODE=1 $PY -m pytest -q -p no:cacheprovider tests . Commit your work on this branch with clear messages (git add/commit only; never push, never switch branches, never edit files outside this worktree, never touch ~/.hermes/config.yaml). Design-impact rule (factory-97): update the affected docs under docs/design/ in this branch, and update the Current plan section in docs/design/factory-design-consolidated.md (move the finished item to Done or add a Done line; python -m factory.docs.cli plan-update --item '...' can do that), or, if the change truly has no design impact, put one line in a commit message: Design impact: none — <reason>. If you update other design docs but not the Current plan, put one line: Plan update: none — <reason> (factory-merge-pr.sh refuses the PR otherwise). PR description: also write two untracked files in the worktree root (never commit them): PR_TITLE (one descriptive line) and PR_BODY.md (standalone prose: what changed and why, how it works, tests run, risks; no card numbers, no local paths, no engine or round details; last line exactly <!-- factory-card: $card -->). The job checks them with python -m factory.pr_description check and otherwise uses a template.${TGT:+ Target repo $TGT: do not install dependencies (no npm ci/npm install/pip install): the engine sandbox has no network. After you finish, the job installs dependencies outside the sandbox and runs the test step. If the branch already holds the right change, make no commit; the job then re-tests and reviews the existing commits.}";
    [ -f "$J/$card.r$round.note" ] && { echo; cat "$J/$card.r$round.note"; }
    if [ $round -gt 1 ]; then echo; echo "This is fix round $round. Address every BLOCKING/MAJOR finding (and cheap MINORs) of the Claude review below, add tests as needed, commit."; echo '--- REVIEW ---'; cat "$J/$card.r$((round-1)).review.md"; fi; [ -n "$LLES" ] && { echo; echo "$LLES"; }; [ -n "$SREM" ] && { echo; echo "$SREM"; }; } > "$P"
  # --- S0 Preflight: kill switch, cardsize advisory, class-P refusal (docs/s0-runner-integration.md) ---
  # A target-repo worktree (e.g. plumerize) has no config/ of its own; FACTORY_DATA_ROOT="$WT" would make the kill-switch and
  # class-P checks read missing files and fail closed (route=local), silently turning a Claude round into a Hermes one.
  # Read the factory's own config from $R for every card (target-repo and factory cards alike).
  pf_root="$R"  # factory settings (kill switch, class-P repos.yaml) always from the factory checkout, for every card
  pf_out=$(FACTORY_DATA_ROOT="$pf_root" $PY -m factory.runner.hooks preflight --card "$card" --worktree "$WT" --engine "$engine" --round "$round")
  pf_rc=$?
  echo "$pf_out"
  if [ $pf_rc -eq 3 ]; then
    echo "PREFLIGHT REFUSED (class-P repository with non-local engine: $engine) $(date)"
    echo "aborted preflight-refused" > "$S.status"
    rep failed "r$round engine=$engine preflight refused: class-P guard triggered"
    exit 3
  fi
  if echo "$pf_out" | grep -q "route=local"; then echo "PREFLIGHT: kill switch active, routing engine to local hermes"; engine="hermes"; fi
  # factory-85: a claude round during an active Claude quota window runs on agy only when escalation_engine is agy, the card is class O, and agy is allowlisted (factory-62 safe mode below); otherwise the card waits.
  if [ "$engine" = claude ]; then _q=$(quota_route build claude); case "$_q" in "agy "*) echo "ENGINE FALLBACK: claude -> agy (Claude quota out until ${_q#agy }) $(date)"; engine=agy;;
    "wait "*) echo "aborted preflight-refused claude-quota-wait" > "$S.status"; rep needs-action "r$round engine=claude not started: Claude quota out until ${_q#wait }; card waits (escalation_engine is not agy, class P, or agy not in its Engine allowlist) - requeue after the reset"; exit 0;; esac; fi
  # factory-43f (docs/oom-guard.md): decider shadow. Flag decider: shadow => probe headroom, ask decide()
  # (headroom is an input) and append a row to $WT/state/shadow-decisions.jsonl; off => no-op; on => refused
  # (rc 2, logged). Never changes $engine: the rc is only logged. 48b bandit hook: --learn-state-dir => $R/state/learn.
  $PY -m factory.runner.decider_shadow --card "$card" --engine "$engine" --flags-path "$R/config/factory-flags.yaml" --tasks-dir "$T" --prompt-file "$P" --state-dir "$WT/state" --learn-state-dir "${FACTORY_LEARN_STATE_DIR:-$R/state/learn}" || echo "DECIDER SHADOW rc=$? (routing unchanged) $(date)"
  # factory-43h4 (docs/self-tuning.md): self-tuning shadow. Flag self_tuning: shadow => learn per-engine caps from
  # $HERMES_HOME/state/round-telemetry.jsonl, append a row to $HERMES_HOME/state/self-tuning-shadow.jsonl and
  # refresh the digest section; off (default) => no-op. Never changes $engine.
  $PY -m factory.selftune --card "$card" --engine "$engine" --flags-path "$R/config/factory-flags.yaml" || echo "SELFTUNE SHADOW rc=$? (routing unchanged) $(date)"
  # factory-49: self_tuning: on => the line above also applies the safe learned caps (audit in
  # $HERMES_HOME/state/self-tuning-apply-audit.jsonl); export the tuned cap for this round only. Prints nothing
  # unless the flag is on now, so self_tuning: shadow is an instant rollback to the static caps.
  stc=$($PY -m factory.selftune caps --engine "$engine" --flags-path "$R/config/factory-flags.yaml" 2>/dev/null) || stc=""; case "$stc" in STRANDS_TOKEN_CAP=*[!0-9]*|STRANDS_TOKEN_CAP=) ;; STRANDS_TOKEN_CAP=[0-9]*) export "$stc"; echo "SELFTUNE APPLY engine=$engine $stc $(date)";; esac
  # factory-43e (docs/oom-guard.md): a hermes/strands round first checks memory/context headroom on :8000
  # (flag preflight_headroom, default off => rc 0, no probes). rc 5 = still insufficient after the bounded wait
  # (HEADROOM_WAIT_SEC): the engine is not started, the round is `aborted preflight-headroom` and coder_fallback
  # queues r+1 on the next usable engine (43c path). Any other rc proceeds.
  case "$engine" in hermes|strands)
    # factory-233 (docs/oom-guard.md "Admission gate and fail fast"): the same fits() decision the :18000 proxy
    # makes (memory_admission check, run from $R so it works while the proxy still has older code loaded). Still
    # refused after gate_wait_s => no local session; the round goes straight to the coder fallback (claude).
    (cd "$R" && $PY -m factory.runner.memory_admission check --prompt-file "$P"); _mac=$?
    if [ $_mac -eq 7 ]; then
      echo "LOCAL ADMISSION REFUSED engine=$engine: no $engine session started; coder fallback (reason local-admission-refused) $(date)"
      echo "failed empty round engine=$engine rc=0 cause=admission-refused reason=local-admission-refused" > "$S.status"; OOM_DONE=1
      coder_fallback || rep needs-action "r$round engine=$engine local admission refused (memory); engine not started, no fallback round queued (see $log)"
      exit 0
    fi;;
  esac
  case "$engine" in hermes|strands)
    $PY -m factory.runner.preflight_headroom --card "$card" --engine "$engine" --prompt-file "$P" --flags-path "$R/config/factory-flags.yaml"; hrc=$?
    if [ $hrc -eq 5 ]; then
      echo "PREFLIGHT HEADROOM INSUFFICIENT engine=$engine; engine not started $(date)"
      echo "aborted preflight-headroom" > "$S.status"; OOM_DONE=1
      # factory-91: memory_degrade on => pending behind a memory pause (re-runs on resume), never a cloud fallback; rc 3 = off.
      (cd "$R" && $PY -m factory.runner.memory_degrade defer --card "$card" --round "$round" --engine "$engine" --reason "preflight headroom insufficient") && { FB_DONE=1; rep queued "r$round engine=$engine low headroom: round pending, re-runs when memory headroom returns (see $log)"; exit 0; }
      coder_fallback || rep needs-action "r$round engine=$engine preflight headroom insufficient; engine not started, no fallback round queued (see $log)"
      exit 0
    fi;;
  esac
  rm -f "$WT/state/stall/$card.json"
  # Empty-round guard (2026-10-26): snapshot HEAD + worktree state before the engine runs.
  h0=$(git rev-parse HEAD); d0=$(git status --porcelain; git diff HEAD | shasum)
  start_wired_sampler
  $PY -m factory.runner.kb_recall_prompt --prompt-file "$P" --card "$card" --round "$round" --jobs-dir "$J" --engine "$engine" --flags-path "$R/config/factory-flags.yaml" 2>>"$log" || true; echo engine > "$S.phase"; echo "ENGINE START engine=$engine $(date)"
  if [ "$engine" = agy ]; then
    # factory-62 safe agy mode (docs/engine-fallback.md): headless agy auto-denies anything not on the
    # session allowlist, so the coder runs --mode accept-edits --sandbox with a per-session --settings file
    # (read/write inside $WT only; the exact test command and git status/diff/log/show/add/commit; push,
    # checkout, reset, rm and network tools denied). Never a permission-skip flag. stdin is /dev/null so agy
    # never waits on a terminal. No settings file => engine not started (rc 2).
    # factory-67 (docs/agy-skip-permissions-vm.md): with agy_skip_permissions: vm in $R's flags (never $WT's) and every
    # factory-64 scope/class-O/canary check passing, agy runs with the skip flag ONLY inside the isolated Tart VM
    # (guest clone via tart exec; only verified commits come back). rc 0 = done in the VM; 11 = failed trial / guard
    # trip / refusal miss => flags rolled back (agy_skip_permissions, antigravity, parallel_slots off); anything else
    # (flag off, refused, VM unavailable, module missing) => the safe command below. No host agy line has a skip flag.
    _avm_cwd="$PWD"; (cd "$WT" && $PY -m factory.runner.agy_vm run --card "$card" --round "$round" --engine agy --prompt-file "$P" --repo "$R" --worktree "$WT" --tasks-dir "$T" --jobs-dir "$J" --cwd "$_avm_cwd" --scope-root "${SCOPE_ROOT:-}"); avm=$?
    [ $avm -eq 11 ] && rep needs-action "r$round engine=agy skip-permissions VM trial rolled back (agy_skip_permissions/antigravity/parallel_slots off; see $log); safe agy command used"
    AGS="$S.agy-settings.json"; AGO="$S.agy.out"
    if [ $avm -eq 0 ]; then
      erc=0; echo "AGY VM TRIAL applied (skip-permissions inside factory-isolated-macos only) $(date)"
    elif $PY -m factory.runner.agy_safe settings --worktree "$WT" --python "$PY" --out "$AGS" >/dev/null; then
      # tee: the round log streams engine output live (and keeps it if the watchdog kills the job).
      _t0=$SECONDS
      agy -p "$(cat "$P")" --mode accept-edits --sandbox --settings "$AGS" --output-format json --print-timeout 40m </dev/null 2>&1 | tee "$AGO"; erc=${PIPESTATUS[0]}
      $PY -m factory.metrics.cloud_usage agy --log "$AGO" --card "${card:-}" --round "${round:-}" --role builder --wall-s "$((SECONDS-_t0))" >/dev/null 2>&1 || true
      agc=$($PY -m factory.runner.agy_probe --classify-log "$AGO" 2>/dev/null)
      [ -n "$agc" ] && { echo "AGY BUILD: $agc $(date)"; case "$agc" in permission*) rep needs-action "r$round engine=agy safe mode: $agc (allowlist in $AGS; see $AGO)";; esac; }
    else
      echo "AGY SAFE SETTINGS FAILED; engine not started $(date)"; erc=2
    fi
  elif [ -n "$SCOPE_ROOT" ]; then
    # factory-64: claude/strands/hermes locked to $WT; refusals => SCOPEDENIED lines here + a card report.
    if [ "$engine" = claude ] && claude_auth_tokenfile_first; then
      echo "BUILDER AUTH: token file first (FACTORY_CLAUDE_AUTH=tokenfile) $(date)"
      claude_tokenfile_run scope_launch; erc=$?
    else
      scope_launch; erc=$?
    fi
    grep -F "SCOPE DONE factory-scope:$card:r$round " "$log" | grep -q ' alerts=[1-9]' && rep needs-action "r$round engine=$engine out-of-scope action(s) refused (SCOPEDENIED lines in $log; report in ~/.hermes/handoffs/reports/)"
    grep -qF "SCOPEDENIED: factory-scope:$card:r$round engine=$engine launch-refused" "$log" && rep needs-action "r$round engine=$engine scope launch refused (see $log)"
  else
    echo "SCOPE UNAVAILABLE: factory/runner/scope.py in neither $R nor $WT; legacy launch $(date)"
    rep needs-action "r$round engine=$engine factory-64 scope launcher missing; legacy (unscoped) launch (see $log)"
    if [ "$engine" = claude ]; then
      if claude_auth_tokenfile_first; then
        echo "BUILDER AUTH: token file first (FACTORY_CLAUDE_AUTH=tokenfile) $(date)"
        claude_tokenfile_run claude -p "$(cat "$P")" --dangerously-skip-permissions --add-dir "$J" --output-format json > "$S.claude.json"; erc=$?
      else
        claude -p "$(cat "$P")" --dangerously-skip-permissions --add-dir "$J" --output-format json > "$S.claude.json"; erc=$?
      fi
      { $PY -m factory.metrics.cloud_usage claude --json "$S.claude.json" --text-out "$S.claude-build.out" --card "${card:-}" --round "${round:-}" --role builder >/dev/null 2>&1 && cat "$S.claude-build.out"; } || cat "$S.claude.json"  # factory-92: per-round usage row (docs/token-ledger.md)
    elif [ "$engine" = strands ]; then (cd "$WT" && $PY -P "$WT/factory/engine/strands_session.py" "$WT" "$P"); erc=$?
    else if [ -f "$R/factory/runner/hermes_builder.py" ]; then (cd "$WT" && PYTHONSAFEPATH=1 PYTHONPATH="$R" $PY -m factory.runner.scope hermes --card "$card" --round "$round" --prompt-file "$P" --python "$PY" --jobs-dir "$J" --repo "$R" ${SCOPE_TGT[@]+"${SCOPE_TGT[@]}"} --worktree "$WT"); else hermes chat --query-file "$P" --oneshot --yolo --max-turns 120 --run-budget "${FACTORY_RUN_BUDGET:-2700}" --in "$WT"; fi; erc=$?; fi  # factory-90: builder profile + resume from the installed checkout (docs/s2-coding-engine.md); old command if absent
  fi
  # builder token-file fallback (see claude_build_needs_tokenfile): one retry on a Claude auth failure.
  # When FACTORY_CLAUDE_AUTH=tokenfile and the token file is present, the first launch already used the
  # token file; retry once with native login if that failed with an auth error.
  if claude_auth_tokenfile_first; then
    if claude_build_needs_native; then
      if [ -n "$SCOPE_ROOT" ]; then scope_launch; erc=$?
      else claude -p "$(cat "$P")" --dangerously-skip-permissions --add-dir "$J"; erc=$?; fi
    fi
  elif claude_build_needs_tokenfile; then
    if [ -n "$SCOPE_ROOT" ]; then claude_tokenfile_run scope_launch; erc=$?
    else claude_tokenfile_run claude -p "$(cat "$P")" --dangerously-skip-permissions --add-dir "$J"; erc=$?; fi
  fi
  echo "ENGINE EXIT $erc $(date)"
  mark_engine_exit "$erc"
  [ $erc -ne 0 ] && oom_check
  [ "$engine" = claude ] && quota_observe "$log" "$erc" build "ENGINE START engine=claude"
  rm -f "$S.phase"
  # factory-91 (docs/oom-guard.md): a local round whose engine output still ends in a model OOM (after the in-round fresh
  # sessions) is resumable, not an empty round and not a cloud escalation: round-oom commits the WIP and queues r+1 on the same
  # engine with a handoff note (headroom back) or pauses the factory with r+1 pending. rc 3 = memory_degrade off (old path).
  case "$engine" in hermes|strands)
    if $PY -m factory.runner.memory_degrade classify-round --log "$log" --rc "$erc"; then
      (cd "$WT" && $PY -m factory.runner.memory_degrade round-oom --card "$card" --round "$round" --engine "$engine" --worktree "$WT" --jobs-dir "$J" --tasks-dir "$T"); _mdo=$?
      if [ $_mdo -ne 3 ]; then
        echo "aborted oom-resumable engine=$engine rc=$erc cause=oom" > "$S.status"; OOM_DONE=1
        if [ $_mdo -eq 0 ]; then rep queued "r$round engine=$engine ran out of model memory: work committed, continuation r$((round+1)) queued or pending on memory headroom (see $log)"
        else rep needs-action "r$round engine=$engine ran out of model memory: work committed, no continuation round (round cap or cron create failed; see $log)"; fi
        exit 0
      fi
    fi;;
  esac
  _ahead=$(git rev-list --count "$base..HEAD" 2>/dev/null || echo 0); if [ "$(git rev-parse HEAD)" = "$h0" ] && [ "$(git status --porcelain; git diff HEAD | shasum)" = "$d0" ] && ! { nochange_ok "${_ahead:-0}" && echo "NO-CHANGE ROUND: engine made no change but card/$card already has $_ahead commit(s) ahead of base; continuing to setup, tests, review, push and merge gate $(date)" && RCAUSE=noop-verified; }; then  # factory: a clean no-change fix round on an already-built branch re-tests it instead of failing empty
    # factory-233: cause= admission-starved | admission-refused | budget-expired | oom | no-edit (memory_degrade round-cause).
    _cause=""; if [ "$engine" = hermes ] || [ "$engine" = strands ]; then _cause=$($PY -m factory.runner.memory_degrade round-cause --log "$log" --rc "$erc" 2>/dev/null); fi; _cause=${_cause:-no-edit}
    echo "EMPTY ROUND: no new commits and no worktree change (engine rc=$erc cause=$_cause) $(date)"; echo "failed empty round engine=$engine rc=$erc cause=$_cause" > "$S.status"
    coder_fallback || rep needs-action "r$round engine=$engine EMPTY ROUND (no commits, no edits; rc=$erc) - review skipped, no next round queued (see $log)"
    [ -z "${OVL:-}" ] && declare -F ovl >/dev/null && ovl review-done --card "$card" --round "$round" --verdict EMPTY; exit 0
  fi
  [ $erc -ne 0 ] && rep failed "r$round engine=$engine exited $erc (see $log)"
  auto_commit
  rep committed "r$round engine=$engine commits since base: $(git log --oneline $base..HEAD | head -8 | tr '\n' ';')"
fi
# factory-81 (docs/batched-testing.md): per-round tests run only the files the diff vs $base affects (static
# mapper from $R, never worktree code); conftest/fixtures/config/runner changes, an unsure mapping, >40% of the
# suite or any mapper error => the full suite. The merge gate (factory-merge-pr.sh) always runs the full suite.
# factory-84 safe point: a paused overlap round waits here (worktree untouched) before its test step.
[ -n "${OVL:-}" ] && ovl wait-resume --card "$card" --round "$round"
# factory-155: a non-default target runs its own test_command from config/targets.yaml (full mode, same sandboxed step).
TSEL="$S.tests.affected"; tsel=""; [ -z "$TGT" ] && { tsel=$(cd "$WT" && $PY -m factory.runner.test_batching select --worktree "$WT" --base "$base" --list-out "$TSEL" 2>>"$log") || tsel=""; }
TARGETS=(tests); tmode=full; case "$tsel" in affected\ *) [ -s "$TSEL" ] && { tmode=affected; TARGETS=(); while IFS= read -r _t; do TARGETS+=("$_t"); done < "$TSEL"; };; esac
[ "$tmode" = full ] && rm -f "$TSEL"; tt0=$SECONDS
# Target dependency install (factory.runner.target_setup; e.g. npm ci for Plumerize). It runs UNSANDBOXED because the
# sandboxed steps (engine and tests) have no network and cannot read the npm cache under $HOME.
# Two calls per build round:
#   1. before the engine (target_setup pre-engine, above): the builder needs node_modules to run the target tests;
#      without it a round churns on "cannot run tests" until the watchdog kills it (factory-184-plum-job-runner-a r2).
#      A failure here is logged to $S.setup.log and the round continues.
#   2. here, before the test step: forced (npm ci wipes node_modules), so nothing the engine did inside node_modules reaches
#      the tests. Call 1 skips a repeat install only when the npm lockfile stamp node_modules/.factory-setup-stamp matches.
# Command: the target's setup_command from config/targets.yaml, else `npm ci --ignore-scripts` detected from
# package-lock.json (pnpm/yarn lockfiles are logged as NOT installed, never silently skipped).
# Guards (review of PR #293): refuses a worktree .npmrc or a lockfile whose "resolved" URLs are not
# https://registry.npmjs.org/ (engine-written files could otherwise steer an unsandboxed npm); pins registry and git
# via env; 10-minute timeout. A refused or failed setup here makes the test step fail (trc below), so stale
# node_modules cannot pass. Nothing is deleted. The factory repo itself ($TGT empty) uses the shared venv and is unchanged.
# Outcomes (all in $S.setup.log and the job log, prefixed "TARGET SETUP <target>"): rc=0 installed, up to date,
# skipped (no command and no supported lockfile), refused (guard), failed rc=N. The merge gate and pre-merge test
# worktrees are fresh trees; their test_command installs for itself and is not affected by this step.
# Rollback: restore the previous factory-job.sh (the install then runs only before tests, as before).
target_setup force; _setup_rc=$?
if [ -n "$TGT" ]; then { echo "=== TESTS $(date) mode=$tmode (target $TGT test_command)"; scoped_step tests /bin/bash -c "$TGT_TEST"; } > "$S.tests.log" 2>&1; trc=$?
if [ -n "$TGT" ] && [ "${_setup_rc:-0}" -ne 0 ]; then { echo "=== TARGET SETUP failed rc=$_setup_rc; tests counted as failed"; cat "$S.setup.log"; } >> "$S.tests.log"; [ $trc -eq 0 ] && trc=$_setup_rc; fi
else
{ echo "=== TESTS $(date) mode=$tmode (${tsel:-full unsure: mapper unavailable})"; scoped_step tests env PYTHONDONTWRITEBYTECODE=1 "$PY" -m pytest -q -p no:cacheprovider "${TARGETS[@]}"; } > "$S.tests.log" 2>&1; trc=$?
fi
tsecs=$((SECONDS - tt0))
echo "TESTS rc=$trc mode=$tmode ${tsecs}s $(tail -1 "$S.tests.log")"
rep tests "r$round rc=$trc mode=$tmode ${tsecs}s $(tail -1 "$S.tests.log")"
# --- Docs↔code drift gate (factory-55b): fail closed on material drift ---
# factory-155: the drift gate checks this factory's docs, so a non-default target skips it (logged).
if [ -n "$TGT" ]; then echo "DOCS DRIFT skipped: target repo $TGT" >"$S.docs-drift.log"; drc=0
else scoped_step docs env PYTHONDONTWRITEBYTECODE=1 "$PY" -m factory.docs.cli check >"$S.docs-drift.log" 2>&1; drc=$?; fi
grep -E "^SCOPE DONE factory-scope:$card:r$round:(tests|docs) " "$log" | grep -q ' alerts=[1-9]' && rep needs-action "r$round tests/docs step: out-of-scope action(s) refused (SCOPEDENIED lines in $log)"
if [ $drc -ne 0 ]; then
  echo "DOCS DRIFT FAILED (rc=$drc): $(tail -1 "$S.docs-drift.log")" >&2
  rep needs-action "r$round docs↔code drift gate failed (see $S.docs-drift.log); fix docs or update the allowlist in factory/docs/drift.py"
  # Fold into trc so the existing pytest-red path handles review + fix-round.
  trc=$drc
fi
# --- GitHub PR flow (2026-10-25): push card branch, open/reuse PR vs $FACTORY_BASE (existing PRs on another base are retargeted), review PR diff ---
PRURL=""; PRD="$S.pr.diff"; REVSRC="git diff $base..HEAD and git log $base..HEAD"; GHE="$S.gh.err"; : > "$GHE"; ghu(){ $PY -m factory.publish job-fail --card "$card" --round "$round" --stage "$1" --err-file "$GHE" --jobs-dir "$J" >> "$log" 2>&1; }  # factory-94: GitHub outage => pending-publish marker + one ping per outage, no per-card needs-action, local review
origin_is_target(){ case "$(git remote get-url origin 2>/dev/null)" in *[:/]"$GH_REPO"|*[:/]"$GH_REPO".git) return 0;; esac; return 1; }
if [ $trc -eq 0 ]; then
  vis=$(gh api "repos/$GH_REPO" --jq .visibility 2>"$GHE")
  if [ "$vis" != private ]; then [ -z "$vis" ] && ghu visibility || rep needs-action "r$round repo $GH_REPO visibility='$vis' (not private/unknown) - NOT pushing card/$card"
  elif [ -n "$TGT" ] && ! origin_is_target; then rep needs-action "r$round origin remote of the $TGT worktree is not $GH_REPO - NOT pushing card/$card"
  elif git push -q origin "card/$card:refs/heads/card/$card" 2>"$GHE"; then
    PRURL=$(gh pr list --repo "$GH_REPO" --head "card/$card" --state open --json url --jq '.[0].url' 2>"$GHE")
    if [ -n "$PRURL" ] && [ "$(gh pr view "$PRURL" --json baseRefName --jq .baseRefName 2>/dev/null)" != "$FACTORY_BASE" ]; then gh pr edit "$PRURL" --base "$FACTORY_BASE" >/dev/null 2>&1 || rep needs-action "r$round could not retarget $PRURL to $FACTORY_BASE"; fi
    $PY -m factory.pr_description prepare --card "$card" --spec-file "$T/$card.md" --worktree "$WT" --base "$base" --tests-log "$S.tests.log" --out-prefix "$S.pr" --pr-url "$PRURL" >> "$log" 2>&1; [ -z "$PRURL" ] && PRURL=$(gh pr create --repo "$GH_REPO" --base "$FACTORY_BASE" --head "card/$card" --title "$(head -1 "$S.pr.title" 2>/dev/null || echo 'Update the software factory')" --body-file "$S.pr.body" 2>&1 | tee -a "$GHE" | grep -oE 'https://github.com/[^ ]+/pull/[0-9]+' | tail -1)  # factory-141: standalone title/body (engine PR_TITLE/PR_BODY.md if they pass the checker, else template); see docs/design/review-and-merge.md
    if [ -n "$PRURL" ]; then $PY -m factory.publish ok --card "$card" --jobs-dir "$J" >> "$log" 2>&1; gh pr diff "$PRURL" > "$PRD" 2>&1; { echo; echo "### commits"; gh pr view "$PRURL" --json commits --jq '.commits[]|.oid[0:7]+" "+.messageHeadline'; } >> "$PRD" 2>&1
      REVSRC="the GitHub PR $PRURL; its full diff and commit list are saved at $PRD (from gh pr diff / gh pr view) - review that PR diff (you may also use git log/show/diff $base..HEAD locally for context)"
    else ghu pr || rep needs-action "r$round pushed card/$card but PR create/lookup failed; reviewing local diff"; fi
  else ghu push || rep needs-action "r$round git push of card/$card failed; reviewing local diff"; fi
fi; [ -s "$GHE" ] && { $PY -m factory.publish redact --in-place --err-file "$GHE" >> "$log" 2>&1 || true; }  # factory-94: no raw gh/git stderr kept
# --- factory-57 guest-suite gate (docs/autonomy-policy.md): a guest-relevant card/PR (directive "Guest suite: required",
# or toolchain/tart/guest/vm paths changed) runs the full suite in the headless factory-isolated-macos VM via tart exec
# only (discard-only --net-fd verified, never changed; factory-127 boots a stopped VM via factory.vm_ondemand), after the host suite and before review. guest=skip|pass|fail|blocked;
# approval (and so kanban auto-merge) needs skip or pass. Runs from $R (main) so older card branches still get the gate.
PRB="$S.pr.body"; : > "$PRB"; [ -n "$PRURL" ] && gh pr view "$PRURL" --json body --jq .body > "$PRB" 2>/dev/null
GJ=$(cd "$R" && FACTORY_DATA_ROOT="$R" $PY -m factory.autonomy_guest gate --card "$card" --worktree "$WT" --base "$base" --card-file "$T/$card.md" --pr-body-file "$PRB" --host-rc "$trc" --log "$S.guest.log")
guest=$(printf '%s' "$GJ" | $PY -I -c 'import json,sys; print(json.load(sys.stdin)["state"])' 2>/dev/null); [ -n "$guest" ] || guest=blocked
greason=$(printf '%s' "$GJ" | $PY -I -c 'import json,sys; print(json.load(sys.stdin)["reason"])' 2>/dev/null); [ -n "$greason" ] || greason="guest gate crashed"
echo "GUEST state=$guest $greason $(date)"
[ $trc -eq 0 ] && case "$guest" in fail|blocked) rep tests "r$round guest suite failed ($guest): $greason";; esac
# factory-64: the reviewer runs the tests only through the sandboxed job step (engine-written conftest.py etc.
# never run with the reviewer's full home/network access); legacy checkout => the plain command.
# factory-81: TESTCMD takes the test file paths as arguments; the reviewer runs targeted tests only, never the suite.
TESTCMD="PYTHONDONTWRITEBYTECODE=1 $PY -m pytest -q -p no:cacheprovider"
[ -n "$SCOPE_ROOT" ] && TESTCMD="$PY -P $SCOPE_ROOT/factory/runner/scope.py exec --card $card --round $round --step review-tests --worktree $WT --jobs-dir $J --repo $R ${TGT:+--target $TGT --git-repo $GR} --python $PY --log $log -- env $TESTCMD"
ALLOW="Read,Grep,Glob,Bash(git show:*),Bash(git log:*),Bash(git diff:*),Bash(git status:*),Bash(ls:*),Bash(cat:*),Bash($TESTCMD:*)"
DENY="Edit,Write,NotebookEdit,Bash(git commit:*),Bash(git push:*),Bash(git checkout:*),Bash(git reset:*),Bash(rm:*),Bash(mv:*)"
PREV=""; [ $round -gt 1 ] && PREV="Your previous review: $J/$card.r$((round-1)).review.md — check each finding was addressed."; RMEM=$(learn_memory); [ -n "$RMEM" ] && RMEM+=$'\n\n'  # factory-53a: card memory prepended to the reviewer prompt (empty while learning_loop is off)
# factory skills: with full_set: on (factory-171) every installed reviewer skill goes to the Claude reviewer; with it off, review-core + diff-security (ui-review too for UI diffs). The check logs the loaded set or a FAILED line.
RSKILLS=$($PY -m factory.runner.skill_packs reviewer --card "$card" --round "$round" --task-file "$T/$card.md" --jobs-dir "$J" --repo "$R" --worktree "$WT" --base "$base" 2>>"$log") || RSKILLS=""
$PY -m factory.runner.skill_packs check --of reviewer --card "$card" --round "$round" --jobs-dir "$J" >>"$log" 2>&1 || true
PROMPT="${RMEM}READ-ONLY code review (round $round). Do not edit/create/delete files or commit. Review all changes on this branch: $REVSRC, against the card spec below. Do NOT run the full test suite (factory-81: the merge gate runs it once on the merged result). This round's job test step ran mode=$tmode rc=$trc in ${tsecs}s (${tsel:-full}); its output is $S.tests.log (with mode=affected the selected test files are listed in $TSEL) - report its real pass/fail count. You may run targeted tests on files you review: $TESTCMD tests/test_<name>.py [...]. Guest-suite gate (factory-57): guest=$guest ($greason); a fail/blocked guest suite blocks merge. Factory flags must stay off unless the card spec states the maintainer approved the specific flag change (then verify only those flags changed). Design-impact gate (factory-97, docs/design/review-and-merge.md): check git diff --name-only $base...HEAD and git log --format=%B $base..HEAD; if the branch touches no docs/design/ file AND no commit message (or PR body) has a line 'Design impact: none — <reason>' with a real reason, that is a BLOCKING finding (factory-merge-pr.sh refuses the merge); if the branch touches docs/design/ but does not change the Current plan section in docs/design/factory-design-consolidated.md AND has no 'Plan update: none — <reason>' line, that is also BLOCKING; also flag as MAJOR a design doc left stale by the change. $PREV Structure the review in two parts: (1) Spec and correctness — does the change meet the card's spec and is it correct? (2) Code quality and tests — do the tests fit the change, test at clearly named seams, and avoid depending on the job's environment (for example env vars like FACTORY_CLAUDE_AUTH leaking into tests). Report only real, evidenced issues; each finding must point at a file:line or a concrete failing behavior. Style nitpicks and speculative suggestions do not block approval — list them as optional notes at most, never as BLOCKING or MAJOR. Produce: summary, the two parts above, numbered findings with severity (BLOCKING/MAJOR/MINOR) and file:line, final line exactly VERDICT: APPROVE or VERDICT: CHANGES REQUESTED (only BLOCKING/MAJOR => CHANGES REQUESTED). Card spec: $(cat "$T/$card.md")"
[ -n "$RSKILLS" ] && PROMPT="${PROMPT}"$'\n\n'"${RSKILLS}"
out="$S.review.md"

log_reviewer_fallback() {
  local from_rev="$1" to_rev="$2" reason="$3"
  echo "REVIEWER FALLBACK: $from_rev -> $to_rev ($reason) $(date)"
  $PY -c 'import os, sys, time; from factory.learn.decisions import DecisionStore; DecisionStore(state_dir=os.environ.get("FACTORY_LEARN_STATE_DIR"))._append({"row_type": "reviewer_fallback", "card": sys.argv[1], "round": int(sys.argv[2]), "from_reviewer": sys.argv[3], "to_reviewer": sys.argv[4], "reason": sys.argv[5], "ts": time.time()})' "$card" "$round" "$from_rev" "$to_rev" "$reason" 2>/dev/null || true
}

# factory-82: the claude reviewer prints JSON (--output-format json) to $rev_out.json; cu_text writes the readable
# result to $1 (raw stdout+stderr when it is not JSON) and appends a token-ledger row. Keeps the claude rc ($?).
cu_text(){ local rc=$? o="$1"; $PY -m factory.metrics.cloud_usage claude --json "$o.json" --stderr "$o.err" --text-out "$o" --card "$card" --round "$round" --role reviewer --wall-s "$2" >/dev/null 2>&1 || cat "$o.json" "$o.err" > "$o" 2>/dev/null; return $rc; }
run_review() {
  local rev="$1"
  local rev_out="$out.$rev"
  if [ "$rev" = agy ]; then
    route=hermes-cron-agy-review
    _t0=$SECONDS; agy -p "$PROMPT" --print-timeout 30m </dev/null > "$rev_out" 2>&1
    crc=$?; $PY -m factory.metrics.cloud_usage agy --log "$rev_out" --card "$card" --round "$round" --role reviewer --wall-s "$((SECONDS-_t0))" >/dev/null 2>&1 || true
    git status --porcelain | grep -q . && {
      echo "agy reviewer modified the worktree; discarding is NOT automatic" >> "$rev_out"
      rep needs-action "r$round agy reviewer left worktree changes"
    }
  else
    claude_tried=1
    # Reuse hermes-cron-claude-tokenfile-fallback when the token file is preferred first so the
    # merge-gate allowlist stays unchanged. Native fallback after a token-file auth error uses
    # hermes-cron-claude-native, which is already accepted.
    if claude_auth_tokenfile_first; then
      route=hermes-cron-claude-tokenfile-fallback
      echo "REVIEW AUTH: token file first (FACTORY_CLAUDE_AUTH=tokenfile) $(date)"
      _t0=$SECONDS; CLAUDE_CODE_OAUTH_TOKEN="$(tr -d '[:space:]' < "$CLAUDE_TOKEN_FILE")" claude -p "$PROMPT" --setting-sources user --strict-mcp-config --allowedTools "$ALLOW" --disallowedTools "$DENY" --add-dir "$J" --output-format json > "$rev_out.json" 2> "$rev_out.err"; cu_text "$rev_out" "$((SECONDS-_t0))"
      crc=$?; _qo=""; [ $crc -ne 0 ] && declare -F quota_observe >/dev/null && { _qo=$(quota_observe "$rev_out" "$crc" review); [ -n "$_qo" ] && echo "$_qo"; }  # factory-85: quota hit => no native retry (same account, same quota)
      if [ -z "$_qo" ] && { [ $crc -ne 0 ] || grep -qiE 'not logged in|invalid api key|/login|authentication' "$rev_out" && ! grep -q 'VERDICT:' "$rev_out"; }; then
        route=hermes-cron-claude-native
        echo "REVIEW FALLBACK: token file auth failed; retrying once with native login $(date)"
        _t0=$SECONDS; claude -p "$PROMPT" --setting-sources user --strict-mcp-config --allowedTools "$ALLOW" --disallowedTools "$DENY" --add-dir "$J" --output-format json > "$rev_out.json" 2> "$rev_out.err"; cu_text "$rev_out" "$((SECONDS-_t0))"
        crc=$?
      fi
    else
    route=hermes-cron-claude-native
    _t0=$SECONDS; claude -p "$PROMPT" --setting-sources user --strict-mcp-config --allowedTools "$ALLOW" --disallowedTools "$DENY" --add-dir "$J" --output-format json > "$rev_out.json" 2> "$rev_out.err"; cu_text "$rev_out" "$((SECONDS-_t0))"
    crc=$?; _qo=""; [ $crc -ne 0 ] && declare -F quota_observe >/dev/null && { _qo=$(quota_observe "$rev_out" "$crc" review); [ -n "$_qo" ] && echo "$_qo"; }  # factory-85: quota hit => no token-file retry (same account, same quota)
    if [ -z "$_qo" ] && { [ $crc -ne 0 ] || grep -qiE 'not logged in|invalid api key|/login|authentication' "$rev_out" && ! grep -q 'VERDICT:' "$rev_out"; }; then
      route=hermes-cron-claude-tokenfile-fallback
      _t0=$SECONDS; CLAUDE_CODE_OAUTH_TOKEN="$(tr -d '[:space:]' < "$HOME/.hermes/secrets/claude-token")" claude -p "$PROMPT" --setting-sources user --strict-mcp-config --allowedTools "$ALLOW" --disallowedTools "$DENY" --add-dir "$J" --output-format json > "$rev_out.json" 2> "$rev_out.err"; cu_text "$rev_out" "$((SECONDS-_t0))"
      crc=$?
    fi
    fi
    [ -z "$_qo" ] && declare -F quota_observe >/dev/null && quota_observe "$rev_out" "$crc" review
  fi
  cp "$rev_out" "$out"
  v=$(grep -iE '^[*_ #]*VERDICT[*_ ]*:?[*_ ]*(APPROVE|CHANGES REQUESTED)' "$out" | tail -1 | grep -oiE 'APPROVE|CHANGES REQUESTED' | tr a-z A-Z)
}

claude_tried=0
ORIG_REVIEWER=${FACTORY_REVIEWER:-claude}
REVIEWER=$ORIG_REVIEWER
# factory-121 local-only install (docs/design/review-and-merge.md "Local-advisory review"): no frontier CLI configured
# and no claude/agy binary => no Claude/agy call. The local model gives one tool-free, read-only advisory review
# (factory.runner.local_review; never hermes chat/-z). Status: review_route=local-advisory verdict=none
# local_advisory=... hold=merge-reviewer-required (token must not end in "verdict="), so the merge gate holds (factory-71); no fix round.
LOCAL_ADV=""; $PY -m factory.runner.local_review is-local-only >/dev/null 2>&1 && LOCAL_ADV=none
# factory-85 Claude quota window (docs/engine-fallback.md): while it is active no Claude review call is made.
# agy reviews only when escalation_engine is agy (opt-in), the card is class O, and agy is allowlisted;
# otherwise the card waits (no agy, no Claude call), hold=claude-quota.
QUOTA_WINDOW=""; QUOTA_WAIT=""; QUOTA_HOLD=""
if [ -z "$LOCAL_ADV" ] && [ "$REVIEWER" = claude ] && declare -F quota_route >/dev/null; then _q=$(quota_route review claude)
  case "$_q" in "agy "*) QUOTA_WINDOW=${_q#agy }; log_reviewer_fallback claude agy "Claude quota out until $QUOTA_WINDOW (factory-85 quota window, class O)"; REVIEWER=agy;;
    "wait "*) QUOTA_WAIT=${_q#wait }; QUOTA_HOLD=1;; esac
fi
if [ -n "$LOCAL_ADV" ]; then REVIEWER=local-advisory; route=local-advisory; v=""
  _la=$($PY -m factory.runner.local_review review --card "$card" --round "$round" --spec-file "$T/$card.md" --worktree "$WT" --base "$base" --out "$out"); crc=$?
  LOCAL_ADV=$(printf '%s\n' "$_la" | sed -n 's/^advisory_verdict=\([A-Za-z_]*\).*/\1/p' | tail -1); [ -n "$LOCAL_ADV" ] || LOCAL_ADV=none; [ -s "$out" ] || echo "factory-121: local advisory review failed (local_review rc=$crc, no review written); local_advisory=$LOCAL_ADV, not merge-authorizing. See the job log." > "$out"
elif [ -n "$QUOTA_WAIT" ]; then route=claude-quota-wait; crc=0; v=""
  echo "factory-85: Claude quota out until $QUOTA_WAIT; card waits (escalation_engine is not agy, class P, or agy not in its Engine allowlist; no agy, no Claude call). Re-run this round's review after the reset." > "$out"
else
# factory-84: the review phase marker lets the tick start one overlap round (Claude reviewer only); a hold this
# card set on the overlap in an earlier round (its fix round went first) is released now.
echo "reviewer=$REVIEWER ts=$(date +%s)" > "$S.reviewing"; [ -z "${OVL:-}" ] && declare -F ovl >/dev/null && ovl review-start --card "$card" --round "$round"
run_review "$REVIEWER"; fi

# Addendum 3: if review yields no verdict, fallback automatically (not inside a factory-85 quota window: agy is all there is)
if [ -z "$v" ] && [ -n "$QUOTA_WINDOW" ]; then QUOTA_HOLD=1
elif [ -z "$v" ] && [ -z "$QUOTA_WAIT" ] && [ -z "$LOCAL_ADV" ]; then
  if [ "$REVIEWER" = agy ]; then
    log_reviewer_fallback "agy" "claude" "no verdict from agy (rc=$crc)"
    REVIEWER=claude
    run_review "$REVIEWER"
  elif [ "$REVIEWER" = claude ]; then
    # claude quota out / failure -> agy only when opted in (escalation_engine: agy), class O,
    # and agy allowlisted (factory-71: agy review is advisory only, never mergeable).
    if $PY -c "import sys; from factory.runner.engine_quota import may_swap_to_agy; sys.exit(0 if may_swap_to_agy(sys.argv[1], sys.argv[2], sys.argv[3] or None) is None else 1)" "$card" "$T" "${WT:-}"; then
      log_reviewer_fallback "claude" "agy" "no verdict / quota from claude (rc=$crc)"
      REVIEWER=agy
      run_review "$REVIEWER"
    else
      CLAUDE_HOLD=1
    fi
  fi
fi

# factory-71 hard merge gate: only a separate Claude review session can produce a mergeable APPROVE.
# An agy APPROVE is advisory: if Claude has not reviewed this round yet, run a Claude review now;
# if Claude already failed (quota / no verdict) or still gives no verdict, HOLD for a Claude review
# retry (verdict=none, hold=claude-review-retry) instead of recording APPROVE or queueing a fix round.
AGY_ADVISORY=""; CLAUDE_HOLD="${CLAUDE_HOLD:-}"
# factory-85 exception (class O only, only when the window was active BEFORE this review started): the agy verdict
# stands under route hermes-cron-agy-quota-window; the review file + PR comment say "reviewed by agy (Claude quota out)";
# an APPROVE queues a read-only Claude re-review for after the window. factory-merge-pr.sh re-checks all of it (merge-ok).
if [ -n "$QUOTA_WINDOW" ] && [ "$REVIEWER" = agy ] && [ -n "$v" ]; then route=hermes-cron-agy-quota-window
  { echo; echo "factory-85: reviewed by agy (Claude quota out) - window until $QUOTA_WINDOW; class O quota-window exception to the factory-71 gate. A read-only Claude re-review is queued for when Claude is back."; } >> "$out"
  [ "$v" = APPROVE ] && declare -F quota_rereview_enqueue >/dev/null && quota_rereview_enqueue
elif [ "$REVIEWER" = agy ] && [ "$v" = APPROVE ]; then
  AGY_ADVISORY=APPROVE
  if [ "${claude_tried:-0}" = 0 ]; then
    log_reviewer_fallback "agy" "claude" "agy APPROVE is advisory only; separate Claude review required (factory-71)"
    REVIEWER=claude
    run_review "$REVIEWER"
  fi
  if [ "$REVIEWER" != claude ] || [ -z "$v" ]; then
    v=""; CLAUDE_HOLD=1
    cp "$out.agy" "$out" 2>/dev/null || true  # keep the advisory agy review text; Claude output stays in $out.claude
    echo "factory-71: agy APPROVE is advisory only and no Claude verdict was obtained; HOLD for Claude review retry (review_route=$route)" >> "$out"
  fi
fi

echo "REVIEW route=$route rc=$crc verdict=${v:-none} $(date)"; rm -f "$S.reviewing"
# factory-71: agy_advisory / hold markers are written in the same line (portable; no sed -i). The merge gates
# match only the exact " verdict=" token and require a Claude review_route (only exception: factory-85 class O quota window), so these markers never merge.
# factory-128 (docs/design/round-model-record.md): coder/reviewer model id + version and the :8000 runtime version,
# resolved once (local: /v1/models + listener; cloud: the CLI-reported model in the token ledger; else unknown) and
# written before verdict= (still the last field before the hold markers) so the verdict= parsers are untouched. Missing helper or bad output => no tokens.
_rv=$REVIEWER; [ -n "$QUOTA_WAIT" ] && _rv=none
RMOD=$($PY -m factory.model.round_record status --card "$card" --round "$round" --engine "$engine" --reviewer "$_rv" 2>/dev/null | tail -1 | tr -cd 'A-Za-z0-9._:/@+~= -'); case "$RMOD" in coder_model=*) ;; *) RMOD="";; esac
echo "done engine=$engine ${ERX}${RCAUSE:+cause=$RCAUSE }tests=$trc guest=$guest review_route=$route ${RMOD:+$RMOD }verdict=${v:-none}${AGY_ADVISORY:+ agy_advisory=$AGY_ADVISORY}${CLAUDE_HOLD:+ hold=claude-review-retry}${QUOTA_HOLD:+ hold=claude-quota}${LOCAL_ADV:+ local_advisory=$LOCAL_ADV hold=merge-reviewer-required}" > "$S.status"
echo "$card r$round: tests rc=$trc guest=$guest verdict=${v:-none}"
rep review "r$round verdict=${v:-none} route=$route claude_rc=$crc tests_rc=$trc guest=$guest review=$out"
# --- S0 Postflight: Langfuse scores + breaker outcome + L0 outcome log (flags: langfuse_scores, circuit_breaker, learning_log) ---
reviewer=$REVIEWER
$PY -m factory.runner.hooks postflight --card "$card" --engine "$engine" --round "$round" --tests-rc "$trc" --verdict "${v:-NONE}" --wall-s "${SECONDS:-0}" --worktree "$WT" --reviewer "$reviewer" --flags-path "$R/config/factory-flags.yaml" ${RMOD:+--round-models "$RMOD"} || echo "postflight hook rc=$? (ignored)"
[ -n "$PRURL" ] && { { echo "**$REVIEWER review (factory r$round, engine=$engine, tests rc=$trc) — verdict: ${v:-none}${QUOTA_WINDOW:+ — reviewed by agy (Claude quota out)}${LOCAL_ADV:+ — advisory only: $LOCAL_ADV, not merge-authorizing}**"; echo; cat "$out"; } > "$S.prcomment.md"; gh pr comment "$PRURL" --body-file "$S.prcomment.md" >/dev/null 2>&1 || echo "PR comment failed"; }
# factory-53a: after the review comment, post the open/fixed findings checklist (no-op while learning_loop is off).
[ -n "$PRURL" ] && learn card-memory --pr-url "$PRURL" --post-pr >/dev/null
if [ "$v" = APPROVE ] && [ $trc -eq 0 ] && { [ "$guest" = pass ] || [ "$guest" = skip ]; }; then rep done "APPROVED r$round engine=$engine; PR ${PRURL:-none(local branch card/$card only)} ready for orchestrator merge (factory-merge-pr.sh $card)"; LEARN_OUTCOME=approved
elif [ "$v" = APPROVE ] && [ $trc -eq 0 ] && [ "$guest" = blocked ]; then rep needs-action "r$round approved but guest suite failed (blocked): $greason; infra issue, no code fix round queued"; LEARN_OUTCOME=stuck
elif [ -n "$CLAUDE_HOLD" ]; then rep needs-action "r$round HOLD for Claude review retry (factory-71): no Claude verdict (claude_rc=$crc); not mergeable, no fix round queued — re-run the Claude review for this round"
elif [ -n "${QUOTA_HOLD:-}" ]; then rep needs-action "r$round HOLD (factory-85): Claude quota out until ${QUOTA_WAIT:-$QUOTA_WINDOW}; ${QUOTA_WAIT:+card waits (escalation_engine is not agy, class P, or agy not in its Engine allowlist; no Claude call)}${QUOTA_WAIT:-agy review gave no verdict}; no fix round queued - re-run this round's review after the reset"
elif [ -n "$LOCAL_ADV" ]; then rep needs-action "r$round local-advisory review (factory-121): local_advisory=$LOCAL_ADV tests rc=$trc guest=$guest; local-only install, no merge-authorizing reviewer configured - not mergeable, no fix round queued (review: $out; to merge, configure Claude: docs/SETUP.md 6.2)"
elif [ "$mode" = build ] && [ $round -lt 4 ] && { ne=$(next_engine); [ $? -ne 3 ]; }; then
  # factory-85: a fix round that would run on claude during an active Claude quota window runs on agy only when escalation_engine is agy, the card is class O, and agy is allowlisted; otherwise the card waits.
  _qw=""; [ "$ne" = claude ] && declare -F quota_route >/dev/null && { _q=$(quota_route fix claude); case "$_q" in "agy "*) echo "ENGINE FALLBACK: claude -> agy for r$((round+1)) (Claude quota out until ${_q#agy })"; ne=agy;; "wait "*) _qw=${_q#wait };; esac; }
  if [ -n "$_qw" ]; then rep needs-action "r$round verdict=${v:-none}: next fix round needs claude but Claude quota is out until $_qw; card waits (escalation_engine is not agy, class P, or agy not in its Engine allowlist) - queue r$((round+1)) on claude after the reset"
  else
  nr=$((round+1)); rv="${FACTORY_REVIEWER:-$ORIG_REVIEWER}"; [ "$ne" != "$engine" ] && rv=claude; w="$HOME/.hermes/scripts/fj-$card-$ne-r$nr.sh"
  # factory-63 detached wrapper (same text as factory/runner/wrappers.py): the cron script exits in ~1s.
  printf '#!/bin/bash\n# factory-63 detached round (docs/runner-wrappers.md): factory-detach.sh starts the round in its own session; this cron script exits in ~1s.\nexport FACTORY_REVIEWER=%s\nexport FACTORY_WORKTREE="$HOME/code/factory-wt/%s"\nexec "$HOME/.hermes/bin/factory-detach.sh" fj-%s-%s-r%s /bin/bash "$HOME/.hermes/bin/factory-run-round.sh" %s %s %s\n' "$rv" "$card" "$card" "$ne" "$nr" "$card" "$ne" "$nr" > "$w"; chmod +x "$w"
  hermes cron create 1m --name "fj-$card-r$nr" --no-agent --script "$(basename "$w")" --repeat 1 --deliver local >/dev/null 2>&1
  if [ "$ne" = "$engine" ]; then rep queued "fix round r$nr via same engine $engine (verdict ${v:-none}, tests rc=$trc, guest=$guest)"
  else rep queued "fix round r$nr escalated $engine -> $ne after failed local rounds (verdict ${v:-none}, tests rc=$trc, guest=$guest); reviewer stays claude"; fi
  fi
elif [ "$mode" = build ] && [ $round -lt 4 ]; then LEARN_OUTCOME=stuck; rep needs-action "r$round verdict=${v:-none} tests rc=$trc guest=$guest; card round cap reached, no more automatic rounds — orchestrator action needed"
else LEARN_OUTCOME=stuck; rep needs-action "r$round verdict=${v:-none} tests rc=$trc guest=$guest; no more automatic rounds — orchestrator action needed"; fi
# factory-85: Claude is usable again => drain queued re-reviews of agy-approved PRs in the background (never fails the job).
declare -F quota_rereview_kick >/dev/null && quota_rereview_kick
# factory-84: the review landed => pause the overlap round (if any) so this card's fix round or merge gate goes
# first; fin() keeps the hold while a fix round is queued or a merge is pending, else releases it. Runs after the
# fix round is queued, so it never delays it.
[ -z "${OVL:-}" ] && declare -F ovl >/dev/null && ovl review-done --card "$card" --round "$round" --verdict "${v:-none}" --tests-rc "$trc"
true
