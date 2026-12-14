# Observability

Logs, status files, reporting, learning log, stall detection, and kanban mirror.

## Directory layout

Runtime state lives across three locations:

| Location | Content |
|----------|---------|
| `state/` (in repo) | Breaker events (`state/breaker-events.jsonl`), engine health (`state/engine_health.json`), stall tracking (`state/stall/<card>.json`), shadow comparisons (`state/shadow/<card>.json`), langfuse spool (`state/langfuse-spool.jsonl`) |
| `state/learn/` | Decisions log (`state/learn/decisions.jsonl`), outcomes (`state/learn/outcomes.json`), lessons (`state/learn/lessons.json`), card memory (`state/learn/cards/<card>.md`) |
| `~/.hermes/handoffs/` | Jobs (`jobs/<card>.r*.status`, `.log`, `.review.md`, `.tests.log`), Tasks (card specs, `.hold`, `.failed`), Scripts (wrapper scripts) |

## Logs and status files

Each round produces these files in `~/.hermes/handoffs/jobs/`:

| File | When | Purpose |
|------|------|---------|
| `<card>.r1.status` | After every round | Round status (running, done, aborted, failed, etc.) |
| `<card>.r1.log` | After every round | Full engine output |
| `<card>.r1.tests.log` | After tests | Test pass/fail/skip counts |
| `<card>.r1.review.md` | After Claude review | Review findings (BLOCKING/MAJOR/MINOR) |
| `<card>.r1.note` | Auto-recovery | Recovery notes with stall reason, log lines, review findings |
| `<card>.merged` | On merge | Marker that card was merged into main |
| `<card>.merge-pending` | After merge script | Wait marker for git log confirmation |
| `strands.broken` | Manual | Marker that strands engine is broken (checked by `factory/kanban/engine_choice.py:is_strands_broken()`) |

## factory-report.sh

External operator script at `~/.hermes/bin/factory-report.sh`. Called by the factory in several scenarios:

```bash
~/.hermes/bin/factory-report.sh <card-id> <event-type> <summary>
```

Events: `needs-action`, `stuck: <reason>`, `batch-finished`, `failed: <reason>`. Sends a Grok Bot webhook report.

Called from:
- `factory/kanban/orchestrator.py:send_report()` — when cards are stuck or batch finishes
- `factory/runner/auto_recovery.py:_escalate_stuck()` — when retry cap is exceeded

## Langfuse (local-only)

Per-card Langfuse scores are posted to a self-hosted Langfuse instance (default `http://localhost:3000`) via `factory/s0/langfuse_scores.py`.

Scores posted per card trace:
- `ci_result`: pass / fail / none
- `claude_verdict`: APPROVE / CHANGES_REQUESTED / NONE
- `fix_rounds`: integer
- `wall_time_s`: float (seconds)
- `tokens`: integer (always 0 from factory itself; may come from engine output)
- `cost_usd`: float (always 0 from factory; may come from cloud engine)
- `engine`: hermes / strands / grok / antigravity / claude / agy

If Langfuse is unreachable or keys are missing, failed scores are appended to `state/langfuse-spool.jsonl` for later replay. Spool entries contain only numeric/categorical scores with deterministic `<trace_id>:r<round>:<metric>` IDs — no card content, no prompts, no code.

Env vars:
- `LANGFUSE_HOST` or `http://localhost:3000` (default)
- `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`
- `FACTORY_LANGFUSE_ALLOW_REMOTE` — must be `"1"` to allow non-localhost hosts (default: refuse)

## Learning log (L0)

When the `learning_log` flag is on (default), two types of rows are appended to `state/learn/decisions.jsonl`:

### routing_decision rows

```json
{
  "row_type": "routing_decision",
  "id": "uuid",
  "ts": "ISO-8601",
  "card": "card-123",
  "data_class": "class-O" | "class-P",
  "engine": "hermes" | "strands" | "agy",
  "alternatives": ["strands", "agy"],
  "confidence": 0.85,
  "breaker_states": {"claude": "closed", "strands": "closed"},
  "flags_snapshot": {"engine": "strands", "stall_detection": "on"}
}
```

