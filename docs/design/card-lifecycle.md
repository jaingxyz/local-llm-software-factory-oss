# Card Lifecycle

Card states, markers, and round lifecycle in the factory.

## Card states

Cards move through states determined by file markers in `~/.hermes/handoffs/tasks/` (card spec files) and `~/.hermes/handoffs/jobs/` (round state files).

### State machine

```
                    ┌─────────┐
                    │  QUEUED  │  Card exists, no markers, deps met
                    └────┬────┘
                         │ (orchestrator starts round 1)
                         ▼
                    ┌─────────┐
              ┌────│ BUILDING │  Round launched, engine running
              │     └────┬────┘
              │          │ (engine completes, tests run)
              │          ▼
              │     ┌──────────┐
              │     │ IN-REVIEW │  Tests ran, Claude reviewing
              │     └────┬─────┘
              │          │
  ┌───────────┤          ▼
  │     approved      changes-requested
  │          │          │ (orchestrator queues r+1)
  │          │          ▼
  │          │    ┌───────────┐
  │          │    │ BUILDING  │  Fix round
  │          │    └────┬─────┘
  │          │         │
  │          └─────┬───┘
  │                │ (repeat until r4 or APPROVE)
  ▼                ▼
┌──────────┐    ┌───────────┐
│ APPROVED │    │ STUCK     │  Max rounds reached, no fix
└──────────┘    └───────────┘
     │
     ▼ (merge)
┌──────────┐
│  MERGED  │  .merged marker, kanban column = done
└──────────┘
```

### Additional states

| State | Trigger | Kanban Column |
|-------|---------|---------------|
| **queued** | Card exists, no `.hold`/`.failed`, all deps merged | `ready` |
| **held** | `.hold` marker exists | `scheduled` |
| **building** | Round launched, engine running, no tests yet | `running` |
| **in-review** | Tests passed, review initiated | `review` |
| **approved** | Claude verdict = APPROVE, tests passed, awaiting merge | `review` |
| **changes-requested** | Claude requested changes; fix round queued | `review` |
| **blocked** | `.failed` marker (stuck after max retries), merge failed | `blocked` |
| **stuck** | Failed empty round, max rounds exceeded, or aborted by watchdog | `blocked` |
| **failed_empty_round** | Round status says "failed empty round" (`factory/kanban/cards.py:434-435`) | `blocked` |
| **merged** | `.merged` marker + git log merge commit | `done` |
| **superseded** | Card spec's first line starts with `# SUPERSEDED` (`factory/kanban/cards.py:343-344`) | `done` |

## Markers

Markers are files in `~/.hermes/handoffs/tasks/`:

- **`<card>.hold`** — Pauses the card. State becomes `held`. Kanban column = `scheduled`. The card will not be started until the hold marker is removed.
- **`<card>.failed`** — Marks the card as stuck. State becomes `blocked`. Kanban column = `blocked`. Written by the orchestrator when max retries are exceeded, merge fails, or stuck is detected.

Marker logic is in `factory/kanban/cards.py`:

- `is_failed_marker_stale()` — returns True when a `.failed` marker is superseded by a newer merge or round status file.
- `clear_stale_failed_marker()` — removes superseded `.failed` markers.
- `is_card_eligible()` — checks `.hold`, `.failed`, board status, dependency merges, and existing state files.

## Round lifecycle

Each round produces state files in `~/.hermes/handoffs/jobs/`:

| File | Description |
|------|-------------|
| `<card>.r1.status` | Round status (running, done, aborted, failed, etc.) |
| `<card>.r1.log` | Full engine output and test results |
| `<card>.r1.tests.log` | Test output (pass/fail/skip counts) |
| `<card>.r1.review.md` | Claude's review findings (BLOCKING/MAJOR/MINOR) |
| `<card>.r1.note` | Auto-recovery notes for next round (written by `factory/runner/auto_recovery.py`) |
| `<card>.merged` | Presence = card was merged (written by orchestrator) |
| `<card>.merge-pending` | Merge script exited 0 but git log doesn't show merge yet |

