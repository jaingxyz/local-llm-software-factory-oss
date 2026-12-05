# Engine escalation: local rounds -> Claude (agy opt-in) (factory-50)

Automates what was done by hand: when a card's local (Strands/Hermes) rounds stall
or keep getting CHANGES REQUESTED, the next round is built by **Claude** by default.
Hermes stays the default builder and Claude stays the reviewer. Claude coding runs
on the approved Claude Pro inference path (credits off, $0). Flag
`escalation_engine: agy` is an opt-in that sends those rounds to agy (headless safe
mode), with Claude as the final fallback coder if agy is unavailable.

Policy: `factory/s0/escalation.py`. Wiring: `factory/runner/escalation_route.py`.

## When a card escalates

After **N failed local rounds** the next round's coder is `claude` (flag `escalation_engine`, default `claude`). Set the flag to `agy` to opt in to agy-first routing.

| `escalate_after_one_round` | N |
|---|---|
| `off` (default) | 2 |
| `on` | 1 |

A **failed local round** is a `hermes`/`strands` build round (engine from the
`=== … engine=E round=N` log header, else the status line) that:

- finished (`done …`) without `verdict=APPROVE` **and** `tests=0`, or
- failed outright: stalled, watchdog timeout, empty round, or aborted/failed after
  `ENGINE START`.

A Hermes build round that lost its gateway mid-turn (disconnect / watchdog exit 75) is first
resumed by the scope launcher (factory-90, `RESUME` lines, see `docs/s2-coding-engine.md`); it only
counts as an empty round when nothing changed after those resumes.

These rounds do **not** count: rounds that never ran the engine
(`aborted preflight-refused`, `aborted preflight-headroom`, infra aborts before
`ENGINE START`), `running`, rounds coded by `claude`/`agy`, and (factory-91) rounds that ended
in a model OOM (`aborted oom-resumable`).

### OOM never escalates (factory-91)

Running out of local model memory is a host condition, not a coder failure. With
`memory_degrade: on` (default) an OOM never moves a card to a cloud or paid engine by itself:
the builder checkpoints and continues in a fresh smaller session, a round that still ends in OOM
is `aborted oom-resumable` and continues as r+1 on the **same** local engine (now or after a
memory pause), `oom_health` does not open `qwen_local`, and the 43c OOM fallback to the next coder
in `CODER_FALLBACK_CHAIN` is skipped. Escalation for real failures (CHANGES REQUESTED, stalls,
empty rounds without OOM) is unchanged. See `docs/oom-guard.md` (factory-91).

## Guards (any one keeps the card on its local engine)

1. The current engine is local (`hermes`/`strands`). Cloud rounds are never re-routed here.
2. **Round cap**: the next round must be within the task file's `Round cap: N` (default 4).
   At the cap, factory-job.sh reports `needs-action … card round cap reached, no more
   automatic rounds`, which the autonomy notifier classifies as `round_cap_reached`
   (the maintainer is pinged, as today). Escalation never raises the cap.
