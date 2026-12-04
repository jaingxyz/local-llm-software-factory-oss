# ADR-F01 — Portable-first cloud (managed adapters as optional layer)

| Field | Value |
|---|---|
| **Status** | Proposed |
| **Date** | 2026-11-05 |
| **Author** | Drafted by factory agent; requested by the maintainer 2026-11-05 |
| **Supersedes** | None |
| **Review** | Claude (local Claude CLI; class-O card) |
| **Approvals** | Claude: pending · the maintainer: not required for merge (auto-merge on Claude approval per card spec) |
| **Feature flag** | None (docs only; `cloud_cell` stays `off`, `managed_adapters` stays `off`) |
| **Cost** | $0 (no new deps, no network) |
| **Rollback** | Revert the PR |

---

## Context

The factory currently runs on local engines (`hermes`, `strands`) with
a local model endpoint (`qwen3.6-35b-4bit` on `localhost:8000`).  Cloud
engines (`antigravity/agy`) are available today when the `antigravity` flag
is set to `trial` or `on` (plan v3 S4), and Grok is used as a fallback
reviewer when the `grok_interim_review` flag is on and Claude is unavailable
(`factory/breaker/router.py`).  Both refuse class-P data.

Plan v3 §5.6 calls for a **portable-first** posture: Kubernetes is the
default deployment target, and managed cloud is an **optional adapter layer**,
not a requirement.

The existing `cloud_cell` flag (row 15 in `docs/design/flags-and-kill-switch.md`,
line 30 of `config/factory-flags.yaml`) is reserved but unimplemented.  This
ADR defines the architectural approach for enabling cloud capabilities without
breaking the local-first default.

### Source

Plan v3 §5.6 (paraphrased from card summary): the factory should treat
Kubernetes as the default deployment target, expose managed cloud providers
through adapters behind a contract, and gate adapter enablement with
contract tests.  The plan text is not a file in this repo.

---

## Decision

**Kubernetes (k8s) is the default deployment target.  Managed cloud providers
are optional adapters behind a well-defined contract.  Contract tests gate
adapter enablement.**

### 1. Portable k8s as default

The target deployment is a standard Kubernetes cluster with:

- **Kustomize or Helm manifests** under `deploy/cell/` (factory-46b chooses
  which), built from standard Kubernetes objects.  46b starts with a
  `factory-cell-controller` Deployment and a worker Job template.
- **Local-first defaults**: packaged config keeps `cloud_cell: off` in
  `config/factory-flags.yaml` and `paid_paths.managed_adapters: off` in
  `config/cost-caps.yaml`.  This ADR creates no flags; section 4 lists the
  existing ones and the ones factory-47a will add.
- **No cloud dependency**: the target must work on a local kind or k3d cluster
  with no external cloud provider.

This is the target architecture, not today's runtime.  The current controller
is `launchd` (`config/factory-flags.yaml:29`).  The path there is carried by
queued cards:

| Card | Delivers |
|---|---|
| factory-46a | `CellRuntime` protocol, local launchd adapter, contract tests |
| factory-46b | Kustomize/Helm skeleton, kind/k3d stub scripts |
| factory-46c | Worker Job image, stub-model image (local build only) |
| factory-46d | `cloud_cell` values `off \| approved \| on`, refusal in cloud entrypoints |
| factory-47a | Managed adapter interfaces, fake adapters, contract harness |

factory-46e (GPU trial) and factory-47b (managed adapter trial) are held for
the maintainer's approval and budget.

**Pod access to the model server is unsolved, and 46b/46c own it.**  The model
is Rapid-MLX on the macOS host, while kind/k3d nodes run in a Linux VM or
container, so neither a pod's nor a node's loopback is the Mac's
`127.0.0.1:8000`.  The local stub avoids this with the 46c stub-model server.
Reaching the real model from a pod needs a host-gateway address, which means:

- the server must bind beyond loopback;
- `config/model-endpoints.yaml:7` hardcodes loopback;
- `factory/model/registry.py:resolve_for_engine()` requires a loopback endpoint
  for every Strands run and every class-P run;
- under the kill switch, a non-local entry falls back to direct loopback
  (`docs/s1-model-registry.md`).

