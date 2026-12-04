# Round model record (factory-128)

Every round names the model behind the engine, not just the engine, so rounds can be split by model
instead of by timestamp (the `:8000` model changed from Qwen3.6-35B-A3B-4bit to Inkling 2 Mini 4bit
at 2026-11-30 21:07 America/Los_Angeles, and may change again).

## Fields

| Field | Local engine (hermes, strands, local-advisory) | Cloud engine (claude, agy) | No review ran |
|---|---|---|---|
| `coder_model` / `reviewer_model` | `resolve_served_model` (`FACTORY_MODEL_ID`, else `GET /v1/models`); `STRANDS_MODEL` first for strands | model the CLI reported for this card/round/role in the token ledger (`cloud_usage` rows), else `ANTHROPIC_MODEL` / `AGY_MODEL`, else `unknown` | `none` |
| `coder_model_version` / `reviewer_model_version` | `revision` / `model_version` / `version` of the `/v1/models` entry, else `unknown` | `unknown` (the CLIs report no version) | `none` |
| `runtime_version` | `FACTORY_RUNTIME_VERSION`, else `rapid-mlx-X.Y.Z` from the command line of the process listening on the loopback port (read-only `lsof` + `ps`), else from `RAPID_MLX_BIN`, else `unknown` | `none` when neither role is local | |

`:8000` unreachable records `unknown`, never the `served.py` default id, so no Qwen or Inkling id is
made up. Values are plain tokens (no spaces); model ids keep slashes and dots.

Code: `factory/model/round_record.py` (resolution, CLI), `factory/model/served.py` (`runtime_version`,
optional `Listed.version`), `factory/metrics/cloud_usage.py` (agy rows now keep a reported `modelVersion`).

## Where the fields are written

1. `jobs/<card>.rN.status`: `ops/hermes/factory-job.sh` runs
   `python -m factory.model.round_record status ...` once and writes the tokens between
   `review_route=` and `verdict=`:
   `done engine=hermes tests=0 guest=skip review_route=... coder_model=mlx-community/Inkling-2-Mini-4bit coder_model_version=unknown reviewer_model=claude-opus-5-5 reviewer_model_version=unknown runtime_version=rapid-mlx-1.1.3 verdict=APPROVE`.
   `engine=`, `tests=`, `review_route=` and `(?<!\w)verdict=` parsers and the merge gates are unchanged.
   A missing helper or bad output writes no tokens (old line).
2. Langfuse: the same tokens go to postflight (`--round-models`) and into the trace metadata
   (`card_id`, `round`, `engine` + the five fields) and each score's `metadata`.
3. Breaker: with `circuit_breaker` on or shadow, postflight appends one `round_outcome` event to
   `state/breaker-events.jsonl` (`from_state == to_state`, `reason` = success|failure, `round` + the
   five fields). It is a record, not a transition; breaker state is unchanged.
4. Round telemetry (`round-telemetry.jsonl`): the row gets the five fields parsed from the status line.

## Backfill

`scripts/backfill_round_models.py` tags past Hermes rounds without `coder_model=` by the cutover:
finished before 21:07 PT is `mlx-community/Qwen3.6-35B-A3B-4bit`, started at or after is
`mlx-community/Inkling-2-Mini-4bit`, a round spanning it is `ambiguous`. It prints JSON rows; `--out FILE`
appends them to a separate JSONL (refused inside the jobs dir). Status files are never rewritten. Cloud
rounds are out of scope.

No flags, routing or merge-gate changes.
