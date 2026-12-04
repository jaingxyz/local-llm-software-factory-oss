# Parallel slots: a second coding slot (factory-62)

The factory runs one card round at a time. The orchestrator's Python slot test
(`factory/kanban/orchestrator.py`) defers when any agent runs or another card's `fj-` cron is
scheduled, and `factory-wait-for-idle-then.sh` waits until no factory-job.sh runs. The
`bench/results/s0-slots-20261024-155644.jsonl` bench showed 2 local agents at 64K context
peaking at 56.8 GiB of 64 GiB, so the local model supports **at most 2** parallel local agents.

Flag `parallel_slots` in `config/factory-flags.yaml`:

| value | behaviour |
|---|---|
| `off` (default) | Single slot. None of the code below runs: the tick and the wait wrapper behave exactly as before (tests compare `off` against a flags file without the key). |
| `shadow` | When the single-slot test would defer, the second-slot decision is computed and appended to `state/controller/shadow.jsonl` as a `row_type: "parallel_slots"` row. The tick still defers and the wait wrapper still uses its single-slot check. Memgate is run (read-only `vm_stat`). |
| `on` | `slots_total = 2`. If the decision allows, the tick starts that card's r1 (`result["slot"] == 2`), and the wait wrapper lets a queued round start next to one running round. |

Anything else (or a missing key) reads as `off`. Flipping to `shadow`/`on` needs the maintainer's
approval; `on` only after a shadow soak.

## Rules (`factory/kanban/parallel_slots.py`)

1. **Two rounds at most.** In-flight rounds are cards in `building`/`running`/`in-review` plus
   every live `fj-<card>-r<N>` cron and live `factory-job.sh <card>` process. With two in flight
   the second slot is busy. If an agent is running but no in-flight card can be identified, it
   fails closed. The tick also reads `ps -axo pid,ppid,command`: any agent process (`hermes chat`,
   `strands_session.py`, `agy -p`, `agy build`) with no live `factory-job.sh` ancestor, e.g. a
   manual `hermes chat` next to one known round, blocks the second slot (it would be a third
   agent). If the process list can't be read while an agent runs, it fails closed.
2. **Local-model limit.** Local engines (hermes, strands, and any engine that can't be identified)
   are limited to 2 at once. Cloud engines (agy, claude) don't count toward it.
3. **Memory gate on every second-slot start.** `~/.hermes/bin/factory-memgate.sh <engine>` must
   exit 0. For a local engine that is the local threshold (`MEMGATE_LOCAL_GB`/`_PCT`, default
   12 GB / 25 %); for agy/claude the cloud threshold (6 GB / 12 %). So a second *local* round
   only starts when the memory gate passes, and one local round at a time stays the default.
   A missing memgate refuses (fail closed).
4. **Dependency chains.** The candidate's chain (task-md `Depends on:` and queue.json `after`,
   followed transitively) must contain no in-flight card and no unmerged card, and no in-flight
   card's chain may contain the candidate. Strictly sequential chains never run in parallel.
5. **Held cards** (`<card>.hold`, e.g. 46e, 47b, 54) are never picked. The usual eligibility
   (`.failed`, superseded, board todo/blocked, never-start-twice) still applies first.
6. Only the Python slot test (`controller: launchd`/`rust-shadow`) consults the second slot.
   With `controller: rust` the Rust gate stays the sole authority (single slot).

The decision never raises; any error is a deferral with a `fail closed` reason.

### Shadow row

```json
{"row_type": "parallel_slots", "writer": "parallel_slots", "source": "orchestrator",
 "mode": "shadow", "ts": 0, "decision": "start-second", "would_start": true,
 "next_card": "factory-80", "engine": "claude", "slots_total": 2, "slots_used": 1,
 "in_flight": {"factory-70": "strands"}, "skipped": {"factory-79": "held"},
 "reason": "second slot: factory-80 on claude (memgate ok engine=claude: ...)"}
```

