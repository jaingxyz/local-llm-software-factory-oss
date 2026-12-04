# S3 — Strands Engine Cutover

**Card:** factory-08-s3-strands-engine
**Branch:** `card/factory-08-s3-strands-engine`
**Data class:** O (open cards only; class-P unchanged)
**Flag:** `engine` value unchanged (already `strands` in `config/factory-flags.yaml`)

## Summary

This card records the Strands engine status. The StrandsEngine adapter exists,
can parse token output, and enforces the 45-minute wall-clock cap.  The
`config/engines.yaml` entry for `strands.cmd` is `null` because
`strands_session.py` does not yet exist and must be extracted from
`~/.strands-pilot/bench_card.py` (see DECISION.md at
`~/code/sample-app-app-plan/bench/DECISION.md`).  Until deployed, config-driven
runs return `status="failed"` with a clear error.  Explicit `cmd` passed to
`StrandsEngine()` continues to work via injected runners in tests.

## Changes

| File | Change |
|------|--------|
| `config/engines.yaml` | Strands.cmd: null (BLOCKED: needs `strands_session.py`) |
| `factory/engine/strands_engine.py` | Token-parsing helper, passes parser to `_run_engine` |
| `factory/engine/base.py` | `_run_engine` uses `communicate()`, handles timeout + kill |
| `tests/test_engine.py` | Real-subprocess tests, TODO/unverified refusal tests |
| `docs/s3-strands.md` | This file — cutover criteria |

## Strands Pilot Runner (Oct 24 Benchmark)

The benchmark used two scripts at `~/.strands-pilot/`:

| Script | Purpose |
|--------|---------|
| `strands_card.py` | Full harness — card lifecycle (build → verify → retry → Claude review → fix rounds) |
| `bench_card.py` | Bench harness — serial card driver with worktree management |

Both use the Strands library (`strands.Agent`, `strands.models.openai.OpenAIModel`)
targeting `http://127.0.0.1:8000/v1` (Qwen3.6-35B-A3B-4bit via Rapid-MLX).

The factory StrandsEngine expects a simpler **session-only** runner:

````
~/.strands-pilot/bin/python ~/.strands-pilot/strands_session.py \
    --prompt PROMPT_FILE --in WORKDIR
````
(Add `--dry` to skip hardware checks when running dry canary.)

`strands_session.py` does not yet exist as a standalone file.
Per the DECISION.md (~/code/sample-app-app-plan/bench/DECISION.md), it should be
extracted from `~/.strands-pilot/bench_card.py` (`_strands_session()` + `TOOLS` + `model()`).

## Cutover Criteria

The Strands engine is considered ready for production when ALL of the
following are met:

1. **Unit tests pass** — `pytest` on this card returns exit code 0 (284+ tests).
2. **Canary passes** — `bench/s2_canary.py --engine strands` runs on all 5
   fixture cards with `status == "ok"` (`--dry-run` or `--live`).
3. **Live canary succeeds** (at least one of the following):
   - `bench/s2_canary.py --engine strands --live` runs on 1 fixture card,
     produces `status == "ok"`, and `verify_passed` is true.
   - **OR** — a skip reason is recorded in `bench/results/s3-skipped.txt`
     because `strands_session.py` has been built and deployed, the model
     server is reachable, and no other local agent is running.
     (Note: a recorded skip reason does NOT satisfy criteria 4–5 below;
     those require actual canary runs on all 5 fixture cards.)
4. **Quality parity** — Strands canary result equals or exceeds the Hermes
   baseline on **all 5** of the 5 fixture cards (fresh Claude review verdict
   PASS or CHANGES, never FAIL).
5. **CI parity** — Strands produces CI-clean diffs (typecheck + unit tests) on
   **all 5** of the 5 fixture cards.
6. **Strands.cmd no longer contains "TODO" or "unverified"** in `config/engines.yaml`.

## Live Canary Result

Run:

```bash
PYTHONDONTWRITEBYTECODE=1 $HOME/.venvs/factory/bin/python \
    bench/s2_canary.py --engine strands --live --cards bench/canary-cards
```

Expected outcomes:

| Outcome | Action |
|---------|--------|
| Exit 0, status `ok` | Row recorded in `bench/results/` — cutover step 3 met |
| Exit 2, "no live agent slot" | Write skip reason to `bench/results/s3-skipped.txt` |
| Non-zero (other) | Record error in skip file; continue evaluating cutover |

## Notes

- **Flag unchanged**: `config/factory-flags.yaml` already says `engine: strands`.
  This card does not touch that file.
- **No live-runner edits**: The pipeline's `supervisor.sh` routing remains
  unchanged. Production requires building `strands_session.py` and updating
  the supervisor separately.
- **45-minute cap**: Enforced via `wall_cap_minutes` in `StrandsEngine`
  (passed to `_run_engine` in `base.py`).  Exit code 124 = timeout.
- **Secret scrubbing**: `_secret_filter()` (in `base.py`) removes env
  variables containing PASSWORD, SECRET, TOKEN, or API_KEY.
- **Token parsing**: `_parse_strands_tokens()` extracts counts from JSON
  or plain-text output (`input_tokens`, `output_tokens`).

## Shadow Run

The S3 shadow-run harness (`factory/engine/shadow.py`) allows Strands to run
alongside the primary coding engine in dry-run mode to observe and benchmark
behavior without affecting active cards.

### Configuration & Flag

- **Flag**: `strands_shadow` in `config/factory-flags.yaml` (`off|dryrun`, default `off`).
- When `strands_shadow != dryrun`: `run_shadow(...)` immediately returns `None` and performs no work.

### Execution Model

- **Harness Entrypoint**: `run_shadow(card, primary_result, *, flags_path=None, runner=None) -> dict | None`
- **Isolation Guarantee**: Runs StrandsEngine in a separate throwaway worktree copy (`tempfile.mkdtemp`), cleaned up immediately upon completion. When the primary is a git repository or linked worktree, an isolated local clone with detached HEAD is used so git refs, index locks, and commits never affect the primary worktree.
- **Read-Only Primary**: `primary_result` is never mutated.
- **No Git State Mutation**: Never pushes, commits, or opens PRs. Remotes and credential helpers are stripped, remote URLs are disabled via git config, and a pre-push hook blocks push attempts.
- **Hard Timeout**: Enforces a 600-second (10-minute) cap on the shadow runner.
- **Class-P Guard**: Strictly refuses class-P personal data cards using `config/repos.yaml` classification.
- **Comparison Output**: Writes telemetry to `state/shadow/<card>.json`:
  - `tests_rc`: return code from acceptance tests in shadow worktree.
  - `files_changed`: count of modified/added files.
  - `diff_size`: byte size of changes.
  - `wall_s`: elapsed execution wall-clock time in seconds.
  - `tokens`: total parsed token usage.
  - Telemetry contains strictly numerical and status metadata; no prompt, code, diff text, or stdout/stderr content is written to disk.
- **Fault Tolerance**: Any unhandled exception is logged and swallowed, returning `None` so the primary run is never interrupted or failed.
