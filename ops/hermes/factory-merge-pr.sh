#!/bin/bash
# Usage: factory-merge-pr.sh <card|pr-url>   Run via Hermes cron one-shot (needs desktop keychain gh creds).
# Claude APPROVE gate (factory-71) -> bundle backup -> pre-merge pytest on base+PR head -> gh pr merge --merge (no squash/force/branch delete) -> ff local $FACTORY_BASE (default main; was factory/s0-guardrails until 2026-10-26) -> pytest.
# Non-default targets (factory-156, docs/design/multi-repo-factory.md): the card's Repo: line resolves to a
# target checkout, base branch and test_command from config/targets.yaml. A non-default target's base branch is
# fast-forwarded with --ff-only (no reset/force) and its test_command runs on the merged base+head result before
# gh pr merge; any target step that fails closes the merge (fails closed), and the factory repo's gate is unchanged.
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
# factory-156 (docs/design/multi-repo-factory.md): resolve the card's target slug once the card id is known (also
# when called with a PR URL). The first "Repo:" line of the card's task file is resolved against config/targets.yaml
# (FACTORY_TARGETS_CONFIG overrides the file, for tests) with factory.targets. A non-default target's slug goes on
# every gh pr call as `gh pr <sub> --repo <slug>`. No Repo: line, or the factory repo itself, leaves TGT empty and
# every gh argv exactly as before. A non-default Repo: value that does not resolve refuses the merge (fails closed).
TGT=""
_cfr=$(grep -E '^Repo:[[:space:]]+[A-Za-z0-9_./-]+' "$HOME/.hermes/handoffs/tasks/$card.md" 2>/dev/null | head -1 | sed -E 's#^Repo:[[:space:]]+([A-Za-z0-9_./-]+).*#\1#')
_cfr="${_cfr%.}"  # a trailing dot is sentence punctuation ("Repo: plumerize. Data class: O.")
if [ -n "$_cfr" ] && [ "$_cfr" != local-llm-software-factory ] && [ "$_cfr" != jaingxyz/local-llm-software-factory ]; then
  _tgt=$(PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.targets resolve "$_cfr" --card "$card" \
    --config "${FACTORY_TARGETS_CONFIG:-$_fr/config/targets.yaml}" 2>&1) \
    || fail "target repo '$_cfr' not resolved from config/targets.yaml: $(printf '%s' "$_tgt" | tail -1)"
  TGT=$(printf '%s\n' "$_tgt" | sed -n 's/^gh: //p' | head -1)
  [ -n "$TGT" ] || fail "target repo '$_cfr' has no gh slug in config/targets.yaml"
  [ "$TGT" = jaingxyz/local-llm-software-factory ] && TGT=""
  # factory-156b: a non-default target resolves its own checkout path, base branch
  # and test_command (config/targets.yaml). TR_* stay empty for the factory repo.
  TR_PATH=$(printf '%s\n' "$_tgt" | sed -n 's/^path: //p' | head -1)
  TR_PATH="${TR_PATH/#\~/$HOME}"
  TR_BASE=$(printf '%s\n' "$_tgt" | sed -n 's/^base: //p' | head -1)
  TR_TEST=$(printf '%s\n' "$_tgt" | sed -n 's/^test_command: //p' | head -1)
  [ -n "$TR_BASE" ] || TR_BASE=main
  echo "target repo: ${TGT:-jaingxyz/local-llm-software-factory} (Repo: $_cfr)"
fi
# factory-156: a target marked `push_forbidden: true` in config/targets.yaml (matched by name or gh slug) refuses
# the merge before the visibility check and any gh pr call. Config path and target name go in as argv (the heredoc
# is quoted). A missing key means not forbidden; the factory repo / unset-target path (TGT empty) skips this.
if [ -n "$TGT" ]; then
  _pf=$(PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY - "${FACTORY_TARGETS_CONFIG:-$_fr/config/targets.yaml}" "$_cfr" "$TGT" <<'PY'
import sys, yaml
cfg, name, slug = sys.argv[1:4]
tg = (yaml.safe_load(open(cfg)) or {}).get("targets") or {}
hit = [t for k, t in tg.items() if isinstance(t, dict) and (k == name or t.get("gh") in (name, slug))]
print("yes" if any(t.get("push_forbidden") is True for t in hit) else "no")
PY
) || fail "could not read push_forbidden for target $TGT from config/targets.yaml"
  [ "$_pf" = no ] || fail "target $TGT is marked push_forbidden in config/targets.yaml; refusing to merge"
