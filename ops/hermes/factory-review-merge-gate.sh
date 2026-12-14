#!/bin/bash
# factory-review-merge-gate.sh <card> <round>
# After a factory-job.sh round: if status says verdict=APPROVE and tests pass (tests=0, or the only
# failures are tolerated live flakes), merge via factory-merge-pr.sh (no squash/force) and write
# jobs/<card>.merged + tasks/<card>.done, retiring tasks/<card>.failed with a backup.
# Otherwise do nothing (factory-job.sh already reported the verdict). Exit 0 merged, 10 held, 1 merge failed.
# Generalised from fj-factory-50-escalate-after-one-round-claude-r4-run.sh (2026-11-16).
# Repo source of truth since factory-63 (ops/hermes; installed to ~/.hermes/bin by ops/install.sh). docs/runner-wrappers.md.
set -u
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"
CARD=$1; RN=$2
J="$HOME/.hermes/handoffs/jobs"; T="$HOME/.hermes/handoffs/tasks"; R="$HOME/code/local-llm-software-factory"
# Tolerated live flakes (local-model smoke tests; they skip when :8000 is down but can fail when the model is busy).
FLAKES="tests/test_strands_session_live.py::test_strands_session_live_edit_one_line tests/test_strands_session_live.py::test_strands_session_live_create_hello"
TS=$(date +%Y%m%d-%H%M%S)
# factory-156c (docs/design/multi-repo-factory.md): resolve the card's target repo the same way
# factory-merge-pr.sh does. The first "Repo:" line of the card's task file resolves against
# config/targets.yaml (FACTORY_TARGETS_CONFIG overrides the file, for tests) with factory.targets.
# A non-default target's slug goes on every gh pr call as `gh pr <sub> --repo <slug>` and is passed
# to factory-merge-pr.sh as the FACTORY_TARGET_REPO env. No Repo: line, or the factory repo itself,
# leaves TGT empty and every gh argv exactly as before.
TGT=""; TWT=""
_cfr=$(grep -E '^Repo:[[:space:]]+[A-Za-z0-9_./-]+' "$T/$CARD.md" 2>/dev/null | head -1 | sed -E 's#^Repo:[[:space:]]+([A-Za-z0-9_./-]+).*#\1#')
_cfr="${_cfr%.}"  # a trailing dot is sentence punctuation ("Repo: plumerize. Data class: O.")
if [ -n "$_cfr" ] && [ "$_cfr" != local-llm-software-factory ] && [ "$_cfr" != jaingxyz/local-llm-software-factory ]; then
  _fr=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." 2>/dev/null && pwd) || _fr="$R"
  # Installed copy (~/.hermes/bin): ../.. is $HOME, not a checkout; use the factory repo instead.
  [ -f "$_fr/factory/targets.py" ] || _fr="$R"
  PY="${FACTORY_PYTHON:-}"; [ -n "$PY" ] || { PY=python3; [ -x "$HOME/.venvs/factory/bin/python" ] && PY="$HOME/.venvs/factory/bin/python"; }
  _tgt=$(PYTHONPATH="$_fr${PYTHONPATH:+:$PYTHONPATH}" "$PY" -m factory.targets resolve "$_cfr" --card "$CARD" \
    --config "${FACTORY_TARGETS_CONFIG:-$_fr/config/targets.yaml}" 2>&1) \
    || { echo "target repo '$_cfr' not resolved from config/targets.yaml: $(printf '%s' "$_tgt" | tail -1)"; exit 1; }
  TGT=$(printf '%s\n' "$_tgt" | sed -n 's/^gh: //p' | head -1)
  [ -n "$TGT" ] || { echo "target repo '$_cfr' has no gh slug in config/targets.yaml"; exit 1; }
  TWT=$(printf '%s\n' "$_tgt" | sed -n 's/^worktree_dir: //p' | head -1)
  [ "$TGT" = jaingxyz/local-llm-software-factory ] && TGT=""
  echo "target repo: ${TGT:-jaingxyz/local-llm-software-factory} (Repo: $_cfr)"
