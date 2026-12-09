# Architecture

Local LLM Software Factory — module overview.

## Directory structure

```
local-llm-software-factory/
├── config/                  # All YAML configuration
│   ├── factory-flags.yaml   # Feature flags (46 flags)
│   ├── cost-caps.yaml       # Cost caps ($0 defaults)
│   ├── engines.yaml         # Engine command definitions
│   ├── model-endpoints.yaml # Model endpoint registry
│   └── repos.yaml           # Data classification (class-P repos)
├── factory/                  # Python source code
│   ├── s0/                   # Guardrails (Step 0)
│   │   ├── killswitch.py    # Kill switch logic
│   │   ├── stall.py         # Stall detection (15-min threshold)
│   │   ├── escalation.py    # Round escalation logic
│   │   ├── cardsize.py      # Card size estimator
│   │   └── langfuse_scores.py  # Per-card Langfuse scores
│   ├── breaker/             # Circuit breaker (Step 1b)
│   │   ├── breaker.py       # CircuitBreaker (closed/open/half_open)
│   │   ├── store.py         # EngineHealthStore (persisted state)
│   │   ├── review.py        # ReviewQueue (Grok interim + Claude re-review)
│   │   ├── router.py        # Router (quota-aware routing)
│   │   ├── matchers.py      # Error pattern matching
│   │   ├── notifications.py # Notification outbox
│   │   ├── locking.py       # Cross-process file locking
│   │   └── flags.py         # Circuit breaker flag reader
│   ├── decider/             # Pure engine recommendation (Step 5)
│   │   └── decider.py       # decide() pure function
│   ├── engine/              # Coding engine adapters
│   │   ├── base.py          # Card, EngineResult, CodingEngine (ABC)
│   │   ├── hermes.py        # HermesEngine
│   │   ├── strands_engine.py # StrandsEngine
│   │   ├── antigravity.py   # AntigravityEngine (agy)
│   │   ├── shadow.py        # Strands shadow runner (dryrun mode)
│   │   ├── engine_select.py # get_engine() selection
│   │   └── round_check.py   # Empty-round detection
│   ├── kanban/              # Board-driven orchestrator
│   │   ├── board.py         # KanbanBoard (Hermes board adapter)
│   │   ├── cards.py         # CardMetadata, state derivation
│   │   ├── engine_choice.py # choose_engine() rules
│   │   └── orchestrator.py  # tick() — full orchestrator
│   ├── learn/               # Learning loop (Card 23, L0)
│   │   ├── decisions.py     # DecisionStore, routing decisions, outcomes
│   │   ├── lessons.py       # Lessons aggregator
│   │   ├── advisor.py       # Routing + lesson advisor
│   │   ├── history.py       # CardOutcome parser
│   │   └── card_memory.py   # Per-card memory (round tracking)
│   ├── adapters/            # S9 managed adapter interfaces + gate (factory-47a; all off)
│   ├── model/               # Model endpoint registry (Step 1)
│   │   └── registry.py      # resolve(), ModelClient
│   ├── runner/              # Pipeline phases
│   │   ├── hooks.py         # Preflight, stall-check, postflight, auto-recover
│   │   ├── auto_recovery.py # Auto-recovery for stalled/failed rounds
│   │   ├── postflight.py    # Langfuse + breaker reporting
│   │   └── stall.py         # Stall-check, escalate, postflight
│   └── inbox/               # Decision inbox (Card 29)
│       └── processor.py     # Inbox processing
├── scripts/                 # Factory shell scripts
│   ├── backup_restore.sh    # Backup/restore utilities
│   ├── factory-auto-recover.sh  # Auto-recovery script
│   └── factory-kanban-orchestrator.sh  # Orchestrator launcher
├── ops/                     # Setup and launchd scripts
│   ├── hermes/              # External operator tooling
│   │   ├── factory-job.sh           # Start a round
│   │   ├── factory-merge-pr.sh      # Merge card PR to main
│   │   ├── factory-boot-recover.sh  # Boot recovery
│   │   ├── retired/factory-kanban-sync.sh  # retired mirror (factory-61)
│   │   ├── factory-inbox.sh         # Inbox processing
│   │   ├── factory-report.sh        # Reporting (Grok Bot webhook)
│   │   └── new-round.sh             # New round launcher
│   └── vm/
│       └── stage-guest.sh           # Offline staging into the isolated VM (git bundle + wheelhouse over tart exec -i; factory/stage_guest.py)
├── tests/                   # ~80 test files
│   ├── conftest.py
│   └── test_*.py
└── state/                   # Runtime state (managed by factory)
    ├── breaker-events.jsonl
    ├── engine_health.json
    ├── learn/
    └── stall/
```