For class-P cards, non-ID fields are stripped (no prompt, code, or message content).

### Outcome rows

```json
{
  "row_type": "outcome",
  "id": "uuid",
  "decision_id": "from-routing-decision",
  "ts": "ISO-8601",
  "card": "card-123",
  "data_class": "class-O" | "class-P",
  "tests_rc": 0,
  "claude_verdict": "APPROVE" | "CHANGES_REQUESTED" | "NONE",
  "provisional": false,
  "rounds": 2,
  "wall_time_s": 180.5,
  "tokens": 0,
  "cost_usd": 0.0
}
```

**Class-P safety**: routing_decision class-P rows strip to IDs only (card, data_class). Outcome rows keep all fields because they contain only numeric or enum data (no prompts, code, or message content).

### Join to labeled rows

`factory/learn/decisions.py:join_to_labeled()` joins routing_decision + outcome rows into labeled rows — but **only** where `claude_verdict != 'NONE'` AND `provisional == False` (i.e., labeled by Claude, not Grok-provisional).

### When the flag is off

When `learning_log` is off (default at code level, but the file currently sets it to `on`), all entry points are no-ops — no files are created or written.

## Stall detection

`factory/s0/stall.py:StallTracker` tracks progress for each card:

- **Progress signals**: git HEAD changes, passed test count going up, failing test count going down
- **Stall threshold**: 15 minutes of no progress by default; `FACTORY_STALL_MINUTES` overrides it (host: 50, see docs/stall-retry-compaction.md)
- **Modes**:
  - `off` — never reports a stall (today's default behaviour for new cards)
  - `shadow` — reports a stall, action is 'log' only (state persisted, but exit 0)
  - `on` — action is 'escalate' (caller ends the run and hands to escalation path, exit 4)

Stall state is persisted to `state/stall/<card>.json` (overridable via test `state_dir`).

## Learning loop

The learning loop (Card 23) consists of several components:

### Advisor (`factory/learn/advisor.py`)

Recommends engine, expected rounds, and approved lessons for a card:
- Respects engine allowlist (agy, hermes, strands)
- Class-P rule: never agy for class-P
- Requires 3+ similar cards (by card_kind) before data-driven recommendations
- Falls back to defaults (`strands` by default from flags) when insufficient data
- Injects up to 8 approved lessons into the prompt, highest evidence first, and logs their ids and the round in the `advice` row of `decisions.jsonl`

### Lessons aggregator (`factory/learn/lessons.py`)

Produces `state/learn/lessons.json`:
- Engine success rate and median rounds by card kind (runner, learn, breaker, kanban, engine, s0, tests, docs, general)
- Recurring Claude blocker themes as do/don't lines with evidence counts and source cards
- Each lesson has: id, text, theme, evidence (count, source_cards), status (proposed/approved/rejected/retired)
- Only approved lessons are used; new lessons start as "proposed"
- factory-110 (`lesson_auto_approve: on`): `record-outcome` auto-approves a proposed lesson with >= 2 source cards once a card that received it, or one of its source cards, merged. It auto-retires an approved lesson after >= 2 consecutive post-injection failed rounds on its own theme. Retired and rejected lessons are kept and preserved. Each change is a JSON line in `state/learn/lesson-status.log` (ts, lesson_id, old_status, new_status, reason). `lessons.json` is backed up to `lessons.json.bak-<UTC stamp>` (newest 20 kept) before each write. See `docs/learning-loop.md`.

### History parser (`factory/learn/history.py`)

Scans job artifacts (`<card>.r<N>.status`, `.review.md`, `.tests.log`, `decisions.jsonl`) into `CardOutcome` records:
- card_kind classification (by files touched: factory/runner/, factory/learn/, factory/breaker/, etc.)
- Blocker categories (tests writing into real state, wrong arg order, malformed scripts, syntax error, missing flag check, class-P violation)
- Engine per round, rounds to merge, empty rounds count, stalls count
- Per-round Claude verdicts and blocker themes (`round_verdicts`, `round_blockers`, factory-110)

### Card memory (`factory/learn/card_memory.py`)

Builds running per-card memory from:
1. GitHub PR review comments (source of truth, via `gh pr view`)
2. Offline fallback: `jobs/<card>.r<N>.review.md`, `.status`, `.tests.log`

Outputs:
- Compact running memory (~4k cap) with open findings first, then fixed, then round history
- PR checklist format for posting to GitHub PR comments

## Kanban mirror

The kanban orchestrator mirrors internal card state to the Hermes kanban board (`software-factory`):

- Board columns: `blocked`, `scheduled`, `ready`, `running`, `review`, `done`
- State mapping: queued→ready, held→scheduled, building/running→running, in-review/approved/changes-requested→review, merged→done, blocked/stuck/failed→blocked, todo→todo (preserved)
- Columns are updated every orchestrator tick (5-min cron)
- Board tasks are created with `board.create_task()` when missing, updated via `board.move_task()`
- The maintained mirror script `factory-kanban-sync.sh` (factory-75) is installed by `factory-report.sh` when `kanban_claim_lane` is off; the retired copy at `ops/hermes/retired/` is the factory-61 variant
- Every project board, not only `software-factory` (factory-223, `factory/kanban/mirror_boards.py`, called from the same script): each card goes to the board of its target repo (`factory/kanban/board_membership.py`, the factory-216 helper; no repo record means the factory board). State from factory records, precedence merged (done, comment with PR and time) > running round (ready, body "Building, round N"; the mirror holds no claim, and Hermes requeues unclaimed `running` tasks to `ready` every tick, so writing `running` would flip on each pass) > `.hold`/`.failed` (blocked with reason) > `queue.json` (ready, created in queue order) > no record (todo, reported). Tasks match by stored card id, then title. Only the newest version of a card family is mirrored; older versions and cards superseded by a fixed phrase plus a card id are reported, never changed. An unmatched open task is archived (never deleted) only when its title clearly names one merged card on that board; everything else is left and reported. Boards are never created; done tasks are never reopened; `.hold` files and the queue are never touched.
- First write lock: `~/.hermes/handoffs/jobs/kanban-mirror.armed` holds the installed script's sha256. A missing or mismatched marker makes the pass a silent dry run (no kanban, log or backup writes, and no stdout, which `factory-report.sh` appends to the log) that writes `kanban-mirror.report.md` (before/after counts per board, archived and unresolved tasks) and then the marker. `--dry-run` prints planned changes and writes nothing. Writing passes back up each changed board DB once (`~/factory-backups/kanban-sync/<board>.<timestamp>.db`, newest 48 kept per board), log only changes, and rotate `kanban-sync.log` by size (5 MB, numbered copies `.1`–`.3`).
- With `kanban_claim_lane: on` the board is the control plane: claims, heartbeats, run history (`hermes kanban runs <tid>`), review/block/complete write-backs (`docs/kanban-control-plane.md`); lane writes are logged as `KANBAN …` lines in each round's job log

### Decisions log integration

Every board state change is logged as a kanban decision to `state/learn/decisions.jsonl`:

```json
{
  "row_type": "kanban_move",
  "card": "factory-20-readme-design-docs",
  "round": 1,
  "engine": "strands",
  "from": "ready",
  "to": "running",
  "reason": "started r1 on strands",
  "ts": 1697234567.89
}
```

---

See also:
- [Architecture](architecture.md) — observability modules (breaker, s0, learn)
- [Card Lifecycle](card-lifecycle.md) — status files and markers
- [Flags & Kill Switch](flags-and-kill-switch.md) — observability flags (stall_detection, langfuse_scores, learning_log, auto_stall_recovery)
