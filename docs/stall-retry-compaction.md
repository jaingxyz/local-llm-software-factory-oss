# Stall 50, transient inference retry, Strands compaction (factory-60)

The repo now does what the host overlays applied on 2026-11-16 do, so reinstalling `ops/hermes` cannot drop it.

## Stall watchdog

- `factory/s0/stall.py`: `STALL_MINUTES = 15` stays the repo default. `FACTORY_STALL_MINUTES` (a positive number)
  overrides it. The value is read **when the check runs**, not when the module is imported, and invalid or
  non-positive values are ignored with a warning.
- `factory/runner/stall.py` (`stall-check`): if `FACTORY_STALL_MINUTES` is set, it replaces the `stall_minutes`
  stored in `state/stall/<card>.json`, so an older timeout from a prior state file is never pinned. If it is
  not set, the persisted value is kept.
- `ops/hermes/factory-job.sh`: the watchdog message reads `STALLED (${FACTORY_STALL_MINUTES:-15}m …)`.
  `LIMIT=${JOB_LIMIT:-3480}` is the repo default (58 min). A 50-min stall plus one 300 s check
  interval (3300 s) still fits under the old Hermes 3600 s *cron* script cap. factory-63 detached
  the job from that cron (`docs/runner-wrappers.md`), so the host `JOB_LIMIT=6480` (t-ref) is not
  killed at 3600 s; the job watchdog is what ends the round as `aborted watchdog-timeout`. Either that timeout or a stall abort (`aborted stalled`) takes the `hermes_timeout_split` path (Claude reviews and splits onto Hermes sub-cards; see `docs/engine-fallback.md`), not the Engine-line Claude coding fallback.
- Host policy keys: `~/.hermes/config/factory-stall.env` (t-ref, 1 Dec 2026) has `FACTORY_STALL_MINUTES=100` and `JOB_LIMIT=6480` (100 min stall + 5 min check + 8 min slack, same slack as the earlier 50 / 3480 host policy). `JOB_LIMIT` is captured once at job start (next rounds only). `FACTORY_STALL_MINUTES` is read from the process environment by stall-check children, who inherit the parent job's value, so a running job also keeps the minutes it started with. Rollback: restore the sibling `.bak-before-stall100-*` (or the earlier `.bak-before-stall50-*`).
  `factory-run-round.sh` sources it with `set -a`, so the keys are exported to the job and its stall-check
  children.

## Local Hermes run budget (trial)

The builder's `--run-budget` default remains 2700 s (45 minutes) in
`factory/runner/hermes_builder.py` (`RUN_BUDGET_S`). `run_budget_s()` reads
`FACTORY_RUN_BUDGET` (seconds) from the job environment when it is a positive
integer of at least 300; otherwise the default is kept. The same key is accepted
in `~/.hermes/config/factory-stall.env` (exported by `factory-run-round.sh`) and
in the legacy unscoped `hermes chat` fallback in `factory-job.sh`. This applies
only to local Hermes coding rounds. Claude, Strands, and other engines are
unchanged. The job watchdog (`JOB_LIMIT`) and the stall detector
(`FACTORY_STALL_MINUTES`) are separate. Rollback: unset `FACTORY_RUN_BUDGET`
(repo default 2700 s returns).


## Transient inference retry (Strands engine)

`factory/engine/strands_retry.py` provides `TransientRetryHook`. `_create_agent` attaches it through `_agent_hooks`.
It hooks `AfterModelCallEvent` and sets `event.retry = True`, so only **that model call** is repeated. The
session is not repeated, and tool calls and commits are never duplicated.

1. A transient error (EventLoopException "transient engine error", Metal command-buffer abort, connection
   reset/refused, 502/503/429, …) gets up to 3 retries, with 2 s, 4 s and 8 s backoff.
2. If the call still fails, the hook health-checks `http://127.0.0.1:8000/v1/models`. If the server is down, it
   runs `launchctl kickstart -k gui/<uid>/com.example.rapidmlx` **at most once per session**, waits up to 90 s
   for the server to come back, and then makes one more attempt.
3. If that attempt also fails, the error propagates (the round fails, as before). Non-transient errors are
   never retried.

Keys (the same names as the host overlay): `FACTORY_ENGINE_RETRY_MAX` (default 3), `FACTORY_MLX_ALLOW_RESTART`,
`FACTORY_MLX_HEALTH_URL` (loopback only) and `FACTORY_MLX_LAUNCHAGENT`.
If the host overlay `~/.hermes/python-overlays/factory_host_hooks.py` has already patched
`OpenAIModel.stream`, the repo hook is not attached, so retries and restarts are not stacked. You can retire
that overlay once this card is installed.