## Related ADRs

- [ADR-F01 — Portable-first cloud](../adr/ADR-F01-portable-first-cloud.md) —
  Kubernetes as default deployment target; managed cloud providers as optional
  adapters behind a contract; contract tests gate adapter enablement.
  (`cloud_cell` flag stays `off`; managed_adapters flag stays `off`.)
  Adapter interfaces, enablement gate and contract tests 1–7:
  [managed-adapters.md](managed-adapters.md) (factory-47a; every `adapter_*` flag `off`).

## Module responsibilities

### factory/s0/ — Guardrails (Step 0)

Every card passes through these guards before any engine executes.

- **killswitch.py** — Three triggers: `factory-flags.yaml kill_switch: on`, `cost-caps.yaml kill_switch: on`, or presence of `state/KILL` file. When killed, `allow(route)` always returns True for local routes only (hermes, strands, claude_review_local_cli, claude, qwen_local).
- **stall.py** — Tracks progress (git HEAD changes, test count improvements). A run is stalled when no progress for 15 minutes. In `on` mode, the stall result calls `escalate` (caller ends the run). In `shadow`, it logs only. In `off`, it's a no-op.
- **escalation.py** — Default: 2 failed local rounds before escalation to Claude (flag `escalation_engine`, default `claude`; `agy` is opt-in). Hermes stays the default builder and Claude stays the reviewer. With flag `escalate_after_one_round: on`, this becomes 1 round. Wired into the round runner by `factory/runner/escalation_route.py` (`docs/engine-escalation.md`). Cards that declare `Engine: hermes (fallback: claude).` queue the next round on Claude after the first empty or failed Hermes round (within the card cap) via `coder_fallback.py`, so the orchestrator does not leave a stuck `.failed` marker. An explicit `fallback: agy` on a card is still honoured. OOM / low-headroom stays on the `memory_degrade` path (no cloud coder only because of memory).
- **cardsize.py** — Advisory estimator: 8 + 4×files + 3×bullets + 6×concern_groups + 1 per 150 words. If estimate > 60% of the 45-min cap (27 min), the card gets a `SPLIT` verdict with reasons. Never blocks dispatch.
- **langfuse_scores.py** — Posts per-card trace scores (ci_result, claude_verdict, fix_rounds, wall_time_s, tokens, cost_usd, engine) to self-hosted Langfuse. If Langfuse is unreachable, scores spool to `state/langfuse-spool.jsonl` for later replay.

### factory/breaker/ — Circuit Breaker (Step 1b)

Per-engine circuit breaker with three states: **closed** (normal), **open** (failures detected), **half_open** (one probe allowed).

- **breaker.py** — `CircuitBreaker` class with open/close/refresh/try_acquire_probe/close_breaker/record_success/record_failure. Quota errors open immediately (1 attempt). Infra failures (non-quota errors from the engine) open after N=3 consecutive failures on different cards. Card-level failures (test fail, reviewer reject, stall) never trip the breaker — the caller reroutes only that card.
- **store.py** — `EngineHealthStore` persists state to `state/engine_health.json` with an append-only event log at `state/breaker-events.jsonl`. Backoff: 30 min default, doubles on each failed probe, capped per engine (claude/antigravity: 300 min, grok: 240 min, qwen_local: 60 min).
- **review.py** — `ReviewQueue` handles Grok interim review + Claude re-review. When `circuit_breaker=on` and Claude is unavailable, Grok can do interim review (if flag `grok_interim_review` is on). All Grok-reviewed PRs queue for mandatory Claude re-review (flag `claude_rereview_queue` is on by default).
- **router.py** — `Router` handles quota-aware routing. `route()` decides who reviews (Claude preferred, Grok interim fallback, or wait if both unavailable). `route_coding()` decides who codes (preferred engine, fallback to local Qwen). Class-P cards: Claude review via local CLI only; never Grok, never agy.

### factory/decider/ — Pure Engine Recommendation (Step 5)

Pure function, no I/O, no network. Rules:
1. Class-P → hermes always (hard rule)
2. Kill switch on → hermes
3. Antigravity off → never agy
4. Open breaker excludes that engine
5. Else default from `flags.engine`
6. History (L0 learning log) used only for confidence

### factory/engine/ — Coding Engine Adapters

