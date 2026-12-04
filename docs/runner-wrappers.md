# Runner wrappers: detached rounds (factory-63)

## Why

Hermes kills a `--no-agent` cron script after 3600 s, along with every process it started. Until factory-63 the
`fj-<card>-<engine>-rN.sh` wrappers ran `exec factory-job.sh …` inside the cron process. When the timeout hit, it
killed the round and factory-job.sh's own watchdog and EXIT/TERM trap with it, so nothing recorded the end. On
16 Nov 2026 this left `jobs/factory-61-kanban-source-of-truth.r1.status` = `running` (46b r4 never started).
The host got a hotfix that day (detach launcher, merge gate, status reaper). This card moves it into the repo
runner so that every generated wrapper detaches.

## The wrapper

Every round wrapper is written in one format, by all five writers: `factory-job.sh` (fix rounds), `new-round.sh`,
and `factory/runner/wrappers.py`, which `coder_fallback`, `auto_recovery` and the kanban orchestrator use.
`tests/test_runner_wrappers.py` checks that all of them produce identical text.

```bash
#!/bin/bash
# factory-63 detached round (docs/runner-wrappers.md): factory-detach.sh starts the round in its own session; this cron script exits in ~1s.
export FACTORY_REVIEWER=claude
exec "$HOME/.hermes/bin/factory-detach.sh" fj-<card>-<engine>-rN /bin/bash "$HOME/.hermes/bin/factory-run-round.sh" <card> <engine> N [mode]
```

* **`factory-detach.sh <name> <cmd…>`**: setsid + double fork. The round is reparented to launchd, keeps the
  gateway's GUI/keychain session (gh/claude creds), has stdin `/dev/null`, and logs to
  `~/.hermes/handoffs/jobs/<name>.detached.log` with its pid in `<name>.pid`. It refuses a second live copy of the
  same name and returns in about 1 s.
* **`factory-run-round.sh <card> <engine> <round> [mode]`**: sources `~/.hermes/config/factory-stall.env`
  (`FACTORY_STALL_MINUTES`, `JOB_LIMIT`, …) and then `exec`s `~/.hermes/scripts/factory-job.sh`. `ps` therefore
  shows `…/factory-job.sh <card> …`, which the status reaper, `parallel_slots` and the idle checks match on. The
  launcher's own command line never contains `factory-job.sh `, so `factory-wait-for-idle-then.sh` does not
  mistake it for a running job.
* `FACTORY_REVIEWER` stays an `export` line because `factory-boot-recover.sh` reads it back from the wrapper.
* No waiting happens inside a cron script. Waits (memgate, `factory-wait-for-idle-then.sh`) run in the detached
  process. `JOB_LIMIT`'s watchdog in factory-job.sh still bounds each round.

Because the cron job now finishes in about 1 s, an `fj-<card>-rN` cron no longer appears "active" while its round
runs. Duplicate and busy checks rely on the `running` status file and the live `factory-job.sh` process instead,
as they already did.

## Gates re-added to factory-job.sh

* **Runtime round-cap entry gate**: `factory-runtime-cap.py <tasks/card.md> <round>`, run before any
  job/log/worktree side effect (`new-round.sh` runs the same gate before writing a wrapper). The policy is the
  task header, meaning everything before the first `## ` heading or code fence:
  * exactly one `Round cap: N.` allows rounds up to N;
  * no `Round cap` at all falls back to the repo default of 4, the same cap the fix-round queueing,
    `coder_fallback` and `escalation_route` use;
  * an ambiguous cap (several mentions), a malformed value, a missing or oversized task file, or a missing gate
    script refuses the round with rc 2 (fail closed).
* **Memgate defer**: `~/.hermes/bin/factory-memgate.sh <engine>` runs before the round is marked `running`.
  * Thresholds: local engines (hermes/strands) need 12 GB free or 25 %; cloud engines (claude/agy) need 6 GB
    or 12 %.
  * While memory is low it re-checks every `MEMGATE_SLEEP` (60 s) up to `MEMGATE_TRIES` (15) times. If memory is
    still low, the status becomes `deferred: low memory`, one needs-action report is sent, and the engine is not
    started.
  * `touch ~/.hermes/memgate.disabled` turns it off. If the gate script is not installed, rounds proceed.

## Safety net: factory-status-reaper

`factory-status-reaper.sh` (in `~/.hermes/scripts`) runs from the Hermes cron `factory-status-reaper` every 5 min
and is silent when there is nothing to do. A status of `running` or `failed engine=…` that is 120 s–72 h old,
with no live `factory-job.sh <card>` process, is treated as orphaned. The reaper:

* backs it up to `.bak-before-reap-<ts>`;
* marks it `aborted orphaned (…)`;
* sends one needs-action report.

It reaps nothing if the process list cannot be read.

## Merge gate (factory-71: Claude APPROVE is a hard gate, no exceptions)

**Only a Claude APPROVE allows a merge.** This covers every PR, including ops/flag PRs (#91 merged with a failing
test) and Claude-authored rounds; those still get a *separate* Claude review session. The mergeable review routes
are exactly `hermes-cron-claude-native` and `hermes-cron-claude-tokenfile-fallback`. Missing, unknown and agy routes
hold.

* **agy reviews are advisory only.** In `factory-job.sh`, an agy APPROVE (as `FACTORY_REVIEWER=agy`, or after a Claude
  quota/no-verdict fallback) starts a Claude review for the round if Claude has not run yet. If no Claude verdict
  comes back, the status is `verdict=none agy_advisory=APPROVE hold=claude-review-retry`. One needs-action report
  asks for the Claude review to be re-run, and no fix round is queued.
