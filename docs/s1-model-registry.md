# S1 Model Endpoint Indirection (Plan v3 Strangler Step S1)

## Overview

Plan v3 strangler step S1 introduces model endpoint indirection for the software factory and Hermes.
Rather than hardcoding endpoint URLs across tools, pipelines, and runners, endpoint configurations are centralized in `config/model-endpoints.yaml` and resolved through `factory.model.registry`.

## Key Components

### 1. Endpoint Configuration (`config/model-endpoints.yaml`)

Defines the default active endpoint identifier and a registry of available endpoints.

```yaml
MODEL_ENDPOINT: rapid-mlx-local

endpoints:
  rapid-mlx-local:
    base_url: http://127.0.0.1:8000/v1
    model: qwen3.6-35b-4bit
    api_key_env: null
    context_limit: 131072   # factory-103: the window the host serves (was 262144)
    local: true
    supports:
      - chat
      - stream
      - tools
```

* `api_key_env`: Contains only environment variable names (e.g. `GROK_API_KEY`), never literal secrets. Literal keys must never be committed.
* `local`: Boolean denoting whether the model executes entirely on local infrastructure.

### 2. Resolution & Feature Flag (`factory.model.registry`)

The active endpoint is resolved via `factory.model.registry.resolve()`:
* **Feature Flag**: Governed by `model_registry` in `config/factory-flags.yaml` (read via `factory.flags.get_flag`).
  * `model_registry: off` (committed default): Returns the fallback `DIRECT` endpoint (`http://localhost:8000/v1`), preserving today's behavior.
  * `model_registry: on`: Resolves the entry named by environment variable `MODEL_ENDPOINT` if present, falling back to the `MODEL_ENDPOINT` key in `config/model-endpoints.yaml`.
* **Error Handling**: Requesting an unknown endpoint name raises `UnknownEndpointError` (subclass of `KeyError`). Configuration errors raise `EndpointConfigError`.
* **Kill Switch Safeguard**: Under active kill switch engagement (`factory.s0.killswitch.is_killed`), any endpoint that is not verified to be local and pointing to a loopback address (`127.0.0.1`, `localhost`, `::1`) is strictly refused, returning the fallback `DIRECT` endpoint instead.

### 3. OpenAI-Compatible Client (`factory.model.registry.ModelClient`)

A minimal, zero-external-dependency client using Python's standard library `urllib`:
* `models()`: Retrieves available models via `GET /models`. Returns a `ModelsResponse` (a list subclass containing model ID strings, with `.raw` providing access to the raw payload).
* `chat(messages, model=None, stream=False, **kwargs)`: Sends chat completion requests via `POST /chat/completions`. If `stream=True` is provided, automatically routes to `chat_stream()`.
* `chat_stream(messages, model=None, **kwargs)`: Streams Server-Sent Events (SSE) line-by-line, parsing JSON chunks until `[DONE]`.

Module-level helpers `models()`, `chat()`, and `chat_stream()` are also available for direct import.

### 4. CLI Utilities (`factory.model.cli`)

Run via `python -m factory.model.cli <subcommand>`:
* `env`: Outputs shell environment definitions:
  * `MODEL_ENDPOINT_NAME`: the resolved endpoint name (`DIRECT` or configured name).
  * `MODEL_ENDPOINT`: emitted only when resolved to a configured registry entry (avoiding accidental export of `DIRECT` into the shell).
  * `MODEL_BASE_URL`: base URL of the active endpoint.
  * `MODEL_NAME`: model name string.
* `json`: Outputs the JSON representation of the resolved `Endpoint` dataclass.
* `check-hermes <path_to_hermes_config>`: Compares `model.base_url` in the specified Hermes configuration against the resolved endpoint's `base_url`.
  * Treats `localhost` and `127.0.0.1` as equivalent.
  * Normalizes trailing slashes.
  * Exits with code `0` on match.
  * Exits with code `2` on drift, syntax error, or configuration mismatch (without tracebacks).