fi
# gh pr <sub> [args] -> gh pr <sub> --repo <slug> [args] for a non-default target (-R/--repo is a subcommand flag).
_gh(){ if [ -n "$TGT" ] && [ "$1" = pr ]; then command gh pr "$2" --repo "$TGT" "${@:3}"; else command gh "$@"; fi; }
st=$(head -1 "$J/$CARD.r$RN.status" 2>/dev/null || true)
echo "$(date '+%F %T %Z') gate $CARD r$RN status='$st'"
echo "$st" | grep -q '^done' || { echo "not done; holding"; exit 10; }
# Exact space-delimited tokens only: an agy_advisory APPROVE token / the claude review-retry hold never count (factory-71).
echo " $st " | grep -q ' verdict=APPROVE ' || { echo "verdict not APPROVE; holding"; exit 10; }
# factory-71: Claude review gate — must be a Claude session (hermes-cron-claude-native or
# hermes-cron-claude-tokenfile-fallback).  agy/missing/unknown routes hold the merge.
_route=$(echo " $st " | grep -oE ' review_route=[a-zA-Z0-9_-]+' | head -1 | sed 's/^ review_route=//')
if [ -n "$_route" ]; then
  case "$_route" in
    hermes-cron-claude-native|hermes-cron-claude-tokenfile-fallback) ;;
    # factory-85 quota window: class O agy APPROVE; factory-merge-pr.sh re-checks class O + review marker (engine_quota merge-ok).
    hermes-cron-agy-quota-window) echo "review_route=$_route (agy during Claude quota window); factory-merge-pr.sh verifies the class O exception" ;;
    *) echo "review_route=$_route is not a Claude session; holding (factory-71 hard merge gate)"; exit 10 ;;
  esac
else
  echo "no review_route in status; holding (factory-71 hard merge gate)"
  exit 10
fi
tests_ok=0
if echo " $st " | grep -q ' tests=0 '; then tests_ok=1
else
  python3 - "$J/$CARD.r$RN.tests.log" "$FLAKES" <<'PY' && tests_ok=1
import re, sys
from pathlib import Path
p, flakes = Path(sys.argv[1]), set(sys.argv[2].split())
if not p.exists(): sys.exit(1)
t = p.read_text(errors="replace")
failed = re.findall(r"^(?:FAILED|ERROR) (\S+)", t, re.M)
sys.exit(0 if failed and all(n in flakes for n in failed) else 1)
PY
fi
[ $tests_ok = 1 ] || { echo "tests not acceptable; holding"; exit 10; }
WT="$HOME/code/factory-wt/$CARD"
# factory-156c: a non-default target's card worktree is the resolver's worktree_dir (<worktree_root>/<name>/<card>).
[ -n "$TGT" ] && [ -n "$TWT" ] && WT="$TWT"
# Card branch sync (docs/design/review-and-merge.md "Card branch sync"): split pieces of one card edit the same
# files, so once one piece merges the next approved piece conflicts with the base. factory-card-sync.sh fetches,
# replaces a stale remote card branch with the locally rewritten (rebased) reviewed head, lease-pinned, card branch only, and merges
# origin/<base> into the card branch when that merge is clean. A conflicting merge is aborted and leaves a
# "merge origin/<base>" note for the next fix round; the gate then stops with a clear .failed instead of calling
# the merge helper on a PR GitHub already reports as conflicting. FACTORY_CARD_SYNC=0 restores the old push.
_sync_base=${FACTORY_BASE:-main}
if [ -n "$TGT" ]; then _sync_base=$(printf '%s\n' "$_tgt" | sed -n 's/^base: //p' | head -1); [ -n "$_sync_base" ] || _sync_base=main; fi
_sync="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/factory-card-sync.sh"; [ -x "$_sync" ] || _sync="$HOME/.hermes/bin/factory-card-sync.sh"
if [ -d "$WT" ] && [ "${FACTORY_CARD_SYNC:-1}" != 0 ] && [ -x "$_sync" ]; then
  "$_sync" "$WT" "$CARD" "$_sync_base" "$J/$CARD.r$((RN+1)).note"; _src=$?
  if [ $_src -eq 3 ]; then
    echo "card branch conflicts with $_sync_base; needs a fix round that merges origin/$_sync_base (note: jobs/$CARD.r$((RN+1)).note)"
    [ -f "$T/$CARD.failed" ] || printf 'merge conflict with %s for %s r%s (%s): needs a fix round that merges origin/%s; see jobs/%s.r%s.note\n' \
      "$_sync_base" "$CARD" "$RN" "$TS" "$_sync_base" "$CARD" "$((RN+1))" > "$T/$CARD.failed"
    "$HOME/.hermes/bin/factory-report.sh" "$CARD" needs-action "r$RN approved but the branch conflicts with $_sync_base; needs a fix round that merges origin/$_sync_base (note jobs/$CARD.r$((RN+1)).note)" || true
    exit 1
  fi
