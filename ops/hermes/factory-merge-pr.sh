#!/bin/bash
# Usage: factory-merge-pr.sh <card|pr-url>   Run via Hermes cron one-shot (needs desktop keychain gh creds).
# Claude APPROVE gate (factory-71) -> bundle backup -> pre-merge pytest on base+PR head -> gh pr merge --merge (no squash/force/branch delete) -> ff local $FACTORY_BASE (default main; was factory/s0-guardrails until 2026-10-26) -> pytest.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH" GIT_TERMINAL_PROMPT=0 GH_PROMPT_DISABLED=1  # factory-94: a dead credential fails fast (classified github-unavailable), never hangs the round on a prompt
# Python/Git resolution: ops/lib/toolchain.sh (FACTORY_PYTHON, FACTORY_GIT).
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
arg=$1; R="$HOME/code/local-llm-software-factory"; B=${FACTORY_BASE:-main}; PY="$(factory_python)" || PY="$HOME/.venvs/factory/bin/python"
factory_install_git || true
J="$HOME/.hermes/handoffs/jobs"; mkdir -p "$J" "$HOME/.hermes/backups"; ts=$(date +%Y%m%d-%H%M%S)
case "$arg" in https://*) PR=$arg; card=$(gh pr view "$PR" --json headRefName --jq .headRefName 2>/dev/null | sed 's#^card/##');; *) card=$arg; PR="";; esac
card=${card:-unknown}; log="$J/$card.merge-$ts.log"; exec >>"$log" 2>&1; echo "=== merge $arg $(date)"
rep(){ "$HOME/.hermes/bin/factory-report.sh" "$card" "$@"; }
fail(){ echo "FAIL: $*"; rep needs-action "merge $arg: $* (log $log)"; exit 1; }
# factory-84 (docs/overlap-during-review.md): this card's APPROVE hold on an overlap round is released on EVERY exit
# path (merge done, gate refused, usage error), so a refused merge never leaves the overlap paused until the 3 h
# safety net. No-op without an overlap record or a hold by this card.
ovl(){ (cd "$R" && $PY -m factory.kanban.overlap "$@" --jobs-dir "$J") || true; }
trap 'ovl release --holder "$card" --reason "merge gate finished"; rm -f "$GE"' EXIT
# factory-94 (docs/github-outage.md): a GitHub step failing as github-unavailable (gh/git auth 401, network,
# 5xx, rate limit) is not a merge refusal: the card gets <card>.pending-publish, the outage is recorded (ONE
# needs-action per outage, not per card) and we exit 75; the publish retrier cron re-runs this script later.
# factory.publish is loaded from this checkout when run from the repo, else from $R (installed copy).
GE=$(mktemp "${TMPDIR:-/tmp}/factory-merge-gh.XXXXXX"); _fr="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." 2>/dev/null && pwd)"
[ -d "$_fr/factory/publish" ] || _fr=$R
pub(){ PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.publish "$@"; }; gecat(){ pub redact --err-file "$GE"; }  # gecat: gh/git stderr, secrets stripped
ghdown(){ pub job-fail --card "$card" ${_rn:+--round "$_rn"} --stage "$1" --err-file "$GE" --source factory-merge-pr.sh --jobs-dir "$J" && { echo "GITHUB-UNAVAILABLE at $1: $card stays pending-publish (exit 75)"; exit 75; }; }
[ -z "$arg" ] && fail "usage: factory-merge-pr.sh <card|pr-url>"
cd "$R" || fail "no repo"
# factory-71 hard merge gate (docs/runner-wrappers.md "Merge gate"): nothing merges without a Claude APPROVE,
# no exceptions (ops/flag PRs and Claude-authored rounds included). Checked locally, before any GitHub call.
# Only the LATEST round counts: its status must be `done` with tests=0 (or only the tolerated live Strands flakes), and
#   (a) the status has review_route=<Claude route> and verdict=APPROVE, or
#   (b) jobs/<card>.r<latest>.review.md.claude (a separate Claude review session for that same round) ends with
#       VERDICT: APPROVE, or jobs/<card>.claude-review.md does and is newer than the latest status.
# agy reviews are advisory only and never satisfy this gate. Missing/unknown routes fail closed. One exception (factory-85,
# docs/engine-fallback.md "Claude quota window"): (c) route hermes-cron-agy-quota-window + verdict=APPROVE, the card is
# class O, and the review file says "reviewed by agy (Claude quota out)" (engine_quota merge-ok); a Claude re-review is queued.
CLAUDE_ROUTES="hermes-cron-claude-native hermes-cron-claude-tokenfile-fallback"
FLAKES="tests/test_strands_session_live.py::test_strands_session_live_edit_one_line tests/test_strands_session_live.py::test_strands_session_live_create_hello"
_lst=$(ls "$J/$card".r*.status 2>/dev/null | sed -E 's/.*\.r([0-9]+)\.status$/\1 &/' | sort -n | tail -1 | cut -d' ' -f2-)
[ -n "$_lst" ] || fail "no round status for $card; no Claude APPROVE review recorded (factory-71 hard merge gate)"
_rn=$(basename "$_lst" | sed -E 's/.*\.r([0-9]+)\.status$/\1/')
_st=$(head -1 "$_lst")
_tok(){ printf ' %s ' "$_st" | grep -oE " $1=[^ ]+ " | head -1 | tr -d ' ' | sed "s/^$1=//"; }
_rr=$(_tok review_route); _vv=$(_tok verdict); _tt=$(_tok tests)
_verdict_of(){ grep -iE '^[*_ #]*VERDICT[*_ ]*:?[*_ ]*(APPROVE|CHANGES REQUESTED)' "$1" 2>/dev/null | tail -1 | grep -oiE 'APPROVE|CHANGES REQUESTED' | tr a-z A-Z; }
case "$_st" in done*) ;; *) fail "latest round r$_rn status is not done ('$_st'); no Claude APPROVE review recorded for $card (factory-71 hard merge gate)";; esac
_claude_ok=0; _why=""
case " $CLAUDE_ROUTES " in *" ${_rr:-none} "*) [ "$_vv" = APPROVE ] && { _claude_ok=1; _why="status r$_rn review_route=$_rr verdict=APPROVE"; };; esac
if [ $_claude_ok -eq 0 ] && [ -f "$J/$card.r$_rn.review.md.claude" ] && [ "$(_verdict_of "$J/$card.r$_rn.review.md.claude")" = APPROVE ]; then
  _claude_ok=1; _why="$card.r$_rn.review.md.claude VERDICT: APPROVE"
