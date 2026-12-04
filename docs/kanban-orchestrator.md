# Kanban-Driven Factory Orchestrator

## Overview

The `factory.kanban` package provides a board-driven factory orchestrator where Hermes coordinates factory card workflows via the `software-factory` board on Hermes Kanban.

Historically, cards were synced as a read-only mirror via `~/.hermes/bin/factory-kanban-sync.sh` and chained through Grok Bot webhooks. Under the new orchestrator, Hermes autonomously advances cards through the kanban lifecycle based on real ground-truth execution states.

> **factory-61:** with `kanban_claim_lane: on` the board is the control plane: the tick claims the next
> card from the Ready column (`hermes kanban claim --ttl 3600`), starts `factory-job.sh` directly, and the
> job heartbeats / requests review / blocks. See `docs/kanban-control-plane.md` (cutover and rollback).

## Architecture

```
                 tasks/<card>.md (metadata & dependencies)
                              │
                              ▼
┌───────────────────────────────────────────────────────────────┐
│                 factory.kanban.orchestrator                   │
│                                                               │
│  1. Check flag: kanban_orchestrator (default: off)            │
│  2. Ground-truth state derivation (status, logs, git merges)  │
│  3. Sync & advance Hermes kanban board tasks                  │
│  4. Handle approvals (factory-merge-pr.sh)                    │
│  5. Handle stalls (auto_recovery delegation & retry caps)     │
│  6. Single-local-agent check                                  │
│  7. Pick next eligible Ready card (dependencies satisfied)    │
│  8. Launch round via Hermes cron (fj-<card>-<engine>-r<N>.sh) │
│  9. Append decision record to L0 DecisionStore                │
└───────────────────────────────────────────────────────────────┘
                              │
                              ▼
         Hermes Kanban Board (`software-factory`)
```

## Board Columns & State Mapping

The orchestrator absorbs and replaces the mapping from `~/.hermes/bin/factory-kanban-sync.sh`:

| Card Real State | Board Column | Notes |
| :--- | :--- | :--- |
| `queued` / `ready` | `ready` | Eligible cards waiting for agent slot |
| `held` (`.hold` file) | `scheduled` | Parked / dependency wait |
| `building` / `running` | `running` | Round actively running |
| `in-review` / `approved` / `changes-requested` | `review` | Engine complete; Claude reviewing / awaiting merge |
| `merged` / `superseded` | `done` | Merged into main or superseded |
| `stuck` / `failed` / `failed_empty_round` | `blocked` | Needs manual intervention or retry cap exceeded |

### Switch-over & Migration

When the `kanban_orchestrator` flag is turned `on`:
1. The orchestrator takes over board updates and task moves.
2. The maintained sync script `ops/hermes/factory-kanban-sync.sh` (factory-75) is the source of truth.
   `factory-report.sh` installs it to `~/.hermes/bin/` when `kanban_claim_lane` is off. The retired
   copy at `ops/hermes/retired/factory-kanban-sync.sh` (factory-61) is not installed by
   `ops/install.sh`. The `factory-report.sh` call is hard-disabled while `kanban_claim_lane: on`,
   and `python -m factory.kanban.lane_migrate apply` moves the live script to `~/.hermes/bin/retired/`.
3. The board transitions from a passive mirror into an active control plane.
4. Schedule the orchestrator via Hermes cron (every 5 minutes, `--no-agent`):
   Use the `fj-` pattern: a one-line wrapper in `~/.hermes/scripts/factory-kanban-orchestrator.sh` that execs the repository script by absolute path:
   ```bash
   cat << 'EOF' > ~/.hermes/scripts/factory-kanban-orchestrator.sh
   #!/bin/bash
   exec "$HOME/code/local-llm-software-factory/scripts/factory-kanban-orchestrator.sh" "$@"
   EOF
   chmod +x ~/.hermes/scripts/factory-kanban-orchestrator.sh

   hermes cron create 5m --name factory-kanban-orchestrator --no-agent --script factory-kanban-orchestrator.sh
   ```

## Metadata & Dependency Gating

Card metadata is parsed from the header comments of `tasks/<card>.md`:
- `Order: <N>`: Priority ordering (fallback to numeric card-id order).
- `Depends:` / `DEPENDENCY:`: Prerequisites that must be merged into `main` before this card can run.
- `Data class:`: `O` (open / code) or `P` (personal data).
- `allowlist:` / `Engine:`: Permitted engine list (`strands`, `hermes`, `agy`).

A card is **not eligible** if:
- A `.hold` file exists (`tasks/<card>.hold`).
- Its board status is `todo` or `blocked`.
- It is superseded or already merged.
- Any prerequisite card is not yet merged into `main`.

Each tick also runs the dependency auditor (factory-76, `factory/queue/dep_audit.py`, flag `dep_auditor`,
absent = `off` = read-only), just before eligibility. It flags phantom, held, failed, stalled, orphan, superseded
and merged-but-unrecognized `Depends` tokens, dependency cycles and stale holds. It also proposes a topological
inbox queue order with in-flight cards first, all in `jobs/dep-audit.json`. With the flag `on`, a token dropped as
unneeded counts in the same tick. See docs/hermes-inbox.md, "Dependency auditor".

## Engine Choice Rules