### Deriving card state

`factory/kanban/cards.py:derive_card_state()` derives the card's state by examining:

1. Whether the card spec starts with `# SUPERSEDED` → state = `superseded`
2. Whether a `.merged` marker exists or the card is in the merged git log → state = `merged`
3. Whether a `.hold` marker exists → state = `held`
4. Whether a `.failed` marker exists and is not stale → state = `blocked` (if no status files) or `stuck`
5. The latest `<card>.r<N>.status` file content and `<card>.r<N>.log` to extract `engine=`, `tests=`, `verdict=`
6. The verdict and test exit code to determine: `approved` (APPROVE + tests rc=0), `changes-requested` (verdict != APPROVE), `failed_empty_round`, or `stuck` (aborted/failed status)

## Fix round flow

When Claude's review returns `VERDICT: CHANGES REQUESTED`:

1. Orchestrator queues the next round (r2, r3, r4...) in the active cron jobs list
2. The next round is launched as a new worktree branch off the previous round
3. Fix rounds are capped at 4 total (r1-r4). After r4 with no APPROVE, the card is marked stuck
4. Each fix round gets an auto-recovery note (`.note` file) with:
   - Stall/failure reason from the previous round
   - Last 10 log lines (secrets filtered)
   - Claude's latest review findings (BLOCKING/MAJOR/MINOR items)
   - Instructions (small edits, split tests, etc.)

The fix round wrapper is written by `ops/hermes/factory-job.sh:169-170`.

If `auto_stall_recovery` flag is on (default), stalled or failed hermes rounds are automatically retried on strands with a recovery note. Auto-recovery is capped at 2 retries per card; exceeded retries escalate the card to stuck.

A hung engine is caught sooner than a stall. The job watchdog runs `factory/runner/hung_engine.py` on each tick during the engine phase: after `hung_engine_minutes` (default 10) with no engine output growth and no commit or worktree change, a round whose engine last printed a provider retry message, or whose local engine holds no connection to the model port, is stopped (TERM, then KILL), marked `aborted hung-engine`, and retried once on the same engine through a `fix_round` request (at most once per card per hour; it counts against the round cap and the auto cap policy applies). If the retry hangs too, the card is held and one `stalled` check-in is posted. A hung round never takes the coder fallback or timeout-split path.

## Card eligibility

A card is eligible to start (by the orchestrator) when:

1. No `.hold` marker exists
2. No `.failed` marker exists (or it is stale — superseded by newer evidence)
3. The kanban board status is not `todo` or `blocked`
4. All dependency cards are merged (git log check)
5. No existing round state files (`<card>.r<N>.status`, `<card>.started`, `<card>.state`) and no active `fj-<card>-*` cron
6. No wrapper scripts already exist for this card
7. The card spec does not start with `# SUPERSEDED`
8. All dependencies (explicit DEPENDENCY/Depends on/Chain after markers) are merged

