# QLoRA Fine-Tuning of the Served Base Model on Review/Fix Pairs (Cards 38, 40)

## Overview

This module provides a weekly overnight QLoRA fine-tuning pipeline for
the base model the host serves on :8000 (configured, not hard-coded; see
[Base model and settings](#base-model-and-settings)) on review/fix pairs exported by factory-37.

**Everything runs local on the Mac with `mlx-lm`; $0, no cloud.**

## Enabling the Flag

Edit `config/factory-flags.yaml` and set:

```yaml
qwen_lora: on
```

The flag defaults to `off`.  It must be explicitly enabled before any
training job will run.  Changing a flag to non-off requires the maintainer's
approval (per the factory-flags design).

## How It Works

### 1. Data

The pipeline reads review/fix pairs from the dataset exported by
factory-37 (`$KB_MEMORY_ROOT/datasets/review-fix-<date>.jsonl`; `$KB_MEMORY_ROOT` is an external KB directory outside this repo, default set in `factory/external_names.py`).
Since factory-41 the pairs are a factory review (`<card>.r<N>.review.md`
in `$HERMES_HOME/handoffs/jobs`) plus the next round's fix
(`<card>.r<N+1>.pr.diff`, else the card's git commits for that round, else
the card's merged GitHub PR diff). History is harvested once, after
factory-41 merges, by `python -m factory.memory.dreaming.job --backfill`
(roughly 70–100 usable pairs were estimated on 2026-11-01; the real count
comes from that run's report). After that, the nightly dreaming run adds
new pairs. Pairs with
class-P personal data, approvals and non-factory cards are left out, and
nothing is padded or synthesized, so `min_pairs` (30, in `config/lora.yaml`) is reached only
through ongoing nightly collection. See
[memory-dreaming.md](memory-dreaming.md#review--fix-sources).
Pairs are:

1. **Deduped** by (review, fix) hash.
2. **Converted** to chat format (system + user + assistant messages).
3. **Split** into train (80%), validation (20%), and a fixed held-out
   set (persisted under `datasets/heldout-ids.json`) that is **never trained on** across runs.

### 2. Training

A QLoRA adapter is trained on the 4-bit base model:

- **Base model**: read from config at run time, never from code (see
  [Base model and settings](#base-model-and-settings)); it is whichever model `:8000` serves.
- **Rank**: 16 (configurable)
- **Target modules**: q_proj, v_proj, k_proj, o_proj, gate_proj, up_proj, down_proj
- **Layers tuned**: top 4 layers (ladder rung `r0-default`)
- **Learning rate**: 2e-4
- **Iterations**: 100
- **Batch size**: 1
- **Max sequence length**: 768 tokens, always written to `lora_config.yaml`
  (`mlx_lm.lora` otherwise defaults to 2048)
- **Gradient checkpointing**: enabled on every rung

Training configuration is stored in `~/.cache/factory-lora/adapters/<adapter-id>/`.

#### Fitting beside :8000 (factory-99)

Training runs in a second process that loads a second copy of the same
35B-A3B 4-bit model while Rapid-MLX keeps serving it on :8000. **:8000 stays
up.** Nothing in the job kills, unloads, stops or restarts it to make room,
and a retry never frees :8000.

On 26 Nov 2026 at 8:47 PM PT, `adapter-20261126-1` (batch 4, 8 layers, the
implicit 2048 tokens) failed at the first `mx.eval` with
`[METAL] ... Insufficient Memory (kIOGPUCommandBufferCallbackErrorOutOfMemory)`.
At the time :8000's footprint was 21 GB, 20 GB of it IOAccelerator (GPU),
against a Metal ceiling of `iogpu.wired_limit_mb` = 49152 MB.

**Ladder** (`factory/tuning/gpu_fit.py` `LADDER`). Every rung uses batch 1
with grad checkpointing on. The estimated peaks below use the 26 Nov
figures: 48.0 GiB ceiling, 20.0 GiB on :8000, which leaves 28.0 GiB, and
26.0 GiB after the 2 GiB margin. Weights are taken as 19.3 GiB.

| Rung | Layers | Max seq | Rank | Iters | Est. peak | Quality note |
|---|---|---|---|---|---|---|
| 26 Nov run (old default) | 8 | 2048 | 16 | 100 | 48.3 GiB | Did not fit (the OOM) |
| `r0-default` | 4 | 768 | 16 | 100 | 25.1 GiB | Pairs longer than 768 tokens are truncated |
| `r1-2layers` | 2 | 768 | 16 | 100 | 24.0 GiB | About half of r0's adapter capacity |
| `r2-2layers-seq512` | 2 | 512 | 16 | 100 | 23.3 GiB | Long pairs lose more of their fix text |
| `r3-smallest` | 1 | 512 | 8 | 100 | 22.5 GiB | Weaker adapter. It must still beat :8000 by the promotion margin to be kept |

`r0-default` leaves about 0.9 GiB beyond the margin. If :8000 holds 21 GiB,
pre-flight drops to `r1-2layers`. The estimate is the sum of these terms:

- base weights: safetensors bytes in the HF cache, or else the :8000 GPU figure;
- LoRA state: fp32 A/B, gradient and two Adam moments on every attention and
  expert projection of the trained layers;
- logits: batch × seq × vocab × ~10 bytes;
- activations;
- a fixed 1.5 GiB plus 10 % for overhead.

The constants are conservative and calibrated only against the one measured
OOM. Before relying on a rung, run the dry-run on the host and read its terms.

**Pre-flight** (before every rung, measured fresh, read-only):

- ceiling: `sysctl iogpu.wired_limit_mb`; 0 means 75 % of RAM;
- :8000's GPU footprint: `lsof` gives the listening pid, then `footprint <pid>`
  gives its IOAccelerator rows;
- host GPU in use: `ioreg -c IOAccelerator` "In use system memory". The larger
  of this and the :8000 figure counts as used.

A rung trains only if its estimated peak plus the margin fits under
ceiling − used. If no rung fits, the job skips cleanly: it logs the reason,
writes the report, exits 0, leaves the pair counter unreset, and never starts
`mlx_lm.lora`. The pre-flight fails closed: no listener on :8000, a missing
IOAccelerator row, an unknown ceiling or an unknown weights size all mean
skip, not train. `memory_admission.metal_headroom_mb` (wired pages) is not
used, because it read about 43 GB free while :8000 held 20 GB of GPU memory.
`FUSE_MIN_FREE_GB` measures disk, not GPU.

**Retry after OOM.** If `mlx_lm.lora` dies with a Metal OOM, the job deletes
any partial `*adapters.safetensors`, then re-runs the pre-flight and training
at the next rung down. If every rung OOMs or fails pre-flight, it skips with
`training failed: Metal OOM on every ladder rung …` or
`pre-flight: no ladder rung fits …`. Other trainer errors are not retried.

**Pause.** The job holds `factory/runner/lora_pause.py`
(`$HERMES_HOME/logs/lora-state/training-pause.json`, or
`$FACTORY_LORA_PAUSE_FILE`) from just before the first pre-flight, for the
whole ladder **and, since factory-100, through fuse, candidate serve, eval and
candidate stop**. It is released only after the candidate has been stopped (or
a failed serve/eval has cleaned up). It is released in a `finally`, so the
pause ends on success, skip and failure alike. Promotion runs after the
release. Before factory-100 the pause ended right after training, so a kanban
tick could start a factory job, or race the idle check, while the candidate
was being fused and served. While the pause is held:

- the factory-metrics collector (`python -m factory.metrics.collector refresh`,
  the dashboard's background refresh) exits 0 and leaves the snapshot as it was;
- `memory_degrade tick` returns 6, so the orchestrator starts nothing;
- `memory_degrade gate`, factory-job.sh's entry gate, defers new rounds
  (`deferred: memory paused`) and records them as pending. They are
  re-queued when the pause is released.

The job waits up to 60 s for a collector refresh that was already running,
and re-checks that the factory is idle after taking the pause. The Hermes
dashboard process and the MLX server keep running. The pause counts only
while its owner pid is alive and for at most 6 h. These checks run before
the `memory_degrade` flag is read, and a broken pause file never blocks
rounds.

### 3. Weekly Cron Job

The Hermes cron job (`ops/tuning/lora-cron.sh`) runs only when **all**
of the following are true:

1. `qwen_lora` flag is `on` in `config/factory-flags.yaml`.
2. At least **`min_pairs` new review/fix pairs** (30 in `config/lora.yaml`) since the last training
   (tracked in `datasets/manifest.json`).
3. The factory is **idle** (no active rounds, no `fj-` crons, no
   running status files, and dreaming is not actually running — a live
   process or lock — and the clock is outside the 03:00–05:30 PT
   dreaming window). An enabled dreaming cron schedule
   (`external_names.DREAMING_CRON_NAME`) alone does not count as busy.
4. `:8000` is serving the configured base and the trainer's `mlx_lm` can load it.
5. **The model server is doing no work** (no request in flight; an open idle socket does not
   count). The check is the one shared idle probe, `server_restart.busy_reason`, also used by
   `guarded_stop`. It first asks the server: `GET :8000/v1/status` busy when `num_running +
   num_waiting > 0` or `status` is not idle; when that answers, sockets are not looked at (the
   gateway that launched the job may keep an idle keep-alive to `:8000`). Without that signal
   (a different server), established client sockets on `:8000` and `:18000` count, except those
   of this run, its descendants and its ancestors (the gateway or shell that launched it).
   Two clean samples, 3 s apart, are needed; the skip reason says how many requests are running
   or waiting, or names the connected processes. If neither the signal nor `lsof`/`ps` can be
   read, the run skips (fails closed). The skip starts with `factory is not idle`, so the run
   exits 2 (retry).
6. **Enough free memory:** available memory (free + inactive + speculative + purgeable, from
   `vm_stat`) is at least `min_free_mem_gb` (16 GB in `config/lora.yaml`). Below it, when
   memory is the only shortfall and `:8000` serves the base being trained, the run may free
   `:8000`, but only through `guarded_stop` / `guarded_start` in
   `factory/model/server_restart.py` and under the same guards as the automatic restart
   ([oom-guard.md](oom-guard.md#guarded-automatic-restart-of-the-8000-model-server)):
   - `guarded_stop` (inside the collector / factory-job pause) refuses when restarts are off
     (`FACTORY_MODEL_RESTART=off`), Hermes maintenance runs, the 3 h automatic-restart limit
     is not over, a request is in flight on `:8000` or `:18000`, or a local-engine round
     runs. Then the run skips cleanly with one line,
     `could not free :8000 (<reason>); :8000 left running`, and `:8000` is not touched.
   - After the stop, available memory is measured again; still below the floor, `:8000` is
     restored and the run skips with the measured and required figures.
   - Training runs, and `guarded_start` ALWAYS runs afterwards (`finally`), also when training
     fails, raises, or the job gets SIGTERM or SIGINT. It is never refused, bootstraps the same
     plist, verifies `/v1/models` plus a one-token chat on `:8000` and `:18000`, and rolls back
     to the last-known-good plist and escalates on failure. The report states the stop and the
     restore outcome (restarted, rolled-back or failed); a failed restore says `:8000` needs
     the owner and the candidate is not evaluated.
   - `:8000` is back before the candidate is served or anything is evaluated, so two models
     are never hosted at once. A stop and its start count as one automatic restart.
   Otherwise (the base is not what `:8000` serves) the run skips with the measured and required
   numbers and `:8000` left running. `--eval-only` never stops `:8000`.

Gates 5 and 6 are checked once, at start; a job or request that arrives later does not abort
training. A Metal OOM during training (after every ladder rung) is recorded as a skipped run
with its reason. Otherwise, the job logs a skip reason and exits 0 (no retry needed).

**Recorded outcome.** Every weekly run, a skip included, appends to the day's
`reports/lora-<date>.md` and writes `last_run` (`at`, `result` = skipped / trained /
promoted, `reason`, `adapter_id`) into `lora-serving-state.json`. At start the run also
writes the served base (`base_model_id`) and `active_adapter` (the served adapter id, or
`null`) there. `python -m factory.tuning.job --write-state-only` writes just that state,
without training. The dashboard's LoRA section shows the base model, the cron state,
pairs since last training versus the gate, the last run's result and reason, and the
latest eval. It makes no new network calls; when the state file is missing it says so
and points at `--write-state-only`.

**Ignore self, not factory work (factory-100).** On 27 Nov 2026 the weekly
run trained `adapter-20261127-1` (7:49–8:01 AM PT), then reported `Candidate
not served: factory is not idle` with no factory job running. The pause had
already been released, and the idle check ran from inside the in-flight cron
`16583f8854d4`. It does not exclude that run, and it fails closed when
`hermes cron list` fails. A nested `hermes cron list` inside `hermes cron run`
is the likely cause. Every idle check the job makes now ignores **only this
LoRA run**: the opening gate, the re-check after the pause, both
`serve_candidate` checks, `--eval-only` and the dry-run
(`is_factory_idle(exclude_self=True)`):

- Processes: the job's own pid, everything it started, and each ancestor
  whose command line belongs to the run (`16583f8854d4`, `qwen-lora-weekly`,
  `lora-cron-wrapper.sh`, `lora-cron.sh`, `factory.tuning.job`). Ancestors are
  excluded one at a time, never with their other children, so a sibling
  `factory-job.sh` under the same Hermes gateway still counts. An ancestor
  that is itself a `factory-job.sh` / strands / agy process is never excluded.
  Other people's `hermes chat`, agy and strands sessions still count.
- Crons: the weekly cron's own id and name are ignored. If `hermes cron list`
  fails, it is retried once and then read from `$HERMES_HOME/cron/jobs.json`
  (only id / name / enabled / paused / state are read). If both fail, the
  check still fails closed.
- Still busy: a live `factory-job.sh`, any enabled `fj-` cron, a
  `jobs/*.status` starting with `running` / `started` / `failed engine=`, and
  live dreaming (process, lock, or the 03:00–05:30 PT window).

`serve_candidate` now names the reason: `factory is not idle: <reason>`.
Other callers of the orchestrator probes (tick, dreaming, coder fallback) are
unchanged.

To register the weekly Hermes cron (Saturday ~01:00 PT; do not register until approved):

Following this repo's Hermes cron convention (see `ops/tuning/registration-template.md` and the KB sweep cron pattern), the script must be a bare filename in `~/.hermes/scripts/` run with `--no-agent`:

```bash
cp ops/tuning/lora-cron-wrapper.sh ~/.hermes/scripts/
hermes cron create \
  --name "qwen-lora-weekly" \
  --cron "0 1 * * 6" \
  --no-agent \
  --script "lora-cron-wrapper.sh" \
  --deliver local
```

**Import fix (factory-66).** Hermes runs cron scripts from its own working
directory, so the old `python -m factory.tuning.job` failed with
`ModuleNotFoundError: factory` (last on 15 Nov 2026, 2:00 AM PST).
`lora-cron.sh` now finds the repo (its own checkout, else `$FACTORY_ROOT`,
else `~/code/local-llm-software-factory`), `cd`s there, prepends it to
`PYTHONPATH`, and checks `import factory.tuning.job` before anything else
(exit 1 with the error if that still fails). The installed wrapper only
`exec`s the repo's `lora-cron.sh`, so the fix needs no re-copy.

**Dry-run.** Checks the import, the gates (flag, idle, new pairs vs `min_pairs`,
datasets, `mlx_lm`), probes :8000 and `lora-candidate` (`/v1/models` only),
and reads the serving / promotion / factory-54 gate state. Its **GPU fit**
section (factory-99) reports the Metal ceiling, :8000's pid and IOAccelerator
footprint, host GPU in use, free memory, the margin, the source of the
weights size, each rung's estimated peak by term, and a `FIT` / `NO FIT` /
`UNKNOWN, fail closed` verdict. Anything that could not be measured is listed
as a `GAP` and never filled in with a guess. A no-fit makes the overall
verdict `would skip (pre-flight)`. The dry-run writes
`$HERMES_HOME/handoffs/reports/<stamp>-qwen-lora-dry-run.md` and changes
nothing else: no `mlx_lm.lora`, no fuse, no candidate server, no serving
change, no promotion, no manifest reset and no pause.

```bash
bash ops/tuning/lora-cron.sh --dry-run
LORA_DRY_RUN=1 bash ~/.hermes/scripts/lora-cron-wrapper.sh   # argument-less wrapper
# GPU fit only (exit 0 fit, 1 no fit / not measurable):
cd ~/code/local-llm-software-factory && ~/.venvs/factory/bin/python -m factory.tuning.job fit-check
```

Run one of these on the host before the next weekly job to confirm the
defaults fit beside :8000.

### 4. Evaluation (candidate on a second port)

Rapid-MLX (0.15.7) has no `--adapter-path`, so nothing serves a raw adapter.
Instead the job (factory-40) evaluates a **fused candidate**:

1. **Fuse.** `mlx_lm.fuse --model <base> --adapter-path <adapter> --save-path
   <fused-dir>/<adapter-id>.partial` builds a separate copy under
   `~/.cache/factory-lora/fused/<adapter-id>` (`FACTORY_LORA_FUSED_MODELS_DIR`).
   The base model is never written to: a target that overlaps the base model's
   HF cache directory is refused. It fails closed if less than 40 GB is free
   (`FACTORY_LORA_FUSE_MIN_FREE_GB`). The `.partial` directory is renamed into
   place, with a `.fused-ok` marker, only after a successful fuse, and removed
   on failure. A marked copy is reused; an unmarked one is rebuilt.
2. **Serve.** Rapid-MLX serves the fused copy on **127.0.0.1:8001**, the
   `lora-candidate` route in `config/model-endpoints.yaml` (override with
   `FACTORY_LORA_CANDIDATE_PORT`; :8000 is refused). It runs as its own
   LaunchAgent (`com.example.rapidmlx.candidate`, `KeepAlive` false), while
   :8000 keeps serving. It starts only when the factory is idle (checked
   before the fuse and again before launch), and not if something already
   answers on the candidate port. That server wasn't started by the job, so
   it is left alone. The job waits until the candidate's `/v1/models` lists a
   model (`FACTORY_LORA_CANDIDATE_TIMEOUT_S`, default 900 s). It stops
   waiting early if the process exits.
3. **Benchmark both endpoints.** The same benchmark is scored against :8000
   (whatever it serves now) and against the candidate:
   - **Canary cards** (`bench/canary-cards`, the default): each class-O
     card's spec is sent to the endpoint in one request. The returned
     `# file: <name>.py` blocks are written to a temp dir, and the card passes
     if `pytest` passes there. The score is the pass rate.
   - **JSONL** (`benchmark_path`, chat or review/fix records): the reply is
     compared with the reference answer.
4. **Held-out set.** The 50 held-out pairs, never trained on, are scored the
   same way against both endpoints.
5. **Stop.** The candidate LaunchAgent is always booted out afterwards. If
   launchd still has it loaded, the report says so.

Scoring compares only the generated text with the reference. It never reads
a number out of the model's output.

**A missing score is an eval error, never 0.0.** Both arms go through the
same scorer with the same settings (`eval_*` in `config/lora.yaml`): per-request
timeout (`eval_request_timeout_s`, 600 s), reply budget (`eval_max_tokens`,
4096, room for a reasoning model to think and then answer), retries for a
failed request (`eval_retries`, 1), and one unscored warm-up request per arm
(`eval_warmup`) so a freshly loaded candidate is not scored cold. `<think>`
blocks are stripped before scoring. Each item is either scorable or counted
under a reason: `request failed (<error>)`, `empty reply`, `reasoning-only
reply` (the reply budget ran out while the model was still reasoning),
`truncated at eval_max_tokens (no stop token)` (the reply was cut off at the
cap, `finish_reason: length`; its code or fix is incomplete),
`unparsable reply (no # file: block)` or `test runner failed` (canary pytest
timed out or could not start). A canary card whose tests run and fail is a
real fail (0 for that card).

A server that does not answer does not hold the training pause for hours:
if an arm's warm-up request is not answered, or after
`eval_max_consecutive_failures` (3) unanswered requests in a row, the arm's
remaining items are not sent and are counted as `not sent: ...`. Only
requests that got no reply count toward that limit; an empty, reasoning-only
or truncated reply came back and does not.

**Fused copies carry the base's stop config (guard).** After `mlx_lm.fuse`
(and when a finished fused copy is reused), the base model's
`generation_config.json`, `tokenizer_config.json`, `special_tokens_map.json`
and `chat_template.jinja` are copied over the fused copy and `config.json`'s
`eos_token_id` is set to the base's. A LoRA changes weights only, so this is
a no-op when the fuse kept them, which it did in the 2026-12-14 run.

**Runaway replies (2026-12-14, cause not yet found).** In that run the
candidate answered every request but never emitted its stop token: every
reply ran to the token cap. Its stop config matched the base's (same
`eos_token_id` 200006, same tokenizer config and chat template) and the
server loaded the same stop token for both models, so the cause is in the
fused weights: what the adapter learned or how it was fused. One unchecked
lead is whether the training examples end assistant turns with the stop
token, or mask it so the model never learns to emit it. Until that is found,
such a candidate gives an eval error (`truncated ...`), not a 0.0 score, and
re-scoring that adapter with `--eval-only` is expected to give the same eval
error rather than real scores.

An arm is scored over its scorable items only, and only when at least
`eval_min_ok_share` (0.8) of them produced a scorable reply. Otherwise it has
no score and the eval is an **eval error** with the reason. The same applies
when the candidate can't be fused, started or reached, when no benchmark is
configured, or when the eval itself raises (the candidate is still stopped).
On an eval error:

- the eval record says `"eval": "error"`, with `eval_error` set and
  `beats_baseline` false, and the failed arm's score is `null`;
- the reports say `eval error: <reason>` instead of scores (not a regression,
  not 0.0), with `n_ok/n_total` for every arm;
- the adapter is not promoted, the L4 gate records eval `error` (separate from
  `failed`), `last_run` is `eval_error`, and the job exits 1 so the run is
  flagged for a retry with `--eval-only`.

Every eval record and report lists `n_ok/n_total` per arm (`counts`).

#### Evaluate an already-trained adapter: `--eval-only` (factory-100)

An adapter that was trained but never evaluated can be finished without
retraining. The immediate case is `adapter-20261127-1`.

```bash
bash ops/tuning/lora-cron.sh --eval-only adapter-20261127-1
LORA_EVAL_ONLY=adapter-20261127-1 bash ~/.hermes/scripts/lora-cron-wrapper.sh   # argument-less wrapper
cd ~/code/local-llm-software-factory && ~/.venvs/factory/bin/python -m factory.tuning.job --eval-only adapter-20261127-1
```

The command:

1. Checks the id (`adapter-YYYYMMDD-N`), that
   `$FACTORY_LORA_ADAPTERS_DIR/<id>/` holds `*adapters.safetensors`, that
   `qwen_lora` is `on`, and that the factory is idle, using the same
   self-excluding check as the weekly run.
2. Takes the pause.
3. Fuses if there is no `.fused-ok` copy yet, serves the candidate on the
   lora-candidate port, and scores it against whatever :8000 serves now. The
   benchmark is the same as the weekly run's. The held-out set is
   `datasets/heldout-<adapter date>.jsonl`, or else the newest
   `heldout-*.jsonl`.
4. Stops the candidate and releases the pause.
5. Records the eval in `reports/lora-evals/<id>.json`.
6. Decides under the weekly run's rules: `PROMOTION_MARGIN` 0.05, no
   benchmark regression, a recorded win, and `FACTORY_LORA_STANDING_APPROVAL`
   for the first promotion (else notify only). Promotion goes through
   `promote-adapter.sh`, followed by the auto-rollback guard.

It never runs `mlx_lm.lora`, never checks the pair count, never resets the
manifest and never stops :8000. It scores through the same function and
`eval_*` settings as the weekly run. If the fused copy was removed (as it is
after an eval that did not keep it), step 3 fuses it again. To re-score an
adapter whose weekly eval was an eval error:

```bash
python -m factory.tuning.job --eval-only <adapter-id>
```

If the eval misses the margin or is an eval error, nothing is promoted,
:8000 keeps what it serves, and the fused copy is removed. Reports go to `reports/lora-<date>.md` and
`$HERMES_HOME/handoffs/reports/<stamp>-qwen-lora-eval-only.md`.

Exit codes: 0 = evaluated (promoted or not); 1 = invalid id, missing adapter
or weights, flag off, or eval error; 2 = factory busy (retry later). A dry-run
(`--dry-run` / `LORA_DRY_RUN=1`) takes precedence over `LORA_EVAL_ONLY` and
never evaluates.

### 5. Promotion Decision

An adapter is promoted only if:

1. The eval is not an **eval error**, and both arms have a **real benchmark
   score** (`n/a` or 0.0 refuses).
2. **No regression** on the benchmark (candidate score ≥ base score).
3. **Clear win** on the held-out set (candidate ≥ base × (1 + margin)).
   The margin is `PROMOTION_MARGIN` (0.05) or `FACTORY_LORA_PROMOTION_MARGIN`.
   With no held-out score the benchmark margin is used. 0.0 vs 0.0 is never
   a win.

If the first real promotion passes these checks, the pipeline stops at
**"candidate ready"**, keeps the fused copy and notifies the maintainer via
`factory-report.sh`. No automatic promotion occurs; the maintainer must explicitly
approve. Subsequent promotions (after at least one prior promotion exists)
are automatic if the criteria are met. A candidate that is not kept has its
fused copy deleted (about 20 GB).

**Standing approval (factory-54 / factory-66).** the maintainer approved first LoRA
promotion as standing on 26 Nov 2026 at 11:05 AM PT (earlier L4 note 16 Nov
2026, 10:16–10:17 PM PST), only if the recorded eval beats the baseline by
the promotion margin (0.05) and with auto-rollback on regression or a failed
health check. With `FACTORY_LORA_STANDING_APPROVAL=1` (set by
`lora-cron-wrapper.sh`; takes effect once the wrapper is re-copied to
`~/.hermes/scripts/`) a first promotion that passes the checks above is
promoted instead of stopping at "candidate ready". Set it to `0` (or `off`)
for report only: the eval is recorded and reported, nothing is promoted (not
even a later promotion), and the winning fused copy is kept so a manual
`promote-adapter.sh` can still serve it. Unset keeps the manual first-promote
step. Training still waits for `min_pairs` (30 in `config/lora.yaml`) new pairs.

### 6. Recorded eval gate (factory-66)

Every candidate eval is recorded to
`$KB_MEMORY_ROOT/reports/lora-evals/<adapter-id>.json` (benchmark and held-out
scores for baseline and candidate, margin, decision, `beats_baseline`).
`promote-adapter.sh` refuses, **even with `--force`**, an adapter that has no
recorded eval, whose eval did not beat the baseline (including no benchmark
win), or that was rolled back. Check one by hand:

```bash
python -m factory.tuning.job eval-ok <adapter-id>
```

The weekly run also writes
`$HERMES_HOME/handoffs/reports/<stamp>-qwen-lora-weekly.md` (eval numbers,
decision, promotion, rollback, factory-54 gate).

**factory-54 (first promote).** `lora-promotion-state.json` keeps an
`l4_gate` entry. factory-54 must not promote if the latest factory-66 eval
failed or was an eval error (`eval: "error"`, no valid score), or if
factory-66 already promoted (this stays set after a rollback):

```bash
python -m factory.tuning.job gate-status   # {"may_promote": ..., "reason": ...}
```

### 7. Auto-rollback guard (factory-66)

`python -m factory.tuning.job guard [--health-only]` acts only when
`lora-serving-state.json` says :8000 serves a fused adapter. It runs
`rollback-adapter.sh` (stops any `lora-candidate` server, puts :8000 back on
the base model) if any of these hold:

- :8000 `/v1/models` does not answer (health check);
- the adapter has no passing eval record;
- (full mode) the live benchmark on :8000 is below the recorded baseline, or
  can't be scored (fails closed);
- (after a promotion by the job) the chat smoke check fails: a few fixed
  prompts ("Say hi.", a short Python function) each need a real final
  answer, no leaked reasoning or think tags, `finish_reason: stop`, and an
  on-topic reply (`chat_check` in `factory/tuning/job.py`).

It runs in full mode right after each promotion, and health-only at the
start of every weekly run. After a rollback the job checks `:8000` health
and notes it in the report. A rollback is appended to `rollbacks` in
`lora-promotion-state.json`, marks the eval record `rolled_back` (so the
adapter is never re-promoted), and writes
`$HERMES_HOME/handoffs/reports/<stamp>-l4-auto-rollback.md`. Exit codes:
0 ok or nothing to guard, 3 rolled back, 1 rollback failed.

### 8. Closing check-in

Every weekly run and every `--eval-only` run (skips and crashes included)
ends with exactly one check-in through the deployed check-in script, in plain
language: base vs adapter benchmark and held-out scores, the result
(promoted, kept the base model, report only, rolled back, rollback failed)
and `:8000` health. The same line is appended under `## Result` in
`$KB_MEMORY_ROOT/reports/lora-<date>.md`. No outside watcher is needed.

The LORA PAUSE (`factory/runner/lora_pause.py`) is always lifted: the job
releases it in a `finally`, SIGTERM is turned into a normal exit so that
`finally` runs, and `lora-cron.sh` has an EXIT trap that runs
`python -m factory.runner.lora_pause release-stale` (releases a pause whose
owner process is gone; a live owner's pause is never touched).

## Approving Promotion

When a candidate adapter is ready, the maintainer is notified via the factory
report.  To approve and promote:

```bash
bash ops/tuning/promote-adapter.sh <adapter-id>
```

For the first promotion, this script will stop at "candidate ready"
and wait for explicit approval.  To force a first promotion:

```bash
bash ops/tuning/promote-adapter.sh --force <adapter-id>
```

Promotion switches :8000 to the fused copy. It uses the shared helpers in
`ops/tuning/serve-lib.sh`:

1. Finds the `rapid-mlx` binary **the LaunchAgent runs**. It checks
   `$RAPID_MLX_BIN`, then the binary named in the plist, then
   `~/.local/bin/rapid-mlx`, and not `PATH`, because launchd's PATH is
   minimal. If the binary is missing, it **fails closed before touching the
   plist**.
2. Uses the fused copy the job evaluated. If there is none, it builds one
   with `python -m factory.tuning.job fuse <adapter-id>`. A failed fuse
   **fails closed before touching the plist**.
3. Stops any candidate server. It records the model :8000 serves now in
   `$KB_MEMORY_ROOT/reports/lora-serving-state.json` (`base_model` on
   the first switch, `previous_model` every time).
4. Backs up the plist, then sets the configured LaunchAgent's model argument
   (`serve_launchagent_label`) to the fused directory. Any `--adapter-path` is dropped;
   `--no-spec-decode` and the plist's `--context-length` (else `serve_context_length`) are kept.
5. Reloads the service:
   - runs `launchctl bootout` on the configured label;
   - waits until `launchctl print` shows it gone (`BOOTOUT_WAIT_S`, default 30);
   - runs `launchctl bootstrap gui/$UID "$PLIST"`, retrying up to 3 times.
6. Waits for `/v1/models` (`SERVER_TIMEOUT_S`, default 900). It then checks
   that the **running** :8000 server shows the adapter, via `/v1/models` or
   the live `rapid-mlx serve` args. The plist it just wrote does not count as
   evidence.
7. If any of steps 5–6 fails, it restores the previous plist, reloads it so
   :8000 isn't left down, and exits non-zero. The promotion is recorded only
   after step 6 succeeds.

## Rollback

One command puts :8000 back on the base model and stops any candidate server:

```bash
# Base model (what :8000 served before the first promotion; default: serve_model in config/lora.yaml)
bash ops/tuning/rollback-adapter.sh

# The model :8000 served before the last switch
bash ops/tuning/rollback-adapter.sh --previous

# A specific adapter's fused copy (must already exist; rollback never fuses)
bash ops/tuning/rollback-adapter.sh <adapter-id>
```

Rollback first stops the candidate LaunchAgent, but only if its plist
exists; it never touches a process this tooling didn't start. It then
rewrites the model argument and reloads the same way as promotion, and
checks health and the running state:
- **Base rollback:** neither `/v1/models` nor the live :8000 args may show
  an adapter.
- **Adapter rollback:** the adapter must be shown.

If any step fails, the previous plist is restored and reloaded. If the
candidate wouldn't stop, :8000 is still restored, but the script exits
non-zero and says so.

## Base model and settings

No model id lives in the LoRA code. `factory/tuning/lora_config.py` reads:

| Setting | Where | Default |
|---------|-------|---------|
| base model | env `FACTORY_LORA_BASE_MODEL`, else `base_model` in `config/lora.yaml`, else `model` of the `rapid-mlx-local` endpoint in `config/model-endpoints.yaml` | the endpoint's model |
| pair gate (`min_pairs`) | `min_pairs` in `config/lora.yaml` | 30 |
| free-memory floor before training (`min_free_mem_gb`, available GB) | `min_free_mem_gb` in `config/lora.yaml` | 16 |
| server aliases | `base_aliases` in `config/lora.yaml` | none |
| LaunchAgent serving `:8000`, its base model argument, and the candidate's context window | `serve_launchagent_label`, `serve_model`, `serve_context_length` in `config/lora.yaml` | see the file |
| Interpreter for `mlx_lm` (train / fuse / generate, architecture check) | `trainer_python` in `config/lora.yaml` (env `FACTORY_LORA_TRAINER_PYTHON`) | `~/.venvs/factory-lora/bin/python` |

**To swap the base model:** change `model:` for `rapid-mlx-local` in `config/model-endpoints.yaml` (and
serve that model on `:8000`). The value must be a Hugging Face repo id (`org/name`) or a local
directory, because `mlx_lm` loads it; if the server uses a short alias, put the repo id in `base_model`
in `config/lora.yaml`. If the new model is served by a different LaunchAgent (or under a different
model argument), also change `serve_launchagent_label` / `serve_model` there. A missing or alias-only base stops the run with a message naming the setting.

- Adapters are written to `<adapters dir>/<base slug>/adapter-YYYYMMDD-N` (slug of the base id, e.g.
  `mlx-community--inkling-2-mini-4bit`), so adapters for different bases never mix. Ids stay unique
  across bases. Adapters from before this change sit flat in `<adapters dir>/`; their base is read from
  their `lora_config.yaml`.
- Each adapter records its base (`lora_config.yaml` `model`). `fuse`, `--eval-only` and
  `promote-adapter.sh` (`base-ok`) refuse an adapter whose base is not the live one.
- `lora-serving-state.json` records the real base as `base_model_id` (each weekly run and every
  promotion). `base_model` there stays the model argument rollback serves.
- Before training, the run skips with a clear message when `:8000` serves a different model than the
  configured base, or when the installed `mlx_lm` has no module for the base's `model_type`.
- The GPU fit estimate reads the base's `config.json` (MoE with or without a shared expert, or
  dense). If it is missing or incomplete the fit check fails closed (no training) instead of using
  another model's numbers.
- `python -m factory.tuning.job config` prints the resolved settings; `--dry-run` shows them too.

## Configuration

| Parameter | Default | Description |
|-----------|---------|-------------|
| `qwen_lora` | `off` | Feature flag (must be `on` to run) |
| `min_pairs` (`MIN_PAIRS`) | 30 | Minimum new pairs to trigger training (`config/lora.yaml`) |
| `PROMOTION_MARGIN` / `FACTORY_LORA_PROMOTION_MARGIN` | 0.05 | Clear win required on held-out set |
| `LORA_RANK` | 16 | LoRA rank |
| `LORA_ITERS` | 100 | Training iterations |
| `LORA_LEARNING_RATE` | 2e-4 | Learning rate |
| `LORA_BATCH_SIZE` | 1 | Batch size (`r0-default`) |
| `LORA_NUM_HIDDEN_LAYERS` | 4 | Number of top layers to tune (`r0-default`) |
| `LORA_MAX_SEQ_LENGTH` | 768 | Written explicitly to `lora_config.yaml` |
| `gpu_fit.LADDER` | r0 → r3 | Configs tried in order (pre-flight / OOM retry) |
| `FACTORY_LORA_GPU_MARGIN_MB` | 2048 | GPU kept free beyond the estimated training peak |
| `FACTORY_LORA_PAUSE_FILE` | `$HERMES_HOME/logs/lora-state/training-pause.json` | Collector / factory-job pause while training and candidate serve/eval |
| `PORT` | 8000 | Live server port |
| `lora-candidate` route / `FACTORY_LORA_CANDIDATE_PORT` | 8001 | Candidate server port |
| `FACTORY_LORA_FUSED_MODELS_DIR` | `~/.cache/factory-lora/fused` | Fused model copies |
| `FACTORY_LORA_FUSE_MIN_FREE_GB` | 40 | Free disk required before fusing |
| `FACTORY_LORA_CANDIDATE_TIMEOUT_S` | 900 | Candidate load timeout |
| `FACTORY_LORA_STANDING_APPROVAL` | unset (wrapper: `1`) | First promotion without the manual approve step, still eval-gated |
| `LORA_DRY_RUN` | unset | `1` makes `lora-cron.sh` run `--dry-run` |
| `LORA_EVAL_ONLY` | unset | `<adapter-id>` makes `lora-cron.sh` run `--eval-only <adapter-id>` (factory-100) |
| `$HERMES_HOME/cron/jobs.json` | — | Read by the self-excluding idle check only if `hermes cron list` fails twice |
| `FACTORY_ROOT` | `~/code/local-llm-software-factory` | Repo the cron runs from if the script is not in a checkout |

## Data Classification

All training data is **class P** (personal data) and stays under
`$KB_MEMORY_ROOT/datasets/` (the external KB directory).  No dataset is committed or pushed
to the repository.

## Testing

Run the test suite:

```bash
PYTHONDONTWRITEBYTECODE=1 ~/.venvs/factory/bin/python -m pytest -q -p no:cacheprovider tests/test_qwen_lora.py tests/test_l4_promotion_gate.py tests/test_factory99_lora_fit.py
```

Tests mock MLX (training, fuse), Rapid-MLX, `launchctl`, the HTTP endpoints
and `factory-report.sh`: nothing is trained or fused, no server is started
or restarted, and no notification is posted. The factory-100 tests (end of
`tests/test_factory99_lora_fit.py`) use a fake process tree, a fake
`hermes cron list` and a fixture `cron/jobs.json`. `--eval-only` is tested
against fixture adapters only.