3. Failed local rounds >= N.
4. **Kill switch** on => escalation refused (stay local).
5. **Coder pick** (first usable of `agy`, then `claude`): a coder is skipped when it is not in
   the card `Engine allowlist` (if present), when the **class-P guard**
   (`auto_recovery.agy_allowed`) refuses it (class P stays local unless the task file
   carries the maintainer's `Cloud coding override`), when agy fails its headless probe
   (`factory/runner/agy_probe.py`: binary, headless flags, `agy models` signed in), or, for
   Claude only, when its **S1b circuit breaker** is `open`/`half_open` in `engine_health.json`
   (unreadable breaker state also counts as open). If neither is usable the card stays local.
   Each skipped coder and its reason is logged on the `engine_escalation` row and in the report.

Escalation never enables `cloud_cell`, never adds spend (Claude Pro path, credits off),
and never changes any flag.

## Where it is wired

| Path | Trigger | What happens |
|---|---|---|
| `ops/hermes/factory-job.sh` fix-round queueing | build round ends without APPROVE + tests rc=0, round < 4 | `next_engine()` runs `python -m factory.runner.escalation_route`; the `fj-<card>-<engine>-r<N+1>.sh` wrapper uses the printed engine. When it differs, the wrapper exports `FACTORY_REVIEWER=claude` and the report reads `fix round rN escalated strands -> claude …; reviewer stays claude`. Exit 3 => round cap reached (needs-action, no round). Any other error => same engine (today's behaviour). |
| `factory/runner/coder_fallback.py` (`fin()` / empty-round path of factory-job.sh) | local round failed (stall, timeout, empty, abort), not OOM | If the task header is `Engine: hermes (fallback: agy).` (or `Engine: <primary> (fallback: <next>).` and the failed round was on that primary), r+1 is queued on the declared fallback within the card cap (`escalated: false`; reason cites the Engine line) so no stuck `<card>.failed` marker is left. Else if escalation is due, r+1 is queued on Claude (or on agy when `escalation_engine: agy` and agy is usable) with the usual de-dupe, one-agent and report-once guards; the `engine_fallback` row carries `escalated: true` and the report reads `via escalation coder <engine>`. Below N and with no declared fallback: unchanged (`skip`). |
| `factory/kanban/orchestrator.py` tick | card in failed/stuck state on a local engine | A declared Engine-line fallback, or `escalation_route.wants_escalation()`, routes the card through `coder_fallback` (same as above). Below N with no declared fallback: the auto-recovery / block paths are unchanged. |

The CLI logs an `engine_escalation` row to the decision log whenever the threshold is
met (`outcome` = `escalate` or `stay`, with the guard that kept it local).

```bash
python -m factory.runner.escalation_route --card C --round N --engine strands \
    [--status S] [--jobs-dir J] [--tasks-dir T] [--worktree WT] [--flags-path F] [--health-dir H]
# stdout: engine for round N+1; exit 0 = queue it, 3 = round cap reached
```

## Escalation off / below threshold

Below N (including every first failed round with the flag off) the runner behaves
exactly as before factory-50: the fix round is queued on the same engine with the same
wrapper and report text, and a non-OOM local failure is not handled by the coder
fallback. Tests: `tests/test_engine_escalation.py` (regression tests are marked in their
docstrings).

**One deliberate behaviour change (all engines, escalation on or off):** factory-job.sh
used to stop queueing fix rounds only at the hard-coded `round < 4`. It now also honours
the card's `Round cap:` line (through `escalation_route`, exit 3), so a card with
`Round cap: 2` or `3` stops at that round and reports `needs-action … card round cap
reached` (=> `round_cap_reached` ping). Cards with no `Round cap:` line default to 4,
the same as before. Tests: `test_card_round_cap_below_4_stops_every_engine` and
`test_card_without_round_cap_keeps_old_limit_of_4`.

## Grok / Antigravity

Grok is not an escalation target. Claude is the default escalation and fallback coder (this document and
`docs/engine-fallback.md`). agy is opt-in via `escalation_engine: agy`; a failed agy round then hands the next round to Claude once per card.
The default OOM/low-headroom chain ends at Claude; the claude → agy hop is added only when the flag is `agy`.

## Factory autonomy policy note

Escalation is a routine routing step within the standing $0 policy: it adds no spend,
no cloud, and no security or isolation change, so it does not ping the maintainer by itself.
The `queued … escalated …` report is informational. the maintainer is pinged only through the
existing policy categories: the round cap reached (`round_cap_reached`), test regressions,
new spend, or security/isolation changes. The live policy file
`~/.hermes/config/factory-autonomy-policy.yaml` lives outside this repo. Mirror this
paragraph there when deploying (no change to its ping rules is needed).

**Deploy step (open):** cards may not edit files outside the worktree, so the live policy
file has not been updated yet. After merge, someone must copy the paragraph above into
`~/.hermes/config/factory-autonomy-policy.yaml` as a comment. No rule changes are needed.
This step is also listed in docs/STATUS.md under factory-50 until it is done.

## Rollback

`escalation_engine: claude` is the default in `config/factory-flags.yaml`. Set it
to `agy` only if the maintainer wants the factory to drive agy again. N comes from `escalate_after_one_round` (default off => 2).
To stop escalation entirely, revert the `next_engine` call in factory-job.sh (queue on
`$engine`) and the `escalation_route` branch in `coder_fallback.decide`. Touching
`state/KILL` (kill switch) also refuses every escalation immediately.