`source` is `orchestrator` (tick) or `wait-for-idle` (the wrapper). Rows are written in `shadow`
and `on`. `factory.kanban.divergence_report` skips them, so the Rust/Python parity report is
unchanged. The S7 shadow rows from `shadow_hook` still report `slots_total: 1`; they mirror
the single-slot dispatcher the Rust core implements.

## Wait wrapper (`ops/hermes/factory-wait-for-idle-then.sh`)

Now kept in the repo and installed to `~/.hermes/bin` by `ops/install.sh` (which backs up the
old copy). Its new `slot_idle` runs
`python -m factory.kanban.parallel_slots idle --jobs-dir "$J" -- <cmd>` from the main
checkout:

- rc 0: a slot is free for this `factory-job.sh <card> <engine> <round>` (nothing else running,
  or one other round and every rule above passes);
- rc 1: busy;
- rc 2 (flag off/shadow), a missing python/repo or any other rc: the original single-slot
  `idle()` check (no factory-job.sh process, no `running` status).

Running rounds come from `running`/`failed engine=` status files (engine from the round log
header) plus live `factory-job.sh <card> <engine>` processes (wait wrappers and the slot check's
own python process excluded). Predecessor (`PRED`) handling is unchanged.

**Same card never overlaps.** A requeued round `r(N+1)` waits while its own card is still mid-round:
any live `factory-job.sh <card>` process (r(N) still in review, commit, push or `fin()` in the same
worktree), or a `running`/`failed engine=` status for round N+1 or later. Only a `running` status
from an *earlier* round with no live process is ignored (that round died before `fin()`); the
single-slot `idle()` would have waited on it forever.

When a second round is about to start, an agent process outside any known round (see rule 1)
makes the slot busy. With nothing else running, the round starts as in single-slot mode.

**Row rate limit.** Every queued wrapper polls every 60 s. Its rows are written only when its
decision (allow + reason) changes, or once every 30 min (`WAIT_LOG_EVERY_S`) while unchanged.
The per-command state is `state/controller/shadow.jsonl.wait-state.json`; entries untouched for
a day are dropped.

## Isolation of two concurrent rounds

Each round already has its own files, keyed by card and round: worktree
`~/code/factory-wt/<card>` on `card/<card>`, `$J/<card>.rN.{status,log,phase,prompt,tests.log,
review.md,wired.json,agy-settings.json,agy.out,...}` and its own wired-memory sampler
(`--pid` of that job, `--out $S.wired.json`). `tests/test_parallel_slots.py` asserts that every
`$J/...` path in factory-job.sh is card-keyed. Shared append-only logs (decisions,
round telemetry) take one short line per write.

The coder fallback (`coder_fallback.py`) and auto-recovery keep their own one-agent check, so
with two rounds running they defer to the next tick. That is conservative and unchanged.

## Rollback

Set `parallel_slots: off` in `config/factory-flags.yaml`. No restart is needed: the next tick and
the next wait-wrapper poll use the single slot. A round already started in the second slot
finishes normally. To drop the repo wait wrapper, restore the `~/factory-backups/<ts>/bin/`
copy that `ops/install.sh` made.

## Soak notes

- The safe agy allowlist format is not yet checked against agy 1.5.9's real `--settings` schema
  (see `docs/engine-fallback.md`, "Unverified rule format"). Check the first live agy round's
  `$J/<card>.rN.agy.out` for `permission auto-denied` before counting agy rounds in the soak.

## Tests

`tests/test_parallel_slots.py`: flag off is identical to a flags file without the key (result,
runner calls, no memgate call, no row); shadow logs and defers; on starts an independent card,
refuses on memgate, dependency (task-md and queue `after`, transitive and reverse), holds, two in
flight, unknown agent, an agent outside a known round; same-card rounds never overlap (live
process or current-round status) while a stale earlier status is ignored; wait-wrapper rows are
rate limited; local/cloud rules; the idle CLI modes; the wait wrapper with a fake python.
Memgate is always a stub (conftest points the default at a missing file).