- **base.py** — `Card` dataclass (id, title, spec, repo_path, base_branch, data_class, workdir), `EngineResult` dataclass (card_id, engine, branch, status, exit_code, commits, wall_time_s, tokens, cost_usd, trace_path, error), abstract `CodingEngine` (ABC with `run(card, workdir)`), helpers: `_run_engine()` (subprocess execution, timeout handling, result/trace writing), `_load_engine_cmd_from_config()` (reads `config/engines.yaml`).
- **hermes.py** — Runs `hermes chat --query-file PROMPT_FILE --oneshot --in WORKDIR`. Default 45-min wall cap.
- **strands_engine.py** — Runs `~/.venvs/factory/bin/python ~/code/local-llm-software-factory/factory/engine/strands_session.py WORKDIR PROMPT_FILE`. Reads from `config/engines.yaml`.
- **antigravity.py** — Runs `agy -p <task> --mode accept-edits --sandbox --output-format json --print-timeout <cap>`. Refuses class-P cards (raises `AntigravityRefusalError`), refuses when flag is off, refuses under kill switch, refuses when breaker is open.
- **shadow.py** — Strands runs alongside the primary coder in a throwaway worktree (when flag `strands_shadow: dryrun`). Never pushes, commits, or opens PRs. Never touches class-P data.
- **engine_select.py** — `get_engine()` reads the `engine` flag (hermes|strands), enforces class-P guard (local engines only).
- **round_check.py** — Detects empty rounds: no new commits AND no worktree diff vs round start.

### factory/kanban/ — Board-Driven Orchestrator (Card 19)