fi
# gh pr <sub> [args] -> gh pr <sub> --repo <slug> [args] for a non-default target (-R/--repo is a subcommand flag).
_gh(){ if [ -n "$TGT" ] && [ "$1" = pr ]; then command gh pr "$2" --repo "$TGT" "${@:3}"; else command gh "$@"; fi; }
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
# factory-156 (docs/design/multi-repo-factory.md): the visibility guard runs on the RESOLVED target slug, never
# on a hard-coded factory repo: a card whose Repo: line names a different repo is checked against that repo's slug,
# and anything but private (e.g. public) refuses the merge here, before any gh pr call. The factory repo's guard
# argv and output are unchanged (a missing or default Repo: line keeps the bare factory slug).
_vis=$(gh api "repos/${TGT:-jaingxyz/local-llm-software-factory}" --jq .visibility 2>"$GE")
[ "$_vis" = private ] || { [ -z "$_vis" ] && ghdown visibility; fail "repo not confirmed private${TGT:+ (target $TGT visibility: $_vis)}"; }
pub ok --jobs-dir "$J" || true  # factory-94: GitHub reachable => end a recorded outage (even without the retrier cron)
[ -z "$PR" ] && PR=$(_gh pr list --head "card/$card" --state open --json url --jq '.[0].url' 2>"$GE")
[ -n "$PR" ] || { ghdown pr; fail "no open PR for card/$card -> $B"; }
git bundle create "$HOME/.hermes/backups/lsf-premerge-$card-$ts.bundle" --all || fail "bundle backup failed"
ob=$(_gh pr view "$PR" --json baseRefName --jq .baseRefName); [ "$ob" = factory/s0-guardrails ] && [ $B = main ] && { echo "retargeting $PR $ob -> main"; _gh pr edit "$PR" --base main || fail "retarget to main failed"; sleep 5; }
st=$(_gh pr view "$PR" --json mergeable,baseRefName --jq '.baseRefName+" "+.mergeable' 2>"$GE"); echo "pr state: $st"
[ -n "$st" ] || ghdown pr
[ "${st%% *}" = $B ] || fail "PR base is not $B ($st)"
[ "${st#* }" = CONFLICTING ] && fail "PR has merge conflicts ($PR)"
# factory-57: never merge a card whose latest round's guest-suite gate is red (guest=fail|blocked in its status).
grep -qE '(^| )guest=(fail|blocked)( |$)' "$_lst" && fail "guest suite not green ($(grep -oE 'guest=[a-z]+' "$_lst")) in $(basename "$_lst")"
# factory-71: test the exact merge result BEFORE gh pr merge (never merge first, test after; PR #91). Fails closed:
# any step that cannot fetch, check out, merge or test the PR head refuses the merge. gh pr merge is pinned to the
# tested head commit (--match-head-commit), so a later push to the PR cannot slip in untested.
_prn=$(_gh pr view "$PR" --json number --jq .number 2>"$GE")
_head=$(_gh pr view "$PR" --json headRefOid --jq .headRefOid 2>>"$GE")
{ [ -n "$_prn" ] && [ -n "$_head" ]; } || ghdown pr
{ [ -n "$_prn" ] && [ -n "$_head" ]; } || fail "cannot resolve PR number/head commit for $PR; refusing to merge untested"
git fetch -q origin "$B" 2>"$GE" || { ghdown merge; fail "cannot fetch origin/$B; refusing to merge untested"; }
# A non-default target: pull/$_prn/head is fetched in the TARGET checkout into an explicit ref. Before this, the
# fetch ran in the factory repo, so a same-numbered factory PR was compared instead (160 / plumerize PR #2, 2026-12-07).
if [ -n "$TGT" ]; then
  { [ -n "$TR_PATH" ] && [ -d "$TR_PATH" ]; } || fail "target repo path '${TR_PATH:-missing}' is not a directory; refusing to merge untested"
  git -C "$TR_PATH" fetch -q origin "$TR_BASE" 2>"$GE" || { gecat; fail "cannot fetch origin/$TR_BASE for target $TGT; refusing to merge untested"; }
  git -C "$TR_PATH" fetch -q -f origin "pull/$_prn/head:refs/factory/pr-$_prn" 2>"$GE" || { gecat; fail "cannot fetch pull/$_prn/head in target $TGT; refusing to merge untested"; }
  _fetched=$(git -C "$TR_PATH" rev-parse "refs/factory/pr-$_prn" 2>/dev/null); _gr="$TR_PATH"; _gb="origin/$TR_BASE"