So this is a config and code change, not only a deployment detail.

### 2. Managed cloud as adapters

Managed cloud providers (for example Bedrock, Vertex, Azure) are exposed through
**adapters** — thin wrappers that sit behind shapes the factory already has.
There are two kinds, both defined by factory-47a:

- **Managed model endpoint adapters**, behind the existing model endpoint shape.
- **Managed runtime adapters**, behind the `CellRuntime` protocol from
  factory-46a (`factory/cell/runtime.py` or similar).

Method names and module locations belong to those cards.  This ADR requires only
that core factory logic reaches a provider through one of these two shapes, and
that adapter modules are **never imported at startup** — they load only after the
rule below passes.

#### Enablement rule

This is the only rule for enabling an adapter.  An adapter may load only when
**all** of these hold:

1. `kill_switch` is off.  The kill switch always wins; `factory/s0/killswitch.py`
   keeps `cloud_cell` and managed adapters off the allowed routes.
2. The card is not class P.  No override applies to adapters.
3. `cloud_cell` is `approved` or `on` (factory-46d: cloud entrypoints refuse
   otherwise).
4. `paid_paths.managed_adapters` is `on` in `config/cost-caps.yaml`.  This is the
   spend switch for the whole adapter layer.  It enables no adapter by itself.
5. That adapter's own flag is `on` (`adapter_bedrock`, `adapter_vertex` or
   `adapter_azure`, from factory-47a).  This selects the provider.

Every flag defaults to `off`, and each change needs the maintainer's explicit approval.
No single flag is sufficient.  In particular, factory-47b's "enable one
adapter_* flag" is only the last of three flag changes: factory-46e's rollback
returns `cloud_cell` to `off`, so 47b must also set items 3 and 4, and raise the
`$0` caps in `config/cost-caps.yaml`.

#### Enablement sequence (ordered)

