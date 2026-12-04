# Token ledger and authorship survival (factory-59, factory-82)

Operator note. Code: `factory/metrics/`. Tests: `tests/test_token_ledger.py`,
`tests/test_proxy.py`, `tests/test_authorship.py`, `tests/test_langfuse_check.py`,
`tests/test_strands_token_tags.py`, `tests/test_factory82_tokens.py` (fixtures only;
no live :8000, no network, no launchd).

## Why a proxy

Rapid-MLX on :8000 logs method, model and token counts to
`/tmp/rapidmlx/serve.log`, but nothing that says *who* called (checked
21 Nov 2026: `[REQUEST] POST /v1/chat/completions stream=… model=…`, no headers).
So attribution travels on the request and a thin loopback proxy records it.

```
caller ──(tags)──▶ 127.0.0.1:18000  token proxy ──(tags stripped, otherwise unchanged)──▶ 127.0.0.1:8000
                          │
                          └─▶ state/engine-token-ledger.jsonl  (ids + numbers only)
```

* Bind address and upstream must both be loopback, or the proxy refuses to start.
* Method, path, query, body and headers are forwarded unchanged (only the
  `X-Factory-*` tags and hop-by-hop headers are dropped). Upstream status,
  headers and body come back unchanged; SSE streams are relayed chunk by chunk.
* No prompt or completion text is written. Tokens come from the response
  `usage` block. If there isn't one, the row has `null` tokens and
  `tokens_source: "missing"`. Tokens are never estimated.
* Upstream down gives a 502 to the caller and a row with `status: 502`.
  A failed ledger write never fails the call.

### Tagging a caller

| Caller | How | card/round |
|---|---|---|
| Strands | sends `X-Factory-Engine: strands`, `X-Factory-Card`, `X-Factory-Round` on every call (OpenAI `default_headers`); card/round from `FACTORY_CARD`/`FACTORY_ROUND` or the `<card>.r<N>.prompt` job file name | yes |
| Hermes, chat, agy, reviewer (anything that can only set a base URL) | point its base URL at `http://127.0.0.1:18000/tag/<engine>/<card or ->/<round or ->/v1`, e.g. `…/tag/chat/-/-/v1` | null unless in the path |
| anything untagged going through the proxy | recorded as `engine: "unknown"`, card/round null | null |

Headers are ignored by :8000, so Strands sends them whether or not the proxy
is in the path. Hermes core and `~/.hermes/config.yaml` are not changed by
this card. Pointing Hermes/chat/agy at the proxy is an operator choice.

## Run / disable

factory-82 keeps the proxy up as a LaunchAgent (`com.example.factory-token-proxy`):

```bash
ops/hermes/install-token-proxy.sh install     # render plist, back up a changed one, bootstrap
ops/hermes/install-token-proxy.sh status      # plist md5, launchd state, is :18000 listening
ops/hermes/install-token-proxy.sh uninstall   # bootout; plist moved to ~/.hermes/backups/
```

The plist runs `<factory python> -m factory.metrics.proxy --host 127.0.0.1 --port 18000
--upstream http://127.0.0.1:8000` from the repo checkout with `KeepAlive`, `RunAtLoad`,
`FACTORY_METRICS_STATE_DIR=<repo>/state`, and logs in
`~/.hermes/logs/factory-token-proxy.{out,err}.log`. The installer is idempotent. An
unchanged plist that is already loaded is left alone. A changed plist is copied to
`~/.hermes/backups/com.example.factory-token-proxy.plist.bak-<ts>` (md5 printed)
before it is replaced and reloaded. A non-loopback upstream is refused. Install it
only while the factory is idle.

Foreground run for debugging: `python -m factory.metrics.proxy --port 18000 --upstream http://127.0.0.1:8000`.

**Strands.** `factory-job.sh` exports
`FACTORY_TOKEN_PROXY_URL=http://127.0.0.1:18000/v1` by default (set it to an empty
string to opt out). It also pins `FACTORY_METRICS_STATE_DIR=$R/state` so every
ledger row lands in the main checkout, never in a worktree. At session start,
`strands_session._model_url()` checks that something listens on the proxy port. If
nothing does, it logs `TOKEN PROXY DOWN … using http://127.0.0.1:8000/v1 directly`
and runs against :8000. A dead proxy never fails a round; that round's local tokens
are then missing from the ledger (and are backfilled from its log, see below).