- **board.py** — `KanbanBoard` adapter over `hermes kanban --board software-factory`. Manages tasks: list, create, move, comment, show.
- **cards.py** — Parses card metadata (order, dependencies, data class, engine allowlist). Derives card state from `.status` files and git log. Maps card states to kanban columns (queued→ready, running→running, in-review→review, merged→done, blocked→blocked, etc.).
- **engine_choice.py** — `choose_engine()` selects the engine based on data class, allowlist, factory-22 merge status, and whether strands is marked broken. Class-P never allows agy.
- **orchestrator.py** — `tick()` runs one orchestrator pass: discovers card states, updates kanban board columns, handles approved→merge transitions, handles stuck→auto-recovery transitions, finds the next eligible ready card, starts round 1. Runs on a 5-minute cron schedule. With `controller: rust` (live since the factory-65 cutover, PR #145) the Rust cell controller (`controller/`, `~/.hermes/bin/factory-cell-controller`) is the pre-`start_round` slot gate, start-pick authority and $0 budget gate; Python keeps the eligibility veto (see [Card Lifecycle](card-lifecycle.md#card-eligibility), `docs/cell-controller.md`).
- **start_pick.py** — `eligible_cards()` / `start_pick()`: the dispatcher's read-only start pick (factory-96), shared by `tick()`, the live parity check and the Python/Rust parity tests.

### factory/learn/ — Learning Loop (Card 23, L0)

- **decisions.py** — `DecisionStore` appends to `state/learn/decisions.jsonl` (append-only JSONL). Two row kinds: `routing_decision` (card, data_class, engine chosen, alternatives, confidence, breaker_states, flags_snapshot) and `outcome` (tests_rc, claude_verdict, provisional, rounds, wall_time_s, tokens, cost_usd). Class-P rows store IDs only.
- **lessons.py** — `aggregate_lessons()` produces `state/learn/lessons.json` with engine success rates, median rounds, and recurring Claude blocker themes (do/don't lines with evidence counts). With `lesson_auto_approve: on` (factory-110), the `record-outcome` hook's call also auto-approves or auto-retires lessons from evidence, logs each change to `state/learn/lesson-status.log` and backs up `lessons.json` before each write.
- **advisor.py** — `advise()` recommends engine, expected rounds, and up to 8 approved lessons per card (highest evidence first). Respects allowlist, class-P rules, and data thresholds (requires 3+ similar cards for data-driven decisions).
- **history.py** — `parse_history()` scans job artifacts (`*.status`, `*.review.md`, `*.tests.log`, `decisions.jsonl`) into per-card `CardOutcome` records (keywords, files_touched, engine_per_round, rounds_to_merge, blockers).
- **card_memory.py** — Builds running per-card memory from GitHub PR review comments (or offline fallback), formats as compact memory capped at ~4k chars with open findings first.
- **lesson_levels.py** — (factory-172, flag `lesson_levels`, a sub-setting of `learning_loop`) two-level lessons: per-target `state/learn/projects/<target>/lessons.json` beside the global `lessons.json`; capture from review findings, abort/fail causes and `lesson:` / `Fix/rule:` notes; merge and stale-retire; injects target then general lessons within a token budget (`config/lesson-levels.yaml`) and writes `<card>.rN.lessons.json`. See `docs/learning-loop.md`.

### factory/model/ — Model Endpoint Registry (Step 1)

- **registry.py** — `resolve()` returns the active endpoint based on flag, env, and killswitch. When `model_registry: off` (default), returns `DIRECT_ENDPOINT` (http://localhost:8000/v1, model mlx-community/Inkling-2-Mini-4bit, the model `:8000` serves). When on, reads from `config/model-endpoints.yaml`. Under kill switch, non-local endpoints are refused.

### factory/runner/ — Pipeline Phases

- **hooks.py** — Preflight (kill switch → cardsize → data class), stall-check (one stall observation + persist state), postflight (Langfuse + breaker reporting), auto-recover (delegate to auto_recovery module), round-check (empty round detection).
- **auto_recovery.py** — Retries stalled/failed hermes rounds on strands. Writes `.note` files for the next round with stall reason, last log lines, and Claude's latest review findings. Enforces a 2-retry cap; exceeded rounds are escalated and marked stuck.
- **postflight.py** — Builds `CardResult`, emits Langfuse scores, records circuit breaker outcomes.
- **stall.py** — Stall-check (persist stall state, print ok/stalled), escalate (print local round count), postflight (delegate).
- **scope.py** + **hermes_builder.py** — Per-card engine sandbox (Seatbelt profile, `docs/engine-scope.md`) and the Hermes builder launch. A scoped Hermes round (factory-114) runs without write access to `~/.hermes/{installs,gateway*,profiles}` and without a unix socket under `$HOME`. The launcher resolves the runtime command outside the sandbox (`hermes --print-runtime-command`). It then runs that command's `hermes_bootstrap` part (install prepare, `.prepare.lock`/`.install.lock`, generation lease) outside too, as the install owner, in an activation holder that lives for the round. The gateway (sandboxed `gateway run --quiet --idle-exit` with `cwd` set to the card worktree, not `gateway ensure`, because the gateway runs the agent's tools and `gateway ensure` probes launchd; inheriting the launcher cwd of `$R` would make sandboxed `os.getcwd()` fail) and the chat client run an entry of the same interpreter under the round's sandbox profile. That entry restores the activated `sys.path`. It imports `hermes_bootstrap`, which Hermes' own modules need, with its install hooks stubbed (`BOOTSTRAP_STUBS`), so helpers and per-process setup still work. A Python audit hook refuses writes under `~/.hermes/installs` with a clear message (Seatbelt stays the boundary). This is verified against a fixture, not live Hermes. The round gets its own Hermes home, `/private/tmp/factory-hermes-<hash>/`. That home holds the gateway socket and session state, plus a copy of the profile's `config.yaml` and nothing else. Homes older than 3 days are pruned. Any failure refuses the round. The profile itself is unchanged. `ops/install.sh` installs the `factory-builder` profile (factory-124); without it, rounds take the legacy default-profile launch. The unscoped launch (the `SCOPE UNAVAILABLE` fallback) runs `gateway ensure`. When that exits 7 `state=inaccessible` on a headless host (no launchd user domain), the launcher starts the profile's unmanaged `gateway run --quiet --idle-exit` and waits, with a bounded timeout, for its socket.

### factory/inbox/ — Decision Inbox (Card 29)

- **processor.py** — Grok Bot decision inbox: processes decision files from Grok Bot, supports priority and sequential wait ordering.

## How modules connect

```
                        ┌─────────────┐
                        │  config/     │
                        │  YAML files  │
                        └──────┬──────┘
                               │
                   ┌───────────┴───────────┐
                   │                       │
            factory/s0/          factory/breaker/
           (Guardrails)         (Circuit breaker)
                   │                       │
                   └───────────┬───────────┘
                               │
                   ┌───────────┴───────────┐
                   │                       │
            factory/engine/        factory/kanban/
           (Coding engines)     (Orchestrator)
                   │                       │
                   └───────────┬───────────┘
                               │
                   ┌───────────┴───────────┐
                   │                       │
            factory/learn/           factory/model/
           (Learning loop)        (Endpoint registry)
                   │
            factory/inbox/
           (Decision inbox)
```

The kanban orchestrator (`tick()`) drives the entire flow: it reads card states from job files, updates the kanban board, starts new rounds on eligible cards, handles auto-recovery for stuck cards, and merges approved cards. Every round passes through s0 guardrails before any engine executes.