1. **Contract tests pass** for the adapter (section 3).
2. **the maintainer approves** the provider and budget (factory-47b's hold).
3. **Flags are set** as the rule requires, for one adapter at a time.

There is no dry-run state.  Rollback is setting the adapter flag back to `off`.

### 3. Contract tests

A contract test is an ordinary pytest test that runs in the normal suite, with
fakes and no network.  factory-46a adds schema and refuse-when-killed tests for
`CellRuntime`; factory-47a adds contract tests 1–7 for the managed adapters.
A real adapter must pass the same tests, with vendor calls faked, before the maintainer
is asked to approve it.

These tests show that an adapter has the right shape and refuses when it should.
They do not show that it works against a real provider; that is what the
factory-47b golden-card replay checks.

Today the gate is the approval step: nothing in code stops a flag flip without a
passing test.

**Future work**: a runtime check that refuses a flag flip without a recorded
passing run.  No card owns this yet.

### 4. Flag architecture

| Flag | Location | Values today | Proposed values | Role in the rule |
|------|----------|--------------|-----------------|------------------|
| `cloud_cell` | `config/factory-flags.yaml:30` (row 15 of `flags-and-kill-switch.md`) | `off` \| `on` | `off` \| `approved` \| `on` (factory-46d) | Cloud entrypoint gate |
| `paid_paths.managed_adapters` | `config/cost-caps.yaml:12` | `off` | `off` \| `on` (this ADR) | Spend switch for the adapter layer |
| `adapter_bedrock`, `adapter_vertex`, `adapter_azure` | `config/factory-flags.yaml` comment placeholders (factory-47a; not keys, so they read `off`) | `off` | `off` \| `on` | Selects one provider |

`cloud_cell` is also listed at `config/cost-caps.yaml:11`
(`paid_paths.cloud_cell`).  That entry is the spend switch for cell compute, such
as the factory-46e GPU trial, and is not part of the adapter rule.

Apart from the kill switch's route handling, no code reads `cloud_cell` or
`managed_adapters` today.  factory-46d wires `cloud_cell` and factory-47a wires
the `adapter_*` refusal.  **No queued card reads
`paid_paths.managed_adapters`**, so factory-47a or a new card must wire it before
factory-47b runs.

*Update (factory-47a):* `factory/adapters/base.py:check_adapter_enabled()` now
reads `paid_paths.managed_adapters` and the `adapter_*` flags and applies the
whole enablement rule above; see
[managed-adapters.md](../design/managed-adapters.md).

### 5. Class-P boundaries

- Class-P cards **never** use cloud adapters.  Class-P enforcement is
  performed by:
  - `factory/engine/engine_select.py:get_engine()` — raises `ValueError` for
    non-local engines on class-P cards
  - `factory/kanban/engine_choice.py:choose_engine()` — class-P allowlist
    excludes cloud engines
  - `factory/engine/antigravity.py:run()` — raises
    `AntigravityRefusalError` for class-P cards
  - `factory/runner/auto_recovery.py:agy_allowed()` (lines 80-95) — refuses
    agy for class-P cards unless the task file carries an explicit the maintainer
    "Cloud coding override" line (checked via
    `read_card_policy().cloud_override`).  When it refuses, `decide()` falls
    back to `strands` (lines 197-198).  This override covers agy only.
- Cloud adapters are never imported or loaded for class-P cards.
- The kill switch refuses cloud adapters (existing behavior preserved).
- **Class-P cards must run only on a local cluster or the host machine.**
  If hermes itself runs on a cloud-hosted cluster, class-P data would
  leave the machine with no adapter involved, violating the local-only
  policy in `docs/design/data-classes-and-local-only.md:96-107`.  The
  portable-first design requires that class-P workloads never leave the
  local machine, regardless of whether the cluster is local or cloud-hosted.

---

## Consequences

### Positive

1. **Portable by default**: the factory targets a standard k8s deployment
   as the default, with local engines as the fallback.  No cloud provider
   lock-in.
2. **Adapters are optional**: managed cloud providers are thin wrappers, not
   core logic.  The factory works without them.
3. **Contract tests come before approval**: adapters must pass contract tests
   before the maintainer is asked to approve a flag change.  Until a runtime check
   exists, this is a process gate, and the tests cover shape and refusal
   behavior, not real provider behavior.
4. **Class-P safety preserved**: class-P cards never touch cloud adapters.
   The existing class-P guards in `engine_select.py`, `engine_choice.py`, and
   `antigravity.py` handle this.  Class-P workloads must run on a local
   cluster or the host.
5. **Kill switch respected**: under kill switch, cloud adapters are refused
   (existing behavior preserved).
6. **Zero cost, zero code changes**: this ADR is documentation only.  No
   flags are flipped, no code is written.

### Negative

1. **No implementation yet**: the deployment manifests, adapter interfaces and
   contract tests are not implemented.  This ADR is aspirational until the
   queued cards (factory-46a–46d, factory-47a) land.  Pod access to the model
   server and the `paid_paths.managed_adapters` reader have no finished design
   yet.
2. **Future complexity**: adding adapter modules increases the codebase
   surface area.  Adapters must be carefully reviewed to avoid introducing
   cloud dependencies into core factory logic.

### Neutral

1. **Flag unchanged**: `cloud_cell` stays `off`.  `managed_adapters` stays
   `off`.  No runtime impact.
2. **Caps $0**: no new dependencies, no network calls, no cost.
3. **Rollback trivial**: revert the PR.  No code was changed; no feature
   flags were modified.

---

## Rollback

Revert the PR.  No code was changed; no feature flags were modified; no
dependencies were added.  The files changed are:

- `docs/adr/ADR-F01-portable-first-cloud.md` (this file)
- `docs/adr/README.md` (ADR index — updated)
- `docs/design/architecture.md` (cross-reference — updated)

---

## Status

**Proposed** — awaiting Claude review.  the maintainer's approval is not required
for merge; auto-merge fires on Claude approval per card spec.

---

## See also

- [S8 — cloud_cell flag](../design/flags-and-kill-switch.md) — reserved flag,
  no implementation yet (row 15 in `flags-and-kill-switch.md`, line 30 of
  `config/factory-flags.yaml`)
- [S4 — antigravity (agy)](../s4-antigravity.md) — existing cloud engine
  (refuses class-P, separate from managed adapters)
- [S1 — model registry](../s1-model-registry.md) — local model endpoint
  resolution (no cloud dependency)
- Plan v3 §5.6 — source requirement for this ADR (text-only reference; plan v3
  is not a file in this repo)
