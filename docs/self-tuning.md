# Self-tuning (factory-43h1)

## Round telemetry (factory-43h1)

Every round writes exactly one JSON line to
`$HERMES_HOME/state/round-telemetry.jsonl` (default `~/.hermes`) via
`factory/selftune/telemetry.py`.  The line is appended by `telemetry_write`
at the end of `fin()` in `ops/hermes/factory-job.sh` (the EXIT/TERM trap), so
every exit path writes exactly one line: normal rounds, worktree/`cd`
failures, preflight refusal, preflight-headroom abort, empty rounds, watchdog
and signal kills.  `--engine-rc` / `--tests-rc` are passed only when set, so a
round that ends before the engine or tests ran still writes a row with
`null` there.  The call runs in a subshell with `|| true` and the hook always
exits 0, so telemetry never changes the job's exit code.

### Schema v1

```json
{
  "v": 1,
  "ts": "<ISO-8601 UTC timestamp>",
  "card": "<card ID>",
  "round": <int>,
  "engine": "<hermes|strands|agy|claude>",
  "card_bytes": <int|null>,
  "card_lines": <int|null>,
  "prompt_tokens_peak": <int|null>,
  "wired_peak_gib": <float|null>,
  "crash_class": "<string|null>",
  "engine_rc": <int|null>,
  "tests_rc": <int|null>,
  "status": "<string>",
  "verdict": "<string>",
  "duration_s": <float|null>,
  "tests_mode": <"affected"|"full"|null>,   // factory-81 per-round test step
  "tests_s": <float|null>,
  "tests_count": <int|null>
}
```

