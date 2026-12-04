# Keep building when GitHub is down (factory-94)

On 2026-11-22/23 `gh` auth returned 401 (Bad credentials). Approved cards (48a r8, 89 r6) could not push,
open PRs or merge (`factory-merge-pr.sh`: "repo not confirmed private"). They were marked `merge failed` and
blocked, and the queue stalled. Rule since factory-94: **an external outage (GitHub auth, push, API, network)
never stops local building.**

## Classification: `github-unavailable`

`factory/publish/github.py` `classify()` reads gh/git stderr+stdout:

| kind | examples |
|---|---|
| `auth` | `HTTP 401`, `Bad credentials`, `Authentication failed`, `gh auth login`, `could not read Username`, `Permission denied (publickey)`, expired/invalid token |
| `network` | `Could not resolve host`, `Failed to connect`, timeouts, `error connecting to`, `HTTP 5xx`, API / secondary rate limit |

Anything else (non-fast-forward push, 404, "No commits between", merge conflicts, a public repo, our own
merge gates) is **not** an outage and stays a normal failure with its usual needs-action.

A `github-unavailable` failure is not a card failure. No round is burned, no `tasks/<card>.failed` is written
and the card is never blocked.

## Where it is applied

* **`factory-job.sh`** (GitHub PR flow): the stderr of the visibility check, `git push`, `gh pr list` and
  `gh pr create` goes to `<card>.r<N>.gh.err`. On failure `ghu <stage>` runs
  `python -m factory.publish job-fail`. For an outage it writes `<card>.pending-publish` and records the outage
  (no per-card needs-action). The round then goes on: it reviews the local diff, and an APPROVE leaves the card
  `approved` with its commits on the local `card/<card>` branch. When a later round pushes and finds or opens
  its PR, it runs `python -m factory.publish ok --card <card>`. That records GitHub as up and clears the
  earlier round's marker, so the orchestrator merges as usual without waiting for the retrier. Before the
  next stage, `<card>.r<N>.gh.err` is rewritten with its secrets stripped.
* **`factory-merge-pr.sh`**: the same applies to the visibility check, PR lookup/view, `git fetch`,
  `gh pr merge` and the post-merge fetch. For an outage it writes the marker and **exits 75** (EX_TEMPFAIL)
  instead of `fail()`. Every factory-71 gate still runs, and the local Claude-APPROVE gate runs first. The
  marker records the round being merged. When the visibility check succeeds, the script runs
  `factory.publish ok`, which ends a recorded outage even if the retrier cron is not installed. gh/git stderr
  only reaches the merge log after `factory.publish redact`.
* **Orchestrator** (`factory/kanban/orchestrator.py`, approved cards):
  * marker present => skip; the publish retrier owns the card;
  * an outage recorded in the last hour (`github.is_down`) => do not run the merge script; write the marker
    (`stage=merge`, `source=orchestrator`);
  * merge script exit 75 => marker + decision `pending-publish`. This is not `merge failed`, the card is not
    blocked, and no `.failed` is written.
  * Every other card is dispatched as usual. While the card is pending publish its board text reads
    `approved rN ...; pending-publish (github unavailable)`.

## Pending-publish marker

`~/.hermes/handoffs/jobs/<card>.pending-publish` (JSON): `card, round, stage (visibility|push|pr|merge), kind,
reason (redacted), source, created, attempts, last_attempt, last_error, pr`. It is rewritten idempotently and
`created` is kept. The retrier removes it once the card is published and, for an approved card, merged
(`.merged` / `.merge-pending` written) or refused by the merge gate (`tasks/<card>.failed` = `merge failed`,
which blocks the card the same way the orchestrator does). Events go to `jobs/publish-retry.log`.

## Publish retrier (cron)

`scripts/factory-publish-retry.sh` -> `python -m factory.publish retry`. It runs as the Hermes cron
`factory-publish-retry` every 10 min, created by `ops/install.sh` (`setup_publish_cron`). It is a Hermes cron
so gh has the keychain credentials. Each pass:

1. Probe `gh api repos/jaingxyz/local-llm-software-factory --jq .visibility`.
   * Outage: record it and stop.
   * Reachable but not `private`: publish nothing and stop.
   * Reachable and private: record the recovery (logged as `github-up`, not pinged).
