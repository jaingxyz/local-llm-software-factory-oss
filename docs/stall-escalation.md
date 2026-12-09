# Stall escalation to Taskfree (factory-86)

When the factory makes no progress for more than 15 minutes, Hermes first gets a chance to fix it with its
normal self-fix rules. If the factory is still stalled, the stall is escalated to Taskfree (Grok Bot) through the
existing webhook poster `~/.hermes/bin/factory-report.sh`.

| Piece | Where |
|---|---|
| Detector and escalation logic | `factory/runner/stall_escalate.py` |
| Cron wrapper | `scripts/factory-stall-escalate.sh` (Hermes cron `factory-stall-escalate`, every 5 min, `--no-agent`) |
| Cron creation | `ops/install.sh` creates the cron if it is missing (`setup_stall_cron`) |
| State | `state/escalations/<card>--<reason-key>.json` (git-ignored), one file per open reason |
| Flags | `stall_escalation: off\|on` (committed `on`, approved by the maintainer for factory-86) and `stall_escalation_minutes: 15` in `config/factory-flags.yaml` |
| Notify policy | `factory/autonomy_policy.py` reason `factory_stalled`: the events `escalation` and `escalation-resolved` always ping |

The checker is cheap: it calls no LLM, and one pass takes about 2 s. It only reads factory state and runs
`pgrep`, `gh auth status`, `hermes gateway status` and `git log`. **It is read-only**: it never starts, kills,
requeues or restarts a card. It never writes card markers or flips a flag, and it never touches the kanban DB.
It writes only two things: its own state files and the reports it sends.

## What counts as stalled

Each condition has a stable reason key. A key belongs to one card, or to `factory` when no single card is
involved.

| Key | Card | Condition |
|---|---|---|
| `queue-idle` | `factory` | All of these hold: the inbox queue has a releasable card, no factory process is running, and no `fj-` round cron is queued. A card is releasable when it is eligible to start but not started, or its round status says it is active but no process runs. The factory process check uses the same `pgrep` pattern as the factory-74 idle watchdog. The stall start is the newest jobs-dir activity or the last merge on main. |
| `failed-marker` | the card | A queued card has an active `tasks/<card>.failed` (not superseded by a later round or a merge), no `.hold`, and no `fj-<card>-*` cron queued. The stall start is the marker's mtime. A card with a pending request (`requests/*.yaml`) listed in `requests/state/waiting.json`, such as a fix_round waiting for an earlier card to merge, is not stuck: it is skipped and listed in the pass result as `<card> waiting: <reason>`. |
| `no-log-growth` | the card | The newest round's status is `running…` or `failed engine=…` (mid-round), and its `<card>.rN.log` has not grown for at least 5 min. Two kinds of intentional wait are excluded. Paused-for-review time from factory-84 (`jobs/overlap.json` intervals, via `overlap.paused_seconds_for`) is subtracted. A round whose last log line is a memory-gate wait (`memgate: …`) is skipped. |
| `gh-auth` | `factory` | `gh auth status` exits non-zero, or `gh` is missing. A timeout reports nothing. |
| `engine-auth:<claude\|agy>` | `factory` | A claude or agy round that ended in the last 2 h, and was not `done`, shows an auth error in its status or log tail (`not logged in`, `please run /login`, `invalid api key`, `401`, …). |
| `gateway` | `factory` | `hermes gateway status` does not report a running or supervised gateway. |
| `cron:<name>` | `factory` | A required Hermes cron (`factory-kanban-orchestrator`, which also runs the inbox tick, `factory-requests` or `factory-status-reaper`) is missing, disabled or paused, or has not run for two intervals. This is read from `~/.hermes/cron/jobs.json`. |

## Lifecycle

Each reason goes through these steps:

1. **First detection.** The checker writes `state/escalations/<id>.json` with `first_seen` and posts nothing.
   Hermes' existing self-fix rules then get their chance to clear the stall: the orchestrator tick (with
   `auto_stall_recovery`), the status reaper and the request processor. The detector adds no mutation path of
   its own.
2. **Escalate.** The reason is escalated when both of these hold:
   - it is still present on a later pass (at least 4 min after `first_seen`);
   - it has been stalled for at least `stall_escalation_minutes`. Stalled time is measured from the condition's
     start (or `first_seen` when the start is unknown), minus paused time.

   The checker then posts ONE report: `factory-report.sh <card|factory> escalation "<summary>"`. The summary
   gives the minutes stalled, the reason in plain words, what Hermes already tried, and the suggested next
   action. "What Hermes tried" is read-only evidence: the length of the self-fix window, the
   `auto_stall_recovery` setting, and any new round status or auto-recovery note for the card since the reason
   was first seen.
3. **Dedupe.** At most one escalation per reason per 60 minutes. While the reason is unresolved, it is
   re-escalated after 60 minutes. Each reason has its own state file and its own `escalated_at`, so different
   reasons never dedupe against each other. Reason text that changes (such as a growing minute count) does not
   reset the dedupe, because the key stays the same.
