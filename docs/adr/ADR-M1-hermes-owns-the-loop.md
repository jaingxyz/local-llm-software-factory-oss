# ADR-M1 — Hermes owns the loop

| Field | Value |
|---|---|
| **Status** | Proposed |
| **Date** | 2026-10-30 |
| **Author** | Drafted by factory agent; requested by the maintainer 2026-10-30 |
| **Supersedes** | "LangGraph owns the loop" (no ADR file found in this repo; see cross-reference below) |
| **Review** | Claude (local Claude CLI; class-P decision 2026-10-24) |
| **Approvals** | Claude: pending (round 2) · the maintainer: pending (merge blocked by `jobs/factory-30-m1-adr-hermes-owns-loop.merge-pending`) |
| **Feature flag** | None (docs only; `personal_memory` stays `off`) |
| **Cost** | $0 (no new deps, no network) |
| **Rollback** | Revert the PR |

---

## Context

The factory's control loop was previously documented as "LangGraph owns the loop" — LangGraph's checkpointer, thread management, state graph, and interrupt/resume mechanism were the canonical description of how rounds execute, recover, and persist.

With the shift to the Hermes-centric architecture (strands + hermes engines, class-P local-only), the **Hermes session database** now provides the equivalent persistence, rewind, and branching capabilities.

This ADR formalises that mapping and establishes that **Hermes owns the loop** — LangGraph is a tool within the loop, not the loop itself.

### Source

Plan v3 §6.3 M1: *"ADR 'Hermes owns the loop,' superseding 'LangGraph owns the loop.' LangGraph's checkpointer role maps onto the Hermes session DB."*

### Cross-reference: "LangGraph owns the loop" ADR

No ADR file for "LangGraph owns the loop" was found in this repo (`docs/adr/` did not exist). A search of the separate personal-agent repo also found no such ADR markdown file (only compiled bytecode caches). Not found in this repo or the personal-agent repo. If it exists elsewhere (e.g., plan v3), it must be marked **Superseded by ADR-M1** there.

---

## Decision

**Hermes owns the control loop.** The Hermes session database is the single source of truth for round state, persistence, rewind, and branching.

### Mapping table: LangGraph → Hermes

| LangGraph concept | Hermes equivalent | Notes |
|---|---|---|
| **Checkpointer** (persist graph state between steps) | **Session DB** (persist session state between turns) | The Hermes session DB stores the full state snapshot; LangGraph's `MemorySaver`/`SqliteSaver` writes are no longer the authoritative persistence layer. |
| **Thread** (isolated execution context) | **Session** (isolated user/session context) | Each Hermes session corresponds to one LangGraph thread. Session ID maps to thread ID. |
| **State** (mutable graph state dict) | **Session state** (current turn state) | The Hermes session state maps to the LangGraph `State` object. |
| **Checkpoint history** (fork from a past checkpoint) | **Session rewind / branch** (rollback to a prior turn, create a new branch) | Rewinding a Hermes session to a prior turn corresponds to forking from a past LangGraph checkpoint. |
| **`interrupt()` / resume** (pause at a node, resume later) | **Approval gate** (Hermes pauses and waits for human/MCP approval) | The approval gate is the Hermes-level equivalent of LangGraph's interrupt + resume. It is target behaviour — enforced by the Hermes session controller (not yet implemented), not by LangGraph's `Interrupt` exception. |
| **Scheduled / background runs** | **Cron sweeps** | LangGraph's scheduled/background runs map to Hermes cron sweeps for deterministic memory maintenance. |

### Five memory types and MCP tool contract

The factory's git-backed Markdown knowledge base supports five memory types, each stored as a file in the external KB directory at `$KB_MEMORY_ROOT` (outside this repo):

| Memory type | Purpose | Retrieval |
|---|---|---|
| **policy** | Factory policies, ADRs, decision logs | Exact retrieval every turn (matched by filename/prefix) |
| **preference** | User preferences, style guides, constraints | Exact retrieval every turn (matched by filename/prefix) |
| **fact** | Factual knowledge (models, endpoints, configs) | Exact retrieval every turn (matched by filename/prefix) |
| **episodic** | Past rounds, decisions, outcomes | Semantic recall on demand |
| **trace** | Execution traces, logs, diagnostics | Semantic recall on demand |

**MCP tools** (available to Hermes):

