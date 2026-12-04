# S2 — CodingEngine Interface

> Plan v3 strangler step S2. Package: `factory/engine/`. Python 3.14, pytest, PyYAML.

## 1. Data types (`factory/engine/base.py`)

### `Card`

| Field        | Type          | Default | Description                              |
|--------------|---------------|---------|------------------------------------------|
| `id`         | `str`         | —       | Unique card identifier                   |
| `title`      | `str`         | —       | Human-readable title                     |
| `spec`       | `str`         | —       | Plain-text specification                 |
| `repo_path`  | `str`         | —       | Absolute path to the target repo         |
| `base_branch`| `str`         | —       | Branch from which work starts            |
| `data_class` | `str`         | `"O"`   | `"O"` (open) or `"P"` (personal data)   |
| `workdir`    | `str \| None` | `None`  | Optional explicit workdir (worktree)     |

### `EngineResult`

| Field        | Type          | Default | Description                              |
|--------------|---------------|---------|------------------------------------------|
| `card_id`    | `str`         | —       | Card identifier                          |
| `engine`     | `str`         | —       | Engine name (`hermes` / `strands`)       |
| `branch`     | `str`         | —       | Actual output branch produced in workdir |
| `status`     | `str`         | —       | `ok` \| `failed` \| `timeout`            |
| `exit_code`  | `int \| None` | `None`  | Process exit code                        |
| `commits`    | `list[str]`   | `[]`    | Commits (`git rev-list base..HEAD`)      |
| `wall_time_s`| `float`       | `0.0`   | Wall-clock duration (seconds)            |
| `tokens`     | `int \| None` | `None`  | Token usage (engine-dependent)           |
| `cost_usd`   | `float`       | `0.0`   | Cost in USD                              |
| `trace_path` | `str`         | `""`    | Path to `.factory/trace.jsonl`           |
| `error`      | `str`         | `""`    | Error message (non-ok only)              |

`EngineResult.to_json()` returns a JSON string via `json.dumps(asdict(self))`.

### `CodingEngine` (abstract)

```python
class CodingEngine(ABC):
    engine_name: str = "base"

    def __init__(self, wall_cap_minutes: float = 45, runner: Callable | None = None) -> None:
        ...

    @abstractmethod
    def run(self, card: Card, workdir: str) -> EngineResult:
        """card in → branch + result JSON + trace out."""
```

Contract per `run()`:
1. Write prompt file to `<workdir>/.factory/<engine>_prompt.txt` with title and spec.
2. Execute the engine command (injected `runner` for tests; real subprocess otherwise).
3. Catch timeouts (`TimeoutExpired` or exit code 124) cleanly: return `status="timeout"` with exit code 124.
4. Compute actual output branch from `workdir` via `git rev-parse --abbrev-ref HEAD`.
5. Compute commits in `workdir` via `git rev-list base..HEAD`.
6. Write `<workdir>/.factory/result.json` (JSON).
7. Write `<workdir>/.factory/trace.jsonl` (command, timings, stdout tail; **never** env/secrets).
8. Return `EngineResult`.

## 2. Adapters

### `HermesEngine` (`factory/engine/hermes.py`)

Runs `hermes chat --query-file <prompt> --oneshot --in <workdir>` (loaded from `config/engines.yaml`).

- **Wall cap**: default 45 minutes (configurable via `wall_cap_minutes` constructor arg).
- **Runner**: injectable via `runner` parameter (subprocess-like callable).
- Writes prompt to `<workdir>/.factory/hermes_prompt.txt` from `card.title` and `card.spec`.
- Filters out variables containing `PASSWORD`, `SECRET`, `TOKEN`, or `API_KEY` (case-insensitive substring match) from the environment before invoking the child process.

```python
from factory.engine.hermes import HermesEngine
engine = HermesEngine(wall_cap_minutes=45, runner=None)  # None = real subprocess
```

### `StrandsEngine` (`factory/engine/strands_engine.py`)

Runs a configurable command from `config/engines.yaml` key `engines.strands.cmd`.

- The config entry currently contains a **TODO/unverified placeholder**.
- When the command is unconfigured or a placeholder, `run()` writes result and trace files and returns `status="failed"` with a descriptive error (does not raise an unhandled exception).
- `StrandsEngine(cmd=...)` accepts an explicit command list to override config.