4. **Resolve.** When the reason is no longer detected, the checker posts
   `factory-report.sh <card|factory> escalation-resolved "…"` and deletes the state file. The resolved post is
   only sent if an escalation was actually posted. A reason that Hermes fixed inside the self-fix window is
   dropped silently.

If a post fails (non-zero exit), the escalation is not recorded as sent and is retried on the next pass. A failed
resolution post keeps the state file, so it is retried too.

## Secrets

Payloads contain only the card id, the event and a summary built from fixed text plus file names, round numbers
and status words. Before sending, the summary is also passed through a redactor. The redactor removes
`token=`/`key=`/`password=`/`secret=`/`authorization=` values, bearer tokens, and `ghp_`/`github_pat_`/`sk-`/`xox?-`
style tokens. `factory-report.sh` adds the webhook key itself, and it never prints it.

## Operating

- Install or repair the cron: `ops/install.sh` (idempotent; `--dry-run` shows what it would do).
- One manual pass: `~/.venvs/factory/bin/python -m factory.runner.stall_escalate`. It prints one line per
  escalation or resolution it posted.
- Look at open reasons: `ls state/escalations/` in the main checkout.
- Silence a long-known reason: fix it, or put a `.hold` on the card (`failed-marker`). The checker posts
  `escalation-resolved` on its next pass.
- Rollback: set `stall_escalation: off` (the cron becomes a no-op on its next run). To remove it fully, also run
  `hermes cron remove factory-stall-escalate` and delete `~/.hermes/scripts/factory-stall-escalate.sh`.

## Limits

- The checker itself runs as a Hermes cron. If the Hermes cron ticker (inside the gateway) is completely down,
  this checker does not run either. The `gateway` and `cron:` checks catch a gateway or cron that is degraded
  while the ticker still runs. The reboot-recovery LaunchAgents (`docs/reboot-recovery.md`) restart the gateway
  after a reboot.
- The factory-74 idle watchdog (`docs/hermes-inbox.md`) uses a separate 15-minute rule and posts a check-in with status `queue idle/blocked` rather than a `factory-report.sh` `needs-action`. If both crons are
  installed, an idle queue can produce one `needs-action` from the watchdog and one `escalation` from this
  checker.
- `no-log-growth` does not subtract time spent waiting on the reviewer. A Claude review that runs longer than
  15 min without log output escalates.

## Merge-aware busy checks (2026-12-07)

Over the weekend of 5-7 Dec 2026 most "factory stalled" pings were false. They fired while the merge step ran:
the orchestrator tick runs `factory-merge-pr.sh` itself, and that script runs the full test suite twice
(10-15 min each). During that time no `factory-job.sh` exists and the tick cannot finish, so its `last_run_at`
goes stale. `factory/merge_aware.py` is shared by the stall escalation and the factory-74 idle-queue watchdog
(and by the host-only `~/.hermes/bin/factory-report-gate.py` idle check, which calls `merge_aware.merge_activity(jobs_dir, now, queue=..., tasks_dir=...)`). It treats these as busy, not stalled:

| Busy reason | Rule |
|---|---|
| `merge-running` | a `factory-merge-pr.sh` process is alive and has made progress in the last 60 min: progress is measured from the process start (`ps -o etime=`) or from the newest log of its own card written since it started |
| `merge-log-recent` | no merge process, but a merge/test log was written in the last 20 min. An attempt whose main log ends in `FAIL:` (conflicts, GitHub outage) does not count, so repeated failing retries cannot hide a real stall |
| `approved-awaiting-merge` | a queued card is approved and awaiting merge, approved less than 15 min ago |
| `queue-recently-changed` | a card entered the queue (entry `ts`) less than 15 min ago |
| `orchestrator-tick-running` | the tick has held `$TMPDIR/factory-kanban-orchestrator.lock.d` for 10-60 min (a normal short tick does not count, and a lock older than 60 min is stale); a stale `cron:factory-kanban-orchestrator` is then not a stall |

A real stall still alerts:

* `merge-hung`: a merge helper has been alive for 60 min or more and its own card's merge/test logs have not been written since it started. If the process age cannot be read, the helper counts as progressing.
* Nothing running, nothing merging, a non-held queue and no progress past the grace windows.
* An approved card still awaiting merge after 15 min (`queue-idle`).

Other rules:

* Before a queued card's `.failed` marker is escalated, the detector checks whether the card's PR is merged:
  the local `origin/main` ref first, then `gh pr list --state merged`. The `gh` lookup uses
  `--head card/<card>`, and live `gh` calls are capped at 3 per pass. If it is merged, the marker is stale
  local bookkeeping ("merged on GitHub but not fast-forwarded") and is not escalated. Results are cached for
  10 min in `jobs/.stall-gh-merged-cache.json`.
* The idle-queue watchdog does not ping when every queued card is held (`.hold`).