| Tool | Description |
|---|---|
| `get_preferences` | Return the user's current preferences (from `preference` memory type) |
| `recall` | Retrieve entries from the KB (exact retrieval on policy, preference, and fact; semantic retrieval on episodic and trace on demand) |
| `remember` | **Confirm before save** — prompts the user/approver before persisting to the KB |
| `supersede` | Mark an existing KB entry as superseded (replaces `remember` for updates) |

**Retrieval contract:**

- **Exact retrieval** every turn: the system retrieves all relevant KB entries by filename/prefix matching. This is a **deterministic pre-turn step** done by Hermes code, not an LLM tool call.
- **Semantic retrieval on demand**: when the user or a cron sweep requests it, semantic search is performed on episodic and trace memory types. This is triggered deterministically, not by the LLM.

### Deterministic sweeps vs "LLM never drives tool calls"

**Risk:** This ADR could conflict with the existing policy that "the LLM never drives tool calls."

**Resolution:** The contract is resolved by distinguishing *who initiates* each operation from *what the LLM sees*:

- **Exact retrieval every turn** is a deterministic pre-turn step done by Hermes code, not an LLM tool call. The system loads policy, preference, and fact entries by filename/prefix before the LLM runs.
- **Semantic `recall` on demand** is triggered deterministically — by the user or by a cron sweep — not by the LLM.
- **Writes** go through `remember`/`supersede`, behind the confirm/approval gate, and are started by deterministic code (cron sweeps or user-initiated requests). The LLM reads memory but does not write to it.

This preserves the "LLM never drives tool calls" constraint: the LLM never decides *which* tools to call or *when* to call them. All memory operations are initiated by deterministic code or user action.

### Class-P boundaries

- **Class P (personal):** Personal memory is class P — local engines only (`strands`, `hermes`). Never `agy` or `cloud`.
- **Filesystem substrate:** The file is the transaction unit, and a git commit is the transaction. The git-backed KB lives in the external KB directory at `$KB_MEMORY_ROOT` (outside this repo). It holds all five memory types (policy, preference, fact, episodic, trace), and `preference` and `episodic` entries are class P.
- **Personal data:** This repo holds no KB content. Personal data (preferences, episodic entries with PII) lives in the external KB directory, never in this repository.
- **Engine guard:** The `personal_memory` flag must be `off` (default) or `readonly`. No write operations are permitted from this repo. Writes come in later M cards, behind their own flag and approval, and only on local engines.

---

## Consequences

### Positive

1. **Clear ownership:** The Hermes session DB is unambiguously the source of truth for loop state. No ambiguity about whether LangGraph or Hermes "owns" persistence.
2. **Deterministic sweeps:** Memory operations are initiated by deterministic code (cron sweeps) or user action, not LLM-driven, preserving the "LLM never drives tool calls" constraint.
3. **No new dependencies:** This ADR is documentation only. No code changes, no new deps, no cost.

### Negative

1. **No LangGraph ADR exists yet:** The superseded "LangGraph owns the loop" ADR was not found in this repo or the personal-agent repo (only bytecode caches). If it exists elsewhere (e.g., plan v3), it must be marked **Superseded by ADR-M1** there.
2. **Documentation-only:** This ADR does not change any code. The mapping is aspirational until the Hermes session DB implementation is complete.

### Neutral

1. **Feature flag unchanged:** `personal_memory` stays `off`. No runtime impact.
2. **Caps $0:** No new dependencies, no network calls, no cost.

---

## Rollback

Revert the PR. No code was changed; no feature flags were modified; no dependencies were added. The files changed are:

- `docs/adr/ADR-M1-hermes-owns-the-loop.md` (this file)
- `docs/adr/README.md` (ADR index)
- `docs/s6-personal-memory.md` (new "Related ADRs" section linking to this ADR)

---

## Status

**Proposed** — awaiting Claude review (round 2) and the maintainer's approval. Merge is blocked by `jobs/factory-30-m1-adr-hermes-owns-loop.merge-pending`.

---

## See also

- [S6 — personal-memory read-only adapter](../s6-personal-memory.md) — read-only KB adapter, not part of factory build/ship (flag `personal_memory` stays `off`)
- Plan v3 §6.3 M1 — source requirement for this ADR (text-only reference; plan v3 is not a file in this repo)
