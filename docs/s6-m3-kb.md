# S6/M3 — KB repo (preference/, memory/) + KB MCP server

## Summary

Git-backed Markdown knowledge-base with five memory types: **policy**,
**preference**, **fact**, **episodic**, **trace**.  MCP tools:
`get_preferences`, `recall`, `remember` (confirm before save),
`supersede`.

## Memory types

| Type       | Directory      | Description                              |
|------------|----------------|------------------------------------------|
| policy     | `policy/`      | Rules & constraints                      |
| preference | `preference/`  | User preferences                         |
| fact       | `fact/`        | Factual knowledge                        |
| episodic   | `episodic/`    | Life events / interactions               |
| trace      | `trace/`       | Reasoning traces                         |

## MCP tools

| Tool           | Description                                              |
|----------------|----------------------------------------------------------|
| get_preferences| Return current user preferences (read-only)              |
| recall         | Retrieve memory entries (exact; semantic deferred)       |
| remember       | Store a new memory entry (requires confirmation)         |
| supersede      | Replace an existing entry with a newer version           |

## Design decisions

### Single-writer, supersede, provenance

- **Single-writer**: All writes are serialized via a file-level lock
  (`fcntl.flock` on `.kb_lock`).  Concurrent writes are serialized —
  tested (thread-level and cross-process).
- **Supersede keeps history**: When an entry is superseded, the old
  version is preserved as `{filename}_v{N}.md`.  Nothing is ever
  deleted; history is append-only.  The `supersedes` key in the
  frontmatter of each versioned file points to the previous version's
  `entry_id`, forming a chain.
- **Provenance on every fact**: Every entry file contains a YAML-like
  frontmatter block with `author`, `timestamp`, `source`, and
  `entry_id` (SHA-256 of content + timestamp, first 16 hex chars).
  Superseded entries carry a `supersedes` key pointing to the actual
  version being replaced.

### Filesystem substrate

- The file is the transaction unit; a git commit is the transaction.
  Each write stages **only the file it wrote** (`git add -- <file>`)
  and commits it under the write lock.  If the commit fails, the file
  is unstaged and deleted, and the error is raised, so no uncommitted
  entry is left behind.  If the KB root is not itself the top level of
  a git repo (e.g. a temp dir, or a dir nested in another repo), the
  commit is skipped and nothing is staged into any enclosing repo.
- Personal memory is class P: local engines only (strands, hermes).
- No personal data committed to this repo.

### Retrieval

- `recall()` supports exact retrieval by memory_type, filename, or
  substring query.  Semantic retrieval on demand is **not implemented**
  in M3; it is deferred to a later M card.

## stdio MCP server

`python -m factory.kb.server` speaks line-delimited JSON-RPC 2.0.
Setup comes only from the server's environment, never from the client:

| Env var          | Meaning                                         |
|------------------|-------------------------------------------------|
| `KB_MEMORY_ROOT` | KB repo root (an external KB directory outside this repo; default set in `factory/external_names.py`) |
| `KB_FLAGS_PATH`  | flags file (default: repo `config/factory-flags.yaml`) |

`remember` / `supersede` are two-step.  A call with `"propose": true`
returns `{"token", "proposal"}` and writes nothing.  A second call with
`{"token": ...}` on the **same method** saves exactly the proposed entry.
Tokens are single-use and expire after 5 minutes.  The token is turned
into a per-call confirmation callback (matching `action`, `memory_type`,
`filename`, `content`); the server's shared state is not modified.

## kb-init.sh

`ops/setup/kb-init.sh [KB_ROOT]` resolves `KB_ROOT` against `$PWD`,
collapses `.`/`..` lexically and resolves symlinks on the deepest
existing ancestor (`pwd -P`).  `REPO_ROOT` comes from
`git -C <script dir>` (fallback: two directories above the script, never
`$PWD`).  It refuses `KB_ROOT == REPO_ROOT` or anything below it.

## Feature flag

`kb_mcp: off` (default).  Rollback: set flag to `off`; KB repo stays
local untouched.

## Personal data

Class P — local engines only (strands, hermes).  No personal data is
committed to this repository.

## Costs

$0 (local filesystem operations only).

## Exit-criterion status (M3)

All rows below are covered by `tests/test_kb_server.py`.  Full suite at
round 5: 1328 passed, 5 skipped, 0 failed.

| Criterion | Status | Tests |
|-----------|--------|-------|
| remember needs confirmation | PASS | `ConfirmationError` without callback / on decline; stdio refuses without token (`test_mcp_stdio_server_remember_without_token_fails`) |
| supersede keeps history | PASS | old versions kept, `_vN.md` chain via `supersedes` (`test_supersede_chain_provenance`, `test_supersede_provenance_written_to_file`) |
| Every fact has provenance | PASS | `author`, `timestamp`, `source`, `entry_id` in every file header; key fields can't be overridden by callers |
| Concurrent writes serialized (tested) | PASS | threads, and 3 separate processes (`test_cross_process_concurrent_supersede`) |
| Commit = txn | PASS | only the written file is committed; a failed commit removes the file (`test_remember_commits_only_the_written_file`, `test_failed_commit_removes_written_file`) |
| stdio confirm-token flow saves | PASS | `remember` and `supersede` propose → confirm end to end over a real subprocess; tokens single-use and bound to their method |
| kb-init.sh guard works | PASS | runs the script: relative, `.`, `..`, trailing `..`, symlink into repo → exit non-zero; outside repo → KB created |

Not done (out of scope for M3): semantic retrieval (exact retrieval only).