```python
from factory.engine.strands_engine import StrandsEngine
engine = StrandsEngine(cmd=["strands", "run", "--prompt", "PROMPT_FILE", "--in", "WORKDIR"])
```

## 3. Selection (`factory/engine/engine_select.py`)

Named `engine_select.py`, not `select.py`: `strands_session.py` runs as a script, so
`factory/engine/` can be `sys.path[0]` and a `select.py` there would shadow the stdlib
`select` module that `subprocess` imports (factory-118).

```python
from factory.engine.engine_select import get_engine

cls = get_engine()                          # reads flag "engine" from factory-flags.yaml
cls = get_engine(card)                      # checks card.data_class for class-P guard
cls = get_engine(name="hermes")             # explicit override
cls = get_engine(card, name="strands")
```

- Default from flag `engine` in `config/factory-flags.yaml` (values: `hermes` | `strands`; anything else → falls back to `hermes`).
- **Class-P guard**: class-P cards (`card.data_class == "P"`) may **only** use local engines (`hermes`, `strands`, loaded dynamically from `config/engines.yaml`). Requesting any non-local or unknown engine for class-P raises `ValueError`.
- **Explicit unknown name**: requesting an unknown explicit name (e.g. `get_engine(name="unknown")`) raises `ValueError`.

### Current flag note
`config/factory-flags.yaml` currently specifies `engine: hermes`. That flag is the live local builder: `factory/kanban/engine_choice.py:choose_engine` (orchestrator round-1 and local retries) reads it from the installed checkout, not from a card worktree, and prefers Hermes even when a card's Engine allowlist omits it, as long as that allowlist includes a local builder (hermes or strands) or is empty. A paid-only allowlist (agy and/or claude) is honored so the $0 budget gate can still refuse those engines. `factory/engine/engine_select.py:get_engine()` uses the same flag for tests/bench. Rollback: set `engine: strands`.

The production job (`ops/hermes/factory-job.sh`) does not go through `engine_select.py`. For engine `hermes` it runs:

```bash
hermes chat --query-file "$P" --oneshot --yolo --max-turns 120 --run-budget 2700 --in "$WT"
```

in the card worktree when the factory builder profile is **not** installed (legacy launch). There is no model or `--base-url` override: Hermes inherits `~/.hermes/config.yaml`, which points at Rapid-MLX on `http://127.0.0.1:8000/v1`, model `qwen3.6-35b-4bit`. The job launches it through `factory/runner/scope.py:hermes_argv` (sandboxed, `-t file,terminal,todo`).

### Factory builder profile and resume (factory-90)

Diagnosis (2026-11-22): every `hermes chat` runs through a gateway. On the default profile that gateway also carries the maintainer's MCP servers (Outlook, Gmail, Google Messages, WhatsApp), plugins and messaging adapters, and its loop-liveness watchdog (3 x 10 s probes) exits 75 when a long local prefill starves the event loop (83b r1: 79k-token turn; r2: 23k-token prefill took 440 s). After the restart MCP discovery held the gateway for ~229 s, session recovery answered `not_found`, the CLI footer printed `0 tool calls` (r1 had made 23) and the job declared an EMPTY ROUND.

`factory/runner/hermes_builder.py` adds:

