# OOM guard (factory-43)

The local models (Rapid-MLX on `:8000`) can run out of GPU memory partway through a round.
factory-25 r3 on strands died with `ran out of memory` /
`kIOGPUCommandBufferCallbackErrorOutOfMemory`. The guard is split into sub-cards
(factory-43a…43g). Each one adds its own section below.

| card | adds |
|---|---|
| factory-43a | `failed` round status on engine exit != 0; strands -> claude in the fallback chain (the claude -> agy hop is now opt-in; see `docs/engine-fallback.md`) |
| factory-43b | OOM crash classifier, breaker OOM matcher, engine health |
| factory-43c | automatic fallback round after an OOM |
| factory-43d | Strands conversation token cap; Hermes context-cap install |
| factory-43e | local preflight memory/context headroom |
| factory-43f | decider shadow with headroom input |
| factory-43g | pre-start card sizing review gate |
| factory-43h1 | per-round telemetry row ([self-tuning.md](self-tuning.md)) |
| factory-43h2 | `prompt_tokens_peak` / `wired_peak_gib` sources ([self-tuning.md](self-tuning.md#peaks-factory-43h2)) |
| factory-43h4 | `self_tuning` flag, shadow decider logging, digest recommendations ([self-tuning.md](self-tuning.md#self-tuning-shadow--digest-factory-43h4)) |
| factory-91 | memory admission + single-flight in the token proxy, OOM as a resumable failure, factory pause/resume ([below](#memory-admission-and-graceful-degrade-factory-91)) |
| factory-99 | weekly LoRA training beside the live :8000. It adds a GPU pre-flight that fails closed and an OOM retry down a config ladder. While training runs, `memory_degrade tick`/`gate` return 6 for the LoRA training pause, which is checked before the `memory_degrade` flag; deferred rounds are re-queued on release. :8000 is never stopped ([qwen-lora-tuning.md](qwen-lora-tuning.md#fitting-beside-8000-factory-99)) |

## Round status on engine failure (factory-43a)

`ops/hermes/factory-job.sh` calls `mark_engine_exit "$erc"` right after it logs
`ENGINE EXIT <rc>`:

- **exit != 0**: `<card>.rN.status` becomes `failed engine=<engine> rc=<rc>` straight away.
  Before this change it stayed `running` through the 10–15 min of tests and review.
- **exit 0**: the status file is not touched.

The status is not terminal. The round still goes through the EMPTY ROUND guard (which
overwrites it with `failed empty round …`), auto-commit, tests, review and fix-round
queueing, the same as before. The final status line keeps its `done` prefix, so the kanban,
orchestrator and merge logic are unchanged. It also records the engine's exit code:

```
done engine=strands engine_rc=1 tests=0 review_route=… verdict=…
```

On exit 0 the final line is byte-identical to the old one (no `engine_rc` field).

If the job dies while the status is `failed engine=…` (crash or signal during
tests/review), `fin()` treats it like `running`. It logs `ABNORMAL EXIT`, rewrites the
status to `aborted rc=N (...)`, reports `failed`, and for claude rounds runs the
claude -> agy coder fallback only when `escalation_engine` is `agy`. `failed engine=` is the only non-terminal `failed…` status:
`done …`, `aborted …` and every other `failed …` (e.g. `failed empty round …`) stay
terminal for `fin()`.

### Every status reader treats `failed engine=` like `running`

A round showing `failed engine=… rc=N` is still alive (tests/review), so each reader that
used to key on `running` also accepts the mid-round mark:

| reader | behaviour on `failed engine=` |
|---|---|
| `factory/kanban/cards.py` `derive_card_state` | `in-review` (same as `running` after `ENGINE EXIT`); the orchestrator sends no `needs-action`, writes no `.failed`, queues no recovery |
| `ops/hermes/retired/factory-kanban-sync.sh` (retired, factory-61) | `in review` |
| `ops/hermes/factory-boot-recover.sh` | marked `interrupted boot-recover` and relaunched, like `running` |
| `factory/runner/coder_fallback.py` `classify_failure` | not a failure (the round has not finished) |
| round locks: `factory/tuning/job.py`, `factory/memory/dreaming/job.py`, `ops/memory/enable-{memory,dreaming}.sh` | lock held |

A `done … engine_rc=N …` line is read by its verdict, as before.

## Fallback chain (factory-43a)

`factory/runner/auto_recovery.py`:

```python
CODER_FALLBACK_CHAIN = {"hermes": "strands", "strands": "claude"}  # engine: strands
HERMES_FALLBACK_CHAIN = {"hermes": "claude", "strands": "claude"}  # engine: hermes (live default; no bounce to Strands)
```

i.e. when `engine: strands`, hermes -> strands -> claude; when `engine: hermes` (live default), hermes -> claude. The claude -> agy hop is added only when `escalation_engine` is `agy` (`active_fallback_chain`); otherwise Claude is the end of the chain, so it cannot loop.
`next_fallback_coder("strands")` returns `claude`.

The strands -> claude entry only names the next coder. factory-43c queues that round
automatically after an OOM crash (see below). Other existing drivers are unaffected: `coder_fallback.py` still acts on the claude -> agy hop only when that hop is in the active chain, and `auto_recovery.decide` still only recovers hermes rounds onto strands. See
`docs/engine-fallback.md` for the (opt-in) claude -> agy guards.

### Rollback

Revert the commit. There is no flag for these two items. Removing `"strands": "claude"`
restores the old chain. Removing the `mark_engine_exit "$erc"` call restores the old
`running` status.

## OOM classification, engine health and breaker (factory-43b)

### Classifier

`factory/breaker/matchers.py` has `OOM_PATTERNS` / `matches_oom_error()`. Only crash-shaped
lines classify as `oom`:

| signature | source |
|---|---|
| `ran out of memory` after an exception repr (`APIError('…`, `EventLoopException('…`), `500 Internal Server Error` or `Error code: 5xx` | MLX / strands / Rapid-MLX HTTP error |
| `kIOGPUCommandBufferCallbackErrorOutOfMemory` on a `libc++abi` or `[METAL]` line | Metal command buffer failure |
| `EventLoopException('…` with `out of memory` / `OutOfMemory` / `OOM` on the same line | strands event loop |

A bare phrase in prose ("round 1 ran out of memory itself") does not match. Neither does a
line with a backtick or a markdown quote, list item or heading (`>`, `- `, `#`), since those
quote an error rather than report one.

`classify_error()` now returns `oom`, `quota` or `None`. When both match, `oom` wins.
`coder_fallback.classify_failure` appends ` (oom)` to the failure reason (` (quota)` as before
otherwise).

### When it runs

`ops/hermes/factory-job.sh` calls `oom_check` (build rounds only, at most once per job):

- right after `mark_engine_exit` when the engine exits != 0;
- in `fin()` when the round ends `aborted*` / `failed*`, before `coder_fallback`. This catches
  the factory-25 r3 case, where the watchdog killed a stalled strands round after the OOM.

`oom_check` runs `python -m factory.runner.oom_health --card C --engine E --log C.rN.log`.
It reads only the log after the last `ENGINE START` line, so text from a previous round or
the preamble is ignored. A `DEGRADE fresh-session` line (factory-91) also starts a new section:
only the latest session's output counts, so a round whose first session OOMed but whose fresh
session finished is not classified as OOM. **The marker is required.** The repo `factory-job.sh` prints it. A
deployed job script that is hand-patched with only the `oom_check` lines and has no
`ENGINE START` makes the classifier fall back to the whole log tail, including memgate,
preflight and preamble output. Deploy the full script.

A crash ends the engine, so the OOM line must be in the **last 30 lines** of the engine
section. An OOM line that the coder echoed earlier (for example `file_read` of a fixture),
followed by more work and some other failure, does not count. Only the matching lines are
passed to the breaker. The command prints
`oom_health class=<oom|none> engine=<key> breaker=<recorded|noop|off|error|skip>` and always
exits 0. Only OOM is recorded from the round log; quota keeps its existing paths.

**Local coders only.** `hermes` and `strands` share the Rapid-MLX server, so they are
recorded under the breaker key `qwen_local` (the same key the router and preflight use).
Remote engines (`claude`, `agy`, …) cannot run out of local memory. Their output can only
quote an OOM (a claude summary of a strands round, for example), so `oom_health` skips them
(`breaker=skip`, class `none`). As a second guard, `CircuitBreaker.record_failure` treats an
`oom` classification on an engine outside `LOCAL_ENGINES` as a plain infra failure.

**Stall path (best effort).** In the factory-25 r3 case the watchdog's `pkill -TERM -P` kills
the engine subshell, and the orphaned python writes its `Session error: …` line after
`Terminated: 15`. `fin()` therefore calls `oom_check --settle ${OOM_SETTLE_SECS:-8}`. If no
OOM is found yet, the log is re-read once a second for up to that many seconds. Remote
engines skip this wait. An OOM line that arrives later than that is missed.

`circuit_breaker=off`: classify and print only, nothing is written. `shadow` and `on` both write
(shadow marks notifications `shadow`, as before).

### Breaker and `state/engine_health.json`

`CircuitBreaker.record_failure` treats `oom` like `quota`: the breaker opens on the first
occurrence (no N=3). The half-open probe waits for the cooldown:

- `cooldown_minutes` argument / `--cooldown-min N`, else env `FACTORY_OOM_COOLDOWN_MIN`, else
  **30** (minimum 1);
- an OOM during a half-open probe reopens with max(doubled backoff, cooldown).

Every open (oom, quota or failures) also writes health fields on the engine record:

```json
"qwen_local": {
  "state": "open", "reason": "oom",
  "healthy": false,
  "unhealthy_at": "2026-11-03T07:20:00+00:00",
  "failure_class": "oom",
  "cooldown_minutes": 30,
  "cooldown_until": "2026-11-03T07:50:00+00:00",
  "next_probe_at": "2026-11-03T07:50:00+00:00", ...
}
```

`factory.breaker.breaker.is_healthy(record)` returns False until `cooldown_until` passes. After
that the normal routing path takes the half-open probe. A successful probe closes the breaker,
sets `healthy: true` and drops the other health fields. factory-43c queues the fallback round
(see below).

The router still gates on `is_available` / `next_probe_at`. Because
`cooldown_until == next_probe_at`, routing behaviour is the same either way. The OOM fallback
(factory-43c) is the first reader of `is_healthy()`.

### Rollback

Revert the commit. To stop OOM health writes without reverting, delete the two `oom_check`
calls in `factory-job.sh` (setting `circuit_breaker=off` also stops them, but turns off the
whole breaker; see `docs/s1b-breaker-enable.md`). To clear a stuck engine: `python -m factory.breaker.cli clear qwen_local`.

## OOM fallback round (factory-43c)

When a hermes or strands build round fails and its engine output ends in an OOM crash, the
next round is queued on the next usable engine in `CODER_FALLBACK_CHAIN`. It goes through the
normal runner path: `coder_fallback.py` writes a `fj-<card>-<engine>-r<N+1>.sh` wrapper and a
1m one-shot `hermes cron`. No hand-written wrappers are needed. **Claude stays the reviewer**:
the wrapper always exports `FACTORY_REVIEWER=claude`.

### Flow

1. The local round fails. `factory-job.sh` sets the status to `failed empty round …`
   (EMPTY ROUND) or `aborted …` (stall, watchdog timeout, signal) in `fin()`.
2. `oom_check` (43b) classifies the log and, with the breaker on, marks `qwen_local`
   unhealthy for the cooldown.
3. `coder_fallback` runs. It now accepts `claude`, `hermes` and `strands` (it used to be
   claude-only) and calls `python -m factory.runner.coder_fallback --engine <engine> …`.
4. `coder_fallback.oom_round()` re-reads the round log with the 43b classifier
   (`oom_health.classify_round_log`: local coder only, `ENGINE START`/`ENGINE EXIT` marker
   required, crash-shaped line in the last 30 lines of the engine section). Quoted or old OOM
   text, remote engines and infrastructure aborts are not OOM.
5. If it is an OOM, `decide()` walks the chain after the crashed engine. An engine is skipped
   (and the skip recorded) when it:
   - shares the crashed engine's breaker key (hermes and strands are both `qwen_local`, so a
     hermes OOM skips strands);
   - is unhealthy in `engine_health.json` (`is_healthy()` false: unexpired OOM/quota cooldown);
   - is not in the card's `Engine allowlist` (`antigravity` counts as an alias for agy only);
   - is a cloud coder (claude, agy) and the card is class P without a `Cloud coding override`
     line naming the maintainer (`auto_recovery.agy_allowed`, the same guard as claude -> agy). The
     outcome is `refused` if no engine is left;
   - is a cloud coder and the kill switch is on. Local targets are not blocked by the kill switch.
6. The usual guards from `docs/engine-fallback.md` then apply unchanged: round cap, de-dupe
   (cron / wrapper / status / queued row), report once, fail closed when the cron list fails,
   one local agent at a time. The agy headless probe runs only when the target is agy.
7. The decision is appended to the learning log (`DecisionStore`, row_type `engine_fallback`)
   with `oom: true`, `from_engine`, `to_engine`, `failure` (e.g. `stalled (oom)`), `outcome`
   and `skipped` (`["claude: unhealthy (engine_health cooldown)"]`). The card gets a `queued`
   report: `r2 via fallback coder claude (…); reviewer stays claude`.

The kanban orchestrator does the same. A `failed`/`stuck`/`failed_empty_round` card whose last
round was an OOM'd local coder goes through `coder_fallback.decide/apply`, like claude rounds
do. The card moves to `running` with `<engine> fallback rN`. The de-dupe keeps the job hook
and the orchestrator from both queueing the round.

### Not changed

- A non-OOM hermes/strands failure takes the same path as before: EMPTY ROUND reports
  `needs-action`, and the orchestrator applies `auto_stall_recovery` (hermes -> strands) when
  that flag is on.
- claude -> agy (factory-39) is opt-in via `escalation_engine: agy`. A claude round is never classified as OOM.
- A round whose engine OOM'd after it had already committed work still runs tests and review.
  Its status ends `done … engine_rc=N`, and the job queues the fix round on the same engine as
  before. Only a *failed* round (EMPTY ROUND or aborted) falls back.
- The orchestrator reads `engine_health.json` from its own checkout's `state/`, and the job
  hook reads it from the card worktree (where `oom_check` writes it). The shared-key skip does
  not depend on that file, so a hermes/strands OOM never falls back onto the other local coder.

### Rollback

Revert the commit. To stop only the OOM path without reverting, change the `coder_fallback()`
gate in `factory-job.sh` back to `[ "$engine" = claude ]` and the orchestrator condition back
to `eng == "claude"`.

## Strands conversation token cap (factory-43d)

`factory/engine/strands_session.py` caps the Strands conversation at `STRANDS_TOKEN_CAP`
tokens (default **65536**, about 64k) by shortening old tool outputs.

### How it works

`_create_agent()` passes `hooks=[TokenCapHook(system_prompt=...)]` to the Strands `Agent`.
On every `BeforeModelCallEvent` the hook calls `trim_tool_outputs(agent.messages, ...)`, which
edits the message list in place:

- Size estimate: about 4 chars per token over the system prompt plus every text, toolUse
  input and toolResult block.
- At or under the cap, nothing changes.
- Over the cap, the content of `toolResult` blocks (read_file / run_shell output) is replaced
  with `[factory token cap: old tool output trimmed (N chars)]`, oldest first, until the
  estimate fits.
- Never touched: the system prompt, `messages[0]` (the task), and the newest 6 messages
  (about 3 tool round-trips).
- No message is removed, so every `toolUse` keeps its matching `toolResult`.

If the protected part alone is over the cap, the trimmer stops there. A real context overflow
is still handled by Strands' default `SlidingWindowConversationManager`. Each trim logs
`Token cap: trimmed N old tool output(s)` to stderr.

### Configuration

| env var | default | description |
|---|---|---|
| `STRANDS_TOKEN_CAP` | `65536` | Cap in estimated tokens. `<= 0` disables trimming. A non-integer value falls back to 65536. |

### Rollback

Set `STRANDS_TOKEN_CAP=0` to switch trimming off, or revert the commit.

## Hermes context cap (factory-43d)

Hermes agent sessions run on Rapid-MLX `:8000`, which has a 131072-token window. Before this
card `~/.hermes/config.yaml` had `model.context_length: 262144`, so with
`compression.threshold: 0.5` Hermes only started compacting at about 131k tokens. That is
already the whole real window.

### Values

The step writes two keys that Hermes reads:

| key | value | why |
|---|---|---|
| `model.context_length` | `131072` | The real `:8000` window. An explicit value takes priority over provider probing. |
| `compression.threshold_tokens` | `98304` | An absolute compaction trigger at about 96k tokens. |

Why about 96k: 131072 minus up to ~32k max output tokens leaves about 96k for the prompt.
Hermes compacts at the **lower** of `compression.threshold` × window and
`compression.threshold_tokens`. With the current ratio of 0.5 that is 65536. If someone later
raises the ratio, `threshold_tokens` still keeps the trigger at or below 98304. The step does
not change `compression.threshold` or any other key.

The r1 install of this card wrote `agent.context_length: 131072` and
`agent.compression_threshold: 32768`. Hermes does not read those keys. The install step
removes them when they still hold exactly those values.

### Install

`ops/install.sh` runs this as step 6, and `ops/install.sh --dry-run` runs it with `--dry-run`.
It uses `$FACTORY_PYTHON`, falling back to `~/.venvs/factory/bin/python` and then `python3`.
A failure in this step is reported but does not stop the install. To run it by hand from the
repo root:

```bash
python -m factory.engine.hermes_context_cap install --dry-run   # show planned changes
python -m factory.engine.hermes_context_cap install
```

The step is idempotent. If the keys are already set, it writes nothing and makes no backup.
`HERMES_HOME` overrides `~/.hermes`; the tests rely on this.

### Backup

Before every install that changes the file, the step copies `config.yaml` byte-for-byte to
`~/.hermes/config.yaml-<YYYYMMDD-HHMMSS>.factory-43d-backup`. A second backup made in the same
second gets a `-NN` suffix. Backups are never deleted.

### Rollback

```bash
python -m factory.engine.hermes_context_cap rollback
```

This restores the newest `*.factory-43d-backup` byte-for-byte, which is the file as it was
before the last install that changed it. If no backup exists, it exits 1. Because a repeat
install makes no backup, running install, install again, then rollback still restores the
original.

To return to the config from before the r1 run (2026-11-03), copy that run's backup back:
`cp -p ~/.hermes/config.yaml-20261103-005717.factory-43d-backup ~/.hermes/config.yaml`.

## Local preflight memory/context headroom (factory-43e)

With the `preflight_headroom` flag on, `ops/hermes/factory-job.sh` runs
`python -m factory.runner.preflight_headroom` before every hermes/strands build round
(after the S0 preflight, before `ENGINE START`). If the local server does not have enough
memory/context headroom, the job waits a bounded time and re-checks. If headroom is still short,
the engine is not started and the round goes to the 43c fallback path. The flag is off by
default: the CLI then prints `headroom skipped` and exits 0 without probing.

### Probes (all read-only, no sysctl writes)

| probe | source |
|---|---|
| Wired memory | `vm_stat` "Pages wired down" × `sysctl hw.pagesize` (16 KiB on Apple Silicon) |
| Wired limit | `sysctl iogpu.wired_limit_mb`; `0` means the macOS default cap, `0.75 × sysctl hw.memsize` |
| Context length | `/v1/models` on `:8000`: the first model's own fields (vLLM `max_model_len`), then its `info`, then top-level fields (`context_length`, `max_model_len`, `contextLength`, `max_context_length`; never `max_tokens`, which is an output cap). Fallback: `--config-path` `model.context_length` |
| Prompt tokens | `len(prompt) / 4` from `--prompt-file` (the job passes the round prompt) |
| `:8001` busy | TCP connect to `localhost:8001` (no data sent): another model is being served there |

Probes fail closed: an unreadable `vm_stat`, or a `0` wired limit with unknown RAM, gives
`insufficient`. An unknown context length (0) skips only the token check.

### Thresholds

Headroom is insufficient when any of these holds:

| check | env var | default |
|---|---|---|
| wired ≥ N % of the limit | `HEADROOM_WIRED_PCT_THRESHOLD` | `85` |
| limit − wired < N MB | `HEADROOM_MB` | `512` |
| context − prompt tokens < N | `HEADROOM_TOKENS` | `8192` |
| `:8001` accepts connections | — | — |

Wait settings: `HEADROOM_WAIT_SEC` (default `120`, or `--wait-sec`) and
`HEADROOM_INTERVAL_SEC` (default `10`, or `--interval-sec`). An explicit `0` is honoured
(for example `HEADROOM_WAIT_SEC=0` means one check, no wait).

### Flow

1. `headroom()` runs the probes and passes the values to `headroom_from_probes()`.
2. `check_with_retry()` checks once. While the result is insufficient and the wait is not used
   up, it sleeps `interval` seconds and checks again.
3. The outcome is logged once to the learning log (when `learning_log` is on) as
   `row_type: "preflight_headroom"` with the probe values, `reason`, `checks` and `timeout`
   (true when the wait expired).
4. CLI exit `0` (ok, or flag off): the round proceeds as before. Exit `5` (still insufficient):
   `factory-job.sh` prints `PREFLIGHT HEADROOM INSUFFICIENT`, writes the status
   `aborted preflight-headroom`, skips `oom_check` and calls `coder_fallback`. Any other exit
   code (a crash in the check) proceeds, so a broken preflight never blocks rounds.
5. `coder_fallback.decide()` treats a local round with that status like an OOM'd one
   (`headroom_round()`): it walks `CODER_FALLBACK_CHAIN` and skips the other local coder
   (same `qwen_local` server), unhealthy engines, engines outside the allowlist, and cloud
   coders blocked by class P or the kill switch. All 43c guards apply: round cap, de-dupe, one
   local agent at a time, Claude stays reviewer. The `engine_fallback` row carries
   `headroom: true` and `failure: "preflight headroom insufficient"`. If nothing is queued, the
   job reports `needs-action`.
6. The kanban orchestrator routes a card whose last round is `aborted preflight-headroom` the
   same way (for example when the job's fallback was deferred because another agent was
   running). `auto_stall_recovery` (hermes → strands) does not match this status, so a
   low-headroom hermes round is never retried on the same server.

### CLI

```bash
python -m factory.runner.preflight_headroom --card C --engine E \
    [--prompt-file P | --prompt TEXT] [--wait-sec N] [--interval-sec N] [--port 8000] \
    [--models-url URL] [--config-path PATH] \
    [--flags-path F] [--state-dir D] [--preflight-flag NAME]
```

Prints `headroom ok|insufficient wired=…/…MB ctx=… tokens=… 8001_busy=…` (plus a `reason:`
line), or `headroom skipped (preflight flag off)`. Exit 0 = proceed, 5 = route to fallback.

### Pure `headroom_from_probes()` for 43f

`headroom_from_probes(wired_mb, wired_limit_mb, context_length, prompt_tokens, port_8001_busy,
ram_mb=…, thresholds…)` makes no subprocess calls, no network calls and has no side effects. `headroom()` does the probing
(including `hw.memsize` when the wired limit is 0) and calls it. 43f's decider shadow can call
it with its own probe values.

### Rollback

- Turn it off without reverting: set `preflight_headroom: off` in the flags file, or remove the
  key (it defaults to off). The job then runs the local engine exactly as before.
- Keep the check but never wait: `HEADROOM_WAIT_SEC=0`.
- Full rollback: revert the commits. The job hook is the single `case "$engine" in hermes|strands)`
  block after the S0 preflight in `factory-job.sh`, and the fallback hook is
  `coder_fallback.headroom_round()` and its uses in `decide()` and the orchestrator.

## Decider shadow with headroom input (factory-43f)

The S5 decider (`factory/decider/decider.py`) runs once per build round in **shadow**. It
records the engine it would have picked, using 43e's `headroom()` as an input. It never changes
the engine the job runs.

### Flag `decider`

| value | effect |
|---|---|
| `off` (default when the key is missing) | Hook is a no-op: no probes, no row, no output. |
| `shadow` (committed since factory-52) | Probes headroom, calls `decide()` (and, factory-52, the d3 model from `config/decider.yaml`; see [s5-decider.md](s5-decider.md)), appends one row to the log and prints `DECIDER SHADOW applied=… shadow=… (reason); routing unchanged`. `$engine` is untouched. |
| `on` | **Refused.** The hook prints `DECIDER SHADOW REFUSED: …` and exits 2. The job logs `DECIDER SHADOW rc=2 (routing unchanged)` and runs the round as under `off`. A later card must lift this. |

A missing or unparsable flags file means `off`; a parse error prints one
`decider shadow: cannot load flags …` line to stderr (the job log).

### Headroom as a decider input

`decide(card_meta, …, headroom=HeadroomResult | {"ok": …} | None)` gains rule 7. When
`headroom.ok is False`, the local coders `hermes` and `strands` are excluded, because both use
the same `:8000` server. `claude` is then added as a candidate (the next step in
`CODER_FALLBACK_CHAIN`). Antigravity and breaker rules still apply. Rules 1–2 still come first:
class P and the kill switch both route to `hermes`. `headroom=None` (not probed) and
`ok=None` (the probe failed) have no effect, so existing callers behave exactly as before.

### Card metadata

The job passes the card ID, and the data class is read from the `Data class: O|P` line in the
first 30 lines of `$T/<card>.md` (`--tasks-dir`). If the task file is missing, or has no such
line, the decider fails closed (class P → `hermes`). This only affects the shadow row, never
routing.

### Hook

`ops/hermes/factory-job.sh`, build mode: one line placed after the S0 preflight (and its
kill-switch reroute) and before the 43e `case "$engine" in hermes|strands)` headroom preflight:

```bash
$PY -m factory.runner.decider_shadow --card "$card" --engine "$engine" \
    --flags-path "$R/config/factory-flags.yaml" --state-dir "$WT/state" --tasks-dir "$T" --prompt-file "$P" \
    || echo "DECIDER SHADOW rc=$? (routing unchanged) $(date)"
```

Placing it here means the recorded probes (and the prompt-token estimate from `$P`) are the
values at routing time. Rounds that 43e then aborts still get a row. stderr is not
suppressed.

### Log

`$WT/state/shadow-decisions.jsonl`, set explicitly with `--state-dir "$WT/state"` (the flags file
itself is read from the factory checkout, `$R/config/factory-flags.yaml`). One JSON row per round:

`ts`, `card`, `applied_engine`, `shadow_engine`, `shadow_reason`, `shadow_confidence`,
`shadow_alternatives`, `headroom_ok`, `headroom_wired_mb`, `headroom_wired_limit_mb`,
`headroom_context_length`, `headroom_prompt_tokens`, `headroom_headroom_mb`,
`headroom_headroom_tokens`, `headroom_port_8001_busy`, `headroom_reason`, `mode: "shadow"`.
factory-52 adds `heuristic_engine`, `decider_source` (`model` | `heuristic`), `decider_model`,
`decider_backend`, `decider_probabilities` and `decider_notes`; `shadow_engine` is then the
model's pick when it answered, else the heuristic's.

Rows where `applied_engine != shadow_engine` are the disagreements to study before any `on`
card. A write failure is ignored, so it never breaks the round.

### Python API

`run_decider_shadow(card, engine, flags_path=, state_dir=, prompt_text=, tasks_dir=)` probes,
then decides and logs. `run_decider_shadow_from_probes(…, wired_mb=, wired_limit_mb=,
context_length=, prompt_tokens=, port_8001_busy=, ram_mb=)` is the pure variant, with no
probes. Both return the `Decision`, or `None` when off. Both raise `ValueError` on `on`.

### Rollback

- Stop recording: set `decider: off`, or remove the key (it defaults to off).
- Full rollback: revert the commits. The job hook is the single
  `$PY -m factory.runner.decider_shadow` line. In `decide()`, rule 7 is the `headroom=` keyword
  (default `None`, so it has no effect).

## Pre-start card sizing review (factory-43g)

Before the orchestrator starts round 1 of any newly released card, it runs a
read-only review of the card file using the local Claude CLI ($0).  The review
asks: "Is this one focused change (~1-3 rounds)?"  On **VERDICT: SPLIT** the
card is held (`tasks/<card>.hold`) and Claude's proposed split is written to
`splits/<card>.split-proposal.md` for the maintainer/grok-bot to apply.  The card is
**never auto-released**.

### Flag

`card_sizing_review: off|on` in `config/factory-flags.yaml` (shipped **off**).
Turning it on needs the maintainer's approval; back up the flags file before editing
it by hand.  The code only reads the flag and never writes the flags file.

### How it works

1. In `tick()`, after the engine is chosen and before `start_round()`,
   `_run_card_sizing_review()` calls
   `card_sizing_review.review_card(card, tasks_dir, flags_path)`.
2. Flag off: returns `skipped` and Claude is never called.
3. Flag on: runs `claude -p --tools ""` with a sizing prompt plus the card
   text.  `--tools ""` disables every built-in tool, so Claude only sees the
   prompt (no file reads/writes, no shell).  Timeout is 120 s.
4. The output must contain a `VERDICT: OK` or `VERDICT: SPLIT` line.  On
   SPLIT, Claude also drafts sub-cards after the verdict line
   (`### <card>-a`, `-b`, ... with title, order, depends-on, scope and
   tests).
5. **Only Claude's VERDICT: SPLIT holds the card.**  The proposal file holds
   everything after the VERDICT line, plus the `factory.s0.cardsize`
   heuristic estimate as advisory context.  The heuristic never holds a card
   on its own.
6. `tick()` returns `{"status": "held", ...}` only if the proposal **and**
   the hold marker were written.  The hold marker makes `is_card_eligible`
   skip the card, so later ticks neither dispatch it nor review it again.

### Fail-open

If the CLI is missing, errors or times out, or the output has no
parseable verdict, the card passes through with `reviewed: False` and reason
"review unavailable".  The same happens if the proposal/hold write fails or
the review crashes.  Every outcome except `skipped` is logged as a
`kanban_sizing_review` row in `decisions.jsonl` (when the learning log is
on).  Unreviewed pass-throughs also go to stderr, so an operator can tell a
card Claude approved from one that was never reviewed.

### Applying a split

Read `splits/<card>.split-proposal.md`, write the sub-card files into
`tasks/`, then mark the parent superseded or delete its `.hold` by hand.

### Rollback

- Turn off: set `card_sizing_review: off` (or remove the key).
- Full rollback: revert the 43g commits.  In `tick()` the gate is the single
  `_run_card_sizing_review(...)` call.

## Memory admission and graceful degrade (factory-91)

Rapid-MLX on `:8000` (qwen3.6-35b-4bit, `--context-length 131072`) holds about 29 GB on the 64 GB
M1 Max; two macOS VMs and ~10 GB of swap use much of the rest. A long builder prompt plus a
concurrent Hermes chat then fails with "The model ran out of memory during generation"; Hermes
retried 3 times and gave up, and factory rounds ended as watchdog timeouts or empty rounds (85 r7,
89 r1) with work in flight lost. factory-91 keeps requests from being sent when they do not fit,
and treats an OOM as a resumable failure. It never stops the MLX server or a VM, and changes no
model, quantization or Rapid-MLX flag.

| piece | where | flag |
|---|---|---|
| admission + single-flight | token proxy `:18000` (`factory/metrics/proxy.py`, `factory/runner/memory_admission.py`) | `memory_admission` (on) |
| compaction of old tool output (factory build calls only) | token proxy | `memory_admission` |
| OOM -> checkpoint + fresh smaller session | `factory/runner/scope.py` `run_hermes` | `memory_degrade` (on) |
| OOM round -> continuation r+1 on the same local engine | `ops/hermes/factory-job.sh` + `memory_degrade round-oom` | `memory_degrade` |
| factory pause / auto-resume | `memory_degrade tick` (orchestrator wrapper), `memory_degrade gate` (job) | `memory_degrade` |
| no breaker trip / no cloud fallback on OOM | `oom_health`, `coder_fallback`, `escalation_route` | `memory_degrade` |
| dashboard section | `factory/metrics/collector.py` `memory_view`, factory-metrics tab | - |

### Admission (token proxy)

Before each generation call (`/chat/completions`, `/completions`, `/responses`, `/messages`) the
proxy estimates the request: prompt tokens (~chars/4 of messages, prompt and tools) plus
`max_tokens` (else `default_max_tokens`), times `kv_bytes_per_token` for the model, plus
`margin_mb` (all in `config/memory-admission.yaml`). It compares that with the headroom probe:

- `vm_stat` free + inactive + speculative + purgeable pages (page size from the vm_stat header),
- `memory_pressure` "System-wide memory free percentage" (below `min_free_pct` => no),
- `sysctl vm.swapusage` (above `max_swap_mb` => no only under real pressure; see
  "Admission gate and fail fast" below),
- Metal working set: `iogpu.wired_limit_mb` (0 = 75 % of `hw.memsize`) minus wired pages.

Headroom is the smaller of available RAM and Metal headroom, minus what requests in flight
reserved. A request in flight reserves its full estimate plus `margin_mb` for
`reservation_settle_s` (30 s) after admission, while its prefill may not show in the probe yet;
after that only its output share (`max_tokens` still to be generated) stays reserved, so the probe
and the reservation do not count the same KV memory twice. All probes are read-only; an
unreadable probe fails open (the request is sent and a `probe-failed` event is logged) so a broken
probe never blocks chat. Probes run outside the controller lock: a slow `memory_pressure` never
holds up a release or another caller (they use the last snapshot meanwhile).

- fits => sent at once (no event);
- does not fit => queued: re-probed every `poll_interval_s` and sent as soon as it fits
  (`queued`, then `admitted` events), or after `queue_timeout_s` refused with
  **503** `{"error": {"message": "busy: low memory - ...", "type": "server_busy", "code": "memory_admission"}}`
  and `Retry-After` (`refused` event). Hermes shows the 503 and retries, so an interactive chat
  sees busy/retrying instead of a lost request;
- larger than the Metal ceiling => refused at once (it can never fit).

**Single-flight:** requests of `big_request_tokens` or more run one at a time on `:8000`, first come
first served (a FIFO with the same timeout). Small requests pass whenever they fit.

**Model OOM from upstream:** an error answer containing "ran out of memory" is an `oom` event. A
tagged factory build call (`/tag/hermes|strands/<card>/<round>/...`, see
[token-ledger.md](token-ledger.md)) is re-sent once after compaction (old `role: tool` messages
before the last 6 keep only their first/last 600 characters, with an "elided" note; system, user,
assistant and recent messages are untouched; `degrade` event with token counts). Any other caller
gets the error as a retryable 503. A build call that host memory itself cannot hold (ignoring
requests in flight) is compacted before it queues; one that only waits for a running request is
not trimmed, so MLX prefix caching keeps working on later turns.

`memory_admission: shadow` decides and logs (`shadow-queue` / `shadow-refuse`) but never waits or
refuses; `off` forwards at once. The proxy reads the flag from the installed checkout (cached 10 s).
`python -m factory.metrics.proxy --no-admission` starts it without admission.

### OOM is resumable (builder and round)

With `memory_degrade: on`:

1. **In the round** (`scope.run_hermes`): a Hermes session whose last 30 lines show a model OOM
   (rc != 0, or "Request was not processed") is classified `degrade` before the factory-90 resume check (resuming would reload the same over-full context).
   The launcher commits the WIP (`<card> rN: WIP checkpoint before memory degrade (factory-91,
   auto-commit)`, plain `git add -A`, refused while backup files are tracked), waits up to
   `headroom_wait_s` for `resume_headroom_mb`, and starts a **fresh** session with the round prompt
   plus a handoff note (checkpoint sha, recent commits, "keep tool output small") in
   `<card>.rN.degradeK.prompt`, at most `max_degrades` times within the round's run budget.
   Log lines: `DEGRADE checkpoint`, `DEGRADE headroom=...`, `DEGRADE fresh-session`,
   `DEGRADE GIVE-UP` (no more fresh sessions or memory stayed short). The proxy's 503
   `busy: low memory` is **not** a model OOM: a fresh session would be refused the same way, so it
   spends no fresh-session attempt and is reported as `cause=admission-refused` (see below).
2. **At the end of the round** (`factory-job.sh`, local engines): `memory_degrade classify-round`
   finds an engine section that still ends in OOM (or `DEGRADE GIVE-UP`); only the output after
   the last `DEGRADE fresh-session` line is read, so a session that recovered is never marked
   OOM-ended by its predecessor's error. Then `round-oom` commits
   the WIP, the status is `aborted oom-resumable engine=E rc=N` (not `failed empty round`) and the
   continuation r+1 is queued on the **same local engine** with a handoff note
   (`<card>.r<N+1>.note`), or, while headroom is below `resume_headroom_mb`, recorded as pending
   and the factory is paused. The round cap applies.
3. **Never a paid engine only because of OOM:** `oom_health` records the OOM as a memory event
   (`breaker=degrade`) instead of opening `qwen_local` (which would route coding to the next,
   possibly paid, engine); `coder_fallback` skips a local OOM / low-headroom / `oom-resumable`
   round ("resumable ... no cloud fallback"); `escalation_route` does not count an `oom-resumable`
   round as a failed local round. A low-headroom preflight abort (factory-43e) is recorded as
   pending behind a pause (`memory_degrade defer`) instead of a cloud fallback.
   **Exception:** after two `oom-resumable` rounds in a row on the same card, `round-oom`
   checkpoints the work but does not queue or pend another local round and does not pause the
   factory. The job then marks the round `oom-resumable` and the exit trap's `coder_fallback`
   sends the next round down the fallback chain (typically claude). If no usable cloud
   target exists (allowlist, class P, kill switch, or a Claude cooldown), the local
   continuation or pending path is kept instead, so the card does not stall. Caps are unchanged.

### Pause and resume

`state/memory-pause.json` holds `paused`, `since`, `reason`, `short_since` and `pending` rounds.
Every read-modify-write runs under an exclusive `flock` on `state/memory-pause.json.lock`, because
`gate`, `tick`, `round-oom` and `defer` are separate processes (a resume clearing `pending` must not
race a round being added to it).

- `memory_degrade tick` runs first in `scripts/factory-kanban-orchestrator.sh`. It pauses when
  headroom has been below `resume_headroom_mb` for `pause_after_s` **and** a request was refused or
  OOM'd in the last `event_window_s`. While paused it exits 6 and the orchestrator tick is skipped.
- `memory_degrade gate` runs in `factory-job.sh` right after memgate (before the kanban claim):
  while paused a round waits up to `gate_wait_s`; still short => status `deferred: memory paused`,
  recorded as pending (no needs-action). This applies to **every** round, cloud engines
  (claude/agy) included, even though they use no local model memory: a pause stops the factory
  taking new rounds, so a cloud round waits `gate_wait_s` (300 s) and is then deferred until resume.
- When headroom is back (>= `resume_headroom_mb`) the tick or a gate resumes: the pause is cleared
  and every pending round is re-queued (`fj-<card>-<engine>-rN.sh` wrapper + 1-minute Hermes
  one-shot cron, continuation note written). A round that cannot be queued stays pending.
- Pause posts `needs-action` and resume posts `auto-fixed` for card `factory-memory` through
  `factory-report.sh` (the factory-57 policy decides what pings).
- Manual: `python -m factory.runner.memory_degrade status | pause --reason R | resume --reason R`.

### Events and dashboard

`state/memory-events.jsonl` (rotated at 4 MB to `.1`): one row per `queued`, `admitted` (after a
wait, or `note=stale-swap`), `refused`, `oom`, `degrade` (compaction, fresh session, give-up, continuation), `checkpoint`,
`pause`, `resume`, `deferred`, `probe-failed` and shadow rows, with engine/card/round tags and
numbers only (never prompt text). `state/memory-admission.json` is the proxy's current view
(headroom, in flight, queued, reserved MB, counters). The factory-metrics tab shows a
**Memory headroom (local MLX)** section: headroom / available / Metal / free % / swap tiles,
in-flight and queued requests, 24 h counts of queued / refused / OOM / DEGRADE events, pending
rounds while paused, and the latest events (as of now; not filtered by the time window).

### Install (only when the factory is idle)

After merge, with no round running:

```bash
bash ops/hermes/install-memory-admission.sh status
bash ops/hermes/install-memory-admission.sh install --dry-run
bash ops/hermes/install-memory-admission.sh install          # job script + proxy restart + chat route
python3 ops/hermes/apply-skill-memory-degrade.py             # software-factory-ops skill (backup first)
```

`install` refuses while a round is running. It checks `bash -n`, backs up
`~/.hermes/scripts/factory-job.sh` to `~/.hermes/backups/` (md5 before/after) and copies the repo
copy; restarts the token proxy LaunchAgent so `:18000` runs the admission code; then backs up
`~/.hermes/config.yaml` (md5 before/after) and points its `base_url: http://127.0.0.1:8000/v1`
lines at `http://127.0.0.1:18000/tag/chat/-/-/v1` (only when the proxy answers; the YAML is checked
before it is written). `--no-chat` skips the chat route. The factory builder needs no install: flag
`hermes_builder_proxy: on` routes it through the tagged proxy URL whenever `:18000` answers, else
`:8000` directly.

**Chat has no fallback.** After `install`, Hermes chat talks only to `:18000`; while the proxy is
down or restarting, chat requests fail (the builder falls back to `:8000`, chat does not). The
proxy LaunchAgent (`com.example.factory-token-proxy`, install-token-proxy.sh) has `KeepAlive` and
`RunAtLoad` with `ThrottleInterval` 10, so launchd restarts it within ~10 s. If it stays down, use
`rollback-chat` below to point chat back at `:8000`.

**Check the thresholds on the host first.** `resume_headroom_mb` (8192) is compared with headroom
= min(available RAM, Metal limit - wired). With MLX (~29 GB) plus two VMs (~12 GB) on 64 GB the
steady-state headroom may sit near 8 GB, which could keep the factory paused for long. Before
relying on the defaults, run `python -m factory.runner.memory_admission probe` on the host (read
only) at a normal and a busy moment, or run a day with `memory_admission: shadow` and read the
`shadow-queue` / `shadow-refuse` rows; lower `resume_headroom_mb` (and `min_free_pct`) in
`config/memory-admission.yaml` if the normal-load headroom is below it.

### Rollback

- `memory_admission: off` => the proxy forwards at once (or `shadow` to keep logging).
- `memory_degrade: off` => the factory-43b/43c path: OOM trips the breaker and walks
  `CODER_FALLBACK_CHAIN`; no pause, no fresh sessions; `round-oom` / `defer` exit 3 and the job
  keeps its old branches.
- `hermes_builder_proxy: off` => builder straight to `:8000`.
- Chat route: `bash ops/hermes/install-memory-admission.sh rollback-chat` (restores the newest
  `config.yaml.factory91-*` backup). Job script: copy the printed backup back.
- A stuck pause: `python -m factory.runner.memory_degrade resume --reason manual`.

### Admission gate and fail fast

macOS keeps swap allocated after memory pressure ends. With the old rule (any swap above
`max_swap_mb` refuses) the proxy refused every local request for days while the host had plenty of
real headroom, and Hermes rounds burned their whole run budget making no model call. Four parts fix
that; none of them restarts or reconfigures `:8000`, `:18000` or a VM.

1. **Pressure-aware swap rule** (`memory_admission.fits`, `admission_swap_mode: pressure`, the
   default). Swap above `max_swap_mb` (unchanged, 16384) refuses only when the host is really short:
   headroom left (minus reservations) < need + `swap_guard_mb` (8192), **or** the vm_stat
   `Swapouts` rate over `swap_rate_window_s` (60) is above `swap_out_pages_per_s_max` (200), and
   free % below `min_free_pct` refuses as before. Otherwise swap is advisory: the request is sent
   and an `admitted` event with `note=stale-swap` is logged. The rate needs an earlier sample from
   the same process; when it cannot be read it counts as no pressure (headroom and free % still
   apply). A probe failure still fails open. `admission_swap_mode: legacy` in
   `config/memory-admission.yaml` restores the old rule exactly.
2. **One predicate before the round.** `python -m factory.runner.memory_admission check
   --prompt-file P` runs the same `fits()` for the round's first request (sized from the prompt),
   waiting up to `gate_wait_s`; rc 0 admit, 7 refused. `factory-job.sh` runs it from the installed
   checkout before a hermes/strands build round (after the memgate and the memory pause gate, before
   the preflight headroom check), so it works even while the running proxy still has older code
   loaded. Refused => no local session starts; the status is `failed empty round engine=E rc=0
   cause=admission-refused reason=local-admission-refused` and the job's `coder_fallback` queues the
   existing fallback (claude by the card's Engine line, or the one automatic empty-round cloud
   fallback; the round cap still applies). The degrade headroom wait
   (`memory_degrade.wait_for_headroom`, used before a fresh session and by the pause gate) also
   requires this predicate, not only `resume_headroom_mb`. The 12 GB / 25 % memgate is unchanged.
3. **Fail fast inside a round** (`scope.run_hermes`). The launcher watches the session every 30 s:
   after `admission_starved_after` (2) proxy refusals for this card and round (`refused` events, or
   `busy: low memory` lines in the session output) with no `admitted` event, no tool call and no
   worktree change or commit, it stops the session through the same SIGINT path the watchdog uses
   (SIGTERM after a 30 s grace) and logs `ADMISSION-STARVED session stopped: ...`. Each refusal
   comes after the proxy's 300 s queue wait, so the round ends ~10-11 minutes in instead of 80. No
   resume and no degrade fresh session follow; the job marks the round `failed empty round
   engine=hermes rc=N cause=admission-starved` and the existing empty-round fallback runs (at most
   one automatic cloud fallback per card, never past the round cap). `admission_starved_after: 0`
   turns this off.
4. **Causes.** Local round status lines carry `cause=`: `failed empty round ... cause=` one of
   `admission-starved`, `admission-refused`, `budget-expired` (Hermes rc 254), `oom` or `no-edit`
   (`memory_degrade round-cause --log L --rc N`); `aborted oom-resumable ... cause=oom`; a verified
   no-change round on an already-built branch (routing unchanged) ends `done ... cause=noop-verified`.
   `stall` stays the `aborted stalled` status. `scripts/factory-status.sh` prints
   `local rounds 7d: productive N, empty N by cause (...)` (`memory_degrade local-rounds`, read from
   the jobs directory's status files) and, while the running proxy's state file was written by code
   older than this rule (no `swap_mode` key), `Needs manual install: :18000 proxy reload (the maintainer's
   OK)`. The proxy is never restarted by the factory for this; until it is reloaded the proxy keeps
   the old swap rule, and parts 2-4 keep rounds from starting or running starved.

Not done here (follow-up): a first-edit checkpoint that ends a session still exploring with a clean
worktree at min(25 min, 30 % of the run budget) and restarts it once with "implement now" notes.
Host swap growth itself (fseventsd) is a manual host fix outside the factory.

## Memory pressure, guarded model-server restart and the Hermes maintenance pause

### Memory-pressure detector

`factory/memory_pressure.py` runs first in `scripts/factory-kanban-orchestrator.sh`
(`python -m factory.memory_pressure tick`, never fails the tick). It reads:

- recent round statuses in the jobs dir (written in the last 6 h): a card whose latest rounds
  stopped for memory (`aborted oom-resumable` or `deferred: low memory`) two or more times in a row;
- host memory, read only: wired pages from `vm_stat` as a fraction of RAM (`sysctl hw.memsize`).
  A missing tool gives `unknown`, never pressure.

It reports one level with a short reason:

| Level | When |
| --- | --- |
| `critical` | wired memory at or above 85 % of RAM for 3 ticks in a row (about 10 minutes) |
| `elevated` | wired memory above the limit for fewer ticks, or a card on a memory-stop streak |
| `ok` | host readable and none of the above |
| `unknown` | host unreadable and no status evidence |

Thresholds are in `DEFAULTS` and can be overridden with environment variables
`FACTORY_MEMORY_PRESSURE_OOM_STREAK`, `_WIRED_FRAC`, `_WIRED_TICKS`, `_RECENT_S`, `_FRESH_S`,
`_RESTART_AFTER_S`, `_RESTART_GAP_S` and `_VERIFY_S`. State is in `<jobs>/memory-pressure.json`.

When the level is `elevated` or `critical`:

1. One line with the evidence (level, wired fraction, ticks, affected cards) is appended to
   `<jobs>/memory-pressure.log`, only when the evidence changes.
2. Routing reuses the memory-stop path above (no second mechanism): two `oom-resumable` rounds in a
   row send the next round to Claude. While the level is `critical` (and the reading is under
   15 minutes old), a single memory stop is already enough. If the card has no usable cloud target,
   `round-oom` pends the continuation behind the memory pause instead of queueing it locally, and
   neither `tick` nor a local round's `gate` ends that pause while the level stays critical. Back at
   `ok`, the pause ends by itself, pending rounds are re-queued, and a one-off memory stop stays local
   again.
3. One plain check-in sentence is posted (the Grok Bot check-in webhook, status `memory pressure`),
   with no card ids, for example: "Memory pressure is critical: the model server's wired memory has
   stayed above 85% of RAM, so Claude is handling the next round instead of the local model, and
   restarting the model server with a smaller memory budget needs the owner's approval." An
   unchanged note is not posted again; the clear is posted once. A smaller memory budget (a plist
   change) is only proposed. An approval file placed by a person
   (`~/.hermes/handoffs/approvals/restart-model-server.ok`) is reported in the note and never acted on.

`scripts/factory-status.sh` (`python -m factory.memory_pressure status`) prints the same plain
lines: the current memory note, the last automatic restart, and a maintenance pause.

### Guarded automatic restart of the :8000 model server

`factory/model/server_restart.py` `guarded_restart`, `guarded_stop` and `guarded_start` are the only
code paths in the factory that restart, stop or start the model server (a test checks that
`launchctl` appears only in its helper, that the helper is reached only from these three functions,
and that only `factory/memory_pressure.py` and the LoRA job import the module). The detector asks for it when wired memory stayed
high for 10 minutes or a card had two memory stops in a row, and only for a trigger newer than the
last restart. It refuses unless every guard passes:

- not disabled (`FACTORY_MODEL_RESTART=off`) and no Hermes maintenance lock held;
- rate limit: at most one automatic restart per 3 hours, recorded in
  `<jobs>/model-server-restart.json` before anything is touched;
- idle: the model server is doing no work, and no factory round is running on a local engine.
  Idle means no request in flight, not no open socket. One shared probe (`busy_reason` in
  `factory/model/server_restart.py`, also the LoRA start gate) decides it: first the server's own
  signal, `GET :8000/v1/status` (busy when `num_running + num_waiting > 0` or `status` is not
  idle; when it answers, sockets are not looked at, and work on the :18000 proxy shows up there).
  Without that signal, established client sockets on :8000 and :18000 count, except those of this
  process, its descendants and its ancestors (the gateway or shell that launched it holds an idle
  keep-alive). Unknown (no signal and `lsof`/`ps` unreadable) counts as busy. Two clean samples
  3 s apart are needed. Otherwise the next tick re-checks; a request is never interrupted.

Method: `launchctl bootout gui/<uid>/<label>` then `launchctl bootstrap gui/<uid> <plist>` of the
existing plist (label `FACTORY_MODEL_SERVER_LABEL`, plist `FACTORY_MODEL_SERVER_PLIST`). The plist is
not edited. Verify within 3 minutes: `GET /v1/models` on :8000 lists a model and a one-token chat
returns 200 on :8000 and :18000 (:18000 is only called, never restarted). On failure the current
plist is backed up under `~/.hermes/backups/` (`.bak-before-rollback-<ts>`), the last-known-good plist
(`FACTORY_MODEL_SERVER_ROLLBACK_PLIST`) is copied in, the job is reloaded and re-verified, and a
"model server restart failed" escalation is posted. Each restart (reason, wired memory before and
after) appears once in the check-in and in `factory-status`. Nothing here co-hosts a second model or
deletes config or models.

**Freeing :8000 for LoRA training.** When the weekly LoRA job finds too little available memory and
`:8000` serves the base it trains, it may free `:8000` only through `guarded_stop` and bring it back
only through `guarded_start` ([qwen-lora-tuning.md](qwen-lora-tuning.md)). `guarded_stop` runs the
same guards as above (off switch, maintenance lock, the 3 h limit, the shared idle probe, no local
round), records the attempt first (kind `stop`), boots out only the :8000 label (never :18000, never
edits the plist) and confirms the port closed. A busy server or the 3 h limit makes the LoRA run skip
cleanly with `:8000` left running. `guarded_start` is never refused (restoring must always be
possible, even with `FACTORY_MODEL_RESTART=off`): it bootstraps the same plist and verifies, rolls
back and escalates exactly like `guarded_restart` (shared code). The start updates the stop's record,
so a stop plus its start counts as one automatic restart for the 3 h limit.

### Hermes maintenance pause

`factory/maintenance/lock.py`. Hermes maintenance jobs (memory consolidation or dreaming, skill
curation, memory pruning, weekly maintenance, any cron tagged `maintenance`) are found from the
Hermes cron list (`python -m factory.maintenance.lock jobs`) plus extra names in
`config/maintenance-jobs.txt`. A maintenance job runs through the wrapper
`python -m factory.maintenance.lock run --job NAME -- CMD...`, which holds
`~/.hermes/handoffs/state/maintenance.lock` (job, pid, start time; `FACTORY_MAINTENANCE_LOCK`
overrides the path) and releases it in `finally`. Installing the wrapper around live crons is a
separate host step.

While the lock is held:

- the orchestrator tick exits after the memory-pressure check (`lock check` rc 6), so no new round,
  fix round or split child starts, and the guarded restart refuses;
- `factory-job.sh` does not start a round (`lock gate` rc 6, status `deferred: Hermes maintenance`);
  it is recorded in `maintenance-pending.json` and re-queued by the first tick after release;
- `factory-requests.py` treats the factory as busy, and `factory-merge-pr.sh` waits before
  `gh pr merge` (rechecking every minute, at most 150 checks);
- stall escalation returns `paused: Hermes maintenance (<job>)` instead of posting a stall, and
  forgets conditions not yet escalated so the pause is not counted as stall time; the idle watchdog
  reports `paused` too. The check-in and `factory-status` show `paused: Hermes maintenance (<job>)`.

A round already running is not stopped. A lock whose pid is dead or that is older than
`FACTORY_MAINTENANCE_LOCK_MAX_S` (default 2 h) is ignored and logged to `maintenance-lock.log`
next to the lock.

Rollback: remove the two new lines from `scripts/factory-kanban-orchestrator.sh` and the gate block in
`factory-job.sh`; `FACTORY_MODEL_RESTART=off` disables automatic restarts on its own.
