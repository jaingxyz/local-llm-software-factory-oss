# S5 Decider Skeleton

## Overview

The **S5 Decider** (`factory.decider.decider`) provides pure, deterministic engine and route recommendations for factory cards based on card metadata, circuit breaker states, feature flags, and historical L0 outcomes.

It operates as a **pure function** with zero I/O, no filesystem access, and no network dependencies.

---

## Flag Gating

The decider is gated by the `decider` feature flag in `config/factory-flags.yaml`
(`off` | `shadow` | `on`):
- **`off`** (also: key missing, file unreadable, any unknown value): no-op.
- **`shadow`** (committed by factory-52): once per build round the runner hook
  (`ops/hermes/factory-job.sh` → `python -m factory.runner.decider_shadow`, after the S0
  preflight, before the engine starts) computes a decision and appends it to
  `$WT/state/shadow-decisions.jsonl`. The engine the job runs is never changed.
- **`on`**: **refused**. The hook prints `DECIDER SHADOW REFUSED`, exits 2, and the job logs
  `DECIDER SHADOW rc=2 (routing unchanged)`. A later card must lift this.
- **Gating helpers**: `should_use_decider(flags)` is `True` only for `on` (live use — refused
  today); `is_decider_shadow(flags)` is `True` only for `shadow`.
- **Rollback**: set `decider: off`.

---

## Decision model (factory-52)

The rules-only `decide()` below is the hard-rule layer and the source of the eligible options.
In shadow, `factory/decider/model.py` can additionally ask a **System One decision model** for
per-option probabilities over those options. The default is vLLM Semantic Router Decision 3.0
**`vllm-sr/d3-flash`** (8.4B, Apache-2.0; the maintainer 2026-11-23). It is selected by config only.

### `config/decider.yaml`

| key | default | meaning |
|---|---|---|
| `decider.model` | `vllm-sr/d3-flash` | model id to ask. Also `vllm-sr/d3-mini`, `vllm-sr/d3`, `vllm-sr/d3-nano`, or any id the endpoint serves. |
| `decider.backend` | `vllm-metal` | `vllm-metal` and `systemone` call `POST <endpoint>/v1/systemone`; `openai_compatible` calls `POST <endpoint>/v1/chat/completions` asking for JSON probabilities; `heuristic` never calls a model (rules-only fallback). |
| `decider.endpoint` | `http://127.0.0.1:8020` | loopback System One base. Port 8000 is **refused** (Qwen3.6-35B serves there); a refused/invalid config means heuristic only. |
| `decider.fallback_model` | `vllm-sr/d3-mini` | tried when the configured model does not fit headroom or does not answer. `null` = no fallback model. |
| `decider.revision` | `null` | pinned Hugging Face revision for official `vllm-sr/*` repos. |
| `decider.timeout_sec` | `10` | per-request timeout (`/v1/models` probe uses at most 2 s). |
| `decider.headroom_margin_mb` | `2048` | free wired MB required on top of the model footprint. |
| `decider.models` | see file | footprint MB per model id for the headroom gate. d3-flash = 16800 (official checkpoint); mini/nano/d3 are estimates to correct once measured. A model missing here never passes the local gate unless the endpoint already serves it. |

Missing file → the defaults above. Unparsable file → heuristic only. `FACTORY_DECIDER_CONFIG`
or `--decider-config` override the path; by default it is `decider.yaml` next to the flags file
the hook reads (the factory checkout, `$R/config/`). Inspect the effective config with
`python -m factory.decider.model show`.

Switching examples (no code change):

```yaml
decider: {model: vllm-sr/d3-mini}                                   # smaller d3
decider: {model: vllm-sr/d3, fallback_model: vllm-sr/d3-flash}      # full d3
decider: {backend: openai_compatible, endpoint: http://127.0.0.1:8030/v1, model: my-router}
decider: {backend: systemone, endpoint: http://10.0.0.5:9000}       # remote System One
decider: {backend: heuristic}                                       # rules only
```

### Selection chain (never crashes, never changes routing)

1. Config invalid or `backend: heuristic` → heuristic `decide()`.
2. The heuristic has one eligible option (class P, kill switch, everything else excluded) →
   heuristic; the model is not asked (nothing to choose, and class-P data is never sent).