* `factory-review-merge-gate.sh <card> <round>` holds (rc 10) unless the status is `done … review_route=<Claude route>
  verdict=APPROVE` with `tests=0` (or only the two known live Strands flakes failing). Otherwise it runs
  `factory-merge-pr.sh` and then writes `jobs/<card>.merged` and `tasks/<card>.done`, retiring `tasks/<card>.failed`.
* `factory-merge-pr.sh <card|pr-url>` enforces the same rule itself, so **every caller is gated**. That includes the
  kanban orchestrator (`merge_card_pr`), the gate above, and hand-written or unstall runners (the
  `unstall-chain*-20261116.sh` scripts called it directly for PR #91). It checks locally, before any GitHub call,
  and fails closed unless the **latest** round is `done` with green tests and has either:
  * a status with a Claude `review_route` and `verdict=APPROVE`, or
  * `jobs/<card>.r<latest>.review.md.claude` whose last `VERDICT:` line is APPROVE (or a `jobs/<card>.claude-review.md`
    newer than that status).

  An older round's APPROVE never counts.
* **Tests run before the merge.** `factory-merge-pr.sh` fetches `origin/<base>` and `pull/<n>/head`, then checks that
  the fetched head equals the PR `headRefOid`. In a temporary worktree it merges that head onto `origin/<base>`
  (`--no-ff --no-edit`, committed in the disposable worktree so tests that compare the worktree to HEAD see a consistent tree) and runs the full pytest suite there with `FACTORY_SKIP_LIVE=1` (factory-122), so the live-model tests in `tests/test_strands_session_live.py` are skipped, as documented in `docs/SETUP.md`. The pre-merge run, the post-merge run and the flake retry all set it. Note: this skip only applies once the merge helper actually running is the post-factory-122 script — a later merge of #167 (using the then-installed helper, which had not yet picked up factory-122) still showed the tolerated `1 failed` retry of the live test; that is expected, not a regression. Fetch, checkout, merge-conflict, or a red test that is not one of the two known live Strands flakes (`tests/test_strands_session_live.py::test_strands_session_live_edit_one_line`, `tests/test_strands_session_live.py::test_strands_session_live_create_hello` — the same allowlist as `factory-review-merge-gate.sh`) refuses the merge. That allowlist remains as a backstop: those two flakes are retried once in the same worktree (pytest rc 1 only; the retry marker is flushed before the child runs); if they are still the only failures they are tolerated, as the merge gate does. `gh pr merge --merge --match-head-commit <tested sha>` then merges exactly the commit that
  was tested. pytest also runs again on the base after the fast-forward (same flake retry and allowlist). Never squash, force-push or delete branches.

Generated wrappers do not chain the gate, because the kanban orchestrator owns merges. A hand-written runner can call
it after factory-job.sh, as in the host template `~/.hermes/scripts/fj-TEMPLATE-detached.sh.example`. Runners must
never call `gh pr merge` directly.

**Rollback:** restore the backed-up host scripts (`~/.hermes/backups/`, the 17 Nov 2026 emergency harden of
`factory-review-merge-gate.sh` / `factory-merge-pr.sh`), then revert this PR. Do not run `ops/install.sh` just to roll
back.


GitHub outages (factory-94, `docs/github-outage.md`): when a GitHub step fails as github-unavailable (auth 401, network, 5xx, rate limit), `factory-merge-pr.sh` writes `<card>.pending-publish` and exits 75 instead of refusing. The orchestrator then does not block the card, and the publish retrier re-runs the merge script once GitHub answers.

## Install (`ops/install.sh`)

* Installs `factory-detach.sh`, `factory-run-round.sh`, `factory-review-merge-gate.sh`, `factory-memgate.sh` and
  `factory-runtime-cap.py` into `~/.hermes/bin`, and `factory-status-reaper.sh` into `~/.hermes/scripts`. It
  creates the `factory-status-reaper` cron only if no cron of that name exists, so re-running is safe.
* **A newer host file is never overwritten.** A host file counts as newer if it changed after the last install
  (sha256 differs from `~/.hermes/factory-install.manifest`). With no manifest entry, it counts as newer if it was
  modified after the repo copy's last commit (or after its mtime when the repo copy is uncommitted). Such a file
  is left in place, with a `HELD:` line and a host→repo diff. `--force-host-overwrite` replaces it; the usual
  backup in `~/factory-backups/<ts>-install/` is taken first.
* Opt-in steps (default skip):
  * `--with-chotu-launchagent`: the rapidmlx-chotu (:8001 lora-candidate) LaunchAgent (`launchagents.sh --with-chotu`);
  * `--with-hermes-context-cap`: the factory-43d step that edits `~/.hermes/config.yaml` after a backup;
  * `--with-git-hooks`: the factory-78 pre-commit hook (`ops/git-hooks/pre-commit`) into the repo's shared
    `.git/hooks` (every worktree), backing up a different existing hook first.

## Rollback

* Re-install the previous repo revision with `ops/install.sh --force-host-overwrite`, or restore files from
  `~/factory-backups/<ts>-install/`.
* Cancel the `factory-status-reaper` cron if it is not wanted. Restore a reaped status from its
  `.bak-before-reap-<ts>` sibling.
* Wrappers that were already written keep working for as long as `factory-detach.sh` and
  `factory-run-round.sh` stay installed.
