#!/bin/bash
# factory-card-sync.sh <worktree> <card> <base> [next-round-note]
# Brings an approved card branch up to date before the merge (docs/design/review-and-merge.md "Card branch sync").
# Split pieces of one card edit the same files, so once one piece merges the next approved piece conflicts
# with the base. Run by factory-review-merge-gate.sh after an APPROVE, for every target repo alike:
#   1. fetch origin/<base> and origin/card/<card> in the card worktree;
#   2. if the round rewrote the branch locally (origin/card/<card> is not an ancestor of HEAD, e.g. the engine
#      rebased), push HEAD with --force-with-lease pinned to the fetched remote sha: card branch only, never <base>;
#   3. if origin/<base> is not an ancestor of HEAD, try `git merge --no-edit origin/<base>`. A clean merge is
#      committed and pushed (fast-forward). A conflicting merge is aborted (tree left as it was) and, when a
#      note path is given, a "merge origin/<base>" instruction is written there for the next fix round;
#   4. otherwise push fast-forward only, as before.
# Never touches <base>, never deletes anything, never skips hooks. Exit 0 = branch pushed and up to date
# (or nothing to do), 3 = conflicts with <base> (fix round needed), 2 = could not sync (fetch/push/dirty tree);
# the caller then merges the PR as it is on GitHub, which is the old behaviour.
set -u
WT=$1; CARD=$2; BASE=${3:-main}; NOTE=${4:-}
BR="card/$CARD"
say(){ echo "card-sync: $*"; }
[ -d "$WT" ] || { say "no worktree at $WT; skipped"; exit 2; }
g(){ git -C "$WT" "$@"; }
[ "$(g rev-parse --abbrev-ref HEAD 2>/dev/null)" = "$BR" ] || { say "worktree is not on $BR; skipped"; exit 2; }
case "$BASE" in ""|card/*) say "refusing base '$BASE'"; exit 2;; esac
g fetch -q origin "$BASE" 2>/dev/null || { say "fetch origin/$BASE failed; skipped"; exit 2; }
remote=""
if g fetch -q origin "refs/heads/$BR:refs/remotes/origin/$BR" 2>/dev/null; then remote=$(g rev-parse -q --verify "refs/remotes/origin/$BR" 2>/dev/null); fi
push_ff(){ g push -q origin "$BR:refs/heads/$BR" 2>&1 && say "pushed $BR (fast-forward)"; }
push_lease(){ g push -q --force-with-lease="refs/heads/$BR:$remote" origin "$BR:refs/heads/$BR" 2>&1 \
  && say "pushed $BR with --force-with-lease (remote was ${remote:0:7}; the reviewed local head replaces it)"; }
rewritten=0
if [ -n "$remote" ] && ! g merge-base --is-ancestor "$remote" HEAD; then rewritten=1; fi
rc=0
if ! g merge-base --is-ancestor "origin/$BASE" HEAD; then
  if [ -n "$(g status --porcelain --untracked-files=no)" ]; then
    say "worktree has uncommitted tracked changes; not merging origin/$BASE"; rc=2
  elif g merge --no-edit -q -m "Merge origin/$BASE into this branch" "origin/$BASE" >/dev/null 2>&1; then
    say "merged origin/$BASE ($(g rev-parse --short "origin/$BASE")) cleanly -> $(g rev-parse --short HEAD)"
  else
    files=$(g diff --name-only --diff-filter=U 2>/dev/null | tr '\n' ' ')
    g merge --abort 2>/dev/null || true
    if [ -z "$files" ]; then
      say "merge of origin/$BASE failed (no unmerged files; e.g. untracked-file overwrite or a failing hook); aborted, branch unchanged"
      rc=2
    else
      say "CONFLICT merging origin/$BASE (files: ${files:-unknown}); merge aborted, branch unchanged; a fix round must merge origin/$BASE"
      if [ -n "$NOTE" ]; then
        printf '%s\n' "MERGE CONFLICT NOTE (card-sync): this branch was approved, but it conflicts with origin/$BASE (files: ${files:-unknown}); a sibling change merged first. This round's FIRST job: run \`git merge --no-edit origin/$BASE\` in this worktree (origin/$BASE is already fetched; there are no credentials here, so do not fetch or push). Use a merge, not a rebase. Resolve every conflict by keeping origin/$BASE as it is and re-applying only this card's change; keep both sides' tests. Commit the merge on $BR and check \`git merge-base --is-ancestor origin/$BASE HEAD\` succeeds before finishing. Then address any review findings below." > "$NOTE"
        say "wrote next-round note $NOTE"
      fi
      rc=3
    fi
  fi
fi
if [ $rewritten = 1 ]; then push_lease || { say "lease push failed"; exit 2; }
else push_ff || { say "fast-forward push of $BR failed"; [ $rc = 0 ] && rc=2; }; fi
exit $rc