Engine selection is governed by data classification and system status (`factory/kanban/engine_choice.py`):
1. **Class-P Guarantee**: Personal data repos and paths (defined in `config/repos.yaml`) **never** use `agy` or any cloud engine.
2. **Strands Default**: When `factory-22` is merged and strands is healthy, `strands` is the default engine.
3. **Hermes Fallback**: Fallback to local `hermes` when strands is unavailable or factory-22 is not merged.
4. **Antigravity (agy)**: Permitted only for Class-O tasks when specified or preferred.

## Single Local Agent Guard

To prevent resource contention on local Qwen / MLX servers:
- The orchestrator checks if any `factory-job.sh`, `strands_session.py`, `hermes chat`, or `agy build` process is active.
- If any local agent is running, starting new cards is deferred.
- The check is process-tree aware and **fails closed** (blocks starting) if process inspection encounters an error.

## Round Execution & Merge Flow

1. **Launch**: Rounds are started only via `fj-<card>-<engine>-r<N>.sh` scheduled with `hermes cron create 1m --no-agent`; since factory-63 the wrapper hands `factory-job.sh <card> <engine> <N>` to `factory-detach.sh` and exits in ~1s (docs/runner-wrappers.md).
2. **Review & Merge**: On `VERDICT: APPROVE` with tests `rc=0`, the orchestrator invokes `~/.hermes/bin/factory-merge-pr.sh <card>`. The board task moves to `Done` only once the merge appears in `git log --merges main`. If the script exits 0 but the merge is not visible yet, the orchestrator writes `jobs/<card>.merge-pending`, does not call the script again, and moves the card to `Done` on the tick where `git log` shows the merge. If the merge script fails, the card goes to `Blocked`; `factory-merge-pr.sh` sends the `needs-action` report itself, so the orchestrator does not send a second one.
3. **Failure & Auto-Recovery**: On failure or empty round, if `auto_stall_recovery` is enabled, recovery is delegated to `factory.runner.auto_recovery`. When retry caps are exceeded or recovery is disabled, the card is moved to `Blocked`, marked with `tasks/<card>.failed`, and a `needs-action` webhook is dispatched.
4. **Unblocking & Marker Lifecycle**: Starting a round via `start_round` or `auto_recovery.launch` clears `tasks/<card>.failed`. The newest evidence always wins over the marker: on each tick the marker is treated as stale and deleted (logged as a `clear-failed` decision) when the card's merge is visible in `git log --merges main` (or `jobs/<card>.merged` exists), or when any `jobs/<card>.rN.status` file is newer than the marker. So a card restarted by hand with `factory-job.sh`, or a late fix round, moves out of `Blocked` to `Running`/`Review`; a later approved round is merged; a PR merged by hand goes to `Done`. A marker newer than the latest status (e.g. a merge failure after approval) keeps the card in `Blocked`. Deleting `tasks/<card>.failed` by hand is not required when restarting outside the orchestrator, but is harmless.
5. **No duplicate reports**: when a `changes-requested` round times out with no next round queued, the card is moved to `Blocked` without a report, because `factory-job.sh` already sent `needs-action` when it queued no round. If that round's verdict was actually `APPROVE` but its tests failed (rc != 0), the `.failed` text says so instead of "changes requested": `stuck: approved rN but tests failed (rc=X); rN+1 not queued (Round cap C reached); branch not pushed; K failed test(s): <up to 5 ids>` (factory-126). `factory-job.sh` pushes the card branch only when tests pass, so the PR still shows an older head. The board description uses the same wording, and says "fix round rN+1 queued" only when that round really is queued.

## Reporting Policy

To avoid webhook noise, Grok Bot receives reports via `factory-report.sh` only for:
- `merged`: Card PR successfully merged.
- `needs-action`: Card blocked / stuck / retry cap exceeded.
- `batch-finished`: All eligible cards are complete.

`batch-finished` is only sent when no inbox-queued card is left waiting. If the inbox queue
(`inbox/state/queue.json`) still has a live card that cannot start, the tick sends one
`needs-action` (`queue blocked (no eligible card): queue head <card>: <reason>; ...`) instead and
does not write `jobs/kanban-batch-finished.flag` (factory-72, see docs/hermes-inbox.md).

## Decision Logging

Every transition (start, move, merge, escalation) appends a structured record to `state/learn/decisions.jsonl` in the same JSONL format `factory.learn.decisions.DecisionStore` reads (written directly, without private `DecisionStore` methods, and only when `learning_log` is on).

## Second slot (factory-62)

The tick starts one round at a time. With `parallel_slots: shadow|on` (default `off`), a tick that
would defer because a round is in flight asks `factory.kanban.parallel_slots` whether an independent
card may take a second slot (dependency chains, holds, local-model limit, memgate). `shadow` only
logs that decision to `state/controller/shadow.jsonl`; `on` starts the card. See
`docs/parallel-slots.md`.

## Overlap during review (factory-84)

With `overlap: shadow|on` (default `off`) and no second slot taken, a tick that would defer while
the one in-flight card is in its Claude review phase (`<card>.r<N>.reviewing`) asks
`factory.kanban.overlap` for one overlap round: the next eligible card that doesn't depend on the
reviewed card, isn't held/spend/cloud_cell/security, and passes the strands memgate. It runs on local
strands only. `on` starts it and records `jobs/overlap.json`. Every tick also runs the overlap guard,
which pauses it when the kill switch is on or memgate fails. The overlap round is paused when the
review lands, so the reviewed card's fix round or merge goes first. See `docs/overlap-during-review.md`.
