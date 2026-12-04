# Overlap during review (factory-84)

While Claude does a read-only review of card X (often 10-20 min), the local Qwen on :8000 and the
Mac are idle. With the `overlap` flag on, the orchestrator starts **one** build round of the next
eligible card Y on local Strands during that window, and pauses it when X's review lands so that
X's fix round or merge always goes first.

Code: `factory/kanban/overlap.py` (reuses the factory-62 `parallel_slots` slot, dependency-chain,
memgate and process-list helpers and the factory-63 detached wrappers). Hooks:
`factory/kanban/orchestrator.py` (tick), `ops/hermes/factory-job.sh`, `ops/hermes/factory-merge-pr.sh`,
`factory/engine/strands_session.py` (`OverlapPauseHook`), `factory/runner/stall.py`.

## Flag

`overlap` in `config/factory-flags.yaml` (default `off`):

| Mode | Behaviour |
|------|-----------|
| `off` | No overlap starts. The tick and the job hooks don't change anything (the job hooks only act on an existing `overlap.json`). |
| `shadow` | When the tick defers because a round is in flight, it computes the overlap decision and appends a `row_type: "overlap"` row to `state/controller/shadow.jsonl`. Nothing starts. |
| `on` | Same decision; if it allows, the tick starts Y's round on `strands` and writes `~/.hermes/handoffs/jobs/overlap.json`. |

Flip to `on` only with the maintainer's approval after the tests pass. Rollback: set `off`. A running overlap
round finishes normally and is still paused/resumed by its holds; no new overlap starts.

## When an overlap starts (`decide_overlap`)

All of these must hold:

1. Kill switch off (`factory/s0/killswitch.py`: flags, cost caps or `state/KILL`).
2. No overlap record already alive (never two). A record whose job is gone is cleared by the guard.
3. A card X is in its **Claude** review phase: `factory-job.sh` writes `<X>.r<N>.reviewing`
   (`reviewer=claude`) just before the reviewer starts and removes it when the verdict is in (and in `fin()`).
4. X is the only round in flight (status files, `fj-` crons and live `factory-job.sh` processes), and
   no agent process is running outside a known round. A missing process list fails closed.
5. Strands is healthy (`is_strands_broken`).
6. Candidate Y, taken from the eligible queue in tick order:
   - not X, and not depending on X (task-md `Depends on:` / queue.json `after`, followed transitively);
   - not held (`<card>.hold`), spend, `cloud_cell` or security. These are read from a marker file
     `<card>.spend|.cloud_cell|.security` or from the card's title/header lines before the first `## `
     section: `cloud_cell`, `security`, or a `Spend:`/`Budget:` line that isn't `$0`/`none`;
   - `strands` allowed by its engine allowlist (an empty allowlist allows it);
   - dependency chain clear and `factory-memgate.sh strands` passing (`parallel_slots.check_candidate`).

Overlap rounds are normal rounds of Y: same round numbers, round cap, reports, review and fix rounds,
and telemetry rows. Only the Python slot test does this (`controller: rust` never overlaps).

## Pause and resume (holds)

The overlap is paused while any **hold** exists:

| Holder | Set by | Released by |
|--------|--------|-------------|
| X | `review-done` after X's verdict (`merge-gate` for APPROVE with tests 0, else `fix-round`; an empty round => `fix-round (empty round)`). It runs after the fix round is queued, so it never delays it. | X's next round reaching review (`review-start`); X's merge gate ending (`factory-merge-pr.sh` EXIT trap); X's round ending with no fix round queued and no merge pending (`round-end`); or `FACTORY_OVERLAP_HOLD_MAX` (default 3 h) as a safety net. |
| X (merge) | `factory-merge-pr.sh` right after its Claude APPROVE gate, before the pre-merge and post-merge full suites | the script's EXIT trap, installed before the first gate check so a refused or failed merge also releases X's `merge-gate` hold at once |
| `__guard__` | `enforce` (every tick and every 300 s in the overlap round's watchdog) when the kill switch is on or `factory-memgate.sh strands` fails | `enforce` once both are clear |

**How it pauses** (`overlap.hold`), never killing anything and never touching the worktree:

1. Checkpoint the worktree: `git stash create` -> ref `refs/factory/overlap/<Y>-r<N>` (the working
   tree and index are unchanged; nothing is lost even if the round later dies).
2. Safe point: write `<wt>/.factory/overlap.pause`. Strands' `OverlapPauseHook` checks it before every
   model call and tool call. When it sees the file it saves the session messages to
   `.factory/overlap-checkpoint.json`, writes the ack `.factory/overlap.paused` and blocks until the file
   is removed. The current model call or tool step always finishes first. `factory-job.sh` also waits
   (`ovl wait-resume`) before the overlap round's test step.
3. Fallback: no ack within `FACTORY_OVERLAP_SAFE_WAIT` (60 s), or the round isn't in its engine phase
   => SIGSTOP the engine/pytest processes under the overlap job (`strands_session.py`, the scope
   launcher, pytest, hermes chat and their children). The job shell, its watchdog and the memory
   sampler are never stopped. Resume sends SIGCONT. If nothing local is running (e.g. Y is in its own
   Claude review), the pause is `soft`: the next safe point blocks.

Resuming removes the pause file and SIGCONTs whatever was stopped. When the overlap round ends,
`round-end` always SIGCONTs, writes `<Y>.r<N>.overlap.json` and clears `overlap.json`.

## Watchdog and stall check

Paused time doesn't count:

- The `factory-job.sh` watchdog loop compares `ELAPSED - PAUSED` against `JOB_LIMIT`, where `PAUSED` comes
  from `python -m factory.kanban.overlap paused-s --card Y --round N --since <job start>`.
- The stall check (`hooks stall-check ... --jobs-dir "$J" --round N`) subtracts the paused seconds since
  the last progress (`StallTracker.stalled(now, paused_s)`). Progress still resets the clock.

## Telemetry

- Round rows (`$HERMES_HOME/state/round-telemetry.jsonl`) have `overlap` (true for the overlap round),
  `overlap_s` (unpaused seconds), `overlap_paused_s` and `overlap_pauses`. Other rounds have `overlap: false`
  and nulls. Source: `<card>.r<N>.overlap.json` via `round-telemetry --overlap-file`.
- Events (`$HERMES_HOME/state/overlap-events.jsonl`): `start`, `pause` (holder, reason, mode
  safe|sigstop|soft, checkpoint ref), `resume` (holder, paused seconds), `end`, `abandon`. These
  are for the 58/82 dashboard throughput view.
- Decisions: `row_type: "overlap"` rows in `state/controller/shadow.jsonl`.

## CLI

```
python -m factory.kanban.overlap status|mode
python -m factory.kanban.overlap pause   --holder <card> --reason manual   # hold the overlap by hand
python -m factory.kanban.overlap release --holder <card>                   # drop that hold
python -m factory.kanban.overlap enforce                                   # run the guard now
```

## Install (host)

The job and merge scripts live in this repo. Install them into `~/.hermes/bin` only while the factory
is idle: back up first, compare md5, run `bash -n`. Then run `ops/hermes/apply-skill-overlap.py`
(it backs up the software-factory-ops skill before editing it).

## Tests

`tests/test_overlap.py` covers the selection rules, a pause on each review outcome (APPROVE,
CHANGES REQUESTED, failing tests, empty round, no verdict), safe-point vs SIGSTOP pauses, the worktree
checkpoint, resume (including several holds), fix round first then resume, the merge-gate hold, hold
timeout, the kill switch and memgate guard, never two overlaps, paused time in the watchdog loop
(it runs the shipped shell loop) and in the stall check, the telemetry fields and the Strands hook.

## Local builder

Overlap uses the same local engine as `choose_engine` (`engine: hermes` or `strands`, read from the installed checkout). When the flag is hermes, a card whose allowlist omits hermes can still be the overlap card if it names a local builder; an allowlist that names only strands is skipped, and a paid-only allowlist is not rewritten to hermes. Hermes does not ship `OverlapPauseHook`; a pause waits for the `.factory/overlap.pause` ack and then falls back to the existing SIGSTOP path in `factory/kanban/overlap.py`. Rollback: set `engine: strands`.