else
  git fetch -q origin "pull/$_prn/head" 2>"$GE" || { ghdown merge; fail "cannot fetch pull/$_prn/head; refusing to merge untested"; }
  _fetched=$(git rev-parse FETCH_HEAD); _gr="$R"; _gb="origin/$B"
fi
[ "$_fetched" = "$_head" ] || fail "fetched pull/$_prn/head${TGT:+ in target $TGT} != PR headRefOid $_head; refusing to merge untested"
# factory-97 design-impact gate (docs/design/review-and-merge.md, docs/docs-code-drift.md): the PR diff
# (origin/$B...head) must touch docs/design/ (and the Current plan section, or Plan update: none), or carry
# "Design impact: none — <reason>". Fails closed (checker rc != 0, unreadable PR body), before gh pr merge.
_bf=$(mktemp "${TMPDIR:-/tmp}/factory-merge-body.XXXXXX") || fail "cannot create temp file for the PR body (design-impact gate)"
_tf=$(mktemp "${TMPDIR:-/tmp}/factory-merge-title.XXXXXX") || { rm -f "$_bf"; fail "cannot create temp file for the PR title (standalone PR description gate)"; }
if ! _gh pr view "$PR" --json body --jq .body >"$_bf" 2>"$GE"; then
  rm -f "$_bf" "$_tf"; ghdown pr; fail "cannot read PR body for $PR; refusing to merge (factory-97 design-impact gate)"
fi
if ! _gh pr view "$PR" --json title --jq .title >"$_tf" 2>"$GE"; then
  rm -f "$_bf" "$_tf"; ghdown pr; fail "cannot read PR title for $PR; refusing to merge (standalone PR description gate)"
fi
# factory-141: title and body must stand alone (no card id or local path in visible text;
# hidden <!-- factory-card: <card> --> present and matching; no recalled KB text or class-P content in title, body or origin/$B..head commits). Fails closed, before pytest.
_pd=$(PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.pr_description check --title-file "$_tf" --body-file "$_bf" --card "$card" --repo "$_gr" --range "$_gb..$_head" 2>&1); _pdrc=$?
echo "PR description gate rc=$_pdrc: $_pd"
if [ $_pdrc -ne 0 ]; then
  rm -f "$_bf" "$_tf"
  fail "PR title/body does not meet the standalone-description standard (factory-141): $(printf '%s' "$_pd" | tail -1); refusing to merge"
fi
_di=$(cd "$_gr" && PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.docs.cli design-impact --base "$_gb" --head "$_head" --body-file "$_bf" --plan-mode "${FACTORY_PLAN_UPDATE_GATE:-enforce}" 2>&1); _dirc=$?
rm -f "$_bf" "$_tf"; echo "design-impact gate rc=$_dirc: $_di"
[ $_dirc -eq 0 ] || fail "design-impact gate refused $PR (rc=$_dirc; 2 = missing docs/design/ or Current plan update, and no valid exemption line in the PR body or merged commits): $(printf '%s' "$_di" | tail -1); refusing to merge (factory-97)"
# factory-143 smoke gate: if the PR touches the model, planning, or intake paths, one real
# read-only call to the model served on :8000 must pass before merge. Fails closed.
_cf=$(mktemp "${TMPDIR:-/tmp}/factory-merge-changed.XXXXXX") || fail "cannot create temp file for the smoke gate"
git -C "$_gr" diff --name-only "$_gb...$_head" >"$_cf" 2>"$GE" || { rm -f "$_cf"; gecat; fail "git diff for the smoke gate failed; refusing to merge (factory-143)"; }
if [ -s "$_cf" ]; then
  _sg=$(PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.smoke_gate --diff-file "$_cf" 2>&1); _sgrc=$?
  rm -f "$_cf"; echo "smoke gate rc=$_sgrc: $_sg"
  [ $_sgrc -eq 0 ] || fail "smoke gate refused $PR (rc=$_sgrc; $_sg); refusing to merge (factory-143)"
