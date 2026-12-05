# Autonomy policy (factory-57)

This is the standing autonomy policy, now kept in the repo. It used to live only on the host, in `~/.hermes/config/factory-autonomy-policy.yaml` and `~/.hermes/bin/factory-autonomy-notify.py`, which a later `ops/hermes` install could overwrite. The policy yaml in this repo documents the rules; the code below enforces them.

| File | Role |
|------|------|
| `factory/autonomy_policy.py` | Notify classifier. This is the only copy of the regexes. |
| `ops/hermes/factory-autonomy-notify.py` | CLI wrapper around the classifier. It imports `factory.autonomy_policy` and exits 3 if it can't. |
| `ops/hermes/factory-report.sh` | Pings only for policy events and logs everything else as `http=suppressed`. It uses the repo copy of the helper first and `~/.hermes/bin` as a fallback. If the helper is missing, fails, or prints bad JSON, the event is pinged (fails open). |
| `ops/hermes/factory-autonomy-policy.yaml` | Repo copy of the policy section of the host yaml. A test keeps its `notify_gaurav_only_for` list equal to `REASONS`. |
| `factory/autonomy_guest.py` | Guest-suite gate. |

## Pings

the maintainer is pinged only for these six reasons:

- `new_spend`
- `security_or_isolation_changes`
- `round_cap_reached`
- `test_regressions` (host or guest suite red)
- `queue_stalled` (factory-74 idle-queue watchdog: a `needs-action` summary starting `factory queue idle`; see `docs/hermes-inbox.md`)
- `factory_stalled` (factory-86 stall escalation: the events `escalation` and `escalation-resolved`, already deduped by `factory/runner/stall_escalate.py`; see `docs/stall-escalation.md`)

Other events are written to `~/.hermes/handoffs/jobs/report-sent.log` and not sent. That covers started, committed, review, queued and done, as well as anything else that doesn't match a reason. The card id is removed from the summary before matching, so an id like `factory-45b-s7-rust-budget-gate` doesn't count as spend on its own.

## Guest-suite gate

A card or PR is guest-relevant if either of these is true:

- It has a directive line `Guest suite: required` (or `must pass`).
- Its diff touches a path with a `toolchain`, `tart`, `guest` or `vm` token, such as `guest-agent/` or `factory-vm-headless.sh`.

For guest-relevant work, `factory-job.sh` does the following after the host suite and before review:

1. It runs `python -m factory.autonomy_guest gate` from the main checkout.
2. The gate checks that the running `factory-isolated-macos` `tart run` process uses exactly the discard-only supervisor flags: `--net-fd=N --no-clipboard --no-audio --no-usb-accessories --no-graphics`. Any other argument blocks the gate, including NAT or softnet networking, `--dir` shares and VNC.
3. It pings the guest agent, then sends a `git bundle` of HEAD over `tart exec -i` stdin.
4. In the guest, it clones the bundle into a fresh `/Users/factory/code/factory-guest-suite/<card>` and runs pytest there.

The gate talks to the guest only through `tart exec`. It never stops or reconfigures the VM. If the VM is down, the gate starts it through the existing headless launcher (see below).

### On-demand VM (factory-127)

The headless VM no longer runs all the time. The KeepAlive LaunchAgent `com.example.factory-isolated-macos-headless` stays disabled, and nothing in the factory re-enables it. To start the VM by hand:

```bash
/bin/bash ~/.hermes/bin/factory-vm-headless.sh   # idempotent; refuses a second copy
python -m factory.vm_ondemand status             # up/down, isolation, leases, last use
```

**Start (`ensure-up`).** When a card is guest-relevant and its host suite is green, `gate()` calls `factory.vm_ondemand.ensure_up(card)` before the guest suite. Guest-irrelevant cards and red host suites return before this step, so they never start the VM. `ensure_up` does the following:

1. It takes the card's lease in `jobs/vm-ondemand.lease` first. The lease is JSON, `{"holders": {card: {ts, pid}}, "last_used": ts}`, and is updated under a file lock. Each card has its own holder, so concurrent cards don't release each other's lease.
2. If a `tart run` for the VM passes `isolation_problem()`, it returns at once. If a `tart run` exists but fails the isolation check, the gate is blocked. A non-isolated VM is never "fixed" or restarted.
3. If the VM is down and the launcher (`factory-vm-headless.sh` / `offline_vm_headless.py`) isn't already running, it checks `tart get factory-isolated-macos --format json`. If tart reports the VM running with no visible `tart run` process, the gate is blocked. Otherwise it runs `/bin/bash ~/.hermes/bin/factory-vm-headless.sh` detached (new session, stdin `/dev/null`, output appended to `~/Library/Logs/factory-isolated-macos-headless.log`). No tart flags are passed from Python. The launcher's own `tart run --net-fd=<discard-only> --no-clipboard --no-audio --no-usb-accessories --no-graphics` is the only start path. Override paths for tests with `FACTORY_VM_HEADLESS` and `FACTORY_VM_LOG`.
4. It waits up to 8 minutes for the isolation check to pass and `tart exec … /bin/echo PING` to answer. It stops waiting early if the launcher exits before the VM comes up. It also stops if the started VM fails the isolation check.