3. `GET <endpoint>/v1/models`. Unreachable → heuristic.
4. For `model`, then `fallback_model`: usable when the endpoint already serves it (it is
   resident), or the endpoint is remote (no local memory check), or the 43f `headroom()` probe
   (`wired_limit_mb - wired_mb`, taken once per round) is at least footprint + margin. The first
   usable model that returns probabilities picks the engine (argmax over eligible options; ties
   go to the heuristic's engine).
5. Otherwise → heuristic `decide()`.

Every exception inside the model layer is caught and recorded in `decider_notes`.

### Shadow row fields (added to the 43f row)

`heuristic_engine`, `decider_source` (`model` | `heuristic`), `decider_model`, `decider_backend`,
`decider_probabilities`, `decider_notes`. `shadow_engine` / `shadow_reason` /
`shadow_confidence` / `shadow_alternatives` are the final shadow pick.

### Serving on macOS (operator step, not run by the factory)

Default path: official **vllm-metal** (MLX backend), which documents native `/v1/systemone`
D3 support (text/JSON states only; no images/video). d3-flash and d3-nano are tested on Metal;
flash on a 64 GB Mac.

```bash
python -m factory.decider.model serve-cmd            # prints the command for decider.model
VLLM_METAL_BACKEND=mlx vllm serve vllm-sr/d3-flash --host 127.0.0.1 --port 8020 --trust-remote-code
```

- Official d3 checkpoints need `trust_remote_code=True` when loaded through transformers;
  `serve-cmd` adds `--trust-remote-code` for `vllm-sr/*` and `--revision <sha>` when
  `decider.revision` is set (pin it). `hf_load_kwargs()` returns the same kwargs for any
  transformers-based loader.
- The factory process never loads weights itself (no in-process
  `transformers.AutoModel.from_pretrained` — slow on Mac and it executes remote code).
- Not the Mac default: `vllm-sr serve` (platforms auto|cpu|cuda|rocm, no Metal).
- Community MLX ports exist (there is no official mlx-community conversion). Some bundled
  loaders give wrong answers because of the Qwen3.5 RMSNorm (`1+w` vs `w`). If you use one,
  serve it behind an OpenAI-compatible or System One endpoint and select it with
  `backend`/`endpoint`; verify answers against vllm-metal first.
- Memory: Qwen3.6-35B on :8000 uses most of the ~48 GB GPU wired limit on the 64 GB Mac;
  d3-flash (~16.8 GB) usually will not fit next to it, so the chain drops to d3-mini, then to
  the heuristic. Check headroom before starting a server.
- Never bind the decider to port 8000.

---

## Public API

### `Decision` Dataclass

```python
@dataclass(frozen=True)
class Decision:
    engine: str              # Chosen engine name (e.g. 'hermes', 'strands', 'antigravity')
    reason: str              # Diagnostic rationale for the route decision
    confidence: float        # Float 0.0 - 1.0 representing route confidence
    alternatives: list[str]  # Other eligible engines that could handle the card
```

Supports attribute access as well as tuple unpacking:
```python
engine, reason, confidence, alternatives = decide(...)
```

### `should_use_decider(flags) -> bool`

Returns `True` only when `flags.decider` is explicitly `'on'` (or boolean `True`). Returns `False` for `'off'`, `'shadow'`, `None`, or missing flag. The runner refuses `on` (shadow only).

### `decide(card_meta, *, breaker_states, flags, history=None) -> Decision`

Recommends an engine route strictly according to the v0 rule priority.

---

## Rules v0 Priority

The routing recommendation follows strict precedence:

1. **class-P => hermes always (hard rule, cannot be overridden)**
   - Any card marked as personal data (`class-P`, `P`, or `class_p=True`) is unconditionally routed to `hermes`.
   - Never yields `agy` or `antigravity` under any flag or breaker combination.
   - Alternatives list is empty (`[]`).
2. **kill_switch on => hermes**
   - When `flags.kill_switch` is active (`'on'`, `True`), all paid and cloud execution routes are blocked.
   - Routes to `hermes`.
3. **antigravity off => never agy**
   - When `flags.antigravity` is `'off'` (or anything other than `'on'` or `'trial'`), neither `agy` nor `antigravity` can be chosen or appear in `alternatives`.
4. **open breaker excludes that engine**
   - If an engine's circuit breaker is in the `open` state in `breaker_states`, that engine is excluded from being chosen and excluded from `alternatives`.
   - If the preferred engine's breaker is open, the decider falls back to the next available engine (defaulting to `hermes`).
   - **Breaker mode handling**: The decider ignores the `circuit_breaker` feature flag mode (`off` | `shadow` | `on`); it evaluates breaker state purely based on what is passed in `breaker_states`. The caller / runner integration harness is responsible for checking the breaker mode and applying it (e.g. passing empty/closed breaker states or ignoring exclusions when `circuit_breaker` is `off` or `shadow`).
5. **else default from flags.engine**
   - In standard execution without exclusions, routes to the engine defined in `flags["engine"]` (defaulting to `hermes` if unspecified).
   - Valid alternatives (allowed engines whose breakers are closed/healthy) are populated in `alternatives`.
6. **history (L0 labeled rows) used only for confidence**
   - Historical labeled rows (from `factory.learn.decisions.py`) do not alter which engine is chosen.
   - Historical success rates for the chosen engine directly scale the `confidence` score (`successes / total`).
   - If no history is provided, confidence defaults to breaker health (`1.0` if closed, `0.5` if half-open, `0.0` if open).

---

## Determinism

`decide` is strictly deterministic:
- Repeated invocations with identical parameters produce identical `Decision` instances.
- Engine ordering in `alternatives` is consistent and deterministic.

---

## Engine name mapping

Engine identifiers currently differ across factory subsystems:
- **Runner / Decider**: uses engine names `hermes`, `strands`, `agy` (or `antigravity`).
- **Circuit Breaker backends**: tracks states by model backend names `claude`, `grok`, `qwen_local` (see `factory/breaker/router.py`).
- **Langfuse score emission**: expects `hermes`, `strands`, `grok`, `antigravity`.

The intended conceptual mapping for coding engines is:
- `hermes` -> `qwen_local`
- `strands` -> `qwen_local`
- `agy` / `antigravity` -> external coding engine
- Reviewers: `claude` -> `claude`, `grok` -> `grok`

*Note*: Today the decider expects `breaker_states` keyed by engine name (`hermes`, `strands`, etc.), while the CircuitBreaker stores states keyed by backend (`qwen_local`, etc.). Implementation of this translation mapping between engine names and breaker backends is deferred to the future wiring card.