else rm -f "$_cf"; fi
# Retry the two known live Strands flakes once in worktree $1; log $2; rc $3.
# Prints 0 if the run is green, or if the only remaining failures are those flakes
# (same allowlist as factory-review-merge-gate.sh). Retries only on pytest rc 1.
# Flushes the retry marker before the child runs so it is not written after the
# retry output (factory-95 PR #139 pretest). Otherwise reprints the rc.
# Defined before the target/factory gate split: the post-merge pytest uses it on both paths.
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
# factory-171 test once (docs/design/review-and-merge.md "Test once", docs/batched-testing.md): a green pre-merge
# pass records what it tested (base SHA = test merge's first parent, PR head, tree hash) in $TREC. After the merge,
# _pmchk exits 0 and logs "post-merge suite skipped: identical to pre-merge tested tree" only when the merged base
# tip's first parent, second parent and tree all match that record; otherwise (base moved, tree differs, no record,
# git error) it exits 1 and the post-merge suite runs as before. Same rule for every target.
TREC="$J/$card.merge-$ts.tested-tree.json"
_pmrec(){ PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.merge_tested_tree record --repo "$1" --ref HEAD --out "$TREC" \
  || echo "pre-merge tested tree not recorded; the post-merge suite will run"; }
_pmchk(){ PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.merge_tested_tree check --repo "$1" --ref "$2" --record "$TREC"; }

# target repos (non-default Repo:) get their own pre-merge gate: the target's base
# branch is fast-forwarded with --ff-only (no reset/force) and the target's
# configured test_command (config/targets.yaml -> test_command) runs on the merged
# result before gh pr merge. The factory repo's own gate below is unchanged.
if [ -n "$TGT" ]; then
  { [ -n "$TR_PATH" ] && [ -d "$TR_PATH" ]; } \
    || fail "target repo path '${TR_PATH:-missing}' is not a directory; refusing to merge untested"
  { [ -n "$TR_BASE" ] && [ -n "$TR_TEST" ]; } \
    || fail "target repo '$TGT' has no base/test_command in config/targets.yaml; refusing to merge untested"
  git -C "$TR_PATH" fetch -q origin "$TR_BASE" 2>"$GE" \
    || { gecat; fail "cannot fetch origin/$TR_BASE for target $TGT; refusing to merge untested"; }
  # fetch into an explicit ref so the check does not depend on which fetch wrote FETCH_HEAD last
  git -C "$TR_PATH" fetch -q -f origin "pull/$_prn/head:refs/factory/pr-$_prn" 2>"$GE" \
    || { gecat; fail "cannot fetch pull/$_prn/head in target $TGT; refusing to merge untested"; }
  { [ "$(git -C "$TR_PATH" rev-parse "refs/factory/pr-$_prn" 2>/dev/null)" = "$_head" ]; } \
    || fail "fetched pull/$_prn/head in target $TGT != PR headRefOid $_head; refusing to merge untested"
  # fast-forward the target's local base branch to origin; a local base that cannot
  # fast-forward (diverged, dirty checkout, branch checked out elsewhere) refuses.
  if [ "$(git -C "$TR_PATH" symbolic-ref --short -q HEAD 2>/dev/null)" = "$TR_BASE" ]; then
    git -C "$TR_PATH" merge -q --ff-only "origin/$TR_BASE" \
      || fail "target base $TR_BASE cannot fast-forward to origin/$TR_BASE; refusing to merge"
  else
    git -C "$TR_PATH" fetch -q "origin" "$TR_BASE:$TR_BASE" \
      || fail "target base $TR_BASE cannot fast-forward to origin/$TR_BASE; refusing to merge"
  fi
  TWT=$(mktemp -d)/t
  git -C "$TR_PATH" worktree add -q --detach "$TWT" "origin/$TR_BASE" \
    || fail "cannot create pre-merge worktree at origin/$TR_BASE for target $TGT; refusing to merge untested"
  if ! git -C "$TWT" -c user.name=factory -c user.email=factory@localhost merge -q --no-ff --no-edit "$_head" 2>>"$GE"; then
    git -C "$TWT" merge --abort 2>/dev/null; git -C "$TR_PATH" worktree remove --force "$TWT" 2>/dev/null
    fail "PR head $_head does not merge cleanly onto target base $TR_BASE; refusing to merge"
  fi
  # eval is safe here: test_command comes from config/targets.yaml, trusted repo-controlled config (not PR text).
  ( cd "$TWT" && npm_config_cache="${FACTORY_NPM_CACHE:-$HOME/.hermes/npm-cache}" eval "$TR_TEST" ) >"$J/$card.merge-$ts.target-tests.log" 2>&1; trtc=$?
  [ $trtc -eq 0 ] && _pmrec "$TWT"
  git -C "$TR_PATH" worktree remove --force "$TWT" 2>/dev/null || true
  [ $trtc -eq 0 ] || {
    _sum=$(awk '/[0-9]+ (failed|passed|error)/{s=$0} END{print s}' "$J/$card.merge-$ts.target-tests.log")
    fail "target test command failed rc=$trtc: ${_sum:-$(tail -1 "$J/$card.merge-$ts.target-tests.log")} (see $card.merge-$ts.target-tests.log)"
  }
  _pres=$(awk '/[0-9]+ (failed|passed|error)/{s=$0} END{print s}' "$J/$card.merge-$ts.target-tests.log")
  echo "target tests passed on origin/$TR_BASE + $TGT head ${_head:0:7}: $_pres"
