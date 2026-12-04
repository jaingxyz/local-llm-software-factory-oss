# ADR-F01 cross-link stub — CellRuntime interface

**Status**: Cross-link stub (ADR-F01 already exists at `docs/adr/ADR-F01-portable-first-cloud.md`)
**Date**: 2026-11-06
**Author**: factory agent (card factory-46a-s8)
**Related**: ADR-F01 (portable-first architecture), plan v3 §4.3 S8, §5.6.6

## Relationship to ADR-F01

ADR-F01 defines the **portable-first** architecture: Kubernetes is the default
deployment target, and managed cloud providers are optional adapters behind a
well-defined contract.  This card (factory-46a-s8) implements the **CellRuntime
protocol** that serves as the contract layer for cell lifecycle management.

### How it maps to ADR-F01

| ADR-F01 concept | This card implementation |
|-----------------|--------------------------|
| `CellRuntime` (abstract interface) | `factory.cell.runtime.CellRuntime` (Protocol class) |
| Local adapter (launchd) | `factory.cell.runtime.LocalLaunchdRuntime` |
| Cloud adapter (future) | Not implemented — `cloud_cell` stays `off` |
| Kill-switch guard | `factory.cell.runtime.RefuseWhenKilled` |
| Cloud entrypoint gate (46d) | `factory.cell.cloud.RefuseUnlessCloudApproved` — refuses start/scale unless `cloud_cell` is `approved`/`on`; kill switch wins; local runtimes not gated |
| Slot accounting | `factory.cell.runtime.SlotAccount` + `SlotAccountingHook` |

### Key design decisions

1. **Protocol-first**: The `CellRuntime` is defined as a `typing.Protocol` so
   that future cloud adapters (k8s, ECS, etc.) can implement it without
   changing the Python dispatcher code.

2. **Kill-switch integration**: `RefuseWhenKilled` wraps any `CellRuntime`
   implementation and checks the kill switch before every operation.
   Owner decision t-ref (round 4): when `kill_switch` is on, every
   action refuses — `start`, `stop`, `scale_to`, and `scale_to_zero`.
   There is no emergency-drain bypass.  This supersedes the round 2
   request that teardown stay allowed while killed.  `LocalLaunchdRuntime`
   and `InMemoryRuntime` apply the same rule themselves, not only the
   wrapper.  Read-only `get_slot_account()` stays available.

3. **No rewrite of existing behaviour**: `LocalLaunchdRuntime` is a thin
   wrapper.  It does not modify `ops/setup/launchagents.sh` or Hermes.
   `start()` is an installer (writes plists and can reload agents).
   `stop()` / `scale_to_zero()` drain cell workers only:
   - `hermes cron delete` for live `fj-` crons (a missing job is a no-op);
   - `launchctl bootout` of `com.example.factory-cell-controller` only
     when `launchctl print` says it is loaded.  A label that is not
     loaded is already stopped.
   Boot-recover, the chotu model server, the page server, and the Hermes
   gateway are not cell workers and are not booted out.  If a local
   worker process is still running after the drain, the result is an
   error and the slot is not reported free.

4. **Slot accounting**: `get_slot_account()` calls
   `shadow_hook.compute_slots` with read-only inputs from
   `get_active_cron_names` and `is_local_agent_running`.  `next_card` is
   left unset so a live `fj-` round counts as used.  A cron probe that
   fails does not report the slot free.

5. **Contract tests**: `tests/contract/test_cell_runtime.py` runs in the
   normal suite.  `tests/contract/conftest.py` fails the test if it
   reaches real `launchctl`, the real `ops/setup/launchagents.sh`, or a
   write under the login `~/Library/LaunchAgents`.  Stub binaries stand
   in for `launchctl` and `hermes`, so the suite stays portable on Linux.

## See also

- `factory/cell/runtime.py` — full implementation
- `tests/contract/test_cell_runtime.py` — contract tests
- `docs/adr/ADR-F01-portable-first-cloud.md` — portable-first ADR
- Plan v3 §4.3 S8, §5.6.6