**Hermes.** Route Hermes's own local-model calls through the proxy by setting the
local provider `base_url` in `~/.hermes/config.yaml` to
`http://127.0.0.1:18000/tag/hermes/-/-/v1`. This is an operator step, not done by the
job. First back up the config (`cp -p ~/.hermes/config.yaml ~/.hermes/backups/config.yaml.bak-$(date +%Y%m%d-%H%M%S)`).
Restart the gateway only when the factory is idle and drained. Then compare one
`hermes chat` answer before and after. If responses change, restore the backup and
restart again. Those rows have `engine=hermes` and card/round `null` (a labelled
gap in the tokens view: "without a card tag").

Disable: set `FACTORY_TOKEN_PROXY_URL=` (Strands goes straight to :8000),
point other callers back at `http://127.0.0.1:8000/v1`, run `install-token-proxy.sh uninstall`.
`--no-ledger` (or `FACTORY_TOKEN_LEDGER=off`) keeps forwarding but records nothing.
No factory flag is involved.

## Cloud usage rows (factory-82)

The proxy only sees local Qwen. Claude CLI and agy calls are recorded by the job
runner (`factory.metrics.cloud_usage`) in the same JSONL, one row per CLI call:

| Call | Where | Source of the counts |
|---|---|---|
| Claude builder (scoped) | `factory/runner/scope.py` `record_claude_usage`, after the sandboxed `claude -p … --output-format json` | `usage.input_tokens / output_tokens / cache_read_input_tokens / cache_creation_input_tokens`, `total_cost_usd`, `modelUsage` |
| Claude reviewer | `factory-job.sh` `run_review`: `claude -p … --output-format json > $rev_out.json`, then `cu_text` writes the readable `result` to the review file (raw stdout+stderr when it is not JSON, so quota/login detection still works) and appends the row | same |
| agy builder | after `agy … --output-format json`, from `$S.agy.out` | any `usage` / `usageMetadata` / `stats` object agy prints; today usually none, so `missing` |
| agy reviewer | after `agy -p` | plain text, so `missing` (call and wall-clock still counted) |

Row fields (additive to schema 1): `engine` (`claude`/`agy`), `model_host: "cloud"`,
`card`, `round`, `role` (`builder`/`reviewer`), `prompt_tokens` (= input),
`completion_tokens` (= output), `cache_read_tokens`, `cache_creation_tokens`,
`wall_s`, `cost_usd` (as the CLI reports it; subscription runs, not a bill), `model`,
`tokens_source` (`claude_json`, `agy_json`, or `missing`). Counts are never estimated.
When the CLI gave none, they are `null` and `tokens_source` is `"missing"`. No prompt
or result text is written. Recording errors are swallowed and never change a round's
outcome. Proxy rows leave `model_host` unset, which means local.

factory-92: the legacy unscoped Claude builder launch (only used when
`factory/runner/scope.py` is missing) now runs with `--output-format json` into
`$S.claude.json` and records a builder row the same way (readable text goes to
`$S.claude-build.out` and the round log). Interactive Claude sessions in a card
worktree write no ledger row but are picked up from their transcripts (below).
Local Qwen rounds are recorded by the `:18000` token proxy, as before.

## Tokens view and backfill (factory-82)

`factory.metrics.tokens_view` builds `tokens.view` in the Factory metrics snapshot:

* `rounds[]` / `cards[]`: tokens per card and per round, split by class (`local`
  = Qwen via the proxy or Strands/Hermes logs, `claude`, `agy`) and by role (`builder`,
  `reviewer`), with the round's builder engine and verdict.
* `by_class`, `by_role`, `detail[]` (card × round × class × role), `untagged`.
* `efficiency`: `tokens_per_merged_card` (merged cards whose every round has full
  token data; `merged_cards_incomplete` counts the others),
  `tokens_per_approved_round` (tokens of complete cards ÷ their APPROVE rounds),
  `approval_rate` (APPROVE ÷ reviewed rounds), `median_hours_to_merge`,
  `local_share_of_tokens` (over `local_share_rounds` rounds with full data only).
* `coverage` (factory-92): `rounds`, `full`, `partial`, `unknown`, `with_data`,
  `not_run`; see "Unknown rounds" below.
* `total = input + output + cache_read + cache_creation`. Local prompt tokens already
  include any prefix reuse; Claude reports cache reads separately, so they are added
  back to make the two comparable. Each part is also shown separately.

