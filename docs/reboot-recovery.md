# Reboot recovery (Card 28)

After the 2026-10-29 reboot, Tailscale was stopped, chotu (:8001) and the :8090 page did not come back,
and the kanban orchestrator had never been scheduled. This card makes the factory recover on its own
wherever it can, and lists what still needs a human.

Install / refresh everything with `ops/install.sh` (`--dry-run` first to see the plan). The LaunchAgents
can also be set up on their own with `ops/setup/launchagents.sh [--dry-run]`.

## What starts automatically

| What | How | Notes |
| :--- | :--- | :--- |
| Rapid-MLX main model (:8000) | existing `com.example.rapidmlx` LaunchAgent | already RunAtLoad + KeepAlive. On a fresh install, `launchagents.sh --with-rapidmlx` (opt-in, factory-103) creates it from `ops/setup/launchagents/rapidmlx.plist.template`; an existing plist is never rewritten |
| Hermes dashboard | existing `com.example.hermes-dashboard` | already KeepAlive |
| WhatsApp MCP daemon | existing `com.example-messages-mcp.daemon` | already KeepAlive |
| Hermes gateway (cron runner, kanban dispatcher) | existing `ai.hermes.gateway` | not changed by this card |
| Interrupted round recovery | new `com.example.factory-boot-recover` (RunAtLoad) | runs `~/.hermes/bin/factory-boot-recover.sh` once per login |
| Kanban orchestrator tick + stall recovery | Hermes cron `factory-kanban-orchestrator`, every 5 min, `--no-agent` | created by `ops/install.sh` if absent and `kanban_orchestrator: on`; stall recovery runs inside the tick when `auto_stall_recovery: on` |
| Idle-queue watchdog (factory-74) | Hermes cron `factory-idle-watchdog`, every 5 min, `--no-agent` | created by `ops/install.sh` if absent; read-only, no flag (see `docs/hermes-inbox.md`) |
| chotu Rapid-MLX (:8001) | new `com.example.rapidmlx-chotu` (RunAtLoad + KeepAlive) | **opt-in** (factory-63): only with `launchagents.sh --with-chotu` / `ops/install.sh --with-chotu-launchagent`, and only if `config/model-endpoints.yaml` has an endpoint on port 8001 (see below) |
| :8090 page server | new `com.example.factory-page` (RunAtLoad + KeepAlive) | **only if** exactly one `serve.py` is found (see below) |

`launchagents.sh` adds `KeepAlive` to the rapidmlx / dashboard / example-messages-mcp agents only if it is missing.
Before changing any plist it copies it to `<plist>.bak-<timestamp>`; it never deletes a plist. Unchanged plists
are left alone, so re-running is safe. Changed agents are reloaded with `launchctl bootout` + `bootstrap gui/$UID`
(this restarts that service).

### chotu (:8001) — model id not known yet

`config/model-endpoints.yaml` currently has only the :8000 endpoint, so the chotu agent is **skipped**.
The script does not guess the model. To enable it, add an endpoint, for example:

```yaml
  chotu-local:
    base_url: http://127.0.0.1:8001/v1
    model: <the rapid-mlx model id chotu uses>
    serve_args: ["--context-length", "32768"]   # optional extra `rapid-mlx serve` flags
```

then re-run `ops/setup/launchagents.sh --with-chotu` (or `ops/install.sh --with-chotu-launchagent`); without the
flag the agent is skipped and an existing chotu plist is left alone. It runs `~/.local/bin/rapid-mlx serve <model> --port 8001 <serve_args>`
and logs to `/tmp/rapidmlx-chotu/serve.log`. Running two models at once needs the RAM for both.

### :8090 page server — serve.py not found

The script searches `~/.hermes` (skipping `hermes-agent`, venvs, caches, sessions, secrets, memories) and this
repo for `serve.py`. On 2026-10-29 none was found, so the agent is **skipped**. When you know where it is, run
`SERVE_PY=/path/to/serve.py ops/setup/launchagents.sh`. It runs `/usr/bin/python3 serve.py` in its own
directory with `PORT=8090` set. If that `serve.py` needs a different port flag or interpreter, edit the template
`ops/setup/launchagents/com.example.factory-page.plist.template`.