1. **Builder profile** `factory-builder` (`~/.hermes/profiles/factory-builder/config.yaml`, written by `python -m factory.runner.hermes_builder install`; backup of an existing config goes to `~/.hermes/backups/`). It is factory-only: `gateway.standalone: true` (own idle-exit daemon, never served by the default multiplexer, so no MCP discovery and no messaging adapters), `mcp_servers: {}`, no plugins, memory writes off, `agent.reasoning_effort: low`, `agent.context_length` and `model.context_length` 131072 (the Rapid-MLX window; the default profile still says 262144; factory-119: `model.default` and both windows follow the served model, `FACTORY_MODEL_ID`/`FACTORY_MODEL_CONTEXT` or `GET /v1/models`, so a small test-VM model is written as served and re-running `install` after a model change rewrites them; the 35B model always gets `qwen3.6-35b-4bit` / 131072), and a tolerant loop watchdog (`loop_watchdog_probe_timeout_s: 30`, `loop_watchdog_max_strikes: 20`). the maintainer's `~/.hermes/config.yaml` and interactive chats are unchanged. With the profile installed the round runs:

   ```bash
   hermes -p factory-builder chat --query-file "$P" --oneshot --yolo --max-turns 120 --run-budget 2700 --in "$WT" -t file,terminal,todo --reasoning low
   ```

   Before each launch the launcher runs `hermes -p factory-builder gateway ensure` (a client whose gateway exited cannot restart it). On a scoped launch (factory-114/114c) it is instead `<scoped entry> gateway run --quiet --idle-exit` under the round's sandbox, with `HERMES_HOME` set to the round's scoped home (`gateway ensure` would probe launchd). factory-124: on the unscoped launch (the `SCOPE UNAVAILABLE` fallback), a headless machine (no GUI login, so no launchd user domain) makes `gateway ensure` exit 7 `state=inaccessible` (`service_manager_unavailable`). The launcher then starts the profile's unmanaged `gateway run --quiet --idle-exit` and waits for `~/.hermes/profiles/factory-builder/gateway.sock`, bounded by the ensure timeout. The `HERMES BUILDER ... gateway=` line names the reason (`headless (no launchd user domain): unmanaged gateway run --idle-exit ...`). `ops/install.sh` installs the profile (docs/SETUP.md section 4.1.1). Profile missing => the legacy command above (`HERMES BUILDER ... not installed` in the log). Rollback: `python -m factory.runner.hermes_builder disable`.

   Launch paths: the factory-64 scope launcher (`scope_launch` -> `run_engine` -> `run_hermes` under `sandbox-exec`) and, when the scope launcher is not used (the installed job today), `python -m factory.runner.scope hermes --card C --round N --prompt-file P --jobs-dir J --repo R --python PY --worktree WT` (same `run_hermes`, no sandbox prefix, from the installed checkout `$R`). factory-114: nothing inside the sandbox writes `~/.hermes/installs` or uses a `$HOME` socket. The runtime command is resolved outside the sandbox. Its `hermes_bootstrap` part (install prepare, locks, generation lease) runs outside too, in an activation holder that holds the lease until the round ends. The gateway and the client run an entry of the same interpreter under the round's sandbox. That entry imports `hermes_bootstrap` (Hermes' own modules import it) with its install hooks replaced by no-ops, and it refuses any write under `~/.hermes/installs`. A per-round Hermes home under `/private/tmp` holds the gateway socket and `state.db`, and resume reads `state.db` from there. If the launch can't be set up, the round is refused (rc 2) instead of starting the wrapper inside the sandbox. This was verified only against a fixture that reproduces Hermes v0.23.3's boot and import sites, not against live Hermes (residual risk in `docs/engine-scope.md`).