fi
if [ $_claude_ok -eq 0 ] && [ -f "$J/$card.claude-review.md" ] && [ "$J/$card.claude-review.md" -nt "$_lst" ] \
   && [ "$(_verdict_of "$J/$card.claude-review.md")" = APPROVE ]; then
  _claude_ok=1; _why="$card.claude-review.md (newer than r$_rn status) VERDICT: APPROVE"
fi
if [ $_claude_ok -eq 0 ] && [ "$_rr" = hermes-cron-agy-quota-window ] && [ "$_vv" = APPROVE ] && _qok=$(PYTHONPATH="$R${PYTHONPATH:+:$PYTHONPATH}" "$PY" -m factory.runner.engine_quota merge-ok \
     --status-file "$_lst" --review-file "$J/$card.r$_rn.review.md" --card "$card" --tasks-dir "$HOME/.hermes/handoffs/tasks" 2>&1); then
  _claude_ok=1; _why="r$_rn $_qok (factory-85)"
fi
[ $_claude_ok -eq 1 ] || fail "no Claude APPROVE review recorded for $card r$_rn (review_route=${_rr:-missing} verdict=${_vv:-missing}; factory-71 hard merge gate)"
if [ "$_tt" != 0 ]; then
  python3 - "$J/$card.r$_rn.tests.log" $FLAKES <<'PY' || fail "latest round r$_rn tests=${_tt:-missing} (not 0, not only the tolerated live Strands flakes); refusing to merge (factory-71)"