## Interrupted rounds (`factory-boot-recover.sh`)

At login it looks at the newest `~/.hermes/handoffs/jobs/<card>.rN.status` of each card. A round is stale when
its status still starts with `running`, no `factory-job.sh <card> … N` process exists, no process is running in
`~/code/factory-wt/<card>`, **and** either the status is older than the boot time or the log has been idle for
20 min or more. For a stale round it:

1. rewrites the status to `interrupted boot-recover <time> (<reason>)`, keeping the old content on `was:` lines
   (nothing deleted), and appends a `BOOT-RECOVER:` line to the round log and to `jobs/boot-recover.log`;
2. relaunches **the same round once** with `new-round.sh <card> <engine> <N>` (reviewer and `--review-only`
   taken from the old wrapper / log), writing `jobs/<card>.rN.boot-recovered` so it never relaunches it again.

It never kills a process and never relaunches when: the card is held (`tasks/<card>.hold`, `.done`,
`jobs/<card>.merged`, a `# SUPERSEDED`/`# HOLD` spec header, or mirror state `held`); the round's last activity
is older than 48 h; another local agent is running; another card has an active `fj-` cron; or it cannot read
the process list or `hermes cron list` (fails closed). Only one round is relaunched per run; others are marked
and listed as deferred — run `~/.hermes/bin/factory-boot-recover.sh` again once the first round has finished.
If the relaunch fails, a `needs-action` report is sent. `--dry-run` prints the plan only.

Known gap: if an orchestrator tick lands between "marked interrupted" and the relaunched job writing `running`
(about a minute), the orchestrator may treat the round as stuck once (Blocked + one `needs-action` report).
The relaunched round's newer status clears that `.failed` marker on the next tick.

## Kanban sync fixes

* **No more triage churn.** Hermes sends a task to Triage when it is blocked again for the same reason after an
  unblock (limit 2). A card that goes stuck → retried → stuck did exactly that. Mirror tasks never run workers,
  so `factory-kanban-sync.sh` now resets `block_recurrences` on its own `factory-mirror` tasks just before it
  blocks them. (Cards moved by the orchestrator's own board code are not covered by this change.)
* **Merged cards leave Triage.** A merged card (merge commit or `.done` marker) that sits in Triage is moved to
  Done with a narrow SQL update (only `factory-mirror` tasks in `triage`), plus a `completed` event and a comment.
  Cards in Triage that are not merged are left for a human, as before.
* **Backups.** Before the first write of each run, the board DB
  (`~/.hermes/kanban/boards/software-factory/kanban.db`) is copied with SQLite's backup API to
  `~/factory-backups/kanban-sync/` (the newest 48 copies are kept). If the backup fails, the run writes nothing.

## Needs a human after a reboot

* **FileVault login.** Nothing runs until you log in once: LaunchAgents start at login.
* **Tailscale.** Open the Tailscale app and click **Connect** (it does not reconnect by itself here).
* **Anything listed as SKIPPED** by `ops/setup/launchagents.sh` (chotu, :8090 page) until it is configured.

## Post-reboot checklist

1. Log in (FileVault), open Tailscale, click Connect; check `tailscale status`.
2. `launchctl list | grep -E 'rapidmlx|factory-|hermes'` — rapidmlx, dashboard, gateway (and
   chotu / factory-page if set up) have a PID.
3. `curl -s localhost:8000/v1/models` (and `:8001` for chotu) answers.
4. `tail ~/.hermes/handoffs/jobs/boot-recover.log` and `~/Library/Logs/factory-boot-recover.log` — interrupted
   rounds were marked and relaunched or deferred.
5. `"$HERMES_BIN" cron list` (CLI path: SETUP section 4.1) — `factory-kanban-orchestrator` is active and any
   relaunched `fj-<card>-rN` job is there.
6. Check the `software-factory` board: nothing new in Triage; merged cards are in Done.