2. **Resume instead of empty round** (default on, `factory/runner/scope.py:run_hermes`). Engine output is streamed to the job log and kept in `$J/<card>.rN.hermes*.out`. When the run exits non-zero or prints `Gateway disconnected`, the session id is read from the output and the profile's `state.db` is read (read-only) for its tool calls. Progress => `--resume <id>` with a continuation prompt (`$J/<card>.rN.resumeK.prompt`); a disconnect / rc 75 / resume `not_found` before any tool call => the round prompt is launched again. At most 2 extra launches, each only while >= 300 s of the 2700 s budget remain, with `--run-budget` set to what is left. Every decision is a `RESUME ...` line in the round log. `EMPTY ROUND` is still declared by `factory-job.sh` when nothing changed after that.
3. **Gateway independence.** Hermes has no gateway-less one-shot mode (`hermes_cli/oneshot.py`: the run goes through the gateway; `connect_gateway` has "no local fallback"). The options it does have and this card uses: a standalone per-profile gateway (`gateway.standalone`), the loop-watchdog knobs (`gateway.loop_watchdog_*`), and no MCP servers for the builder (MCP discovery cost 0 s instead of the default profile's 120 s+ pass). The default gateway's MCP discovery timeout is not changed (that would change the maintainer's config).
4. **Token proxy** (flag `hermes_builder_proxy`, `on` since factory-91): adds `--provider custom --base-url http://127.0.0.1:18000/tag/hermes/<card>/<round>/v1` so the ledger records Hermes rounds and the factory-91 memory admission applies. The route is chosen once per round (`hermes_builder.builder_route`, logged as `HERMES BUILDER route=...`): the tagged proxy when the flag is on and `:18000` accepts connections, else the profile default `:8000`; resumes and fresh sessions keep the same route. Rollback: `hermes_builder_proxy: off`.
5. **Memory degrade (factory-91, flag `memory_degrade`, default on).** A session that ends in a model OOM ("ran out of memory") or the proxy's 503 `busy: low memory` is classified `degrade` before the resume check: the launcher commits the WIP, waits (bounded) for memory headroom and starts a **fresh** session with the round prompt plus a handoff note (`$J/<card>.rN.degradeK.prompt`, output `$J/<card>.rN.hermes.degradeK.out`) instead of resuming the over-full context; at most `max_degrades` (config/memory-admission.yaml) per round. `DEGRADE ...` lines in the round log; `DEGRADE GIVE-UP` makes `factory-job.sh` end the round as `aborted oom-resumable` with its work committed and continue in r+1 on the same engine. The proxy also compacts old tool output of a tagged build call that does not fit or comes back with an OOM. Details: `docs/oom-guard.md` (factory-91).

## 4. Configuration (`config/engines.yaml`)

```yaml
version: 1
engines:
  hermes:
    description: "Local Hermes Agent (Qwen via :8000)"
    type: local
    cmd: ["hermes", "chat", "--query-file", "PROMPT_FILE", "--oneshot", "--in", "WORKDIR"]
  strands:
    description: "TODO: Strands pilot runner (unverified)"
    type: local
    cmd: ["TODO", "unverified", "placeholder"]   # ← REPLACE before use
```

## 5. Canary Harness (`bench/s2_canary.py`)

Canary test harness for S2 coding engines (`hermes` and `strands`), exercising class-O cards in isolated throwaway git repos and recording per-card JSONL execution results.

### Exact Canary Commands

1. **Dry-run (default, safe, zero model calls)**:
   ```bash
   # Run against Hermes (uses default fake runner)
   python bench/s2_canary.py --engine hermes --cards bench/canary-cards

   # Run against Strands (reports unconfigured status while placeholder exists)
   python bench/s2_canary.py --engine strands --cards bench/canary-cards
   ```
   *Note*: In dry-run mode with the default fake runner, throwaway repos do not contain test files, so pytest returns exit code 5 (`tests_rc == 5`, "no tests collected"). This is expected behavior during dry-run validation.

2. **Live canary run (requires `--live`, strictly 1 local agent slot)**:
   ```bash
   python bench/s2_canary.py --live --engine hermes --cards bench/canary-cards
   ```

### Operational Guardrails

* **Single-Slot Memory Guard**: Real runs (`--live`) refuse to start if another local agent process is detected (`pgrep -f "hermes chat"` or strands runner). Enforces the 1-slot limit measured on the 64 GB host.
* **Class-P Refusal**: Any fixture card marked `data_class="P"` is strictly refused before execution to ensure open/personal data boundary enforcement.
* **Throwaway Git Isolation**: Each card runs in its own temporary repository initialized on the card's `base_branch` and branched to `canary/<card_id>`. Acceptance is verified by running `pytest -q -p no:cacheprovider` in the repository after engine completion.
* **Output Schema**: Appends one row per card to `bench/results/s2-canary-<timestamp>.jsonl`:
  ```json
  {"card_id": "canary-01-add", "engine": "hermes", "status": "ok", "wall_time_s": 0.042, "commits": ["abc1234"], "tests_rc": 0}
  ```

### Promotion criteria (future)

When preparing to evaluate an engine for production cutover:
1. **Canary card selection**: Choose cards with sufficient complexity to exercise the engine.
   - **Mandatory data-class restriction**: Only select cards with `data_class="O"` (open data). **Never** canary or relabel class-P cards, preserving strict personal data isolation.
2. **Duplicate cards**: Create shadow copies with a `-canary` suffix, maintaining `data_class="O"`.
3. **Run in shadow**: Execute the baseline engine (Hermes) on original cards and the candidate engine (Strands) on shadow copies without merging results.
4. **Compare outputs**: Diff output branches, verify test pass rates, review commit histories, and inspect token usage.
5. **Promotion thresholds**: The candidate engine must achieve a card success rate ≥ 80% and test pass rate ≥ 70% across the canary suite before proceeding to flag promotion with the maintainer's approval.

## 6. Integration notes

- **No new dependencies** beyond stdlib + PyYAML (already used by factory).
- **Existing pipeline untouched**: no changes to `factory/s0/`, `factory/breaker/`, or runner scripts.
- **~/.hermes untouched**: no config or profile modifications.
- **Output isolation**: `.factory/` artifacts in workdir are ignored by git (`.gitignore`).
- **Tests use fake runners**: no real Hermes or Strands processes are invoked.