On any failure the lease is released and the gate returns `blocked`, with a reason that starts `on-demand VM not ready: …`. This keeps the existing fail-closed behaviour. After the suite, the gate releases the card's lease, whatever the outcome, and records `last_used`. The VM is left running for idle stop.

**Idle stop (`idle-stop`).** This is a cron/tick hook: `python -m factory.vm_ondemand idle-stop [--idle-minutes 20] [--mechanism report-only|guest-sudo-shutdown]`. It is gated by the flag `vm_idle_stop`, which defaults to `off`. With the flag off, it does nothing. With the flag on, it asks for a clean stop only when all of these hold:

- The VM is up.
- No live lease is held. A lease counts as stale, and is reported, once its process is gone or it is older than the boot wait plus the suite timeout plus 1 hour.
- No `tart exec` is running against the VM.
- The VM hasn't been used for N minutes (default 20).

Findings from 30 Nov 2026:

- `kill -USR2 <tart run pid>` (`VZVirtualMachine.requestStop`) did not shut the guest down within 3 minutes. The guest sits at loginwindow with no user session.
- `tart stop` sends SIGINT and then SIGKILL after its timeout, so it is a forced stop.
- The guest `factory` user has no passwordless sudo.

So the default mechanism is **report-only**. It logs `idle; clean stop unavailable: <reason>` and touches nothing. `vm_ondemand` never sends SIGKILL, SIGINT or USR2 to tart, never runs `tart stop` or `tart delete`, and never falls back to a forced stop.

One-time admin setup to enable a clean stop (the maintainer, inside the guest, as an admin):

```bash
# inside factory-isolated-macos, as an admin user
echo 'factory ALL=(root) NOPASSWD: /sbin/shutdown -h now' | sudo tee /etc/sudoers.d/factory-shutdown
sudo chmod 0440 /etc/sudoers.d/factory-shutdown && sudo visudo -c
```

This grants only `shutdown -h now`. After that, `--mechanism guest-sudo-shutdown` runs `tart exec factory-isolated-macos /usr/bin/sudo -n /sbin/shutdown -h now`. The guest powers off cleanly, and the launcher's `tart run` exits by itself. `-n` means there is never a password prompt: without the rule, the call fails and is reported as `clean stop unavailable`. To turn idle stop on, add the sudoers rule, set `vm_idle_stop: on`, and add the cron with that mechanism. Both the flag flip and the cron need the maintainer's approval. Neither is done by factory-127.

The result is written to the round status as `guest=skip|pass|fail|blocked`. A round is approved, and the kanban orchestrator auto-merges it, only when all three hold:

- Claude says `APPROVE`.
- The host suite passed.
- The guest result is `skip` or `pass`.

`blocked` means the suite didn't run cleanly: tart missing, the guest agent down, an isolation mismatch, a timeout, garbled output, or a gate crash. It blocks merge just like `fail`. Unlike `fail`, an approved round that is only `blocked` does not queue a code fix round (the engine can't fix the VM): `factory-job.sh` reports `needs-action` and the kanban state is `blocked` until someone fixes the infrastructure and re-runs the round. A blocked or failed guest result always pings as `test_regressions`, even when its reason quotes exit 0. `factory-merge-pr.sh` also refuses to merge if the latest round's status has `guest=fail|blocked`.

## Install order

Install `ops/hermes/factory-job.sh` on the host (`~/.hermes/scripts/`) only after this card's merge has reached the main checkout `$R`. The job runs the gate from `$R`; if `factory.autonomy_guest` isn't there yet, the gate crashes, every card (relevant or not) gets `guest=blocked`, and nothing merges.

After the first install, run the gate once by hand against this card to check the guest venv, git and the bundle path end to end (this card's own rounds were reviewed by the pre-57 job, so its guest suite never ran):

```
cd "$R" && python -m factory.autonomy_guest gate --card factory-57-orchestrator-autonomy-policy \
  --worktree "$R" --base main --card-file ~/.hermes/handoffs/tasks/factory-57-orchestrator-autonomy-policy.md \
  --host-rc 0 --log /tmp/factory-57-guest.log
```

Note: the automatic round limit in `factory-job.sh` and `factory/kanban/cards.py` is still 4, independent of a card's stated round cap; that predates this card.

## Rollback

- Restore the previous reporter:
  - `git show 6d722b2:ops/hermes/factory-report.sh > ~/.hermes/bin/factory-report.sh`
  - Alternatively, use the host backup `~/.hermes/bin/factory-report.sh.bak-before-autonomy-*`.
- To remove the guest gate, revert this card's merge commit. Its edits are in `factory-job.sh`, `factory/kanban/cards.py` and `factory-merge-pr.sh`. Round statuses without `guest=` are treated as `skip`.