2. For each marker, in queue order (`inbox/state/queue.json`, then the oldest marker first):
   * card already merged => clear the marker;
   * push `card/<card>` only if `git ls-remote` shows a different commit;
   * reuse the open PR. If there is a merged PR whose head is the local commit, the card counts as merged:
     local main is fast-forwarded and `.merged` is written. Otherwise open the PR;
   * latest round approved and `kanban_orchestrator: on` => run `factory-merge-pr.sh` (at most 3 merges per
     pass). With the flag off (factory paused), the card is pushed and its PR opened, and the result is
     `merge-deferred`. The marker is kept (`stage=merge`). The cron never merges a paused factory;
     the first retrier pass after the flag is back on merges it.
     * exit 0 => merged;
     * exit 75 => GitHub is gone again: keep the marker and stop the pass;
     * any other exit => `merge failed` and the card is blocked;
   * not approved => the card is published and the marker cleared. Its next round runs normally.
3. Any outage stops the pass, and later cards keep their markers. A card-specific error (for example a missing
   local branch) sends one needs-action for that card and the pass moves on to the next card.

The pass is idempotent: re-running after a partial or a completed pass pushes, opens and merges nothing new.
`jobs/publish-retry.lock.d` keeps passes from overlapping (a lock older than 2 h counts as stale).

## Dependencies and base branch

* A card that depends on a pending-publish card waits. Dependency checks need the dependency merged in `git log`
  (or `.merged`), and `order: sequential` inbox cards wait for the previous card's merge as before.
* Independent cards keep going. New worktrees branch from local `main`, which only ever moves by fast-forward
  to `origin/main` (`factory-merge-pr.sh`, retrier). So during an outage they build on the last known
  `origin/main`. We never stack on unmerged pending cards: it is not safe to assume a card merges unchanged.

## One ping per outage

`jobs/github-status.json` holds `state up|down, outage #, kind, since, last_seen, reason, notified`. It is
updated under an `fcntl` lock (`github-status.lock`). The first caller of an outage flips `notified` and sends
**one** `factory needs-action` that names the failure and the exact fix. Later cards, jobs, merges and
retrier passes in the same outage stay silent. Recovery resets the record, so a later outage pings again.

    github unavailable (auth): gh/git auth failure: gh: Bad credentials (HTTP 401). Local building continues;
    2 card(s) pending publish. Fix: gh auth login --hostname github.com --git-protocol https --web &&
    gh auth setup-git (verify: gh auth status). The publish retrier (factory-publish-retry cron) then pushes,
    opens PRs and merges pending cards in queue order.

The autonomy policy pings it as `queue_stalled` (`GITHUB_DOWN_RE` in `factory/autonomy_policy.py`).

## No secrets in logs

`github.redact()` removes GitHub tokens (`gh[pousr]_…`, `github_pat_…`), `https://user:token@` credentials,
`Authorization:` headers and `token=` / `password=` values. Text is truncated to 300 chars before it reaches the
status file, the markers, `publish-retry.log` or a ping. `github.scrub()` applies the same rules but keeps the
layout. It is used for log files: `python -m factory.publish redact [--in-place] --err-file F` handles
`<card>.r<N>.gh.err` and the gh/git stderr that `factory-merge-pr.sh` prints to its merge log.

## Dashboard

The factory-metrics snapshot has a `publish` section (`collector.publish_view`): GitHub state, kind, since,
last seen, fix command, and the pending-publish cards with stage, attempts, last error and PR. The tab shows
`GitHub` and `Pending publish` stats and a "GitHub publish" section.

## Operator commands

    python -m factory.publish status                  # github status + pending markers (JSON)
    python -m factory.publish retry                   # one retrier pass now
    python -m factory.publish adopt --card factory-89 # hand a card blocked as "merge failed" during an outage
                                                      # (pre-94) to the retrier; drops tasks/<card>.failed only
                                                      # if it is a plain "merge failed" marker

Rollback: cancel the `factory-publish-retry` Hermes cron. The installed job and merge scripts (`ops/install.sh`)
return to the previous behaviour after `git revert` of factory-94 and a re-install.
