# local-llm-software-factory

Local LLM software factory using Hermes Agent, Rapid-MLX (local Qwen), and hierarchical multi-agent orchestration on Apple Silicon (M1 Max 64GB).

## What it is

A fully local, self-driving software factory that takes card specifications (`.md` task files), runs them through coding engines, runs tests, creates PRs to `main`, performs Claude review, handles fix rounds, and merges. Every component runs on the developer's Mac — no cloud compute.

### Goals

- **Fully local**: All model inference runs locally (Qwen 35B 4-bit via Rapid-MLX on :8000). No cloud by default.
- **Safe by default**: Feature flags and a kill switch ensure no paid/cloud path executes unless explicitly approved.
- **Resilient**: Auto-recovery retries stalled/failed local rounds on alternative engines. A circuit breaker handles remote engine outages.
- **Learnable**: An L0 learning log records every routing decision and outcome; a learning loop advisor recommends engines and lessons.

## Setup

> **New contributor? Start with the full setup guide: [docs/SETUP.md](docs/SETUP.md).** It walks a fresh
> Apple Silicon Mac through prerequisites, safe test runs, Rapid-MLX, Hermes (gateway, crons, handoffs),
> engine logins, the isolated Tart VM, flags/caps, the merge gate and troubleshooting. For the local model
> (Qwen3.6-35B-A3B 4-bit or Inkling 2 Mini 4-bit), see [section 3](docs/SETUP.md#3-local-model-serving-rapid-mlx-on-8000) and [section 3.2](docs/SETUP.md#32-inkling-2-mini-4-bit-alongside-qwen-35b) (Inkling) of the guide —
> that section is where you pick, install, switch and roll back between the two models. The short notes below
> are a quick reference only.

### Virtual environment

Factory packages live in a dedicated venv at `~/.venvs/factory`.

```bash
python3 -m venv ~/.venvs/factory
~/.venvs/factory/bin/pip install -r requirements-dev.txt
```

Current dependencies (`requirements.txt`):

- `strands-agents[openai]==1.61.1`
- `strands-agents-tools==0.8.9`
- `openai==2.54.0`
- `mlx-lm==0.32.2`
- `pyyaml==6.0.3`
- `ruamel.yaml==0.19.1`

`requirements-dev.txt` adds `pytest==9.1.1` for the test suite.

### Config files

All configuration lives in `config/`:

| File | Purpose |
|------|---------|
| `config/factory-flags.yaml` | Feature flags — every flag's OFF value = plain Hermes pipeline behaviour. See [Flags & Kill Switch](docs/design/flags-and-kill-switch.md). |
| `config/cost-caps.yaml` | Cost caps — defaults are $0 per card, per day. See [Flags & Kill Switch](docs/design/flags-and-kill-switch.md). |
| `config/engines.yaml` | Engine command definitions (hermes, strands, antigravity). See [Architecture](docs/design/architecture.md#factoryengine--coding-engine-adapters). |
| `config/repos.yaml` | Data classification (class-O vs class-P repos). See [Class-P / Local-Only Policy](docs/design/data-classes-and-local-only.md). |
| `config/model-endpoints.yaml` | Local model endpoint registry (default: `rapid-mlx-local` → `http://127.0.0.1:8000/v1`, model `mlx-community/Inkling-2-Mini-4bit`). |

### Secrets

Credentials live in `~/.hermes/secrets/` (never readable by any engine). This directory is not managed by the factory — it is external operator tooling.

## Cards and rounds

### Card specification

Each card is a Markdown file at `~/.hermes/handoffs/tasks/<card>.md` (e.g. `~/.hermes/handoffs/tasks/factory-20-readme-design-docs.md`). A card contains:

- `Order: N` — priority ordering
- `Data class: O|P` — data classification (see `config/repos.yaml`)
- `Dependencies:` — other cards that must be merged first
- `Engine: hermes|strands|agy` — preferred coding engine
- Acceptance / checklist bullets
- File paths and source references

### Card lifecycle

Cards move through states tracked by kanban markers and job status files:

1. **Queued** — card spec exists, no `.hold` or `.failed` marker, all dependencies merged
2. **Building/Running** — a round has been launched (file `<card>.r<N>.status` exists with `running` status)
3. **In-review** — tests ran, review initiated (`.review.md` exists)
4. **Approved** — Claude verdict is `APPROVE` with green tests; awaiting merge
5. **Changes-requested** — Claude requested changes; fix round queued
6. **Merged** — PR merged into `main` (`.merged` marker + git log entry)
7. **Held** — `.hold` marker present (card paused)
8. **Blocked** — `.failed` marker present (stuck after max retries)

Markers live at `~/.hermes/handoffs/tasks/<card>.hold` and `<card>.failed`. Round state files live at `~/.hermes/handoffs/jobs/<card>.r<N>.status`.

### The worktree flow

For each card, the factory creates a git worktree: `~/code/factory-wt/<card>`. The flow:

1. Kanban orchestrator (`factory/kanban/orchestrator.py`) selects the next eligible card
2. `factory-job.sh` (in `~/.hermes/scripts/`) runs the coding round
3. A worktree is created: `card/<card>`
4. The selected coding engine (hermes or strands) runs on local Qwen
5. After the engine run, `pytest -q` runs the test suite
6. If tests pass, a PR is pushed to `origin/main` and a review is requested
7. Claude reviews the PR and returns a VERDICT (APPROVE or CHANGES REQUESTED)
8. If changes are requested, fix rounds (r2, r3, r4…) are launched automatically
9. On APPROVE, `factory-merge-pr.sh` merges the PR into `main` (normal merge, no force-push)
10. The card is marked merged and the kanban board updates to `done`

### Launching a card job

```bash
~/.hermes/scripts/factory-job.sh <card-id> <engine> <round>
```

See scripts listed under `ops/hermes/` and documented in `docs/design/card-lifecycle.md`.

## Engines

The factory supports three coding engines, all defined in `config/engines.yaml`:

| Engine | Type | Command | Flag |
|--------|------|---------|------|
| **hermes** | local | `hermes chat --query-file PROMPT_FILE --oneshot --yolo --max-turns 120 --run-budget 2700 --in WORKDIR` (Rapid-MLX `http://127.0.0.1:8000/v1`, model `qwen3.6-35b-4bit`, inherited from `~/.hermes/config.yaml`) | default (`engine: hermes`); live rounds use `factory/kanban/engine_choice.py:choose_engine` |
| **strands** | local | `~/.venvs/factory/bin/python ~/code/local-llm-software-factory/factory/engine/strands_session.py WORKDIR PROMPT_FILE` | when `engine: strands` (rollback) |
| **antigravity (agy)** | cloud | `agy -p <task> --mode accept-edits --sandbox --output-format json --print-timeout <cap>` | flag `antigravity` (off/trial/on) |

The live local builder is `config/factory-flags.yaml` `engine: hermes` (rollback: `strands`). `factory/kanban/engine_choice.py:choose_engine` honors that flag from the installed checkout for new round-1 and local retries; `factory/engine/engine_select.py` still uses the same flag for tests/bench. The job does not override Hermes' model or endpoint.

### Available engines in config (config/engines.yaml)

- **hermes** (local, default) — `hermes chat --query-file PROMPT_FILE --oneshot --yolo --max-turns 120 --run-budget 2700 --in WORKDIR` (Rapid-MLX `http://127.0.0.1:8000/v1`, `qwen3.6-35b-4bit` via `~/.hermes/config.yaml`)
- **strands** (local) — `~/.venvs/factory/bin/python ~/code/local-llm-software-factory/factory/engine/strands_session.py WORKDIR PROMPT_FILE`
- **antigravity** (cloud) — `agy -p <task> --mode accept-edits --sandbox --output-format json --print-timeout <cap>` (requires `antigravity` flag; refuses class-P cards)

## Flags

Every feature flag lives in `config/factory-flags.yaml`. Setting a flag to `off` reverts to the previous (safe) behaviour. Changing any flag to a non-off value requires the maintainer's approval.

Full list (see `config/factory-flags.yaml`):

| Flag | Values | Default | Description |
|------|--------|---------|-------------|
| `kill_switch` | `off` \| `on` | `off` | Stops all paid/cloud paths; forces local Qwen. Also triggers from `config/cost-caps.yaml` or `state/KILL` file presence. |
| `model_registry` | `off` \| `on` | `off` | Enables endpoint indirection (reads `config/model-endpoints.yaml`). When off, uses `http://localhost:8000/v1` directly. |
| `circuit_breaker` | `off` \| `shadow` \| `on` | `off` | Per-engine circuit breaker (S1b). Closed / open / half_open transitions. |
| `grok_interim_review` | `off` \| `on` | `off` | Only effective when `circuit_breaker=on` and Claude breaker is open. Uses Grok for interim review. |
| `claude_rereview_queue` | `off` \| `on` | `on` | Grok-interim-reviewed PRs queue for Claude re-review (default active so no grok-reviewed merge goes unreviewed). |
| `stall_detection` | `off` \| `shadow` \| `on` | `on` | Detects stalled rounds (no commits or test progress for N=15 min). `shadow` logs only; `on` escalates. |
| `escalate_after_one_round` | `off` \| `on` | `off` | After N failed local (strands/hermes) rounds the next round is built by Claude ($0, credits off; Claude still reviews): `off` => N=2, `on` => N=1. Claude breaker open => stay local; kill switch refuses. See `docs/engine-escalation.md`. |
| `langfuse_scores` | `off` \| `on` | `on` | Per-card Langfuse scores (ci_result, claude_verdict, fix_rounds, wall_time_s, tokens, cost_usd, engine). Spools locally if Langfuse is down. |
| `engine` | `hermes` \| `strands` | `strands` | Default coding engine (S2/S3 decided). |
| `strands_shadow` | `off` \| `dryrun` | `off` | Runs Strands in a throwaway worktree alongside the primary coder (S3). |
| `antigravity` | `off` \| `trial` \| `on` | `off` | Enables the Antigravity (agy) cloud engine (S4). Refuses class-P. |
| `decider` | `off` \| `on` | `off` | S5 pure engine/route recommendation. No I/O, no network. |
| `personal_memory` | `off` \| `readonly` | `off` | S6 personal-memory adapter (not part of factory build/ship). `off` = PersonalMemory unusable. `readonly` = read-only access. Controlled by `factory/memory/personal_memory.py`. |
| `controller` | `launchd` \| `rust-shadow` \| `rust` (legacy: `off`→`launchd`, `shadow`→`rust-shadow`, `on`→`rust`) | `rust-shadow` | S7 Controller. Read by `factory/flags.py:get_controller_mode()` with loader mapping. Rollback: `launchd`. |
| `cloud_cell` | `off` \| `on` | `off` | S8. No code reads this flag (reserved — no implementation yet). Requires explicit approval + budget. |
| `learning_log` | `off` \| `on` | `on` | L0 append-only JSONL of routing decisions and outcomes (`state/learn/decisions.jsonl`). |
| `auto_stall_recovery` | `off` \| `on` | `on` | Auto-retry stalled/failed hermes rounds on strands (Card 21). |
| `kanban_orchestrator` | `off` \| `on` | `on` | Board-driven factory orchestrator (Card 19). |
| `learning_loop` | `off` \| `on` | `on` | Learning loop advisor & card memory (Card 23). |
| `skills_autopromote` | `off` \| `shadow` \| `on` | `off` | L1a: turn merged, Claude-approved, CI-green cards into skill candidates (`state/learn/skill-candidates/`); `on` also writes Hermes skills. Class-P refused. See `docs/learning-loop.md`. |
| `bandit` | `off` \| `shadow` \| `live` | `off` | L1b: log a shadow epsilon-greedy engine pick per build round to `state/learn/bandit-shadow.jsonl`; routing never changes; `live` refused. See `docs/learning-loop.md`. |
| `prompt_variant` | `off` \| `shadow` \| `on` | `off` | L2: write GEPA-style SDE prompt / skill candidates from Claude review findings to `state/learn/prompt-candidates/`; live prompts never change; `on` refused. See `docs/learning-loop.md`. |

Cost caps (`config/cost-caps.yaml`) default to $0 per card, $0 per day. All paid paths (antigravity, cloud_cell, managed_adapters) are disabled. See [Flags & Kill Switch](docs/design/flags-and-kill-switch.md).

## Safety guardrails

### Kill switch

Triggered when **any** of these is true:
- `config/factory-flags.yaml` has `kill_switch: on` (non-"off" value)
- `config/cost-caps.yaml` has `kill_switch: on`
- `state/KILL` file exists (touch it to kill without editing YAML)

When killed: all paid/cloud paths are refused; routing forces to local Qwen. Implementation: `factory/s0/killswitch.py`.

### Circuit breaker

Per-engine circuit breaker (closed / open / half_open) — `factory/breaker/breaker.py`. Open on quota errors (immediately) or 3 infra failures on different cards. Half_open allows one probe after a backoff (default 30 min, doubles). Implementation controlled by flag `circuit_breaker` (off/shadow/on).

### Class-P / Local-only

Personal data folders listed in `config/repos.yaml` (personal agent repo: runtime/, data/, state/, logs/; external KB directory: preferences/, memory/; example-messages-mcp: store/, data/, "*.db", "messages*"; example-mail-mcp: data/, cache/, "*.db", "*.json"; example-calendar-mcp: data/, cache/, "*.db", "*.json"; example-messages-app: data/, "*.db"; example-personal-app: all ("**")) are classified as class-P. Only local engines (hermes, strands) are allowed. Antigravity/grok is refused. Enforcement in `factory/runner/hooks.py:_get_data_class()` and `factory/engine/engine_select.py` (class-P card check on every call, refusing non-local engines). Note: only the listed data *folders* are class-P; each repo's code itself is class O.

### Preflight hooks

`factory/runner/hooks.py` runs these checks before every round:
1. Kill switch → prints `route=local`, exits 0 (skipping the class-P check); `factory-job.sh:60` then switches the engine to hermes
2. Card size estimate (plan v3 advisory: 8 + 4×files + 3×bullets + 6×concerns + 1 per 150 words; split if >27 min = 60% of 45-min cap)
3. Data class check → refuses class-P repos to non-local engines (exit 3)

### Other safety rules

- No force-push, no history rewrite, no branch delete — the merge script (`gh pr merge --merge`) simply does not use these operations
- Bundle backups before merge (git bundle create)
- Private repo visibility is checked via `gh api` (repos.yaml visibility is metadata only, no enforcement)
- The merge script's private repo check confirms the repository is private; push behavior is a human operational convention, not a technical guarantee

## How to run

### Tests

```bash
PYTHONDONTWRITEBYTECODE=1 ~/.venvs/factory/bin/python -m pytest -q -p no:cacheprovider tests
```

All ~80 test files live under `tests/`. The suite runs against mocks and test fixtures (see `tests/fixtures/`).

### Running a card

```bash
# From the repo root:
PYTHONDONTWRITEBYTECODE=1 ~/.venvs/factory/bin/python -m factory.kanban.orchestrator
```

Or manually start a round:

```bash
~/.hermes/scripts/factory-job.sh factory-20 hermes 1
```

### Launchd agents

Launchd plists (in `ops/setup/launchagents/`) run at login (not periodically):
- `com.example.factory-boot-recover.plist` — boot recovery
- `com.example.factory-page.plist` — serves a static page (not a kanban sync)
- `com.example.rapidmlx-chotu.plist` — local model server

Hermes Kanban is the factory control plane (factory-61, `docs/kanban-control-plane.md`): the orchestrator tick claims cards from the board Ready order and `factory-job.sh` heartbeats and writes back review/block; the maintained `factory-kanban-sync.sh` mirror (factory-75) is installed by `factory-report.sh` when `kanban_claim_lane` is off.

## State and observability

Runtime state lives in:
- `state/` — breaker events, engine health, stall tracking
- `state/learn/` — decisions log, outcomes, lessons
- `~/.hermes/handoffs/jobs/` — per-round status, logs, review files
- `~/.hermes/handoffs/tasks/` — card specs, hold/failed markers
- `~/.hermes/scripts/` — wrapper scripts for cron

See [Observability](docs/design/observability.md) for full details (Langfuse, learning log, stall detection, kanban mirror).

## Documentation

- [Architecture](docs/design/architecture.md) — module breakdown, how they connect
- [Card Lifecycle](docs/design/card-lifecycle.md) — states, markers, rounds
- [Review & Merge](docs/design/review-and-merge.md) — Claude review, PR workflow, merge script
- [Flags & Kill Switch](docs/design/flags-and-kill-switch.md) — every flag, cost caps, kill switch
- [Class-P / Local-Only](docs/design/data-classes-and-local-only.md) — data classification, enforcement
- [Observability](docs/design/observability.md) — logs, Langfuse, learning loop, stall detection

Additional docs (existing, pre-existing):

- `docs/STATUS.md` — current status
- `docs/card-splitting.md` — card splitting guidance
- `docs/ops.md` — operational procedures
- `docs/kanban-orchestrator.md` — detailed orchestrator docs
- `docs/github-outage.md` — keep building when GitHub is down (pending-publish, publish retrier)
- `docs/learning-loop.md` — learning loop details
- `docs/s0-runner-integration.md`, `docs/s1-model-registry.md`, `docs/s2-coding-engine.md`, `docs/s3-strands.md`, `docs/s4-antigravity.md`, `docs/s5-decider.md`, `docs/s6-personal-memory.md`, `docs/strands-engine.md`, `docs/reboot-recovery.md`, `docs/auto-stall-recovery.md`, `docs/hermes-inbox.md`, `docs/l0-decision-log.md`, `docs/STATUS.md`

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for the full text.