Backfill happens at read time and is never written to the JSONL. Rows are rebuilt
from `~/.hermes/handoffs/jobs/<card>.rN.log` `Session complete: {…}` lines (Strands
/ Hermes build rounds, summed per round) and from `<card>.rN.claude.json` (scoped
Claude builder output). They are marked `backfilled: true` and shown as
"(backfilled)" on the tab. A (card, round, class, role) with live ledger rows that
carry usage never uses backfill, so nothing is counted twice (a card-tagged Hermes
proxy row and the Hermes log row count as the same builder key). `serve.log` has
token counts but no caller tags, so it cannot be split per card. It stays in the
Models section and is noted as a gap.

### Claude and agy backfill (factory-92)

Before factory-92 the tab showed Claude = 0 and agy = 0 and "100% local", because the
installed job script ran the Claude builder without JSON output and the reviewer
before factory-82, so no Claude row existed. Backfill sources added:

| Source | What it gives | Attribution |
|---|---|---|
| Claude Code session transcripts, `~/.claude/projects/<worktree path with non-alphanumerics as ->/*.jsonl` (subagent files included) | real API usage per assistant message (`input_tokens`, `output_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`), de-duplicated by message id; `tokens_source: claude_transcript` | card = the worktree in the record `cwd`; reviewer = first prompt `READ-ONLY code review (round N)`; builder = first prompt equals `<card>.rN.prompt` (latest such round started before the session); anything else is role `interactive`, in the round whose start..end window holds it (or card-level) |
| `<card>.rN.agy.out` (agy builder), `<card>.rN.review.md.agy` / `<card>.rN.agy.review.md` (agy reviewer) | agy's `usage` object (`input_tokens`, `output_tokens`, `cache_read_tokens`) when printed; else a `missing` row = "no usage data" | file name |
| round log with `ENGINE START` but no usage, `<card>.rN.claude-build.out`, `<card>.rN.review.md.claude` (text-only Claude output) | a `missing` marker for that engine class: it ran, counts unknown | file name |

Checked and not a source: Hermes cron outputs (`~/.hermes/cron/output`): factory
rounds run there as script jobs (`fj-*`) whose output has no usage, and the cron
`usage_audit.jsonl` only covers Hermes' own agent jobs. agy's local conversation
store (`~/.gemini/antigravity-cli`) has no readable token counts. Nothing is
estimated. The transcript dir is `$FACTORY_METRICS_CLAUDE_PROJECTS` or
`~/.claude/projects`. Parsed files are cached by (mtime, size); the cache keeps only
totals, ids and a hash of the prompt head, never prompt or completion text.

### Unknown rounds (factory-92)

Per job round, a class (local / claude / agy) is *known* when it has a row with
usage, *unknown* when it only has `missing` rows. A round is:

* `full`: every class that ran is known;
* `partial`: some known, some unknown (`unknown_classes` lists them);
* `unknown`: no usage at all (including job rounds with no row);
* `not_run`: deferred / held / queued / still running with no rows (not counted).

Unknown values are `null` in the view and "unknown" on the tab, never 0. Only `full`
rounds enter the local share; per-card and per-approved-round figures use complete
cards only. The headline reads e.g. "Local share of tokens (346 of 398 rounds with
full data; 35 unknown, 17 partial)", and each card shows its unknown / partial
round count.

## Files

`<state>` is `$FACTORY_METRICS_STATE_DIR` if set, otherwise `<repo>/state`.
All of these are gitignored (`state/*.jsonl`, `state/metrics/`).

| File | Written by | Content |
|---|---|---|
| `<state>/engine-token-ledger.jsonl` | proxy, `cloud_usage` (or `TokenLedger.append`) | one row per call: `schema, id, ts, engine, engine_label, card, round, prompt_tokens, completion_tokens, tokens_source, latency_s, status, model, path, stream`; factory-82 adds `role, cache_read_tokens, cache_creation_tokens, wall_s, cost_usd, model_host, backfilled` |
| `<state>/metrics/token-summary.json` | `python -m factory.metrics.token_ledger summarize` | `totals`, `by_engine`, `by_card`, `by_engine_card_round[]`, `gaps[]` |
| `<state>/metrics/authorship-survival.json` | `python -m factory.metrics.authorship --merge <sha>` (per merge) or `--all main` | `summary`, `cards[]`, `latest` |
| `<state>/metrics/langfuse-check.json` | `python -m factory.metrics.langfuse_check` | Langfuse finding (optional) |