### 5. Engine Integration

All engines go through `factory.model.registry.resolve_for_engine(data_class, loopback_only)`, which wraps `resolve()` and:
* lets registry errors (`UnknownEndpointError`, `EndpointConfigError`) propagate; there is no silent fallback to `:8000`;
* raises `NonLocalEndpointError` for class P unless the endpoint is `local: true` and loopback;
* with `loopback_only=True` (Strands), raises `NonLocalEndpointError` for any non-loopback host.

#### Strands Session (`factory/engine/strands_session.py`)
- Flag off: unchanged. Default `http://127.0.0.1:8000/v1` (`registry.DIRECT_LOOPBACK_URL`); `base_url` / `STRANDS_BASE_URL` overrides are honoured but only that exact URL is accepted.
- Flag on: URL and model id come from the registry entry (`_resolve_model_id` returns the entry's `model` without calling `/v1/models`). Any loopback URL (any port/path) is accepted, overrides included; non-loopback hosts are refused.
- Kill switch with a non-local entry: `resolve()` returns DIRECT, so Strands uses `http://127.0.0.1:8000/v1`.
- Class P: `FACTORY_DATA_CLASS=P` requires a local loopback endpoint.

#### Hermes Adapter (`factory/engine/hermes.py`)
- `model_env(data_class)` returns the same variables as `python -m factory.model.cli env` (shared `factory.model.cli.env_vars`): `MODEL_BASE_URL`, `MODEL_NAME`, `MODEL_ENDPOINT_NAME`, ...
- `HermesEngine.run()` exports them into the environment inherited by the Hermes subprocess, then restores `os.environ`. Class-P cards with a non-local endpoint fail before Hermes starts.
- Flag off: DIRECT (`http://localhost:8000/v1`). Flag on: the registry entry. Class O may use a non-local entry (subject to the kill switch).

#### Hermes Drift Gate (`ops/hermes/model-drift-check.sh`)
- Read-only: runs `python -m factory.model.cli check-hermes <config>` from the repo root. Default config `~/.hermes/config.yaml`; interpreter `$FACTORY_PYTHON` (default `~/.venvs/factory/bin/python`).
- Exit `0` match, `1` config or interpreter missing, `2` drift or unreadable config.
- Never edits `~/.hermes/config.yaml` or live runner scripts.

A proposed (unapplied) patch is provided in `docs/s1-hermes-model-registry.patch`:
* Adds an informational comment in `~/.hermes/config.yaml` marking `config/model-endpoints.yaml` as the source of truth (values unchanged).
* Adds a pre-card check in `~/.hermes/handoffs/run-factory-after-bench.sh` running `ops/hermes/model-drift-check.sh` after the `=== START` log marker. If drift is detected, the runner logs the error and marks the card failed immediately.
* **Prerequisite**: `$R` (`~/code/local-llm-software-factory`) must contain this card's merge (for `ops/hermes/model-drift-check.sh`).
* To apply manually after the maintainer's approval:
  ```bash
  patch -p1 -d ~ < docs/s1-hermes-model-registry.patch
  ```
* Live configuration files are never modified automatically.

#### Bench Script (`bench/s0-slots.py`)
- `URL`/`MODEL` come from `resolve()` at import. Flag off: DIRECT `http://localhost:8000/v1` with the bench's historical model id (unchanged). Flag on: the registry entry. Run it with the factory venv.

#### Router (`factory/breaker/router.py`)
- Comment only: the `qwen_local` URL is resolved by the engines from the registry.

### 6. Testing

* **Unit Tests (`tests/test_model_registry.py`)**: Covers flag off/on, environment overrides, unknown endpoint handling, killswitch loopback safeguards, mock SSE streams, mock completions, and CLI operations isolated to temporary files.
* **Engine Tests (`tests/test_model_engines.py`)**: temp flags/endpoints files via `monkeypatch`, with a registry entry (`127.0.0.1:8123`, model `registry-test-model`) distinguishable from DIRECT. Covers:
  - Flag off: Strands gets `http://127.0.0.1:8000/v1` (overrides honoured, others refused); Hermes path and bench get `http://localhost:8000/v1`.
  - Flag on: Strands URL + model id, Hermes `model_env` and the env seen by the Hermes subprocess, and bench all come from the registry.
  - Kill switch: a cloud entry falls back to DIRECT. Kill switch off: Strands refuses cloud and LAN entries.
  - Class P: Hermes and Strands refuse non-local endpoints; class O Hermes may use them.
  - Registry errors surface (no `:8000` fallback).
  - Source scan: no `:8000` URL literal outside `factory/model/registry.py` in engine, CLI, router and bench code.
  - `ops/hermes/model-drift-check.sh` exit codes 0/1/2.
* **Strands Session Tests (`tests/test_strands_session.py`)**: Flag-off guard (non-`127.0.0.1:8000` refused).
* **Contract Tests (`tests/contract/test_model_contract.py`)**: Light live tests gated behind `FACTORY_CONTRACT=1`. The tool-call test forces `tool_choice="required"`, then the named function. It is xfail only if the server rejects both with HTTP 4xx. An accepted forced choice with no `tool_calls` fails as a regression. `"auto"` is not used, because the 2026-10-25 run showed it may answer in prose.

## Contract run

Run performed against live Rapid-MLX on 2026-10-25 (raw log: `bench/results/s1-contract-20261025-1516.txt`):
* **Endpoint**: `http://localhost:8000/v1` (model: `qwen3.6-35b-4bit`)
* **Execution**: `FACTORY_CONTRACT=1 PYTHONDONTWRITEBYTECODE=1 <py> -m pytest -q -p no:cacheprovider --durations=0 tests/contract` (note: `--durations=0` was added to the card's command to report per-test latencies)
* **Summary**: 3 passed, 1 failed in 19.92s
  * `test_contract_models_lists_model`: PASS (0.07s) — models endpoint returns active model ID.
  * `test_contract_short_completion`: PASS (14.08s) — non-streaming chat completion responds with content.
  * `test_contract_short_stream`: PASS (4.03s) — streaming chat emits SSE chunks with delta content.
  * `test_contract_tool_call`: FAIL (1.68s) — model returned direct assistant text (`'$189.84'`) rather than emitting structured `tool_calls` under `tool_choice="auto"`.

### Hermes Config Canary

* **Command**: `python -m factory.model.cli check-hermes ~/.hermes/config.yaml` (read-only)
* **Exit code**: `0`
* **Resolved endpoint**: `DIRECT` -> `http://localhost:8000/v1` (matches `model.base_url` in `~/.hermes/config.yaml`)

## Gap Closure (factory-35)

1. **Strands**: resolves URL and model from the registry when `model_registry=on`; loopback-only guard and class-P locality kept; flag off unchanged (`http://127.0.0.1:8000/v1`).
2. **Hermes**: `model_env()` (same output as `cli env`) is exported by `HermesEngine.run()`; drift gate `ops/hermes/model-drift-check.sh`; runner patch updated to call it.
3. **bench/s0-slots.py** reads from the registry (default unchanged); **router.py** comment updated.
4. **Contract tool-call test** forces the tool choice; xfail only when the server rejects forced choices.

## Follow-ups for the maintainer (not run in this card)

- Live contract run: `FACTORY_CONTRACT=1 PYTHONDONTWRITEBYTECODE=1 ~/.venvs/factory/bin/python -m pytest -q -p no:cacheprovider tests/contract` against Rapid-MLX (records whether forced `tool_choice` is supported).
- 5-canary time-to-Claude-pass comparison (`bench/s2_canary.py`, `bench/canary-cards/`) with `model_registry` off vs on.
- Approve/apply `docs/s1-hermes-model-registry.patch`.

## Flags

- `model_registry: off` stays the committed default (not flipped).
- Rollback: `model_registry: off` => every engine calls `http://localhost:8000/v1` directly as today.