import re, sys
from pathlib import Path
p, flakes = Path(sys.argv[1]), set(sys.argv[2:])
if not p.exists(): sys.exit(1)
failed = re.findall(r"^(?:FAILED|ERROR) (\S+)", p.read_text(errors="replace"), re.M)
sys.exit(0 if failed and all(n in flakes for n in failed) else 1)
PY
fi
echo "claude review gate ok: $_why"
# factory-84: keep the overlap paused while the merge-gate suites run (hold set above at review-done / here).
ovl pause --holder "$card" --reason merge-gate
_vis=$(gh api repos/jaingxyz/local-llm-software-factory --jq .visibility 2>"$GE")
[ "$_vis" = private ] || { [ -z "$_vis" ] && ghdown visibility; fail "repo not confirmed private"; }
pub ok --jobs-dir "$J" || true  # factory-94: GitHub reachable => end a recorded outage (even without the retrier cron)
[ -z "$PR" ] && PR=$(gh pr list --head "card/$card" --state open --json url --jq '.[0].url' 2>"$GE")
[ -n "$PR" ] || { ghdown pr; fail "no open PR for card/$card -> $B"; }
git bundle create "$HOME/.hermes/backups/lsf-premerge-$card-$ts.bundle" --all || fail "bundle backup failed"
ob=$(gh pr view "$PR" --json baseRefName --jq .baseRefName); [ "$ob" = factory/s0-guardrails ] && [ $B = main ] && { echo "retargeting $PR $ob -> main"; gh pr edit "$PR" --base main || fail "retarget to main failed"; sleep 5; }
st=$(gh pr view "$PR" --json mergeable,baseRefName --jq '.baseRefName+" "+.mergeable' 2>"$GE"); echo "pr state: $st"
[ -n "$st" ] || ghdown pr
[ "${st%% *}" = $B ] || fail "PR base is not $B ($st)"
[ "${st#* }" = CONFLICTING ] && fail "PR has merge conflicts ($PR)"
# factory-57: never merge a card whose latest round's guest-suite gate is red (guest=fail|blocked in its status).
grep -qE '(^| )guest=(fail|blocked)( |$)' "$_lst" && fail "guest suite not green ($(grep -oE 'guest=[a-z]+' "$_lst")) in $(basename "$_lst")"
# factory-71: test the exact merge result BEFORE gh pr merge (never merge first, test after; PR #91). Fails closed:
# any step that cannot fetch, check out, merge or test the PR head refuses the merge. gh pr merge is pinned to the
# tested head commit (--match-head-commit), so a later push to the PR cannot slip in untested.
_prn=$(gh pr view "$PR" --json number --jq .number 2>"$GE")
_head=$(gh pr view "$PR" --json headRefOid --jq .headRefOid 2>>"$GE")
{ [ -n "$_prn" ] && [ -n "$_head" ]; } || ghdown pr
{ [ -n "$_prn" ] && [ -n "$_head" ]; } || fail "cannot resolve PR number/head commit for $PR; refusing to merge untested"
git fetch -q origin "$B" 2>"$GE" || { ghdown merge; fail "cannot fetch origin/$B; refusing to merge untested"; }
git fetch -q origin "pull/$_prn/head" 2>"$GE" || { ghdown merge; fail "cannot fetch pull/$_prn/head; refusing to merge untested"; }
[ "$(git rev-parse FETCH_HEAD)" = "$_head" ] || fail "fetched pull/$_prn/head != PR headRefOid $_head; refusing to merge untested"
# factory-97 design-impact gate (docs/design/review-and-merge.md, docs/docs-code-drift.md): the PR diff
# (origin/$B...head) must touch docs/design/ (and the Current plan section, or Plan update: none), or carry
# "Design impact: none — <reason>". Fails closed (checker rc != 0, unreadable PR body), before gh pr merge.
_bf=$(mktemp "${TMPDIR:-/tmp}/factory-merge-body.XXXXXX") || fail "cannot create temp file for the PR body (design-impact gate)"
_tf=$(mktemp "${TMPDIR:-/tmp}/factory-merge-title.XXXXXX") || { rm -f "$_bf"; fail "cannot create temp file for the PR title (standalone PR description gate)"; }
if ! gh pr view "$PR" --json body --jq .body >"$_bf" 2>"$GE"; then
  rm -f "$_bf" "$_tf"; ghdown pr; fail "cannot read PR body for $PR; refusing to merge (factory-97 design-impact gate)"
