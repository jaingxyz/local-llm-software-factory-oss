# Auto-Stall Recovery (Card 21)

## Overview

Auto-recovery automatically retries stalled or failed hermes-lane rounds
on the strands engine **only when** `engine: strands`. When the live local
builder is `engine: hermes` (the default), `auto_recovery.decide()` is a no-op
and failed hermes rounds follow `escalate_after_one_round` to Claude rather
than bouncing to Strands. The feature is also gated by the flag
`auto_stall_recovery` (default: **false**).

## Feature Flag

```yaml
# config/factory-flags.yaml
auto_stall_recovery: false  # off|on  (default: off)
```

When the flag is `off` (default), all auto-recovery logic is a no-op
and exits 0 immediately. the maintainer flips the flag after merge.

## Trigger Conditions

A recovery plan is generated **only** when:

1. The round ran on engine `hermes`.
2. The status is one of:
   - `aborted stalled` (or `stalled`)
   - `aborted watchdog-timeout` (or `watchdog-timeout`)
   - `aborted rc=N`
   - Contains `failed empty round` (zero exit, no new commits).
3. Status `aborted preflight-refused` is **never** retried.

All other engines (strands, agy, antigravity, grok, local) are
silently ignored.

## Recovery Plan

When triggered, the system creates a plan for the **next round (N+1)**
on engine `strands` (never agy — class-P cards are always strands).

The plan includes:

- **Note**: A `.note` file at `<jobs_dir>/<card>.r<N+1>.note` containing:
  - Claude's latest review findings (BLOCKING/MAJOR/MINOR items) from the
    most recent `<card>.rK.review.md`, if any.
  - The stall/failure reason (status + last log lines, with secrets
    filtered).
  - Instructions: write small files, make edits in small pieces,
    split big test files.
- **Launch**: A wrapper script `<scripts_dir>/fj-<card>-strands-r<N+1>.sh`
  is created and scheduled via `hermes cron create 1m --name fj-<card>-r<N+1> --no-agent --script <wrapper> --repeat 1 --deliver local`.

The wrapper script (detached since factory-63, see docs/runner-wrappers.md) calls:
```bash
#!/bin/bash
exec "$HOME/.hermes/bin/factory-detach.sh" fj-<card>-strands-r<N+1> /bin/bash "$HOME/.hermes/bin/factory-run-round.sh" <card> strands <N+1>
```
`factory-run-round.sh` sources `factory-stall.env` and execs `~/.hermes/scripts/factory-job.sh <card> strands <N+1>`.
This chains through the normal PR + Claude review path of `factory-job.sh`
unchanged.

## Retry Cap & Escalation

- At most **2 automatic retries** per card (counted via prior auto-recovery
  notes under `<jobs_dir>` and `auto_retry` rows in the decision log). Manual notes are ignored.
- On the 3rd failure (2 retries already made), the card is not retried
  — it is escalated as **stuck**:
  - Webhook report via `~/.hermes/bin/factory-report.sh <card> needs-action "stuck: <reason>"`.
  - `<tasks_dir>/<card>.failed` marker created; the orchestrator tick moves the kanban card to `blocked`
    (factory-61 retired the `factory-kanban-sync.sh` call; with `kanban_claim_lane: on` the block carries
    the reason and a human hold is never clobbered — `docs/kanban-control-plane.md`).
- If already escalated, repeated checks do not duplicate reports or log entries.

## Single-Local-Agent Guard & Deferrals

Before launching, the system checks whether any local agent is running:
- `strands_session.py`
- `hermes chat`
- `factory-job.sh` build processes

The guard inspects the process tree using `ps` and `pgrep`:
- Excludes the calling process (`--calling-pid` and current process) and its descendants
  (such as the watchdog subshell and child `hermes chat` process).
- Excludes any processes belonging to this card (e.g. `factory-job.sh <card>`).
- Does NOT exclude ancestors or descendants of ancestors, ensuring other cards sharing a
  common ancestor (e.g. a long-running Hermes daemon) are properly detected.
- If another card's agent is running, the guard triggers. If inspection fails,
  the guard **fails closed** (returns True).

When another local agent is running:
- Recovery is **deferred**: an `auto_deferral` row is logged to the decision log.
- A recovery wrapper `<scripts_dir>/fj-<card>-recover-r<N+1>.sh` is written and
  scheduled via `hermes cron create 2m ...`. The wrapper cds to `REPO_ROOT`, exports
  `PYTHONPATH`, and quotes all arguments with `shlex.quote`.
- The deferred cron re-runs the `auto-recover` command itself so that the retry
  cap, review findings, `.note` creation, and one-agent guard are fully
  evaluated when the deferral fires.
- The command exits 0 with `defer: local agent running`.

## Duplicate Launch Prevention

When both the stall-check watchdog and the abnormal exit (`fin`) trap trigger,
`auto-recover` may be invoked twice for the same stalled round. The system
checks `is_already_launched`:
- If `<jobs_dir>/<card>.r<N+1>.status` or `<card>.r<N+1>.note` exists,
- Or `<scripts_dir>/fj-<card>-strands-r<N+1>.sh` or `fj-<card>-recover-r<N+1>.sh` exists,
- Or an `auto_retry` entry for round N+1 already exists in `decisions.jsonl`,
the second invocation exits 0 immediately with `already launched: <card> r<N+1>`
without duplicating wrappers, crons, or notes.

## Decision-Log Integration

Every auto-retry, deferral, and escalation is logged to the L0 decision log
(when `learning_log` is enabled) with:
- `row_type`: `auto_retry`, `auto_escalation`, or `auto_deferral`
- `card`, `round`, `reason`, `engine`
- Timestamp

Each retry is logged once upon launch.

## Integrating with factory-job.sh

The orchestrator (`~/.hermes/scripts/factory-job.sh`) calls the hook
in the stall and abnormal exit (`fin`) paths:

```bash
# In factory-job.sh (stall-check watchdog or fin exit path):
(cd "$WT" && $PY -m factory.runner.hooks auto-recover \
    --card "$card" \
    --round "$round" \
    --engine "$engine" \
    --status "$(cat "$S.status" 2>/dev/null)" \
    --jobs-dir "$J" \
    --calling-pid "$ME")
```

The hook is registered as an `auto-recover` subcommand in
`factory/runner/hooks.py`.

## Files

| File | Purpose |
|------|---------|
| `factory/runner/auto_recovery.py` | Core logic: decide, write_note, launch, check_retry_cap |
| `factory/runner/hooks.py` | `auto-recover` subcommand CLI entrypoint |
| `scripts/factory-auto-recover.sh` | Thin shell wrapper delegating to factory venv |
| `config/factory-flags.yaml` | Feature flag `auto_stall_recovery: false` |
| `docs/auto-stall-recovery.md` | Architecture and hook integration docs |

## Claude coder fallback

Failed `claude` coder rounds are handled by `factory/runner/coder_fallback.py`
(not gated by `auto_stall_recovery`); see `docs/engine-fallback.md`. The default
chain in `auto_recovery.CODER_FALLBACK_CHAIN` ends at Claude (when `engine: hermes`:
hermes -> claude; when `engine: strands`: hermes -> strands -> claude). The
claude -> agy hop is added only when `escalation_engine` is `agy`. See
`docs/oom-guard.md`.