Numbers and labels only — no prompt/response text.  Peak values
(`prompt_tokens_peak`, `wired_peak_gib`) are nullable; factory-43h2 fills them
when a source exists (see [Peaks](#peaks-factory-43h2)).

### Integration

`factory/runner/hooks.py` exposes a `round-telemetry` phase that builds and
appends one row (errors are logged to stderr, rc is always 0):

- `card_bytes` / `card_lines`: size of `--tasks-dir/<card>.md`
  (default `$HERMES_HOME/handoffs/tasks`).
- `crash_class`: `oom` from the 43b classifier (`classify_round_log` on
  `--log`), otherwise the `classify_failure` label for failed/aborted rounds
  (e.g. `timeout`, `stalled`, `empty round`, `failed rc=1`); `null` for
  successful rounds.
- `prompt_tokens_peak` / `wired_peak_gib`: filled by factory-43h2, see below.

## Peaks (factory-43h2)

Both peak fields are best-effort: if no source is available, the field is `null`.
The row is still written.

| Field | Source | `null` when |
|---|---|---|
| `prompt_tokens_peak` | Strands only. `PromptPeakHook` in `factory/engine/strands_session.py` handles each successful model call (`AfterModelCallEvent`). It keeps the largest single call's `inputTokens`, read from `message["metadata"]["usage"]`. Accumulated usage over the session is not used. The value is printed as `prompt_tokens_peak` on the `Session complete: {...}` line. The `round-telemetry` hook parses the **last** `Session complete:` line of the round log (`parse_prompt_tokens_peak`). | The engine is not `strands` (hermes, agy and claude are always `null`). The log has no summary line, for example after a crash or a run that never reached the engine. The JSON is malformed. No model call reported usage. |
| `wired_peak_gib` | `factory/selftune/wired_sampler.py`. `factory-job.sh` starts it in the background just before `ENGINE START` (`start_wired_sampler`). Every 5 s it runs `vm_stat` and reads `Pages wired down` times the page size. It uses the same parser as `bench/s0-slots.py` (`parse_vm_stat`). Whenever the peak grows, it atomically rewrites `$J/<card>.r<round>.wired.json` (`{"wired_peak_bytes", "wired_peak_gib", "samples", "ts"}`). It exits when the job PID is gone, and `fin()` also kills it, the same way as `$WD`. The hook reads the file next to `--log` (`<log minus .log>.wired.json`; override with `--wired-file`). The file is removed at job start, so a re-run never reports a stale peak. | The engine never started (early abort, review-only round), `vm_stat` failed on every sample, or the file is missing or unreadable. |

The sampler is read-only. It only runs `vm_stat`: no sysctl and no kernel writes.
It never fails the job.

### State files

| File | Purpose |
|---|---|
| `$HERMES_HOME/state/round-telemetry.jsonl` | One JSON line per round (this card). |
| `$J/<card>.r<round>.wired.json` | Wired-memory peak for one round (43h2 sampler; jobs dir `~/.hermes/handoffs/jobs`). |
| `$HERMES_HOME/state/self-tuning-shadow.jsonl` | Self-tuning shadow rows, one per build round when `self_tuning: shadow` (43h4; not the 43f `$WT/state/shadow-decisions.jsonl`). |
| `$HERMES_HOME/state/self-tuning-digest.md` | "Self-tuning recommendations" section (43h4), used only when no factory digest exists. |

Paths are resolved via `factory/selftune/paths.py` (not `factory/tuning/`).

## Per-engine cap tuner (factory-43h3)

The tuner (`factory/selftune/tuner.py`) computes per-engine prompt-token caps
from historical telemetry rows.  It is a **pure learner** — no I/O, no LLM
calls, no side effects.

### `learn()` signature

```python
learn(
    rows: Sequence[Dict[str, Any]],
    static_caps: Dict[str, int],
    min_samples: int = 5,
    pct: float = 90.0,
    margin: float = 0.10,
    window: int = 200,
) -> List[EngineRecommendation]
```

### Parameters

| Parameter | Default | Description |
|---|---|---|
| `rows` | — | Telemetry rows (schema v1 from `telemetry.py`). Only the last *window* rows are considered. |
| `static_caps` | — | **Required.** Fallback caps keyed by engine name, used when an engine has fewer than *min_samples* successful samples. Its key order is the order of the low-sample tail, and every engine listed here gets a recommendation even with no rows. |
| `min_samples` | 5 | Minimum successful samples (rows with a valid `prompt_tokens_peak`) needed to produce a learned cap. Below this, the static cap is used. |
| `pct` | 90.0 | Percentile (0–100) of successful prompt-token peaks to use. Default is p90. |
| `margin` | 0.10 | Safety margin subtracted from the percentile cap (0.10 = 10 %). |
| `window` | 200 | Only the last *window* rows are considered (rows are oldest first, as appended to `round-telemetry.jsonl`). |

### Cap computation

Row outcomes use the real telemetry vocabulary (`factory-job.sh` statuses such as
`done`, `failed engine=…`, `aborted …`; verdicts `APPROVE`, `CHANGES REQUESTED`, `NONE`):

- **OOM**: `crash_class` contains `oom`, whatever the `status`. This covers
  `"oom"` from the 43b classifier and `"… (oom)"` from `classify_failure`.
- **Success (approval)**: `verdict` is `APPROVE` (case-insensitive) and the row is not an OOM.
- Anything else (`CHANGES REQUESTED`, `NONE`, non-OOM failures) counts toward the
  total only.

For each engine with ≥ *min_samples* successful samples that carry a `prompt_tokens_peak`:

1. Collect all successful `prompt_tokens_peak` values (only rows with a valid int peak).
2. Compute the nearest-rank **p90** (configurable via *pct*).
3. Multiply by `(1 - margin)` and floor to an integer.
4. **Floor** the result to 1024 (minimum cap).
5. **Clamp** below 0.9 × the lowest OOM'd peak (if any OOMs exist for that engine):
   `cap = min(cap, floor(0.9 × lowest_oom))`.

Each `EngineRecommendation` includes:

| Field | Description |
|---|---|
| `engine` | Engine name. |
| `cap` | Recommended cap (integer tokens), or `None` when `cap_source` is `"none"`. |
| `why` | Human-readable explanation (percentile value, margin, whether the 1024 floor or the OOM clamp applied, n). |
| `n` | Number of successful samples (rows with valid peaks) used. |
| `cap_source` | `"learned"`, `"static"` (low-sample fallback), or `"none"` (low-sample and no static cap; consumers must keep their own default). |

### Ranking

Recommendations are sorted by:

1. **Approval rate** (descending) — approved rows / all rows for the engine in the window.
2. **OOM rate** (ascending) — among equal approval rates, lower OOM rates rank first.
   OOM count is based on `crash_class` alone (regardless of `prompt_tokens_peak`).
3. **Median duration** (ascending) — faster engines rank first among ties.
4. **Insufficient-sample engines** are placed last, in `static_caps` key order;
   engines not in `static_caps` come after them, by name.

### EnginePolicy interface

Three policy classes implement the `EnginePolicy` abstract base:

| Class | Description |
|---|---|
| `EnginePolicy` | Abstract base with `name`, `rank()`, and `recommend()` methods. |
| `RulesPolicy` | Default implementation. Wraps `learn()` with configurable parameters (`min_samples`, `pct`, `margin`, `window`, `static_caps`). |
| `BanditPolicy` | **Stub** — raises `NotImplementedError` on every method call. Registered nowhere; placeholder for future L1b bandit-based engine selection. |

### Example

```python
from factory.selftune.tuner import learn, RulesPolicy
from factory.selftune.telemetry import read_rows

rows = read_rows()  # from factory/selftune/telemetry.py
static = {"hermes": 8192, "strands": 16384}

recs = learn(rows, static)
for r in recs:
    print(f"{r.engine}: cap={r.cap} ({r.cap_source}) — {r.why}")

# Or via the policy interface:
policy = RulesPolicy(min_samples=10, pct=95.0, margin=0.15)
names = policy.rank(rows)  # ["strands", "hermes"]
recs = policy.recommend(rows)
```

## Self-tuning shadow + digest (factory-43h4)

### Flag semantics

`self_tuning` in `config/factory-flags.yaml`, read with
`factory.flags.self_tuning_mode(path=None)`. The previous file is backed up as
`config/factory-flags.yaml.bak-20261103-pre-selftune`.

| value | effect |
|---|---|
| `off` (default, committed) | No-op. Telemetry is not read and the tuner is not called; no shadow row, no digest. |
| `shadow` | Reads `$HERMES_HOME/state/round-telemetry.jsonl`, runs `tuner.learn()`, appends one shadow row and rewrites the digest section. The real engine and caps are **never** changed. |
| `on` | Shadow, plus the apply path (factory-49, [below](#apply-path-factory-49)): safe learned caps are put in force. **Not enabled**: flipping it live needs the maintainer's explicit approval after a shadow soak. |

Missing or unknown values are `off`.

### Runner wiring

`ops/hermes/factory-job.sh` runs, once per build round, right after the 43f
decider shadow line and before the 43e headroom preflight:

```bash
$PY -m factory.selftune --card "$card" --engine "$engine" --flags-path "$WT/config/factory-flags.yaml" || echo "SELFTUNE SHADOW rc=$? (routing unchanged) $(date)"
```

`main()` catches every exception (one `SELFTUNE SHADOW error ...` line on
stderr) and exits 0, and the shell `||` only logs a non-zero rc, so the
round's engine, caps and exit code are never affected. `--flags-path` only
selects the flag file: state always goes to `$HERMES_HOME/state` (or
`--state-dir`), never into the worktree.

### Caps in force

The "applied" cap each recommendation is compared with comes from
`digest.engine_static_caps()`, which reads the same configuration the engines
use: strands has `STRANDS_TOKEN_CAP` (default 65536, `<= 0` disables it;
factory-43d `TokenCapHook`). hermes, agy and claude have no prompt-token cap, so
they get `cap_source: "none"` until they have enough samples for a learned cap.

### Shadow log format

One JSON line per shadow round in `$HERMES_HOME/state/self-tuning-shadow.jsonl`:

```json
{
  "ts": 1793750400.0,
  "card": "factory-43h4-selftune-shadow",
  "applied_engine": "hermes",
  "mode": "shadow",
  "recommended_engine": "strands",
  "engine_matches": false,
  "recommendations": [
    {"engine": "strands", "cap": 13500, "cap_source": "learned", "applied_cap": 65536,
     "cap_delta": -52036, "would_change": true, "n": 6, "total": 7,
     "approve_rate": 0.857, "oom_rate": 0.143,
     "why": "p90=15000 * (1-10%) = 13500, n=6"},
    {"engine": "hermes", "cap": null, "cap_source": "none", "applied_cap": null,
     "cap_delta": null, "would_change": false, "n": 0, "total": 2,
     "approve_rate": 0.5, "oom_rate": 0.0,
     "why": "no cap (only 0 successful samples, need 5, no static cap)"}
  ]
}
```

| Field | Meaning |
|---|---|
| `applied_engine` | Engine the job actually runs (unchanged by this module). |
| `recommended_engine` | First engine in the tuner ranking that has a learned cap; `null` while none has enough samples. |
| `engine_matches` | `recommended_engine == applied_engine` (`null` when there is no recommendation). |
| `recommendations[]` | One per engine, in tuner ranking order. `cap`, `cap_source`, `n` and `why` come from `learn()`. `applied_cap` is the cap in force (`null` = none). `cap_delta` is `cap - applied_cap` (`null` if either is missing). `would_change` is true when a learned cap differs from the cap in force. `total`, `approve_rate` and `oom_rate` cover the same 200-row window and use the tuner's outcome rules; rates are `null` when `total` is 0. |

A write error is swallowed: the round never fails because of the log.

### Digest section

The "Self-tuning recommendations" section goes into the factory digest if one
exists (`$FACTORY_DIGEST`, else `$HERMES_HOME/state/factory-digest.md`).
Today there is none, so it goes to `$HERMES_HOME/state/self-tuning-digest.md`.
The section is **replaced in place**, and every other section of the file is
kept. Each shadow round refreshes it. Example:

```markdown
## Self-tuning recommendations

Shadow only: nothing below is applied (`self_tuning: shadow`).

**Engine preference**: strands
(low-sample, unranked: hermes)

| engine | cap | source | in force | n | approve | OOM | why |
|---|---|---|---|---|---|---|---|
| strands | 13500 | learned | 65536 | 6 | 86% (6/7) | 14% (1/7) | p90=15000 * (1-10%) = 13500, n=6 |
| hermes | - | none | none | 0 | 50% (1/2) | 0% (0/2) | no cap (only 0 successful samples, need 5, no static cap) |
```

The engine preference lists the engines with a learned cap, ordered by approve
rate (descending), then OOM rate (ascending), then median duration (ascending).
Low-sample engines are listed separately, unranked.

### Digest CLI

```bash
python -m factory.selftune digest [--state-dir DIR]
```

This writes the section from all telemetry and prints the path. It is a manual
command, so it **ignores the `self_tuning` flag**, and it never changes any
engine or cap. It sends no webhook and uses no network. The shadow form is
`python -m factory.selftune --card C --engine E [--flags-path F] [--state-dir D]`.

## Apply path (factory-49)

Code: `factory/selftune/apply.py`. Runs only with `self_tuning: on`; the
committed flag stays `off` and the live flag stays `shadow` until the maintainer
approves the flip after a soak. With `shadow` (or `off`) nothing below runs:
no applied state, no audit line, the `caps` command prints nothing.

### What is applied

Per round, `python -m factory.selftune --card C --engine E` (the shadow line)
also calls `run_selftune_apply()` with the same `learn()` output:

- Only **learned** caps for engines with an enforced prompt-token cap are
  applicable. Today that is strands (`STRANDS_TOKEN_CAP`). Static / none
  recommendations and uncapped engines (hermes, agy, claude) are left alone,
  and nothing is imposed when the static cap is disabled (`<= 0`).
- **Bounds**: an int with `1024 <= cap <= min(static cap, 131072)`. The tuner
  may tighten the cap (more headroom), never raise it above the static cap.
- **Floor**: a tuned cap is never below `max(1024, 50% of the static cap)`
  (`cap_floor()`); a learned cap between 1024 and that floor is clamped *up* to
  it (looser is the safe direction).
- **No ratchet**: once a tuned cap is in force, `TokenCapHook` trims prompts
  to it, so later telemetry peaks are censored at the cap and `learn()` would
  return ~0.9x of it every cycle, shrinking toward 1024. So a learned cap
  *below* the (still valid) cap in force is not applied: the current cap is
  held. It may rise back toward the static cap; a lower cap needs a rollback
  to static first (fresh uncensored telemetry).
- **Refusal**: one unsafe value refuses the whole batch. The applied state is
  removed (static caps again), the rollback is audited, and
  `SELFTUNE APPLY refused (...)` goes to stderr. Any other error (state write,
  telemetry read) also rolls back and prints `SELFTUNE APPLY error (...)`; the
  round never fails.
- Safe caps are written atomically to `$HERMES_HOME/state/self-tuning-applied.json`
  (`{"v", "ts", "card", "engine", "caps", "baseline"}`).

The shadow row gets `"mode": "on"` and `tuned_caps` (the caps in force, `{}` =
static), and the digest names the tuned caps instead of "Shadow only".

### Engine side

`factory-job.sh` runs, right after the shadow line:

```bash
stc=$($PY -m factory.selftune caps --engine "$engine" --flags-path "$WT/config/factory-flags.yaml" 2>/dev/null) || stc=""; case "$stc" in STRANDS_TOKEN_CAP=*[!0-9]*|STRANDS_TOKEN_CAP=) ;; STRANDS_TOKEN_CAP=[0-9]*) export "$stc"; echo "SELFTUNE APPLY engine=$engine $stc $(date)";; esac
```

`caps` (`effective_caps()`) prints `STRANDS_TOKEN_CAP=N` only when the flag is
`on` **now** and the stored cap still passes the bounds against the current
static cap; otherwise it prints nothing and the engine keeps its static cap. The
export only lives for that round's job process, and only an all-digit value
is exported (anything else, e.g. a stray second line, is ignored).

### Audit log

`$HERMES_HOME/state/self-tuning-apply-audit.jsonl`, one line per action:

| `action` | fields |
|---|---|
| `apply` | `caps`, `previous` (caps before), `baseline`, `why`, `held` (learned caps not applied by the no-ratchet rule) |
| `rollback` | `reason` (`refused: ...`, `no learned caps`, `error: ...`, `manual`), `removed`, `previous` |

All lines carry `ts`, `card`, `engine`. An `apply` line is written only when
the caps in force change, not every round.

### Rollback (instant)

- Set `self_tuning: shadow` in `config/factory-flags.yaml`. The next round's
  `caps` prints nothing, so the engines use their static caps. Nothing else
  needs undoing. **This is the lasting rollback.**
- `python -m factory.selftune rollback` removes the applied state and audits
  it, but while the flag is still `on` the next round re-applies the learned
  caps, so it only lasts one round (useful to reset a held cap; not a substitute
  for the flag change).

### Hold

The flag flip is human ops: the maintainer must explicitly approve `self_tuning: on`
after the shadow soak. the maintainer approved it (16 Nov 2026) on condition that the
exit criteria pass, a backup exists, and both a one-command rollback and an
auto-rollback exist; factory-68 (below) implements those conditions.

## Flip, rollback and auto-rollback (factory-68)

`python -m factory.selftune.flip` (`factory/selftune/flip.py`):

| command | effect |
|---|---|
| `check --flags-path F [--tests-rc N]` | Evaluates the exit criteria, writes a report, changes nothing (rc 0 pass / 1 not met). |
| `flip --flags-path F [--tests-rc N] [--clear-marker]` | Exit criteria, then a backup to `$HERMES_HOME/backups/`, then `self_tuning: on`, then a report. If a criterion fails it refuses (rc 1): no backup, no edit. |
| `rollback --flags-path F [--to shadow\|off]` | One-command rollback: writes the durable marker, removes the applied caps, sets the flag, and writes a report. |
| `health --card C --engine E ...` | Per-round auto-rollback hook (`selftune_health` in `fin()` of `ops/hermes/factory-job.sh`, every exit path). |

Without `--tests-rc`, `check` and `flip` run the self-tuning tests themselves.

Exit criteria (all required):

1. The flag is `shadow`. Because of this, running `flip` again once the flag is `on` is refused.
2. There is no rollback marker, unless you pass `--clear-marker`.
3. The shadow log has at least 10 rows.
4. `round-telemetry.jsonl` has at least 10 rows. Both minimums are twice the tuner's 5-sample minimum.
5. `tuner.learn()` produces at least one learned cap for an engine whose cap is enforced, and `apply.validate_recommendations()` accepts the batch. This rejects caps such as `cap=0`.
6. The self-tuning tests pass.

**Durable marker** `$HERMES_HOME/state/self-tuning.disabled`: each job reads the
flag from its own worktree, which is checked out from main. A rollback
therefore can't rely on a flags edit reaching every worktree. While the marker
exists, `apply.effective_mode()` reads `on` as `shadow`, so no tuned cap is
applied or exported anywhere. Only `flip --clear-marker` removes it.

**Auto-rollback** (`health`): it does nothing unless the effective mode is
`on`. It rolls back (rc 11: marker, applied caps removed, audit line, report)
in two cases:

- A round fails (status `failed*` or `aborted*`, or engine rc ≠ 0) for an
  engine that ran under a tuned cap. Rounds on a static cap say nothing about
  tuning, so they are ignored. A CHANGES REQUESTED verdict is not a failed
  round.
- The health check fails: the applied state is unreadable, or a stored cap
  fails `check_cap`.

`health` never edits the worktree flags file, because that edit would leak
into the card's branch. Its report asks you to commit `self_tuning: shadow` on
main.

