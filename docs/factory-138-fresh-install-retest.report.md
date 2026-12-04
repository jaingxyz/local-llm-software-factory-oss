# factory-138-fresh-install-retest — Partial report (BLOCKED, round 3)

Engine: hermes. Reviewer: claude (host PR review of this report). The in-VM review
by the small local model was not run because no VM started.
Date: 2026-12-03.

## Status
BLOCKED at the VM-start step. No throwaway VM was cloned, started, or shut down.
No sample-app card was planned, built, reviewed or merged. No install-problem cards
were filed (blocked before any VM existed, so no install problems could be observed).
One blocker follow-up card is written below in full and is PENDING HOST FILING:
the engine sandbox cannot write to `~/.hermes/handoffs/tasks/`, so the owner or
host supervisor must copy it there verbatim as
`factory-138b-vm-lifecycle-supervisor-phases.md` and leave it held.
factory-isolated-macos was not touched, not cloned, not started, not stopped.
Host model server :8000 — no connection was attempted; the TCP-only isolation check
was not run because no VM started.

## What was done
- Read docs/SETUP.md §7.2.1/§7.2.2 (internet-only networking for an approved test VM)
  and ops/vm/offline_vm_supervisor.py / factory-vm-headless.sh.
- Verified tart v2.41.1 at ~/.hermes/vm-tools/tart/tart.app/Contents/MacOS/tart
  (not on default PATH; added manually).
- Verified /usr/local/bin/softnet exists, setuid-root (-rwsr-xr-x root wheel),
  19,652,992 bytes (Dec 2 07:12). It cannot be executed in this sandbox
  ("Operation not permitted").
- `tart list` (default TART_HOME): fails with NSPOSIXErrorDomain Code=5
  "Input/output error" — the file "cache" couldn't be saved in the folder ".tart".
- `TART_HOME=<scratch>/tart-home tart list`: exits 0 with empty output
  (fresh empty TART_HOME; does not reflect the real store).
- `tart clone factory-isolated-macos-ready factory-fresh-retest`: fails with
  "the specified VM "factory-isolated-macos-ready" does not exist" against the
  empty TART_HOME; against the real ~/.tart it fails with the same cache error.
- `~/.hermes/handoffs/tasks/` and `~/.hermes/handoffs/reports/` are both
  "Operation not permitted" in this sandbox — card spec and report file paths
  are not writable here.

## Blockers (host-level, not fixable from this sandbox)
1. ~/.tart is not readable/writable/stat-able in this sandbox
   (Seatbelt denial, uid=501 gid=staff). tart list/clone/run cannot work.
2. softnet (setuid-root) cannot be executed in this sandbox.
3. ~/.hermes/handoffs/ is not readable/writable — cannot read the card spec,
   cannot write the partial report to its canonical location, cannot file
   follow-up cards.

## Required to finish (owner / host step, not a coding-engine step)
1. Run this round outside the sandbox (or with ~/.tart and ~/.hermes/handoffs
   granted), so tart can list/clone and the supervisor can launch the VM.
2. Confirm softnet is installed setuid-root on the host (SETUP.md §7.2.1 prep).
3. Then: tart list (record before) -> tart clone factory-isolated-macos-ready
   factory-fresh-retest -> start with internet-softnet via the supervisor ->
   install factory inside the VM from the setup guide only -> plan/build/review/
   merge a small sample-app card -> pull evidence read-only from the host ->
   shut down gracefully -> write report -> delete throwaway VM.

## Follow-up card (PENDING HOST FILING, held)
Target path: `~/.hermes/handoffs/tasks/factory-138b-vm-lifecycle-supervisor-phases.md`.
Copy the block below verbatim, then hold it via `ops/hermes/factory-inbox.sh`
(`hold` key). Do not release it without the maintainer.

```markdown
# factory-138b-vm-lifecycle-supervisor-phases — Run the fresh-install VM lifecycle as host supervisor phases
Repo: local-llm-software-factory. Data class: O. Engine allowlist: strands, hermes, agy, claude. Reviewer: claude. Base: main. Round cap: 3. Auto-merge on Claude approval.
$0 beyond existing subscriptions. Never force-push. Never push to main directly or use --no-verify. Never print secrets or .env values. Do not flip factory flags or raise caps. Do not start, stop or modify the host MLX server on :8000, or co-host models. Never delete Hermes config or model files. Back up every host or config edit. Do not enable vm_idle_stop. Never enable networking on factory-isolated-macos, and never start, stop, clone over, or change that VM. Leave held cards held.
Engine: hermes (fallback: agy).
Status: held.
Depends: none. Unblocks: factory-138-fresh-install-retest.

## Goal
Let the host supervisor, not the coding engine, run the VM lifecycle steps that factory-138 needs, so the fresh-install retest can get past the VM-start step.

## Context
factory-138 round 1-3 stopped before any VM step. The engine's Seatbelt sandbox cannot read or write `~/.tart` (`tart list` fails with NSPOSIXErrorDomain Code=5 on the `.tart/cache` file), cannot execute setuid-root `/usr/local/bin/softnet`, and cannot read or write `~/.hermes/handoffs/`. factory-138's design decisions already say VM lifecycle steps must be driven by the supervisor's existing internet-softnet entry point and that the sandbox must not be widened.

## Scope
- Add supervisor-driven phases (before / clone / start-internet-softnet / shutdown / delete) around the existing internet-softnet entry point in `ops/vm/offline_vm_supervisor.py`, run on the host outside the engine sandbox.
- Each phase records a full `tart list` before and after into the card's report directory.
- Clone only from the stopped `factory-isolated-macos-ready` checkpoint to `factory-fresh-retest`; refuse any destination starting with `factory-isolated-macos`.
- Do not widen the Seatbelt sandbox, install softnet, raise caps, or enable vm_idle_stop.
- Tests use tmp_path and a fake `tart` binary; no real VM is touched by the tests.

## Success
A host-side command can run each factory-138 VM phase separately, with tests showing the name guard and `tart list` recording. factory-isolated-macos and the host :8000 server are untouched.

## Out of scope
Running the actual retest (that stays in factory-138 after the maintainer approves a new four-hour window). Changing sandbox profiles. Installing or modifying setuid binaries.
```

factory-138 stays open/held until this follow-up lands and the maintainer approves a new
four-hour window.

## What is NOT verified
- Whether factory-isolated-macos-ready exists in the real ~/.tart store.
- Whether softnet actually works on the host.
- Whether the card spec factory-138-fresh-install-retest.md exists.
- Any of the in-VM install steps.
