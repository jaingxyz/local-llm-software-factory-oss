# Strands Engine & Empty-Round Detection

## 1. Overview

The Strands engine provides local autonomous coding agent capabilities using the `strands` library running against a local OpenAI-compatible endpoint on `http://127.0.0.1:8000/v1` (Rapid-MLX serving Qwen models).

Components:
- `factory/engine/strands_engine.py`: `StrandsEngine` adapter implementing the `CodingEngine` interface.
- `factory/engine/strands_session.py`: Standalone single-session runner executing in a target worktree.
- `factory/engine/round_check.py`: Empty-round detection utility (`check_round`).
- `factory/runner/hooks.py`: CLI hooks entry point supporting the `round-check` subcommand.

## 2. Strands Session Runner (`factory/engine/strands_session.py`)

### 2.1 Tool Execution & Prompting
- **Tools**: Provides `read_file`, `write_file`, `edit_file`, and `run_shell` scoped strictly inside `WORKDIR`.
- **System Prompt**: Configured for Python codebase tasks ("You are a senior Python software engineer working autonomously on a Python codebase using file and shell tools...").
- **Sampling Temperature**: Default `0.2` (capped at `<= 0.2`, configurable via `STRANDS_TEMPERATURE`).
- **Model Resolution**: Resolves model ID dynamically from `GET /v1/models` on `127.0.0.1:8000` when `STRANDS_MODEL` is unset.
- **Nudge Loop**: If a model turn finishes with zero tool calls and no edits to the worktree, the runner re-prompts up to 2 times with:
  `"You must use the tools read_file/edit_file/write_file/run_shell to make the changes; do not reply in prose."`
- **Output Logging**: Logs the final assistant message (first 2,000 characters, secrets scrubbed) and a structured JSON summary (`Session complete: {"kind": "session", "tool_calls": N, ...}`).
- **Exit Code 5**: Exits with return code 5 if `tool_calls == 0` or no file changed in `WORKDIR` (git status/HEAD compared to start).
- **Transient retry & compaction (factory-60)**: `TransientRetryHook` repeats a single model call on transient engine errors (2s/4s/8s backoff, at most 3 retries, then a `:8000` health check, at most one Rapid-MLX LaunchAgent restart and one resume). `SummarizingConversationManager` on the local model compacts the conversation proactively at 0.65 of a 65,536-token window and keeps the task pinned. See [stall-retry-compaction.md](stall-retry-compaction.md).

### 2.2 Import Shadowing Resolution
The engine adapter was renamed from `factory/engine/strands.py` to `factory/engine/strands_engine.py`. This ensures `import strands` resolves to the installed `strands` library regardless of whether `factory/engine` is on `sys.path`, allowing `python factory/engine/strands_session.py` to run without requiring the `-P` flag.

## 3. Empty-Round Detection (`factory/engine/round_check.py`)

`check_round(worktree, start_head=None, start_state=None, session_log=None)` inspects a completed round:
1. **Session Log**: If `session_log` reports `tool_calls: 0` (reading the last `Session complete:` summary line), the round is immediately classified as `FAILED("empty round")`.
2. **Git Commits**: If `HEAD` differs from `start_head`, the round produced commits (`OK("commit")`).
3. **Worktree Diff vs Round Start**:
   - `compute_worktree_fingerprint(worktree)` computes a sha256 content fingerprint combining `git status --porcelain`, `git diff HEAD`, and untracked file stats.
   - If `start_state` is provided (as a fingerprint, diff hash, or status string), current state is compared directly against `start_state`. If unchanged, returns `FAILED("empty round")`.
   - If `start_state` is None (assumed clean start), modifications in `git status --porcelain` or `git diff start_head` return `OK("worktree modified")` / `OK("worktree diff")`.
4. **Empty Round**: If no commits and no diff vs round start exist, returns `FAILED("empty round")`.

## 4. Runner Integration (`factory-job.sh`)

At round start, `preflight` automatically records the worktree fingerprint into `state/round_check/<card>.json` (or the caller may capture it and pass `--start-state`).

At round completion, the runner hook `round-check` evaluates worktree changes:

```bash
$PY -m factory.runner.hooks round-check \
    --card "$card" \
    --worktree "$WT" \
    --start-head "$start_head" \
    [--start-state "$start_state"] \
    --session-log "$SESSION_LOG"
```

- If `--start-state` is omitted, `round-check` loads the recorded fingerprint from `state/round_check/<card>.json`.
- **Exit Code 0**: Round produced changes; proceed to acceptance tests and reviewer pipeline.
- **Exit Code 6**: Empty round detected.

