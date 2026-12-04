# Managed adapters (S9) — interfaces and contract harness

**Card**: factory-47a-s9-adapter-interface · **Plan**: v3 §4.3 S9, §5.6 ·
**Decision**: [ADR-F01 — Portable-first cloud](../adr/ADR-F01-portable-first-cloud.md)

ADR-F01 makes portable Kubernetes the default and managed cloud services an
optional adapter layer.  This card adds that layer's interfaces, its
enablement gate, fake adapters and contract tests 1–7.  **No vendor adapter
exists and none is enabled.**  The cost is $0: no vendor SDK, no network,
no credentials.

## Interfaces (`factory/adapters/base.py`)

| Interface | Behind | Methods |
|---|---|---|
| `ManagedModelAdapter` | model endpoint shape (`factory/model/registry.py`) | `provider`, `endpoint() -> Endpoint` (`local=False`), `models()`, `chat()`, `chat_stream()` with the same OpenAI-compatible payloads as `ModelClient` |
| `ManagedRuntimeAdapter` | `CellRuntime` (`factory/cell/runtime.py`) | `provider`, `start()`, `stop()`, `scale_to_zero()`, `scale_to(n)`, `get_slot_account()` |

An adapter can only be obtained through `load_model_adapter()` or
`load_runtime_adapter()`.  Each takes a `loader` callable, which is where a
future vendor adapter does its imports.  The loader runs only after the
enablement rule passes, so no vendor module is imported while an adapter is
off (ADR-F01 §2).  The returned `GatedModelAdapter` / `GatedRuntimeAdapter`
re-checks the rule on every call, so turning a flag back to `off` revokes
an adapter that is already loaded.

## Enablement rule (`check_adapter_enabled`)

All five conditions must hold, and they are checked in this order:

1. The kill switch is off (`state/KILL`, or `kill_switch` in either YAML).
2. The data class is given and is not P.  A missing data class refuses.
3. `cloud_cell` is `approved` or `on`.
4. `paid_paths.managed_adapters` is `on` in `config/cost-caps.yaml`.
5. The provider's flag is `on`.

Any other state refuses.  This includes missing or unparsable config, an
unknown provider, and any flag value other than `on`.  Model adapters raise
`AdapterRefusedError`.  Runtime adapters return
`RuntimeResult(success=False, status="refused")`, like every other
`CellRuntime`.  Runtime teardown (`stop()` / `scale_to_zero()`) is refused
only under the kill switch, as in `factory/cell/cloud.py`, so switching an
adapter off never blocks tearing its cell down.

## Flags

| Flag | Location | Values | Default |
|---|---|---|---|
| `adapter_bedrock` | `config/factory-flags.yaml` (comment placeholder) | `off` \| `on` | `off` |
| `adapter_vertex` | `config/factory-flags.yaml` (comment placeholder) | `off` \| `on` | `off` |
| `adapter_azure` | `config/factory-flags.yaml` (comment placeholder) | `off` \| `on` | `off` |
| `paid_paths.managed_adapters` | `config/cost-caps.yaml` | `off` \| `on` | `off` |

The adapter flags are YAML comments, not keys, so every read returns `off`.
Turning any of them on is factory-47b (held) and needs the maintainer's approval of
the provider and budget.  It also needs `cloud_cell` and
`paid_paths.managed_adapters` set, and the `$0` caps raised.  Rollback is
setting the flag back to `off`.

## Contract tests (`tests/contract/test_managed_adapters.py`)

These run in the normal suite against the fakes in
`factory/adapters/fakes.py`, with sockets blocked:

1. **Shape**: payloads match the model endpoint and `CellRuntime` schemas,
   and a managed endpoint must declare `local=False`.
2. **Default off**: the committed config refuses every provider without
   calling the loader.  Only an explicit `on` enables an adapter.  Missing or
   corrupt config refuses.
3. **Kill switch wins**: any kill trigger refuses loading and every call on a
   loaded adapter, including runtime teardown.
4. **Class P**: class P, or an unknown data class, is refused.
5. **`cloud_cell`**: it must be `approved` or `on`.
6. **`paid_paths.managed_adapters`**: it must be `on`.
7. **Isolation and revocation**: one flag enables only its own provider.
   Turning a flag `off` refuses the next call on an adapter that is already
   loaded, while teardown is still allowed.

The harness also checks that importing `factory.adapters` loads no vendor SDK.
A real adapter must pass these tests, with its vendor calls faked, before
the maintainer is asked to approve it.  The tests check shape and refusal behaviour,
not the real provider; that is the factory-47b golden-card replay.
