# factory-67: agy skip-permissions, only inside the isolated VM

> **Card**: `factory-67-agy-skip-permissions-vm-trial` · **Depends on**: factory-64 (merged, PR #97)
> **Approval**: the maintainer, 16 Nov 2026 22:16-22:17 PST: agy `--dangerously-skip-permissions` as standing,
> only inside the factory-64 per-card scope, first trial in the isolated Tart VM, one-command rollback.

Nothing changes on merge: the committed flag is `agy_skip_permissions: off`, so every agy round keeps
the factory-62 safe command (`agy -p … --mode accept-edits --sandbox --settings <allowlist>`, no skip
flag). The skip flag is never put on a host agy command line. `tests/test_agy_safe_mode.py` and
`tests/test_agy_vm_trial.py` check every `ops/` and `scripts/` shell line for it.

## Flag

`agy_skip_permissions` in `config/factory-flags.yaml`: `off` (default) | `vm`. Any other value reads as
`off`. The gate reads it, and `antigravity`, **only from the installed checkout**
`$R/config/factory-flags.yaml`, never from the card worktree, which the engine can edit.

## Gate (`factory/runner/agy_vm.py`)

`ops/hermes/factory-job.sh` calls `python -m factory.runner.agy_vm run …` at the start of every agy
build round (code from `$R`; before this card is installed there the module is missing and the round
takes the safe path). The skip path is used only if **all** of these hold:

1. engine is agy;
2. `agy_skip_permissions: vm` and `antigravity: trial|on` in `$R`'s flags;
3. the factory-64 scope gate is installed in `$R` (`factory/runner/scope.py`) **and the running job is
   the factory-64 job script**: its `SCOPE_ROOT` (set only by the factory-64 block) must be `$R`, so a
   host still on a pre-64 `~/.hermes/scripts/factory-job.sh`, or a launcher taken from the card branch,
   is refused;
4. the worktree is the card's canonical `~/code/factory-wt/<card>`, `FACTORY_WORKTREE` equals it and the
   job's cwd is inside it (factory-64 `check_worktree`);
5. the card is class O. A class-P card (task file `Data class: P` or `config/repos.yaml`) is refused
   **even with a cloud-coding override**, and that refusal is a guard trip: flags are rolled back;
6. the card's `Engine allowlist` names agy (or antigravity);
7. **canary**: the gate is re-run on bad variants of the real input (cwd outside the worktree or in
   another worktree, `FACTORY_WORKTREE` mismatch/unset, non-canonical worktree, class P, flag off,
   antigravity off, scope gate missing, engine claude, allowlist without agy), and the VM isolation
   check is run on bad `tart run` command lines (not running, softnet, a `--dir` share, missing
   `--no-clipboard`). If any one of them is **not** refused, that is a scope-gate refusal miss: flags
   are rolled back and the skip path is not used;
8. the VM: the running `factory-isolated-macos` `tart run` uses exactly the discard-only supervisor
   flags (`factory.autonomy_guest.isolation_problem`, same rule as the guest-suite gate; the isolation
   rules of `factory-vm-headless.sh` are unchanged), the guest agent answers `tart exec … echo`, and
   `/Users/factory/.local/bin/agy` exists in the guest. This module never boots, stops or reconfigures
   the VM. If the VM is unavailable, the round uses the safe command (no rollback, logged and audited).

## The VM run

The worktree HEAD goes to the guest as a git bundle over `tart exec -i` stdin. The guest script
(`GUEST_SCRIPT`, run with the guest's python `-I`) clones it fresh into
`/Users/factory/code/factory-agy-vm/<card>` and runs

    agy -p <prompt> --dangerously-skip-permissions --sandbox --output-format json --print-timeout 40m

with cwd = that clone, the guest user's `HOME`, stdin `/dev/null`. It commits leftovers and returns
**only** a git bundle of the new commits. On the host the bundle is verified, the commits must
descend from the card HEAD (which must not have moved), must not touch `config/factory-flags.yaml`,
and are fast-forwarded onto `card/<card>`. Nothing from the guest runs on the host. The job's tests,
docs-drift check and Claude review then run as usual under the factory-64 job profile.

The host never sees the agy process: no host home, no shares, no clipboard, no NAT. The guest has
discard-only networking, so agy in the guest cannot reach its API with the isolation rules as they
are. Until that changes, a trial proves the gating, round trip and rollback, and the agy step itself
fails (auto-rollback). See "Open item" below.

`run` rc: `0` = trial ran, commits applied (or none made), the job skips the host agy command;
`10` = skip path not used, safe command; `11` = failed trial / class-P trip / refusal miss, flags rolled
back, `rep needs-action`, then the safe command runs for this round.

Log lines: `AGY-VM <card> r<N>: …` in the round log; audit rows in
`$HERMES_HOME/state/agy-skip-permissions.jsonl` (`refused`, `vm-unavailable`, `trial`, `rollback`,
`enable`, `soak-promote`).

## Enable, rollback, second slot

```bash
# enable the trial (refused unless the factory-64 scope gate is installed in the repo):
#   agy_skip_permissions: vm, antigravity: trial, parallel_slots: shadow
~/.venvs/factory/bin/python -m factory.runner.agy_vm enable

# ONE-COMMAND ROLLBACK (also run automatically on a failed trial, a class-P guard trip or a refusal miss):
#   agy_skip_permissions: off, antigravity: off, parallel_slots: off  => safe agy command, single slot
~/.venvs/factory/bin/python -m factory.runner.agy_vm rollback

# second slot soak: report, then promote to on only when clean and currently shadow
~/.venvs/factory/bin/python -m factory.runner.agy_vm soak-check
~/.venvs/factory/bin/python -m factory.runner.agy_vm soak-promote
```

All three edit `~/code/local-llm-software-factory/config/factory-flags.yaml` in place, keeping the
comments. A backup goes to `~/.hermes/backups/factory-flags.yaml.bak-<stamp>-<tag>`, and a report
goes to `~/.hermes/handoffs/reports/` for rollbacks. Commit the flag change afterwards (the merge
script will not fast-forward a dirty main checkout):
`git -C ~/code/local-llm-software-factory commit -m 'flags: …' config/factory-flags.yaml`.
Run them between jobs, never while one runs.

Every rollback (manual or automatic) also writes the durable marker
`$HERMES_HOME/state/agy-skip-permissions.disabled`. While it exists the gate refuses the skip path and
`soak-promote` refuses, even if the flags edit is lost to a `git checkout`/`reset --hard`/pull of the
uncommitted file. Only a deliberate `enable` removes it.

Soak is clean when `state/controller/shadow.jsonl` has at least 20 `parallel_slots` rows in `shadow`
mode spanning at least 24 h, at least one of them `would_start: true` (an idle soak, where the
second slot never would have started, is not clean), none of them failed closed or errored, and none
with more than 2 slots in use (`--min-rows`, `--min-hours` override). `soak-promote` refuses unless `parallel_slots` is
`shadow` and the soak is clean. The parallel-slot rules themselves are unchanged
(docs/parallel-slots.md).

## Open item

The isolated VM has discard-only networking (no NAT), and that rule is out of scope to change. agy
is a cloud CLI, so a real agy turn in the guest cannot authenticate or reach its model. A live trial
will therefore end `TRIAL failed` and roll back by design. A working skip-permissions agy run needs
a decision from the maintainer: a VM network profile allowing only agy's API endpoint, or keep agy on the
safe host path.