fi
if ! gh pr view "$PR" --json title --jq .title >"$_tf" 2>"$GE"; then
  rm -f "$_bf" "$_tf"; ghdown pr; fail "cannot read PR title for $PR; refusing to merge (standalone PR description gate)"
fi
# factory-141: title and body must stand alone (no card id or local path in visible text;
# hidden <!-- factory-card: <card> --> present and matching; no recalled KB text or class-P content in title, body or origin/$B..head commits). Fails closed, before pytest.
_pd=$(PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.pr_description check --title-file "$_tf" --body-file "$_bf" --card "$card" --repo "$R" --range "origin/$B..$_head" 2>&1); _pdrc=$?
echo "PR description gate rc=$_pdrc: $_pd"
if [ $_pdrc -ne 0 ]; then
  rm -f "$_bf" "$_tf"
  fail "PR title/body does not meet the standalone-description standard (factory-141): $(printf '%s' "$_pd" | tail -1); refusing to merge"
fi
_di=$(PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.docs.cli design-impact --base "origin/$B" --head "$_head" --body-file "$_bf" --plan-mode "${FACTORY_PLAN_UPDATE_GATE:-enforce}" 2>&1); _dirc=$?
rm -f "$_bf" "$_tf"; echo "design-impact gate rc=$_dirc: $_di"
[ $_dirc -eq 0 ] || fail "design-impact gate refused $PR (rc=$_dirc; 2 = missing docs/design/ or Current plan update, and no valid exemption line in the PR body or merged commits): $(printf '%s' "$_di" | tail -1); refusing to merge (factory-97)"
# factory-143 smoke gate: if the PR touches the model, planning, or intake paths, one real
# read-only call to the model served on :8000 must pass before merge. Fails closed.
_cf=$(mktemp "${TMPDIR:-/tmp}/factory-merge-changed.XXXXXX") || fail "cannot create temp file for the smoke gate"
git diff --name-only "origin/$B...$_head" >"$_cf" 2>"$GE" || { rm -f "$_cf"; gecat; fail "git diff for the smoke gate failed; refusing to merge (factory-143)"; }
if [ -s "$_cf" ]; then
  _sg=$(PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.smoke_gate --diff-file "$_cf" 2>&1); _sgrc=$?
  rm -f "$_cf"; echo "smoke gate rc=$_sgrc: $_sg"
  [ $_sgrc -eq 0 ] || fail "smoke gate refused $PR (rc=$_sgrc; $_sg); refusing to merge (factory-143)"
else rm -f "$_cf"; fi
TW=$(mktemp -d)/t
git worktree add -q --detach "$TW" "origin/$B" || fail "cannot create pre-merge worktree at origin/$B; refusing to merge untested"
# Commit the merge in this disposable worktree before pytest. An uncommitted
# merge leaves HEAD at origin/$B while the index/worktree already contain the
# PR, so tests that compare on-disk files to git show HEAD: (e.g.
# test_breaker_enable) false-fail when the PR adds a flag.
if ! git -C "$TW" -c user.name=factory -c user.email=factory@localhost merge -q --no-ff --no-edit "$_head"; then
  git -C "$TW" merge --abort 2>/dev/null; git worktree remove --force "$TW" 2>/dev/null
  fail "PR head $_head does not merge cleanly onto origin/$B; refusing to merge"
