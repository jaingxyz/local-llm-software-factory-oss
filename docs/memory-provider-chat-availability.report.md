# Chat memory-provider availability, part c (factory-146 c): recorded deferral (not run this round)

Date: 2026-12-04.

## Status
DEFERRED. The live plugin reinstall and verification were NOT run in this round.

Precondition status (as of 2026-12-04 12:35 AM PT): the factory-146 availability part a
(PR #226), `-a-b` (PR #232), `-a-c` (PR #234) and `-b` (PR #229) are all merged.
The queue has NOT drained — `factory-147` is running and `factory-148` waits on it —
so per the card scope the live reinstall must not run now.

## Why deferred
- The card requires the reinstall and gateway restart only when no factory job is
  running and the gateway is drained. A job is running.
- This round is a documentation-only round: no repo code changes, no install,
  no backup, no `~/.hermes` reads, no gateway restart.

## What to run when the queue drains
From the main checkout:
1. Take fresh dated backups of the live plugin directory and of `~/.hermes/config.yaml`.
   Keep the first-install backup; do not delete any Hermes config or model files.
2. Run `ops/hermes/install-memory-provider.sh`.
3. If no factory job is running and the gateway is drained, restart the Hermes
   gateway only. Never touch the :8000 model server. If a job is running, leave
   the new plugin installed, skip the restart, and record that verification is
   pending a drain.
4. Verify:
   - `hermes memory status` shows the KB memory provider (its external name is
     `LEGACY_MEMORY_PROVIDER_VALUE` in `factory/external_names.py`) with Status available.
   - Run `ops/hermes/memory-provider-recall-check.sh` (or call the provider's
     prefetch/recall directly) and check it returns at least one known KB entry.
   - Dashboard memory-provider row no longer shows unavailable.
   - Built-in MEMORY.md and USER.md are still enabled.
   - Confirm `config/factory-flags.yaml` `memory_provider` is still `builtin`.

## What is NOT verified
- Live plugin reinstall, gateway restart, `hermes memory status`, recall check,
  dashboard row, built-in memory files, factory flag value — all unverified until
  the queue drains and the steps above are run.