Since factory-96 (PR #142) this selection is one read-only function, `factory/kanban/start_pick.py` (`eligible_cards`, then `order_by_queue`): eligible cards sorted by `(Order, card)`, inbox-queue cards first in queue order, a queue card whose `after` is not merged or superseded waits. "Merged" is `get_merged_cards_from_git`: a `card/<card>` merge on main, a `direct/...` PR merge that names the card (branch's last segment, a `direct: factory-<id>` title, or a `Card: factory-<id>` body line), or `jobs/<card>.merged` / `tasks/<card>.done`.

With `controller: rust` (live since the 2026-11-24 factory-65 cutover, PR #145) the Rust cell controller (`controller/src/eligibility.rs`, `slot_math.rs::select_next_card`) makes the same pick from the same inputs (factory-95 PR #139 added `.failed`, sequential `after`/`order`, `--active-crons` and `--agent-running`; factory-96 PR #142 added specs, `Depends` parsing, the merged set and leftover wrappers). Python keeps a veto: Rust's pick must be in `eligible_cards`, and only the board column (`todo` / `blocked`) is outside Rust's view. Any controller error defers the tick (fail closed). Details: `docs/cell-controller.md` ("Start pick parity").

## Card metadata

Card specs are parsed by `factory/kanban/cards.py:parse_card_metadata()` for:

- **Order** (`Order: N`) — priority for the ready queue (lower = higher priority)
- **Dependencies** (`DEPENDENCY:`, `Depends on:`, `Dependencies:`, `Chain after:`, `HELD until:`, `Runs only after:`) — other cards that must be merged first
- **Data class** (`Data class: O|P`) — affects engine allowlist
- **Engine allowlist** (`Engine: hermes|strands|agy`) — which engines can run this card
- **Engine constraints** — `hermes (local) only`, `never agy`, `<engine> allowed` clauses

## After merge: auto-delete merged branches (best-effort)

At job start (`factory-job.sh`, for the card's repo) and again after a merge succeeds (`factory-merge-pr.sh`),
the factory runs a best-effort pass that sets `delete_branch_on_merge=true` on the
target repo (only repos owned by `jaingxyz` where the factory has admin rights). It never fails the merge; every
decision is appended to `jobs/target-repo-settings.jsonl` in the jobs dir that is passed in.

## After merge: weekly branch and worktree maintenance

GitHub already deletes a PR's head branch on merge. Local branches, remote-tracking refs and card worktrees
under `factory-wt/` stay behind; `factory/maintenance/weekly.py` (factory-139-weekly-maintenance-a) cleans them.

**The cron only reports.** The Hermes cron `factory-weekly-maintenance` (`0 4 * * 0`, Sunday 04:00 PT, two
hours after `qwen-lora-weekly`; no agent; wrapper `scripts/factory-weekly-maintenance.sh`, log
`jobs/weekly-maintenance.log`) runs a dry-run: it writes a backup list and prints what it would prune, and
deletes nothing. Pruning needs a manual `python -m factory.maintenance.weekly --apply`. On its own this is
not yet the automatic safety net the parent card asked for; TODO(factory-139-weekly-maintenance-b or a
follow-up): decide whether the cron may apply.

One pass (dry-run and `--apply` alike):

1. Lock `jobs/weekly-maintenance.lock.d`; held => `skipped: lock held`, exit 0.
2. Snapshot local branches, `origin/*` remote-tracking refs and worktrees before any fetch, into
   `jobs/weekly-maintenance/backup-<ts>-<pid>-<rand>.txt` (exclusive-create, fsynced, never overwritten;
   restore hints in the header). No backup => nothing deleted, exit 1.
3. `git fetch --prune` (dry-run: `--dry-run`; `remote.origin.followRemoteHEAD=never` so no ref moves).
4. Protected cards: inbox `queue.json` / `waiting.json`, `tasks/<card>.hold`, and running cards
   (`jobs/<card>.rN.status` running, or `.started` / `.state` without `.merged` / `.done`), matched by
   branch `card/<card>` and by worktree directory name. Unreadable state => no worktree or branch (local or
   remote) is deleted, exit 0. Protection is re-read right before each delete.
5. Clean worktrees merged into `origin/main` are removed (`git worktree remove`); ignored files count as
   dirty and are reported as `dirty (ignored only)`. Then `git worktree prune`, then `git branch -d` for
   merged branches listed in the backup at the same commit (never `main`, `HEAD`, the checked-out branch or a
   branch still checked out in a worktree).
6. Remote branches: one `gh pr list --state all` call; `git push origin --delete` only when a same-repo PR
   MERGED at exactly the backed-up commit and none is open. A branch that appears during the fetch is not in
   the backup and is skipped. `gh` failure => `remote section unavailable`, local sections still run.

Never forced: no `branch -D`, no `worktree remove --force`, no force-push. This repo merges PRs with merge
commits (not squash), so `git branch -d` and the is-ancestor check see merged card branches as merged.
The same pass also applies the auto-delete-head-branches setting for every owned target (see `factory/targets_repo_settings.py`): it reports one `target-repo-settings: <slug> <decision> (<reason>)` line per slug and never aborts the pass on failure. Unlike pruning, it is applied even when the cron runs as a dry run (turning the setting on deletes nothing). Decisions are logged to `jobs/target-repo-settings.jsonl`.

Installed only by `setup_weekly_maintenance_cron` in `ops/install.sh`, which creates the cron only if absent.
Rollback: `hermes cron remove factory-weekly-maintenance` (and delete
`~/.hermes/scripts/factory-weekly-maintenance.sh`).

### Housekeeping: rotation, dependency audit, status (factory-139-weekly-maintenance-b)

`factory/maintenance/housekeeping.py` runs in the same command, under the same lock, after the prune (skip it
with `--no-housekeeping`). Dry-run unless `--apply`; the cron still only reports.

7. **Rotation (moves, never deletes).** Logs: top-level `jobs/*.log` older than 14 days, live total capped at
   2 GiB, archived to `jobs/archive/`. Backups: top-level entries of `~/factory-backups` (`--backups-dir`)
   older than 30 days, capped at 5 GiB, archived to `~/factory-backups/_weekly-archive/`. The age pass runs
   first, then the size-cap pass archives the oldest remaining eligible entries. Kept always: anything
   modified within 24 hours (both passes); the newest log of each card group (the card id is the name before
   `.r<N>.`, or `<card>` in `fj-<card>[-<engine>]-r<N>.detached.log`; ids need not contain digits; logs with
   no card id are one `other` group); the newest backup of each subject (name without its timestamp) and the
   overall newest backup; the pinned keep-list (`factory-smoke-hermes-114*`,
   `factory-smoke-hermes-114b.detached.log`, the lesson evidence from 2026-11-29) and any name cited in the
   repo lessons (`state/learn/`, including `lessons.json`), `~/.hermes/skills` or the repo `skills/` text;
   entries of queued/waiting/held/running cards (unreadable state => nothing moves); symlinks; Hermes config,
   model files, `hold-backups*` and `dep-audit.json`. A symlinked root is refused; sizes use `lstat`. Backup
   age comes from a `YYYYmmdd[-HHMMSS]` stamp in the name, else the newest mtime inside. The plan is written
   to `jobs/weekly-maintenance/rotate-<ts>-<pid>-<rand>.txt` before anything moves. The run reports how many
   bytes were kept only because they were the newest of their group. The archives are never pruned
   automatically; delete from them by hand to free disk. Restore: `mv` back.
8. **Dependency audit (read-only).** Offline: every `requirements*.txt` line must be pinned with `==`.
   Online: `pip-audit -r <file> --no-deps --disable-pip --format json` if pip-audit is already installed (no
   install, no upgrade). This sends package names and versions to the OSV/PyPI vulnerability services
   ($0, read-only). Missing tool or network failure is reported as `online=skipped: ...`, never as 0
   findings. With findings, `--apply` writes `tasks/factory-weekly-dep-audit-<YYYYmmdd>.md` (`CARDS_DIR`
   overrides the tasks dir) and drops an inbox `release` (appended at the end of the queue, no `priority`);
   the same finding set is filed once. Dry-run only reports what it would file.
9. **Status.** `jobs/weekly-maintenance-status.json` (never `jobs/dep-audit.json`) plus one
   `factory-report.sh` line, event `weekly-maintenance`, summary starting `dry-run:` or `apply:`. No
   dashboard hook reads maintenance status yet, and nothing is appended to `docs/STATUS.md`.

---

See also:
- [Architecture](architecture.md) — module overview
- [Review & Merge](review-and-merge.md) — the Claude review and PR merge flow
- [Flags & Kill Switch](flags-and-kill-switch.md) — feature flags controlling lifecycle behavior
- [Observability](observability.md) — logs, status files, reporting