### Invariant Semantics in `factory-job.sh`:
- When exit code 6 is received, `factory-job.sh`:
  1. Marks card status as `"failed empty round"`.
  2. Completely skips Claude review (avoiding review of byte-identical diffs even if the round started dirty).
  3. Generates a needs-action report with the failure diagnosis.
  4. Never leaves the final card status as `"running"`.

## 5. Tool-call failures on local Qwen (Card 27)

Symptom (factory-26 r1/r2): r1 made 13 tool calls, ended on the prose
"The old string is too long. Let me write the entire file instead:" and exited 5;
r2 raised `MaxTokensReachedException` 8 s into the round (exit 1).

### 5.1 Reproduction (2026-10-28, rapid-mlx `qwen3.6-35b-4bit`, parser `qwen3_coder_xml`)

| Request | Result |
|---|---|
| Direct, 1 tool (`write_file`), user content as string, stream and non-stream | `finish_reason=tool_calls`, 39 tokens, correct args |
| Strands session, 4 tools, user content as `[{"type":"text",...}]`, stream | `finish_reason=stop`, 19-32 tokens, **empty** content, 0 tool calls (live test rc=5) |
| Same Strands body replayed non-stream (3x) | `stop`, content like `<tool_call>$\`\n...`, invented param `fullscreen` |
| Same body, cache-busted system prompt / temp 0 / explicit `enable_thinking` | `tool_calls`, correct |
| Same identical body ~10 min later | `tool_calls`, correct (failure is transient) |

The request payloads were otherwise equivalent (same `max_tokens` 8192, temperature
0.2, no `chat_template_kwargs`; the server already injects `enable_thinking=False`
for tool requests, log tag `R12-T1F`, so thinking was **not** eating the budget).
The difference is server state: a deterministic bad generation on a 832-token
prefix-cache hit that cleared later. Server log (`/tmp/rapidmlx/serve.log`) shows
the two mechanisms that turn a bad generation into a failed round:

1. **Dropped tool calls.** `qwen3_coder_xml: the model called 'write_file\n<parameter=content'
   ... which this request did not declare (4 tool(s) declared). The call is not executed
   and its markup is removed`. The client receives prose + `finish_reason=stop`, so
   Strands ends the turn normally (r1: announced a whole-file write, call dropped).
2. **Repetition guard reported as length.** `repetition-guard stop; finishing stream with
   finish_reason=length (~280 tokens)`. Strands maps `length` to
   `MaxTokensReachedException`, which the runner treated as fatal (r2: rc=1 in 8 s).

Also seen: a tool call truncated by `max_tokens` is returned as
`finish_reason=tool_calls` with arguments `{` (log tag `SSE-FALLBACK-TC-MERGED`);
Strands passes an empty input to the tool, which errors and the model retries.

### 5.2 Fix (client side, `strands_session.py`)

- `chat_template_kwargs.enable_thinking=False` sent explicitly (via `extra_body`)
  instead of relying on the server heuristic; `max_tokens` 8192 -> 16384
  (`STRANDS_MAX_TOKENS`) so whole-file writes fit.
- Recovery loop: a cut-off turn (`MaxTokensReachedException`), or a session with
  tool calls but no worktree change, is re-prompted with `RECOVER_PROMPT` up to 3
  times. The 0-tool-call `NUDGE_PROMPT` loop (2x) is unchanged.
- `edit_file(path, old, new, start_line=0, end_line=0)`: line-range replacement
  (line numbers from `read_file`); `old` pasted with the `read_file` gutter
  (`   12|`) is accepted; trailing-whitespace-tolerant unique line match as
  fallback; errors point to the line-range form. System prompt tells the model to
  use line ranges for large edits instead of long `old` strings.

### 5.3 Server side (not changed; optional)

No server change is required. If dropped/garbled tool calls recur on cache hits,
restart with `--disable-prefix-cache` added to the existing
`rapid-mlx serve qwen3.6-35b-4bit --port 8000 --no-spec-decode --context-length 131072`
command (the host's window since factory-103; this section was written against 262144) to confirm the prefix cache is the trigger, and report it upstream.

### 5.4 Tests

- `tests/test_strands_edit_recovery.py`: offline (edit modes, params, recovery loop).
- `tests/test_strands_session_live.py`: two live sessions (create file, one-line
  edit in a 120-line file). Opt-in only (`FACTORY_RUN_LIVE=1`); also skips if
  `FACTORY_SKIP_LIVE=1`, strands missing, `:8000`
  not answering in 2 s, or the session exceeds 300 s (model busy).