elif [ -d "$WT" ]; then git -C "$WT" push -q origin "card/$CARD:refs/heads/card/$CARD" && echo "pushed card/$CARD (fast-forward only, no force)" || echo "push of card/$CARD failed or not fast-forward; merging the PR as it is on GitHub"; fi
# factory-136: non-blocking leak-check warning (forbid-list over the merge head; never fails the merge).
_LEAK_TMP=$(mktemp -d)
_LEAK_OUT="$_LEAK_TMP/tree"
if command -v python3 >/dev/null 2>&1; then
  _PY="$HOME/.venvs/factory/bin/python"; [ -x "$_PY" ] || _PY="python3"
  _leak_base="origin/card/$CARD"
  git -C "$R" rev-parse --verify -q "$_leak_base" >/dev/null 2>&1 || _leak_base="HEAD"
  _leak_out=$(cd "$R" && PYTHONPATH="$R" "$_PY" -m factory.export_pipeline leak-check --repo "$R" --base "$_leak_base" --out "$_LEAK_OUT" 2>&1)
  _leak_rc=$?
  echo "leak-check (non-blocking, base=$_leak_base) rc=$_leak_rc: $(printf '%s' "$_leak_out" | tail -1)"
  if [ $_leak_rc -ne 0 ]; then
    if printf '%s\n' "$_leak_out" | grep -qE '^(ModuleNotFoundError|ImportError|Traceback|usage:)'; then
      echo "leak-check warning: could not run the leak-check (import/usage error; see above). This is not a forbid-list hit."
    else
      echo "leak-check warning: forbid-list hits in the merge head (review the exported tree before any OSS push):"
      printf '%s\n' "$_leak_out" | grep -E '^LEAK ' | head -20
    fi
  fi
fi
rm -rf "$_LEAK_TMP"
echo "$(date '+%F %T %Z') APPROVE + acceptable tests -> factory-merge-pr.sh $CARD"
# factory-156c: pass the resolved target through (a non-default target's slug; empty for the factory repo).
if [ -n "$TGT" ]; then
  FACTORY_TARGET_REPO="$TGT" "$HOME/.hermes/bin/factory-merge-pr.sh" "$CARD"; mrc=$?
else
  "$HOME/.hermes/bin/factory-merge-pr.sh" "$CARD"; mrc=$?