else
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

( cd "$TW" && FACTORY_SKIP_LIVE=1 PYTHONDONTWRITEBYTECODE=1 $PY -m pytest -q -p no:cacheprovider tests ) > "$J/$card.merge-$ts.pretests.log" 2>&1; ptrc=$?
ptrc=$(_tolerate_live_flakes "$TW" "$J/$card.merge-$ts.pretests.log" "$ptrc")
[ "$ptrc" -eq 0 ] && _pmrec "$TW"
git worktree remove --force "$TW" 2>/dev/null || true
[ $ptrc -eq 0 ] || {
  failed=$(awk '/^(FAILED|ERROR) /{print $2}' "$J/$card.merge-$ts.pretests.log" | awk '!seen[$0]++' | paste -sd, -)
  _sum=$(awk '/[0-9]+ (failed|passed|error)/{s=$0} END{print s}' "$J/$card.merge-$ts.pretests.log")
  fail "pre-merge pytest on origin/$B + PR head failed rc=$ptrc: ${_sum:-$(tail -1 "$J/$card.merge-$ts.pretests.log")} (FAILED test ids: ${failed:-none}, see $card.merge-$ts.pretests.log)"
}
_pres=$(awk '/[0-9]+ (failed|passed|error)/{s=$0} END{print s}' "$J/$card.merge-$ts.pretests.log")
echo "pre-merge tests passed on origin/$B + $PR head ${_head:0:7}: $_pres"
fi  # target-repo gate / factory-repo gate
# Hermes maintenance pause (docs/oom-guard.md): no merge starts while a maintenance job holds the lock. Wait (re-check
# every MAINT_SLEEP s, default 60); the lock counts only while its pid lives and it is under 2 h old, and the wait is
# capped at MAINT_TRIES checks (default 150), after which the merge goes ahead.
_mt=0
while [ "$_mt" -lt "${MAINT_TRIES:-150}" ]; do
  (cd "$R" && $PY -m factory.maintenance.lock held >/dev/null 2>&1); [ $? -eq 6 ] || break
  [ "$_mt" -eq 0 ] && echo "merge waits: Hermes maintenance is running"
  _mt=$((_mt+1)); sleep "${MAINT_SLEEP:-60}"
