# Hermes Kanban as the factory control plane (factory-61)

Research: `~/.hermes/handoffs/jobs/hermes-orchestrator-research-20261116-0759.md` (agy report and
the verification appendix). Code: `factory/kanban/claim_lane.py`, `factory/kanban/orchestrator.py`,
`ops/hermes/factory-job.sh`, `factory/kanban/lane_migrate.py`. Flag: `kanban_claim_lane` (ships `off`).

## Control plane and execution plane

- **Control plane: Hermes Kanban**, board `software-factory`. The board decides which card runs
  next (Ready column order) and holds the lifecycle: `ready → running → review / blocked → done`.
- **Execution plane: `factory-job.sh`**, unchanged in what it runs: preflight, kill switch, memgate,
  engine, stall watchdog, pytest, guest suite, PR, Claude review, postflight, breaker, round caps.

The factory uses Hermes's **control-plane pull lane**. Cards are assigned to `factory-worker`, which is
**not** a Hermes profile. The gateway dispatcher records `skipped_nonspawnable` for it and never starts
`kanban_worker_client` / `hermes chat`. The factory claims the card itself. Never create
`~/.hermes/profiles/factory-worker/`: that would make the assignee spawnable as a chat worker.

| Step | Who | Hermes verb |
|---|---|---|
| Pick the next card | orchestrator tick (cron `5f534c38c0b8`, 5 min) | `list` (Ready column, by priority) |
| Pre-claim gates | tick: inbox waiters, deps, `.hold`/`.failed`, slot/agent check, Rust slot+budget, card sizing | — |
| `ready → running` | tick | `claim <task_id> --ttl 3600` (atomic CAS; only path into `running`) |
| Run the round | tick starts `~/.hermes/scripts/factory-job.sh <card> <engine> <round>` with `FACTORY_KANBAN_TASK_ID` | — |
| Liveness | tick, then the job | `worker_pid` = the job PID (Hermes `adopt_worker_pid`), `heartbeat --note "rN engine=E …"` every 5 min from the stall watchdog |
| Round finished | job `fin()` | `request-review <tid> --summary "rN engine=E PR=… <status>" --force` |
| Stall / failure / abort | job `fin()` | `block <tid> "factory rN engine=E: <status>"` |
| Stuck / `.failed` / merge failed on a card in Review | tick | `reopen-review` then `block <tid> "factory: <reason>"` (Hermes only blocks `running`/`ready`) |
| PR merged | tick (after `factory-merge-pr.sh` and a visible merge) | `complete <tid> --result "merged into main: <PR> (round rN, engine=E)" --force` |

A fix round (`fj-` one-shot queued by the previous round) claims for itself: `review → ready`
(`reopen-review`) or a factory block is released (`unblock`), then `claim`. If a card is already
`running` and the job was not handed that claim (`FACTORY_KANBAN_TASK_ID`), it is refused as a
double start (`KANBAN begin rc=12`), so an `fj-` wrapper and the tick cannot both run a card. The
claim CAS is that backstop; draining the `fj-` crons at cutover is still required. If the live claim
belongs to an *earlier* round (its `fin()` write-back is late or failed), the new round is not silently
dropped: `KANBAN begin rc=13`, status `aborted kanban-double-start`, and a needs-action report, so the
tick / auto-recovery see it and requeue it. Memgate runs before the claim, so a memory-deferred round
never claims; if the tick had already claimed for it, the defer writes back a block with the reason.