fi

# Retry the two known live Strands flakes once in worktree $1; log $2; rc $3.
# Prints 0 if the run is green, or if the only remaining failures are those flakes
# (same allowlist as factory-review-merge-gate.sh). Retries only on pytest rc 1.
# Flushes the retry marker before the child runs so it is not written after the
# retry output (factory-95 PR #139 pretest). Otherwise reprints the rc.
_tolerate_live_flakes() {
  python3 - "$1" "$PY" "$2" "$3" $FLAKES <<'PY'
import os, re, subprocess, sys
from pathlib import Path
tw, py, log, rc = sys.argv[1], sys.argv[2], Path(sys.argv[3]), int(sys.argv[4])
flakes = set(sys.argv[5:])
def failed_ids(text):
    return re.findall(r"^(?:FAILED|ERROR) (\S+)", text, re.M)
if rc == 0:
    print(0); raise SystemExit
# 1 = pytest test failures. 2 = interrupted, 3 = internal error, 4 = usage: fail closed.
if rc != 1:
    print(rc); raise SystemExit
text = log.read_text(errors="replace")
failed = list(dict.fromkeys(failed_ids(text)))
if not failed or any(n not in flakes for n in failed):
    print(rc); raise SystemExit
marker = "# retry tolerated live Strands flakes once: " + " ".join(failed)
with log.open("a") as f:
    f.write("\n" + marker + "\n")
    f.flush()
    os.fsync(f.fileno())
    env = os.environ.copy()
    env.update(PYTHONDONTWRITEBYTECODE="1", FACTORY_SKIP_LIVE="1")  # skip live-model tests (factory-122)
    r = subprocess.run([py, "-m", "pytest", "-q", "-p", "no:cacheprovider", *failed],
                       cwd=tw, env=env, stdout=f, stderr=subprocess.STDOUT)
if r.returncode == 0:
    print(0); raise SystemExit
retry_text = log.read_text(errors="replace").split(marker, 1)[-1]
failed2 = failed_ids(retry_text)
# The retry is invoked only with flake nodeids. If the marker was flushed after
# the child wrote (unflushed text IO), retry_text is empty; rc 1 still means
# only those flakes failed. Any other retry rc stays a refusal.
if r.returncode == 1 and (not failed2 or all(n in flakes for n in failed2)):
    print(0); raise SystemExit
print(r.returncode or rc)
PY
}

( cd "$TW" && FACTORY_SKIP_LIVE=1 PYTHONDONTWRITEBYTECODE=1 $PY -m pytest -q -p no:cacheprovider tests ) > "$J/$card.merge-$ts.pretests.log" 2>&1; ptrc=$?
ptrc=$(_tolerate_live_flakes "$TW" "$J/$card.merge-$ts.pretests.log" "$ptrc")
git worktree remove --force "$TW" 2>/dev/null || true
[ $ptrc -eq 0 ] || {
  failed=$(awk '/^(FAILED|ERROR) /{print $2}' "$J/$card.merge-$ts.pretests.log" | awk '!seen[$0]++' | paste -sd, -)
  _sum=$(awk '/[0-9]+ (failed|passed|error)/{s=$0} END{print s}' "$J/$card.merge-$ts.pretests.log")
  fail "pre-merge pytest on origin/$B + PR head failed rc=$ptrc: ${_sum:-$(tail -1 "$J/$card.merge-$ts.pretests.log")} (FAILED test ids: ${failed:-none}, see $card.merge-$ts.pretests.log)"
}
echo "pre-merge tests passed on origin/$B + $PR head ${_head:0:7}: $(awk '/[0-9]+ (failed|passed|error)/{s=$0} END{print s}' "$J/$card.merge-$ts.pretests.log")"
gh pr merge "$PR" --merge --match-head-commit "$_head" 2>"$GE" || { gecat; ghdown merge; fail "gh pr merge failed ($PR)"; }
git fetch -q origin $B 2>"$GE" || { gecat; ghdown merge; fail "fetch failed"; }
if [ "$(git rev-parse --abbrev-ref HEAD)" = $B ]; then
  [ -n "$(git status --porcelain --untracked-files=no)" ] && fail "main checkout on $B has local changes; merged on GitHub but not fast-forwarded"
  git merge --ff-only origin/$B || fail "local $B cannot fast-forward to origin/$B (merged on GitHub)"
