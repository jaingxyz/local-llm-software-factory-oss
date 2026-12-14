# Factory metrics tab in the Hermes dashboard (factory-58, factory-82, factory-89, factory-98, factory-157)

A **Factory metrics** tab next to Kanban at `http://127.0.0.1:9120/factory-metrics`.
The stand-alone dashboard listens on port 9120 (override with `HERMES_DASHBOARD_PORT`). Port 9119 is the Hermes web app, not this tab.
It shows live factory metrics computed only from local records. It is the live
version of the 15 Nov 2026 snapshot.

The page shows:

- a headline and stat tiles (merged, in progress, held, queued, median round, tests). In progress, held, and queued are live: running factory jobs, holds still on a live (non-lineage) board, and the current inbox queue — not every historical status or leftover hold file.
- charts for merges per week (Monday weeks, PT) and test growth (max passed per day)
- a sortable, filterable card table: id, PR link, state, rounds, engine, verdict, hours to merge, merged time (PT), lines +/−
- builder engines: rounds, reviewed, approved, approval rate, failed, median wall-clock
- reviews by reviewer
- interventions: empty/stalled/watchdog rounds, cap raises, human reruns, cloud-assist PRs
- cost as run counts ($0 local / subscription / paid cloud; dollars only if a record exists)
- models: serve.log and sibling serve-*.log tok/s and TTFT per model (the current served model is marked), OOM events, the 24 Oct S0 bench
- **tokens per card and round** (factory-82): local Qwen vs Claude vs agy, builder vs reviewer, with efficiency tiles (tokens per merged card, tokens per approved round, approval rate, median hours to merge, local share of tokens). Rows rebuilt from job logs are marked "(backfilled)". See [token-ledger.md](token-ledger.md#tokens-view-and-backfill-factory-82)
- factory-59 tokens and authorship survival
- **Memory headroom (local MLX)** (factory-91): current headroom, available RAM, Metal headroom, free %, swap, in-flight and queued model requests, 24 h counts of queued / refused / OOM / DEGRADE events, pending rounds while the factory is paused for memory, and the latest events. As of now, not filtered by the time window. See [oom-guard.md](oom-guard.md#memory-admission-and-graceful-degrade-factory-91)
- **LoRA (weekly QLoRA, :8000 serving)** (factory-98): see [LoRA section](#lora-section-factory-98). As of now, not filtered by the time window
- **Lessons and delivery impact**: KB lesson recalls per card and round, top lessons used, lessons added per day by dreaming, and delivery metrics for cards with lessons injected, in the shadow period, and with no recall. Filtered by the time window. See [Lessons and delivery impact](#lessons-and-delivery-impact)
- **Factory lessons (global and per repo)**: learning-loop lessons added per day (global vs project), lessons used in coding prompts, and the repeat-mistake rate. See [Factory lessons](#factory-lessons-global-and-per-repo)
- a **Notes and gaps** list

All times are America/Los_Angeles.

## Time windows (factory-89)

A **Time range** bar at the top filters the whole tab:

- presets **Last 1h / 6h / 24h / 7d / 30d / All**
- a custom **From / To** pair of date-time pickers (Pacific wall time) plus **Apply**

The selection is stored in the page URL, so a view can be bookmarked or shared. Back and forward also work. Examples:

- `/factory-metrics?range=24h`
- `/factory-metrics?from=2026-11-20T09:00&to=2026-11-22T18:00`

A **Showing:** line names the active window, for example "Last 24 hours: Nov 21, 2026 15:00 PST to Nov 22, 2026 15:00 PST". With no parameters, the tab shows all time, as before.

What is filtered:

| Figure | Counts when |
|---|---|
| rounds, approvals, empty/failed rounds, engines, reviews, round wall-clock, interventions, cost run counts, test growth | the round ended in the window (`.status` mtime; its start if it never ended) |
| merged PRs/cards, lines, start-to-merge, rounds per merged card | the merge commit time is in the window |
| tokens view (ledger + backfilled rows) | the row's `ts` is in the window (backfilled rows: the job log's mtime) |
| human reruns, cap raises | the `req-*` / cap-raise backup file's mtime is in the window |
| in progress / held / queued | always **as of now**: running `factory-job.sh` / `factory-merge-pr.sh` processes, live holds (`.hold` on a non-lineage, non-archived board, excluding merged/done/superseded cards and leftover children of merged parents), and cards in the current inbox queue. Historical status files and lineage boards are not counted. |
| card table | only cards with a round or merge in the window; adds `rounds_in_window` and `merged_in_window`. `time_to_merge_h` and `rounds_per_card` still use all of the card's rounds (the whole history of a merge that landed in the window) |

Windows are half-open `[from, to)`. An event exactly at `to` belongs to the next window. Some sources have no per-event times, so they stay all-time; a `window` gap says so. These are serve.log tok/s and TTFT, the S0 bench, OOM counts, the factory-59 token summary and authorship survival, and kanban counts.

Windowed responses add two blocks:

- `window`: `range`, `from`/`to` in PT ISO-8601, `from_utc`/`to_utc`, `timezone`, `label`, `granularity`
- `series`: rounds, merges, approvals, failed rounds and tokens per **hour** for windows up to 48 h, per **day** up to about 13 months, otherwise per **week**. Buckets are Pacific time. The tab draws them as "Rounds per hour/day" and "Merges per hour/day" charts.

### How it is computed

On every refresh, the collector writes `state/metrics/factory-metrics-events.json` next to the snapshot. This file holds the per-event rows the snapshot came from: rounds with start/end times, merges with commit times, token rows with `ts`, and rerun/cap-raise times. A window is computed by `python -m factory.metrics.window --events <path> [--range R] [--from T] [--to T]`. It filters those rows and reruns the same `compute()` as the snapshot, so no log is re-parsed per request.

The plugin API runs that command with the factory venv python. It caches each result per window until the events file changes. Windows that end "now" (presets, open-ended custom) are also recomputed after 60 s.

## Board filter (factory-157)

A **Board** selector above the time range narrows the tab to one Kanban board. It lists **All boards** (the default) and every non-archived board by the `name` in its `board.json`. Boards with no factory jobs are listed too. Archived boards are left out.

The selection lives in the page URL as `board=<slug>`. No `board`, or `board=all`, means All boards. Changing the board keeps `profile` and the time window (`range`, `from`, `to`). Changing the time range keeps `board` and `profile`. Bookmarks and back/forward work, for example:

- `/factory-metrics?profile=default&board=plumerize`
- `/factory-metrics?profile=default&board=software-factory&range=7d`

**Which cards belong to a board.** A card belongs to the board of its target repo (factory-216). The repo comes from the card's task file `Repo:` line, or else from the `PR=` URL in `jobs/<card>.merged`. The default target in `config/targets.yaml` maps to the factory board (the board of the configured kanban DB, `software-factory`). Any other repo maps to the board whose slug is the repo name, so `jaingxyz/plumerize` lands on `plumerize`. A repo listed in `targets.yaml` under a different owner is not that target. Such a card counts on exactly one board, even when it is missing from kanban or a stale mirror copy sits on another board. Only a card with neither record, or whose repo has no board, falls back to kanban membership. That fallback is a task (any status) with the card id as its title, as its idempotency key (bare id or `factory-card:<id>`), or as a `Factory card: <id>` line in its body, and such a card can belong to more than one board. Queued and in-progress counts per board therefore match the board's cards in the inbox `queue.json` and the running jobs. All boards totals do not change. Job and task records still come from the shared handoffs directories.

**What follows the board.** With a board selected, every job-derived figure counts only that board's cards: headline tiles, card table, rounds, merges, merges per week, test growth, engines, reviews, interventions (round failures and cap raises), cost run counts, lines, the tokens view, lesson recalls and cohorts, pending-publish rows, and the time-window series. Kanban counts come from that board's DB alone. A board without matching cards shows zeros and empty tables, and its Kanban counts still show. Some figures stay factory-wide because they carry no card id, and a `board` gap says so: human-requested reruns (shown as unknown), models, memory, LoRA, GitHub status, lessons added per day, and the factory-59 token summary.

**All boards** is the unfiltered combined view, the same as before. Its Kanban counts are summed over every non-archived board. The **Kanban counts** section lists each board's counts plus the total, so it is never silently only the factory board.

**Boards directory.** The collector reads boards from `$FACTORY_METRICS_BOARDS_DIR`, default `~/.hermes/kanban/boards` (one directory per board with `board.json` and `kanban.db`, opened read-only). Without a boards directory it falls back to the single board DB (`FACTORY_KANBAN_DB`, otherwise the `software-factory` board). Only slugs made of lowercase letters, digits, `-` and `_` are listed.

**API and CLI.** `GET /snapshot?board=<slug>` works with or without `range` / `from` / `to`. A board view runs `python -m factory.metrics.window --events <path> --board <slug> [window flags]`. An unknown or archived slug gets **400**. Every response carries `boards` (`slug`, `name`) for the selector and `board` (`selected`, `slug`, `name`) for the current selection. `cards.kanban_by_board` lists the counts behind `cards.kanban_counts`. A board view with no window has `window: null` and no `series`. A collector refresh is needed once after upgrading, so the events file carries the board list.

## Pieces

| Piece | Path |
|---|---|
| Collector (CLI + library) | `factory/metrics/collector.py` — `python -m factory.metrics.collector refresh [--print]` |
| Snapshot it writes | `state/metrics/factory-metrics.json` (gitignored; `$FACTORY_METRICS_STATE_DIR` overrides `state/`) |
| Incremental cache | `state/metrics/factory-metrics-cache.json`: parsed job files keyed by mtime+size, shortstat per merge sha, per-file serve.log byte offset + inode + aggregates |
| Dashboard plugin (source) | `ops/hermes/plugins/factory-metrics/` (`plugin.yaml`, `dashboard/manifest.json`, `dashboard/dist/index.js`, `dashboard/plugin_api.py`) |
| Install helper | `ops/hermes/install-factory-metrics-plugin.sh` |

The plugin follows the bundled Kanban plugin's shape:

- `manifest.json` has `tab.path=/factory-metrics` and `position=after:kanban`.
- The bundle calls `window.__HERMES_PLUGINS__.register("factory-metrics", …)` and only talks to its API through `__HERMES_PLUGIN_SDK__.fetchJSON`.
- `plugin_api.py` exports a FastAPI `router`, which the host mounts at `/api/plugins/factory-metrics/`.

`plugin_api.py` imports nothing from this repo, so it loads in the dashboard's own Python (cwd `/`). It only reads the snapshot JSON. When the snapshot is older than `refresh_after_s` (300 s) it starts **one** background `python -m factory.metrics.collector refresh` with the factory venv python. That run reads local files only and is throttled to one at a time, at least 30 s apart. This is the light local timer: the open page polls every 60 s.

## Install and enable

```sh
cd ~/code/local-llm-software-factory
ops/hermes/install-factory-metrics-plugin.sh install
# copies the plugin to ~/.hermes/plugins/factory-metrics, writes factory-metrics.json there
# (repo_dir, python, state_dir, snapshot_path), runs one collector refresh, then:
#   hermes plugins enable factory-metrics
launchctl kickstart -k gui/$(id -u)/com.example.hermes-dashboard   # reload the dashboard
open http://127.0.0.1:9120/factory-metrics
```

`hermes plugins enable factory-metrics` adds the plugin to `plugins.enabled`. User plugins that are not listed there, or that are listed in `plugins.disabled`, get a 404 from the API. Use `--no-enable` to copy the files without enabling, and `--no-refresh` to skip the first collector run.

Do not use `./.hermes/plugins` in a checkout. Project plugins are opt-in (`HERMES_ENABLE_PROJECT_PLUGINS`), and the host never imports their Python API.

### Going live (factory-82 checklist, run while the factory is idle)

1. `ops/hermes/install-factory-metrics-plugin.sh install` (idempotent; safe to re-run after every merge that changes the plugin).
2. `launchctl kickstart -k gui/$(id -u)/com.example.hermes-dashboard`.
3. Verify: `open http://127.0.0.1:9120/factory-metrics` renders. An unauthenticated `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:9120/api/plugins/factory-metrics/snapshot` returns 401. The page itself (authenticated `fetchJSON`) shows data, and `state/metrics/factory-metrics.json` exists.
4. `ops/hermes/install-token-proxy.sh install`, then `ops/hermes/install-token-proxy.sh status` shows `listening on 127.0.0.1:18000`.
5. Copy the updated `ops/hermes/factory-job.sh` to `~/.hermes/bin` only when no job is running (backup + md5 + `bash -n`).
6. Optional: route Hermes through the proxy (docs/token-ledger.md, "Hermes").

After the next rounds, the Tokens section shows live (non-backfilled) local rows from the proxy and Claude rows from the CLI usage records.

## Disable or remove

```sh
hermes plugins disable factory-metrics          # tab and API go away after a dashboard reload
ops/hermes/install-factory-metrics-plugin.sh uninstall   # disable + remove ~/.hermes/plugins/factory-metrics
```

`uninstall` deletes the plugin directory only if this helper created it (marker file `.factory-metrics-installed`). The snapshot and cache under `state/metrics/` are left in place; delete them by hand if you want to.

## Auth

Plugin routes sit under `/api/`, so the dashboard's normal session auth applies:

- loopback: the session token, which `fetchJSON` sends
- gated bind: the session cookie and `/login`

An unauthenticated call such as `curl http://127.0.0.1:9120/api/plugins/factory-metrics/snapshot` returns **401** `{"detail":"Unauthorized"}`. Nothing is added to `PUBLIC_API_PATHS`, and the plugin has no auth scheme of its own.

API routes:

- `GET /snapshot`: the all-time snapshot, plus `_served` (path, age, refresh state). Unchanged for existing callers.
- `GET /snapshot?range=1h|6h|24h|7d|30d|all`: last N, ending now. `range=all` is the all-time snapshot.
  - `range` with exactly one of `from`/`to` anchors the window at that time.
- `GET /snapshot?from=<ISO8601>&to=<ISO8601>`: a custom window. Either end may be omitted.
  - A time without an offset (`2026-11-22T09:00`) is America/Los_Angeles; `Z`/`+00:00` are honoured.
  - In a hand-typed URL, write a `+` offset as `%2B` (`...T17:00:00%2B00:00`) or use `Z`. A bare `+` in a query string decodes to a space and gets a 400. The tab's own links are already encoded.
- `GET /snapshot?board=<slug>` (alone or with the window parameters): one Kanban board; see [Board filter](#board-filter-factory-157). `board=all` is All boards.
- Bad input returns **400**. Examples: an unknown or archived board, an unknown range, an unparseable time, `from` ≥ `to`, `range=all` with `from`/`to`, or `range` with both `from` and `to`.
- `POST /refresh`: start a background refresh
- `GET /health`

## What it reads

The collector only reads local records. It never contacts GitHub or any paid API.

| Source | Used for |
|---|---|
| `~/.hermes/handoffs/jobs/<card>.rN.status` | state, engine, verdict, review route per round |
| `…/<card>.rN.tests.log` | last pytest summary (test growth) |
| `…/<card>.rN.prompt` mtime → `.status` mtime | round wall-clock |
| `…/<card>.rN.review.md.<reviewer>` | reviewer fallback |
| `…/req-*` | human-requested reruns |
| `~/.hermes/handoffs/tasks/factory-*.md` / `.done` / `.failed` / `.hold` / `.hold-note` | queued / done / failed / held |
| `…/*cap-raise*` backups | round-cap raises |
| `~/.hermes/kanban/boards/software-factory/kanban.db` | board status counts (opened read-only, `mode=ro`) when no boards directory is set |
| `$FACTORY_METRICS_BOARDS_DIR` (default `~/.hermes/kanban/boards`) `*/board.json` and `*/kanban.db` | board list, per-board card membership and status counts for the board filter (read-only) |
| `git log --merges --first-parent main` and `git diff --shortstat <sha>^1 <sha>` | merges, PR numbers, lines, time to merge |
| `/tmp/rapidmlx/serve.log` and sibling `serve-*.log` (`FACTORY_METRICS_SERVE_LOG` sets the configured path; siblings such as `serve-qwen4.log` are picked up automatically) | tok/s, TTFT, starts, OOM events per model; each file is read incrementally from a byte offset. The newest log's model is marked current. If that model has no completion lines yet, it is still listed and the page says so. |
| `bench/results/s0-slots-*.jsonl` | 24 Oct S0 bench |
| `$FACTORY_METRICS_HEALTH_LOG` (optional), `state/breaker-events.jsonl` | OOM and restart counts |
| `state/metrics/token-summary.json`, `state/metrics/authorship-survival.json` | factory-59 contract (`factory/metrics/api.py`), read as files |
| `state/engine-token-ledger.jsonl` (proxy + Claude/agy CLI rows) and `…/jobs/<card>.rN.log` `Session complete` lines, `<card>.rN.claude.json` (backfill) | `tokens.view`: per card/round/engine/role tokens and efficiency (`factory/metrics/tokens_view.py`) |
| `state/metrics/github-prs.json` (optional) | cached PR additions/deletions; overrides shortstat. Never fetched by this code |

**Gaps.** Any missing or unparseable source is listed under `gaps`, and its figures stay `null`; they are never estimated or zero-filled. Examples: no serve.log, no 27B/4B model in serve.log, no health log, no factory-59 files, git failure.

**Metric definitions:**

- Approval rate = APPROVE verdicts ÷ rounds that got any verdict. Empty, stalled and aborted rounds count toward `rounds` and `failed`, not the denominator.
- First-round approval = cards whose r1 verdict was APPROVE ÷ cards with an r1 verdict.
- Start-to-merge = earliest round prompt → merge commit time.
- Engine classes:
  - `local`: strands, hermes
  - `subscription`: claude, agy
  - `paid_cloud`: any engine or branch containing cloud, cursor, managed, gpu or codex

**Serve-log rotation.** If serve.log's inode changes, or the file shrinks below the stored offset, parsing restarts at byte 0. Aggregates already collected are kept. Only whole lines are consumed, so a half-written last line is read on the next pass.

## LoRA section (factory-98)

`factory/metrics/lora_view.py` builds this section on each collector refresh. It is the `lora` block of the snapshot and of `factory-metrics-events.json`, and windowed views pass it through unchanged. It is read-only: nothing here trains, fuses, serves, promotes or rolls back. See [qwen-lora-tuning.md](qwen-lora-tuning.md).

| Item | Source (`$KB` = `$KB_MEMORY_ROOT`, `$HH` = `$HERMES_HOME` or `~/.hermes`) |
|---|---|
| Serving state of :8000 | Recorded: `$KB/reports/lora-serving-state.json` `current_model`. Live: a loopback `GET http://127.0.0.1:8000/v1/models`, plus `ps -axo args` for the running `rapid-mlx serve … --port 8000`. Each is shown as the base model or a fused adapter id. If they disagree, both are shown with a `DISAGREE` note; nothing is guessed |
| Training pairs vs the gate | `$KB/datasets/manifest.json` `new_since_last_training` / `last_training_at`. This is the same counter as `count_new_pairs` in `python -m factory.tuning.job`, compared with `MIN_PAIRS` (133). A missing manifest is a gap, not 0. No dataset file or pair text is opened |
| Last / next weekly run | `$HH/cron/jobs.json`, job `16583f8854d4` (`qwen-lora-weekly`). Only id, name, enabled, state, schedule, `last_run_at`, `next_run_at` and `last_status` are read out. The job's `script`, `prompt` and env never are |
| Training runs (status, duration) | `$HH/cron/output/16583f8854d4/*`, one file per run. Start = the `Run Time` header (else the file-name stamp); end = the file mtime. Prompt/script sections are skipped. A run that printed `SKIPPED — training failed`, or an OOM / Metal `Insufficient Memory` line, is **FAILED (training)** even when the wrapper exited 0 (for example the 26 Nov 2026 8:47 PM PT run). `$KB/reports/lora-*.md` and `$HH/handoffs/reports/*qwen-lora*` are listed as reports |
| Candidate vs base eval | `$KB/reports/lora-evals/<adapter-id>.json`: benchmark and held-out scores, the margin, and whether the candidate would promote under `compute_promotion_decision` with `PROMOTION_MARGIN` (0.05) or `FACTORY_LORA_PROMOTION_MARGIN`. A missing score shows "gap", never 0. A missing benchmark means the job refuses promotion. A rolled-back adapter never would promote |
| Promotion / rollback history | `$KB/reports/lora-promotion-state.json` (`promotions`, `rollbacks`, `l4_gate`) and `$HH/handoffs/reports/*l4-auto-rollback*` |
| One-command rollback | `bash ops/tuning/rollback-adapter.sh`, shown as text to copy. The dashboard never runs it, and the plugin API has no route for it |

Missing or unparseable sources go under `gaps` with a `lora_*` source, and their figures stay `null`. In displayed detail lines, the KB path is replaced by `$KB_MEMORY_ROOT` and the home directory by `~`. Overrides:

- `FACTORY_METRICS_LORA_KB_ROOT`: the KB root for this view only.
- `FACTORY_METRICS_LORA_PROBE_URL`: `off` disables the :8000 probe. Only loopback URLs are probed, with a 3 s timeout.

## Lessons and delivery impact

`factory/metrics/lessons_view.py` builds this section on each collector refresh. It is the `lessons` block of the snapshot. Its raw rows are stored under `lessons` in `factory-metrics-events.json`, so time-window views filter them with the same `range` / `from` / `to` parameters. It is local and read-only: no network, no KB or job writes, no flag changes.

| Shown | Source |
|---|---|
| Recalls per card and round: lessons injected, lessons in shadow, dropped (by category), truncated, timeouts | `<jobs>/<card>.r<N>.kb-recall.json`, written by the KB recall step (`factory/memory/kb_recall.py`). An artifact counts at its file time |
| Top lessons used | The `recalled` entries of those artifacts, ranked by uses (injected uses first on a tie). Only `id`, `type`, `name` and use counts are shown |
| Lessons added per day | `$KB/reports/dreaming-<YYYY-MM-DD>.md`, the nightly dreaming reports. Only the `- Added: N` lines are read and summed per day |
| Delivery by cohort | The collector's own rounds and card table, joined by card: first-pass review approval (round 1 verdict), rounds to merge, escalations (cards and rounds built by agy or Claude), and median hours from first round start to merge |

Cohorts are per card, from all of its artifacts, whatever the time window:

- **on**: at least one round had lessons injected into the coding prompt.
- **shadow**: recall ran (shadow mode, or on mode with nothing to inject) but no round was injected. This is the no-injection baseline.
- **off**: no recall artifact at all (flag `factory_kb_recall: off`, or history from before the flag).

Privacy: recalled entry bodies and every other artifact field are never copied. Drop reasons are shown only as a fixed category (`denied_type`, `class_p`, …). An entry of a denied type (preference, episodic, trace), or whose id or name matches the class-P content guards used by recall, is shown as `withheld-<hash>` with no name.

Missing data is a visible gap, not zero: with no recall artifacts, the recall table and top lessons are `null` with a `kb_recall` gap; with no dreaming reports, lessons per day is `null` with a `dreaming` gap; an empty on or shadow cohort adds a gap saying the comparison is not available. The rest of the page still renders.

## Factory lessons (global and per repo)

`factory/metrics/factory_lessons_view.py` builds this section on each collector refresh. It is the `factory_lessons` block of the snapshot and of `factory-metrics-events.json`. It is separate from the KB-recall "Lessons and delivery impact" section above, which stays as it is. It covers the learning loop's own lessons (flag `lesson_levels`, see `docs/learning-loop.md`). The block is factory-wide and shows the state as of the refresh: time windows and the board filter pass it through unchanged. It reads local files only and writes nothing.

| Shown | Source |
|---|---|
| Lessons added per day, global and project | `created` of each lesson in `state/learn/lessons.json` and `state/learn/projects/<target>/lessons.json`, by Pacific-time day. Lessons from before two-level lessons have no `created` and are counted as `undated` |
| Totals by level and status | Same stores |
| Lessons used | `<jobs>/<card>.rN.lessons.json`: rounds with lessons, total lesson uses, uses by level, and the top 20 lessons by uses (id and level only) |
| Repeat-mistake rate | A round counts when it had lessons injected and has a review or status file. It is a repeat when one of its BLOCKING/MAJOR findings, or its abort cause, matches a lesson that was already injected on that card (this round or earlier) or, for a project lesson, on an earlier round of the same target. A match is the same theme, the same cause, or a 60% word overlap with the lesson text. Rate = repeat rounds / counted rounds. Up to 20 examples list the card, round and lesson id |

The collector reads the lesson stores from `<repo_dir>/state/learn`. Tests can pass `Sources(learn_dir=…)` to point it elsewhere. Lesson text is never shown. With no store, `added_by_day` and `added_total` are `null` with a `factory_lessons` gap. With no `.lessons.json` artifacts (flag off, or no round since it was turned on), `used`, `top_used` and `repeat_mistakes` are `null` with a gap. Neither case is reported as zero.

## Manual or cron refresh

```sh
cd ~/code/local-llm-software-factory && ~/.venvs/factory/bin/python -m factory.metrics.collector refresh
```

A warm refresh (nothing changed) takes well under a second on the real records. A cold one takes about 2 s.

While weekly LoRA training holds its pause (factory-99, `factory/runner/lora_pause.py`), `refresh` prints `refresh paused (LoRA training in progress …)`, exits 0 and leaves the snapshot alone. The page keeps serving the last snapshot. The next refresh after training ends runs as normal. The dashboard process is never stopped. See [qwen-lora-tuning.md](qwen-lora-tuning.md#fitting-beside-8000-factory-99).