Replay and backfill: the summary is always rebuilt from the JSONL
(`summarize`). `python -m factory.metrics.token_ledger backfill OLD.jsonl …`
imports rows from rotated or copied ledgers and skips ids already present.

Gaps are labelled, never filled in: `engine_without_rows` for each expected
engine (hermes, strands, chat, reviewer, agy) with no rows,
`untagged_or_unknown_engine`, `calls_missing_usage`, `calls_without_card`,
and `malformed_rows`.

## Authorship survival (15 Nov method)

Per merged card PR (`Merge pull request #N from …/card/<card>`):

1. PR commits are the commits reachable from the second parent and not from
   the first. Each is attributed to a round/engine by **commit evidence
   first**: a `Co-Authored-By: … Claude` trailer means claude, and a Cursor
   Agent author means cloud. Otherwise `rN` in the subject plus
   `~/.hermes/handoffs/jobs/<card>.rN.status` `engine=` is used. If there is
   no round in the subject but exactly one coder round, that round's engine
   is used. Anything else is `unknown`. When commit evidence contradicts job
   status, it is counted as `status_missed_engine` (the 46a r4 / factory-32/34 case).
2. `git blame --line-porcelain <merge>` on files changed vs the first
   parent. A line is PR-introduced if it blames to one of the PR's own
   non-merge commits.
3. Classes: `local` (strands + hermes), `agy`, `claude`, `cloud`, `unknown`.
   Merge-from-main commits and lines blamed to merge commits are excluded and
   counted as gaps. Whitespace-only lines are excluded and counted.
4. The summary reports shares by class, the share of cards with zero
   Claude/cloud coder rounds, first-round local approval (`approved /
   local_first_rounds`), mean rounds-to-merge for local-only vs escalated
   cards, and local survival (lines still blamed to the exact inserting SHA
   ÷ lines that SHA inserted, overall / local-only / escalated).
5. Catch-up PR #15 appears under `summary.excluded`, not in the totals.

To record after each merge, the merge step can run (best effort; it never
blocks a merge):
`python -m factory.metrics.authorship --repo <repo> --merge <merge-sha> || true`.

## Langfuse: optional, self-hosted only

Checked 21 Nov 2026 (`python -m factory.metrics.langfuse_check`, loopback GETs only):

* `http://127.0.0.1:3000/api/public/health` returns 200. The server runs
  Langfuse **v4 in `events_only` mode**, so the legacy `traces`, `scores`,
  `observations` and `sessions` list APIs answer "not available".
  `v2/observations` returns no data.
* `langfuse_scores` is `on`, and `factory/runner/postflight.py` calls
  `langfuse_scores.emit()` every round (job logs show `postflight langfuse=sent`).
  But it posts **per-card scores** with `tokens` hard-coded to `0`. It is not
  a per-request token ledger and holds nothing by engine/card/round.
* `TELEMETRY_ENABLED=false` in `~/langfuse/.env` and `~/langfuse-local/.env`.
  `~/langfuse-local/docker-compose.yml` binds every published port to
  `127.0.0.1`. In `~/langfuse`, `docker-compose.override.yml` (written by
  `ops/setup/langfuse.sh`) overrides web :3000 and MinIO to `127.0.0.1`.
  The check warns if a compose tree leaves telemetry unset (upstream defaults to `true`).

The JSONL ledger is therefore the source of truth. Langfuse
export/import is optional future work. The check refuses any non-loopback URL
before sending a request, never prints or stores keys, and nothing here
enables Langfuse Cloud.

## Contract for factory-58

Read through `factory.metrics.api` (or the JSON files above directly). Every
reader returns `None` or `{}` when a file is absent, never raises, and does no
network I/O.

```python
from factory.metrics import api
api.paths()                     # dict of the four file paths
api.token_summary(refresh=False)  # token-summary.json; refresh=True replays the JSONL first
api.engine_totals()             # {"strands": {"calls", "prompt_tokens", "completion_tokens",
                                #   "total_tokens", "latency_s", "calls_missing_tokens"}, ...}
api.card_totals()               # {"<card>": {same fields}}
api.authorship_survival()       # full doc: summary, cards[], latest
api.authorship_summary()        # just the summary block
api.langfuse_check()            # optional finding
```

Every JSON has `schema: 1` and a `kind`. Adding fields keeps the version;
renaming or removing a field bumps it. 58 should show gaps as gaps (for
example "reviewer: no rows"), not as zero usage.