Rollback (host): `~/.hermes/scripts/rollback-stall50-20261116-063204.sh` (backups `*.bak-before-stall50-20261116-063204`).

## Conversation compaction (Strands engine)

`_create_agent` sets `context_window_limit=65536` on the `OpenAIModel` and passes
`conversation_manager=_build_conversation_manager()`:

- `SummarizingConversationManager` with `summarization_agent=None`, so summaries use the agent's own local
  `:8000` model ($0). Other settings:
  - proactive compression at `0.65` (~42,598 tokens)
  - `pin_first=1` (the task spec)
  - `preserve_recent_messages=10`
  - `summary_ratio=0.3`
  - `SUMMARIZE_PROMPT`, which keeps the task, the changes made, the latest test failures and open blockers
- Fallback, if that manager is unavailable: `SlidingWindowConversationManager(should_truncate_results=True)`
  with the same threshold and pin, and a window of 40 messages.
- `TokenCapHook` (factory-43d) still trims old tool output at `STRANDS_TOKEN_CAP`.

The host overlay is `~/.hermes/python-overlays/factory_compaction_hooks.py`. It defers when a
`conversation_manager` is passed, which the repo now does. Rollback (host):
`~/.hermes/scripts/rollback-compaction-20261116-064541.sh`.
In the repo, revert this card's commit.

Tests: `tests/test_factory60_stall_retry_compaction.py`. These use a fake Strands model and mocked
health/restart/sleep; no GPU or server is involved.

## Hung engine (fast detection and one retry)

The long stall threshold above (`FACTORY_STALL_MINUTES`, host 100) is right for an engine that is still
working, but far too long for one that has gone silent, for example a provider-retry message followed by
nothing while the model server is healthy. `factory/runner/hung_engine.py` covers that case. The job
watchdog in `ops/hermes/factory-job.sh` runs `hung_engine check` on each tick during the engine phase,
after the stall check.

- **Progress** is only growth of the round's engine output streams (`<jobs>/<card>.rN.*.out`, e.g. the
  Hermes tee files and `agy.out`) or a new commit / worktree fingerprint change. The round log is never
  read, so host-hook, sampler and guard lines do not reset the timer. Per-round state:
  `<jobs>/<card>.rN.hung.json`.
- **Hung** = no progress for `hung_engine_minutes` (config/factory-flags.yaml, default 10; 0 = off) and
  either the engine's last output line is a provider retry / unavailable message, or a local engine
  (hermes, strands) holds no ESTABLISHED connection to port 8000 (read-only `lsof`; if `lsof` cannot be
  read, this ground is not used). A cloud engine with no retry line keeps the long threshold only.
- **On hung** the watchdog writes `aborted hung-engine engine=E: <reason>`, stops every descendant of the
  job except its own chain (TERM, KILL after `HUNG_STOP_GRACE` s, default 15), then runs
  `hung_engine recover`: the first hang of a card in an hour drops a `fix_round` request for r+1 on the
  same engine (`handoffs/requests`; the request processor applies the round cap and the auto cap policy);
  a hang of that retry round, or another hang within the hour, holds the card through the inbox hold path
  and posts one `stalled` check-in through `~/.hermes/bin/grokbot-checkin.sh <status> <summary>` (when
  that script is absent, the same webhook via `factory.kanban.idle_watchdog`). Record:
  `<jobs>/<card>.hung-retries.json`. The coder fallback and timeout split skip this status.
- The job shell honours that mark: when the stopped engine returns, `mark_engine_exit` sees
  `aborted hung-engine`, leaves the status as is and waits for the watchdog's TERM, so neither the
  `failed engine=` mark, the empty-round path nor a coder fallback round runs after a hung stop.
- Known limits: Strands writes no `<card>.rN.*.out` stream (its stdout goes to the round log, which is
  never read here), so for a Strands round only commits, worktree changes and the endpoint connection
  sample count. The connection check sees any client of port 8000 (Hermes reaches it through the
  `:18000` proxy), so it reads as "the model server is in use"; that avoids false kills while another
  round uses the server, at the cost of precision.
- The model server (`:8000`, `:18000`) is never restarted from here.

Rollback: set `hung_engine_minutes: 0`. Tests: `tests/test_hung_engine.py` (fake engine streams, fake
`curl`, no network or model).