fi
echo "factory-merge-pr.sh rc=$mrc"
murl=$(_gh pr list --head "card/$CARD" --state merged --json url --jq '.[0].url' 2>/dev/null)
mc=$(_gh pr list --head "card/$CARD" --state merged --json mergeCommit --jq '.[0].mergeCommit.oid' 2>/dev/null)
# Fallback (2026-11-16, emergency fix approved): `gh pr list --state merged` can come back empty right
# after a merge (46b PR #87 merged at 6d2f2b2 but the gate said "not merged"). Before declaring a miss,
# check the PR with `gh pr view` and the merge commit on origin/main.
if [ -z "$murl" ] || [ -z "$mc" ]; then
  sleep 15
  git -C "$R" fetch -q origin main 2>/dev/null || echo "fallback: git fetch failed; using local origin/main"
  prn=$(_gh pr list --head "card/$CARD" --state all --json number --jq '.[0].number' 2>/dev/null)
  if [ -n "$prn" ]; then
    pv=$(_gh pr view "$prn" --json state,mergedAt,url,mergeCommit --jq 'select(.state=="MERGED") | .url+" "+.mergeCommit.oid+" "+.mergedAt' 2>/dev/null)
    if [ -n "$pv" ]; then
      set -- $pv; murl=$1; mc=$2; echo "fallback: gh pr view #$prn says MERGED at $3 ($mc)"
    fi
  fi
  # The origin/main merge-commit fallback only applies to the factory repo ($R); a target PR's merge is not there.
  if [ -z "$TGT" ] && { [ -z "$murl" ] || [ -z "$mc" ]; }; then
    gl=$(git -C "$R" log origin/main --merges -n1 --grep="^Merge pull request #[0-9]* from [^ ]*/card/$CARD\$" --format='%H %s' 2>/dev/null)
    if [ -n "$gl" ]; then
      mc=${gl%% *}; prn=$(printf '%s\n' "$gl" | sed -n 's/.*Merge pull request #\([0-9][0-9]*\) from .*/\1/p')
      murl="https://github.com/jaingxyz/local-llm-software-factory/pull/$prn"
      echo "fallback: origin/main has merge commit ${mc:0:7} for card/$CARD (PR #$prn)"
    fi
  fi
fi
if [ -z "$murl" ] || [ -z "$mc" ]; then
  echo "PR not merged on GitHub; leaving .failed"
  [ -f "$T/$CARD.failed" ] || printf 'merge failed for %s r%s (%s)\n' "$CARD" "$RN" "$TS" > "$T/$CARD.failed"
  "$HOME/.hermes/bin/factory-report.sh" "$CARD" needs-action "r$RN approved but merge failed (factory-merge-pr rc=$mrc)" || true
  exit 1
fi
git -C "$R" fetch -q origin main 2>/dev/null
mlog=$(ls -1t "$J/$CARD".merge-*.log 2>/dev/null | grep -v tests | head -1)
when=$(date '+%Y-%m-%d %H:%M:%S %Z')
printf 'PR=%s\nmerge_commit=%s\nshort=%s\nwhen=%s\nhelper=factory-review-merge-gate.sh -> factory-merge-pr.sh rc=%s (%s)\n' \
  "$murl" "$mc" "${mc:0:7}" "$when" "$mrc" "$(basename "${mlog:-none}")" > "$J/$CARD.merged"
printf 'merged %s into main at %s\nwhen: %s\nsee %s\n' "$murl" "${mc:0:7}" "$when" "${mlog:-jobs/$CARD.merge-*.log}" > "$T/$CARD.done"
if [ -f "$T/$CARD.failed" ]; then cp -p "$T/$CARD.failed" "$T/$CARD.failed.cleared-$TS"; rm -f "$T/$CARD.failed"; fi
# After .done: delete this card's leftover wip/timeout-split snapshots and its
# merged card branch (remote and local). Never touches queued, running, or
# held-unfinished cards. SHA is logged before each delete. Best-effort: a
# cleanup failure must not change the merge result.
_PY="${FACTORY_PY:-$HOME/.venvs/factory/bin/python}"; [ -x "$_PY" ] || _PY="python3"
# Merge check-in: one ping on the card's board (once only, at most 3 attempts, the reaper retries).
# Bounded by a hard time limit inside the module; a failure is logged to jobs/merge-checkin.log only.
if [ -f "$R/factory/kanban/merge_checkin.py" ]; then
  (cd "$R" && PYTHONPATH="$R" "$_PY" -m factory.kanban.merge_checkin ping --card "$CARD" \
    --jobs-dir "$J" --tasks-dir "$T") >/dev/null 2>>"$J/merge-checkin.log" </dev/null || true
fi
if [ -d "$R/factory/runner" ]; then
  (cd "$R" && PYTHONPATH="$R" "$_PY" -m factory.runner.branch_cleanup --repo "$R" --card "$CARD" \
    --jobs-dir "$J" --tasks-dir "$T" --inbox-dir "$(dirname "$T")/inbox") || \
    echo "branch-cleanup warning: finished-card cleanup failed (merge itself succeeded)"
fi
echo "$(date '+%F %T %Z') merged $CARD -> ${mc:0:7}"
exit 0