The tick starts a claimed round through `~/.hermes/bin/factory-run-round.sh` (factory-63: sources
`factory-stall.env`, then execs `factory-job.sh`, so the PID registered as `worker_pid` is the job's),
in its own session.

**Hermes block-loop breaker.** Hermes counts an untyped block after an unblock as a recurrence of the
same block, and the second one routes the task to **Triage** (`BLOCK_RECURRENCE_LIMIT = 2`; only
`complete` resets it). So r1 fails → blocked, r2 fails → triage. When a factory block lands in Triage
(or Todo), the lane records it in `jobs/kanban-lane.json` (`parked`) as the factory's own park, not a
human hold. The next round (or a tick release) moves it back with Hermes's own non-LLM
`specify_triage_task` (`triage → todo → ready`), then claims. A card a human put in Triage stays put.

Gates stay where they were. Hermes `failure_limit` is for spawn, crash, and timeout failures. It does not
replace factory round caps (a `CHANGES REQUESTED` verdict is not a crash). The board never fails a round:
if Hermes is down, every lane call is a logged no-op.

## Holding and reordering a card on `/kanban`

- **Reorder:** raise a card's priority (drag within Ready / the priority field). The tick picks Ready
  cards by priority, highest first. Equal priorities keep the factory order (inbox `queue.json`, then
  `Order:`), so a board where nobody set a priority behaves as before. Inbox waiters (`after:`) still
  apply. For example, 61 waits for 50 and 46b waits for 61 whatever their priority.
- **Hold:** move the card to **Blocked** or **Scheduled**, or park it in **Todo**. The factory never
  moves a card a human put there. It records its own blocks in `jobs/kanban-lane.json` and releases only
  those. A held card is not claimed. A fix round that comes due while its card is held is deferred
  (`held board-hold engine=E round=N` status). It starts when you move the card back to **Ready**.
- **Release:** drag the card back to **Ready**.
- A card a human moves while its round runs keeps the human's column. The round's write-back is
  skipped (`not clobbering` in the job log).

## Every board steers one line (factory-230)

Code: `factory/kanban/board_order.py`, called by the tick when `kanban_claim_lane` is on.

- **All boards, one line, one slot.** Every board except `default` and `lineage-*` is read each
  tick. A card's *home* task is the one on its target repo's board (the board whose slug is the
  target name; the default target's board is `software-factory`), else its factory-board copy.
  Order: home-board priority, highest first; ties keep `queue.json` order; `after:`/sequential waits
  still apply. `parallel_slots` is unchanged.
- **Board → inbox (one tick).** A human move of the home task to Blocked/Scheduled/Todo/Triage
  writes `tasks/<card>.hold` ("held on the board …"). A drag back to Ready moves the marker to
  `tasks/hold-backup/` and puts the card in `queue.json`. The home priority is copied into the card's
  `queue.json` entry (`priority`). A factory block for a failure is not a human hold and writes nothing.
- **Inbox → board (one tick).** An inbox `hold:` blocks a Ready home task
  ("factory: held by inbox decision"); an inbox `release:` moves a held home task back to Ready
  (unblock, promote from Todo, or the non-LLM triage release). An inbox `priority:` moves the card up
  in `queue.json`; on the board it shows through the position line (board priority still sorts first).
- **Conflict.** `jobs/board-sync.json` remembers each card's last board hold and marker. If both
  changed in the same tick and disagree, the board move wins and `inbox/state/inbox.log` gets a
  `board/inbox conflict` line. The first time a card is seen, only its state is recorded.
- **Real order.** Each card face gets a `Line:` line under `Status:`: `#2 of 6 in the run line`, plus
  why it waits (`waiting on <title>`, `held`, `plan check`, `needs-locks`, `held (failed, needs a look)`).
  The running card shows `running now — <engine> round N`; a card in review shows `in review`,
  `review asked for changes — next round queued` or `approved, waiting to merge`. Eligible cards that
  are not in `queue.json` follow the queued ones in the line. Only changed bodies are edited. The same
  rows are saved to `inbox/state/run-order.json` and printed by `factory-inbox.sh status` and
  `factory-status` (`python -m factory.kanban.board_order status`).
- **Hand-made cards.** A board task with a title and description and no factory card id, on a board
  that has a target repo, becomes `tasks/factory-<title-slug>.md` (repo = the board's target, base main,
  round cap 3, `Engine: hermes (fallback: claude)`, the standard safety lines). Its board body gets
  `Card: <id>`. It waits held (Todo/Triage) until dragged to Ready; created directly in Ready, it is
  released at once. It gets the intake plan check like any card. A task with no description stays in
  Triage and is reported once. Tasks already on a board when this first runs are never imported.
- **Board down.** If listing any board fails, the tick writes nothing to the boards, picks from
  `queue.json` order and starts the round through the legacy path (no claim). It logs
  `kanban board unreachable` at most once an hour.
- **Turning it on** is the existing cutover: `lane_migrate apply` (it now also backs up every target
  board's `kanban.db` as `kanban-<slug>.db`); `lane_migrate rollback` restores them. Hold markers the
  sync wrote stay in place after a rollback (release them with the inbox).

## What stays off

- **No Nudge, no Auto orchestration, no chat profiles.** Nudge is `dispatch_once` and would try to spawn a
  chat worker. Auto is the triage auto-decomposer, which uses an auxiliary LLM and creates tasks without
  factory metadata. A Hermes profile per engine would run `hermes chat`, not `claude -p` / `agy -p` /
  Strands, and would bypass preflight, pytest, PRs, review and the $0 policy.
- **`kanban.auto_decompose: false`** stays in `~/.hermes/config.yaml`.
- **No `kanban.dispatch_profiles`** in `~/.hermes/config.yaml`. That allowlist applies to the whole Hermes
  home and fails closed, so it would stop every other board. The pull lane needs no allowlist. The
  migration refuses to run while the key is present.
- **No global `kanban.default_assignee`**. That setting also applies to the whole home. The factory sets
  `factory-worker` on every factory card itself and moves legacy `factory-mirror` cards over.
- `ops/hermes/factory-kanban-sync.sh` is the **maintained copy (factory-75)** and the source of truth.
  `factory-report.sh` installs it to `~/.hermes/bin/` when `kanban_claim_lane` is off.
  The retired copy at `ops/hermes/retired/factory-kanban-sync.sh` is the factory-61 variant — not
  installed, not called from auto-recovery. The maintained script also checks `kanban_claim_lane`
  at the shell level (safety net). Its `building → ready` mapping would clobber In Progress.

Attention flags after cutover should come from real factory events only: a stall or failure block with
its reason, a human hold, a dead worker PID (`stale_running`). Stale `factory-mirror` claims are
reclaimed at cutover, and legacy assignees are moved to `factory-worker`.
Queued cards waiting on an unmet `after` predecessor (or a sequential predecessor still ahead of
them in `queue.json`) are mapped to `scheduled` by the sync script, not `ready`, so the age-based
`stranded_in_ready` warning no longer fires for normal queue waits. A queue head that is actually
runnable stays `ready`, and a Ready card not in the queue stays Ready. A card that is held, failed,
or out of auto rounds is not runnable. If the queue is non-empty and nothing is building and
nothing is runnable, the sync script surfaces a Ready signal so the board still flags it. The
plan-backlog holder (`PLAN BACKLOG` title / `idempotency_key: plan-lineup-20261201:backlog-parent`)
is kept unfinished: when it is blocked or Ready it is moved to `scheduled`, never `complete`d, so
its Todo children are not promoted.

## Cutover (guarded migration)

Run only when no factory job is in flight. Never start, pause or rewrite in-flight waiters. The
existing 50 → 61 → 46b order stays as it is.

1. Merge this card, then run `ops/install.sh` so `~/.hermes/scripts/factory-job.sh` has the lane hooks.
   The new `factory-report.sh` still starts the mirror while the flag is off, so the board keeps
   updating between install and cutover; it stops the moment Phase 3 turns the flag on.
2. **Drain** `fj-` one-shots and wait-for-idle wrappers: let them finish. `hermes cron list` must
   show no active `fj-`/`fpw-`/`fpm-`/`fm-`/`fw-`/`wait-` job, and no `jobs/*.rN.status` may say `running`.
3. `~/.venvs/factory/bin/python -m factory.kanban.lane_migrate check` lists anything still in flight
   and checks config and profiles. This command is read-only.
4. `~/.venvs/factory/bin/python -m factory.kanban.lane_migrate apply`. Re-running it is safe.
   - Phase 0 makes timestamped backups in `~/factory-backups/kanban-lane-<ts>/*.bak-before-factory-61`:
     `kanban.db` (sqlite backup API), `board.json`, `config.yaml`, `queue.json`, `waiting.json`, the
     live `factory-report.sh` and `factory-kanban-sync.sh`, and `factory-flags.yaml`, plus a `manifest.json`.
   - Phase 1 moves the live sync script to `~/.hermes/bin/retired/` (and comments out a legacy,
     unconditional mirror line if an old `factory-report.sh` is still installed).
   - Phase 2 sets the board description ("Software Factory control board, driven by a factory-worker
     pull lane; not a Hermes chat dispatcher"), moves `factory-mirror` cards to `factory-worker`, and
     reclaims stale mirror claims.
   - Phase 3 sets `kanban_claim_lane: on` in the factory checkout's `config/factory-flags.yaml`. The
     migration refuses to start unless that checkout has no uncommitted tracked changes, and prints
     the exact `git -C … commit … config/factory-flags.yaml` step. Run it right away so later pulls
     and merges in the checkout stay clean.
   - `config.yaml` is never written.
5. Cron `5f534c38c0b8` (`factory-kanban-orchestrator`) **stays**. Through the flag it is now the thin
   pre-claim tick. Retire or pause it only after this tick is proven in production.
6. Verify: `hermes kanban --board software-factory list`, `hermes kanban runs <tid>` (one run per round, with
   heartbeats), and `hermes kanban diagnostics`.

## Rollback

`~/.venvs/factory/bin/python -m factory.kanban.lane_migrate rollback [--backup-dir DIR] [--restore-config]`
does the research-report rollback:

1. `hermes cron pause 5f534c38c0b8`.
2. Restore the timestamped `kanban.db` and `board.json` backups. `config.yaml` is restored only with
   `--restore-config`, because the migration never changes it and a restore would undo unrelated edits.
3. Re-enable the mirror: the live hook is restored from the Phase 0 backup and the sync script moved
   back to `~/.hermes/bin`. The installed factory-61 hook's flag-gated call runs it again once the flag
   is off (step 4). The tool checks this and logs either `factory-kanban-sync.sh mirror back on` or
   `mirror NOT back on: …` with the fix (for a hook with no call at all, step 6 brings it back).
4. Set `kanban_claim_lane: off` (it prints the commit step for the flag). With the flag off, the
   lane code is inert.
5. `hermes kanban reclaim <tid> --reason "rollback"` for every factory card still `running`.
6. Revert `factory-job.sh` and `orchestrator.py` via git (`git revert` the factory-61 merge, then
   `ops/install.sh`). The tool prints this step but does not run it.

Resume the tick with `hermes cron resume 5f534c38c0b8` once the legacy path is back.