else git fetch -q origin $B:$B || fail "local $B cannot fast-forward to origin/$B (merged on GitHub)"; fi
TW=$(mktemp -d)/t; git worktree add -q --detach "$TW" $B || fail "test worktree failed"
( cd "$TW" && FACTORY_SKIP_LIVE=1 PYTHONDONTWRITEBYTECODE=1 $PY -m pytest -q -p no:cacheprovider tests ) > "$J/$card.merge-$ts.tests.log" 2>&1; trc=$?
trc=$(_tolerate_live_flakes "$TW" "$J/$card.merge-$ts.tests.log" "$trc")
git worktree remove --force "$TW"
res=$(awk '/[0-9]+ (failed|passed|error)/{s=$0} END{print s}' "$J/$card.merge-$ts.tests.log")
[ $trc -eq 0 ] || {
  failed=$(awk '/^(FAILED|ERROR) /{print $2}' "$J/$card.merge-$ts.tests.log" | paste -sd, -)
  # factory-143: record the merged-path failure; the same signature twice makes the health watch revert.
  PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.health_watch --jobs-dir "$J" --record-failure \
    --card "$card" --signature "post-merge-pytest:${failed:-rc=$trc}" --note "$card.merge-$ts.tests.log" || echo "could not record the merged-path failure"
  fail "merged $PR but pytest on $B failed rc=$trc: $res (FAILED test ids: ${failed:-none}, see $card.merge-$ts.tests.log)"
}
rep done "MERGED $PR into $B at $(git rev-parse --short $B); pytest ok: $res"
# factory-147 KB recall soak (docs/design/flags-and-kill-switch.md): at shadow, three clean merged cards flip factory_kb_recall to on (backup first). Reports a flip or a failed soak; never fails the merge.
_ks=$(PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.memory.kb_recall_soak --card "$card" --jobs-dir "$J" --flags-path "$R/config/factory-flags.yaml" --backup-dir "$HOME/.hermes/backups" 2>&1); _ksrc=$?
echo "$_ks"; [ $_ksrc -eq 0 ] || rep needs-action "merged $PR; KB recall soak (rc=$_ksrc): $(printf '%s' "$_ks" | tail -1)"
# factory-143 stale-artifact check: the installed factory-cell-controller must match the
# controller sources on origin/main; rebuilt (with backup) when stale, card held + alert when
# the rebuild fails. The post-merge health watch runs on the status-reaper tick, not here.
_sa=$(PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.stale_artifacts --repo "$R" --card "$card" \
  --tasks-dir "$HOME/.hermes/handoffs/tasks" 2>&1); _sarc=$?
echo "$_sa"
[ $_sarc -eq 0 ] || rep needs-action "merged $PR but the stale-artifact check failed (rc=$_sarc): $(printf '%s' "$_sa" | tail -1)"
# Compare installed factory scripts (factory-job.sh, factory-merge-pr.sh, …) to the
# repo copies. Report only; never overwrite. A stale host copy is how standalone
# PR descriptions (and later merge gates) can be merged but never run.
_id=$(PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.install_drift --repo "$R" --ref "origin/$B" 2>&1); _idrc=$?
echo "$_id"
[ $_idrc -eq 0 ] || rep needs-action "merged $PR but installed factory scripts differ from the repo (rc=$_idrc): $(printf '%s' "$_id" | head -1)"
echo "OK $(date)"