done
_gh pr merge "$PR" --merge --match-head-commit "$_head" 2>"$GE" || { gecat; ghdown merge; fail "gh pr merge failed ($PR)"; }
# factory-192: best-effort repo-settings pass (auto-delete merged branches); never fails the merge.
_ensure_settings(){
  local _arg
  if [ -n "$TGT" ]; then _arg=(--slug "$TGT"); else _arg=(--default); fi
  PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" "$PY" -m factory.targets_repo_settings ensure --apply "${_arg[@]}" --jobs-dir "$J" >/dev/null 2>&1 || true
}
_ensure_settings
# factory-156b: after the merge, the target's local base branch is fast-forwarded only (--ff-only, never reset or
# force); a base that cannot fast-forward (diverged, dirty) fails. The factory repo's own ff step below is unchanged.
if [ -n "$TGT" ]; then
  git -C "$TR_PATH" fetch -q origin "$TR_BASE" 2>"$GE" \
    || { gecat; fail "merged $PR but cannot fetch origin/$TR_BASE for target $TGT"; }
  if [ "$(git -C "$TR_PATH" symbolic-ref --short -q HEAD 2>/dev/null)" = "$TR_BASE" ]; then
    [ -n "$(git -C "$TR_PATH" status --porcelain --untracked-files=no)" ] \
      && fail "target checkout on $TR_BASE has local changes; merged on GitHub but not fast-forwarded"
    git -C "$TR_PATH" merge -q --ff-only "origin/$TR_BASE" \
      || fail "target base $TR_BASE cannot fast-forward to origin/$TR_BASE after merge (merged on GitHub)"
  else
    git -C "$TR_PATH" fetch -q origin "$TR_BASE:$TR_BASE" \
      || fail "target base $TR_BASE cannot fast-forward to origin/$TR_BASE after merge (merged on GitHub)"
  fi
  echo "target base $TR_BASE fast-forwarded to $(git -C "$TR_PATH" rev-parse --short "$TR_BASE")"
fi
git fetch -q origin $B 2>"$GE" || { gecat; ghdown merge; fail "fetch failed"; }
if [ "$(git rev-parse --abbrev-ref HEAD)" = $B ]; then
  [ -n "$(git status --porcelain --untracked-files=no)" ] && fail "main checkout on $B has local changes; merged on GitHub but not fast-forwarded"
  git merge --ff-only origin/$B || fail "local $B cannot fast-forward to origin/$B (merged on GitHub)"
else git fetch -q origin $B:$B || fail "local $B cannot fast-forward to origin/$B (merged on GitHub)"; fi
# factory-171 test once: the post-merge suite runs on the card's own target (its test_command for a non-default
# target, the factory pytest otherwise) unless _pmchk shows the merged tip is the tree the pre-merge pass tested.
# A skip is not a failure and writes no merged-path failure record.
if [ -n "$TGT" ]; then
  if _pmchk "$TR_PATH" "$TR_BASE"; then
    res="post-merge run skipped (identical tree; pre-merge: ${_pres:-passed})"
  else
    TWT=$(mktemp -d)/t
    git -C "$TR_PATH" worktree add -q --detach "$TWT" "$TR_BASE" || fail "merged $PR but cannot create the post-merge test worktree for target $TGT"
    # eval is safe here: test_command comes from config/targets.yaml, trusted repo-controlled config (not PR text).
    ( cd "$TWT" && npm_config_cache="${FACTORY_NPM_CACHE:-$HOME/.hermes/npm-cache}" eval "$TR_TEST" ) > "$J/$card.merge-$ts.target-posttests.log" 2>&1; trc=$?
    git -C "$TR_PATH" worktree remove --force "$TWT" 2>/dev/null || true
    res=$(awk '/[0-9]+ (failed|passed|error)/{s=$0} END{print s}' "$J/$card.merge-$ts.target-posttests.log")
    # No health_watch record here: its automatic revert acts on the factory repo only, never on a target repo.
    [ $trc -eq 0 ] || fail "merged $PR but the target test command on $TGT $TR_BASE failed rc=$trc: ${res:-$(tail -1 "$J/$card.merge-$ts.target-posttests.log")} (see $card.merge-$ts.target-posttests.log; revert by hand if needed)"
  fi
  rep done "MERGED $PR into $TGT $TR_BASE at $(git -C "$TR_PATH" rev-parse --short "$TR_BASE"); tests ok: ${res:-passed}"
else
if _pmchk "$R" "$B"; then
  res="post-merge run skipped (identical tree; pre-merge: ${_pres:-passed})"
else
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
fi  # post-merge skip / run
rep done "MERGED $PR into $B at $(git rev-parse --short $B); pytest ok: $res"
fi  # target / factory post-merge suite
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
# Post-merge self-install (docs/design/review-and-merge.md "Post-merge self-install"): for a factory-repo merge,
# run the guarded installer of each component in ops/hermes/installed-components.json whose installed copy
# differs from origin/main. Busy => pending, retried by the status-reaper tick; a failed health check restores
# the backup and alerts. Never fails the merge.
if [ -z "$TGT" ]; then
  _si=$(cd "$R" && PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" $PY -m factory.self_install run --repo "$R" --ref "origin/$B" 2>&1) || true
  echo "$_si"
fi
echo "OK $(date)"
