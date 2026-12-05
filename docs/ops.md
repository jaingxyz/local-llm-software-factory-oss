# Factory Operations & Runtime Scripts

Every factory script, wrapper, and environment setup lives in the repository under `ops/`, installed by a single command.

---

## 1. Scripts Inventory

### Runtime Scripts (`ops/hermes/`)

- **`ops/hermes/factory-job.sh`**
  - **Purpose:** Executes a single card round as a Hermes cron one-shot (`--no-agent --script`), providing keyring access to `agy` and `claude`.
  - **Phases:**
    1. Sets watchdog timeout and abnormal-exit traps.
    2. Initializes/switches to worktree `~/code/factory-wt/<card>` on branch `card/<card>`.
    3. Runs S0 preflight (class-P guard, kill switch, card size estimation).
    4. Evaluates empty-round guard (detects if the engine exited without commits or worktree modifications).
    5. Executes the coder engine (`agy`, `claude`, `strands`, or `hermes`).
    6. Runs the tests the branch diff affects, or the full suite on any fallback trigger (factory-81, see [batched-testing.md](batched-testing.md)); the merge gate still runs the full suite.
    7. Creates or updates GitHub Pull Request vs `$FACTORY_BASE` (default: `main`).
    8. Performs code review with automated fallback:
       - Default reviewer: `claude` (or `$FACTORY_REVIEWER`).
       - If review produces no verdict (empty output, permission denied, quota out, or auth failure):
         - `agy` -> falls back to `claude`.
         - `claude` (quota/auth error on class O card) -> falls back to `agy`.
         - Every fallback is recorded in the L0 decision log (`state/learn/decisions.jsonl`).
       - Each reviewer writes to `<review>.md.<reviewer>` so error output (e.g. quota or permissions) is preserved on disk.
       - Runs `agy` headless review with pre-approved read-only allow rules (`ops/setup/agy-review.sh`) rather than unrestricted permission skips.
    9. S0 postflight hook: emits scores to Langfuse and records circuit breaker outcomes.
    10. If approved: reports done for orchestrator merge. If changes requested and round < 4: queues next fix round.
    - **Coder fallback (factory-39):** a failed/stalled/timed-out/EMPTY `claude` build round queues the next round on `agy` (Claude stays reviewer), gated by the class-P guard, de-dupe, one-agent check and the `agy` headless probe. See `docs/engine-fallback.md`.

- **`ops/hermes/factory-merge-pr.sh`**
  - **Purpose:** Safely merges approved PRs via GitHub API.
  - **Flow:** Creates git bundle backup (`~/.hermes/backups/lsf-premerge-<card>-<ts>.bundle`), performs `--merge` (no squash, no force, no branch deletion), fast-forwards local base, validates via detached pytest worktree, and notifies webhook.

- **`ops/hermes/install-factory-metrics-plugin.sh`** (factory-58)
  - **Purpose:** Installs/enables/removes the **Factory metrics** Hermes dashboard tab (`/factory-metrics`, after Kanban) from `ops/hermes/plugins/factory-metrics/` into `~/.hermes/plugins/factory-metrics`. The tab serves the snapshot from `python -m factory.metrics.collector refresh` (local records only; gaps labelled). See [`docs/factory-metrics-dashboard.md`](factory-metrics-dashboard.md).

- **Memory dashboard plugin installer** (factory-93; Hermes/personal-agent-owned, not a factory-job dependency)
  - **Purpose:** Installs/enables/removes the read-only memory dashboard tab (after Factory metrics). Shows provider status, KB counts, recent writes/recalls/refusals from the provider activity journal, and KB search. Install only when idle; reload only `com.example.hermes-dashboard`. Paths are listed in [`ops/hermes/HERMES-OWNED.md`](../ops/hermes/HERMES-OWNED.md). See [`docs/memory-dashboard.md`](memory-dashboard.md).

- **`ops/hermes/factory-report.sh`**
  - **Purpose:** Emits JSON progress events (`started`, `committed`, `tests`, `review`, `queued`, `done`, `failed`, `needs-action`) to the Grok Bot webhook. Never logs secrets. While `kanban_claim_lane` is off it installs (copy-if-different) and launches the maintained kanban sync mirror `ops/hermes/factory-kanban-sync.sh` in the background; while the flag is on it never launches it (factory-61, see `docs/kanban-control-plane.md`).

- **`ops/hermes/factory-kanban-sync.sh`** — **maintained copy (factory-75)**. This is the source of truth. It is installed to `~/.hermes/bin/factory-kanban-sync.sh` by `factory-report.sh` when `kanban_claim_lane` is off. The retired copy at `ops/hermes/retired/factory-kanban-sync.sh` is the factory-61 variant — not installed, not called by `factory-report.sh`. Hermes Kanban is now the control plane: see `docs/kanban-control-plane.md`. Historical behaviour:
  - **Purpose:** Idempotent read-only synchronization of factory card states onto the Hermes kanban board `software-factory`.
  - **Behavior:** Assigns tasks to inert assignee `factory-mirror` (never spawned/dispatched by Hermes). Maps statuses: held -> scheduled, queued/building -> ready, in-review/approved/changes-requested -> review, blocked/stuck -> blocked, merged/superseded -> done.
  - **Merged detection:** a `~/.hermes/handoffs/tasks/<card>.done` marker counts as merged (desc `merged (<first line>)`), so cards merged under another branch name still land in done; a `Merge pull request #N ... /card/<card>` commit wins when both exist (keeps the PR URL). Tasks already in done are never reopened and are skipped silently.
  - **Triage:** the Hermes CLI only leaves `triage` via `specify`/`decompose`, which run an LLM, so the sync never calls them; it prints `cannot leave triage: <card>` once (remembered in `kanban-sync-state.json`). Move the task out of triage by hand in the dashboard; the next sync then routes it as usual.
  - **backup() (factory-75):** retries `sqlite3.OperationalError` up to 5 times with exponential backoff (0.5s start), each attempt opens the source with `mode=ro` and on `OperationalError` falls back (same attempt) to a normal `sqlite3.connect(DB, timeout=30)`; up to 5 attempts with 0.5s/1s/2s/4s backoff. Every failure logs type + `str(e)` + a short traceback to `kanban-sync.log` and unlinks the 0-byte/partial dest. A copy with no `tasks` table is a schema problem and is not retried. No backup -> no writes. **Install:** `factory-report.sh` is the only install path (copy-if-different from the factory checkout into `~/.hermes/bin/`); `ops/install.sh`/Ansible do not install it. After merge the next report replaces the host emergency patch — check with `cmp ops/hermes/factory-kanban-sync.sh ~/.hermes/bin/factory-kanban-sync.sh`.

- **`ops/hermes/new-round.sh`**
  - **Purpose:** Starts a new card round cleanly.
  - **Usage:**
    ```bash
    ops/hermes/new-round.sh <card> <engine> <round> [--reviewer agy|claude] [--review-only]
    ```
  - **Guards:** Refuses execution if the card already has a running job in `~/.hermes/handoffs/jobs/<card>.r*.status` or an active Hermes cron job.
  - **Actions:** Writes wrapper script `~/.hermes/scripts/fj-<card>-<engine>-r<round>.sh` and creates the Hermes cron one-shot (`hermes cron create 1m --name fj-<card>-r<round> ...`).

---

## 2. Installation & Dependencies

### Package Manifest (`ops/Brewfile`)

Factory Homebrew dependencies:
- `colima`: Headless container runtime for local Langfuse.
- `docker`, `docker-compose`: Container engine and compose orchestrator.
- `gh`: GitHub CLI for PR flows and private repository access.
- `git`: Version control and worktree isolation.
- `python@3.14`: Python interpreter powering the factory virtualenv.

### Installer (`ops/install.sh`)

Installs runtime scripts into `~/.hermes/scripts` and `~/.hermes/bin`.

- **Dry-run check (diff only, no file mutations):**
  ```bash
  ops/install.sh --dry-run
  ```
- **Live installation:**
  ```bash
  ops/install.sh
  ```
- **Options (factory-63, all default off):** `--force-host-overwrite` (replace host files that are newer than the
  repo copy), `--with-chotu-launchagent` (rapidmlx-chotu :8001 LaunchAgent), `--with-hermes-context-cap`
  (factory-43d step that edits `~/.hermes/config.yaml` after a backup), `--with-git-hooks` (factory-78 backup-file
  pre-commit hook into the repo's shared `.git/hooks`; affects every worktree, so only once `main` tracks no
  `*.bak*`/`*.orig`/`*.moved-*` files). See `docs/runner-wrappers.md`.
- **Safety guarantees:**
  - Backs up existing scripts to `~/factory-backups/<timestamp>-install/`.
  - Never overwrites a host file that is newer than the repo copy without `--force-host-overwrite`; it prints the
    diff (host -> repo) and a `HELD:` line instead.
  - Copies scripts with `chmod +x`.
  - Configures headless `agy` review permissions via `ops/setup/agy-review.sh` (or runs dry-run check in `--dry-run`).
  - Never deletes any file.
  - Never touches `~/.hermes/config*` (except the opt-in context-cap step), secrets (`~/.hermes/secrets/`), or Hermes runtime configurations.

---

## 3. Starting a Round

To start or retry a card round:

```bash
# Start card round 1 with claude coder and agy reviewer
~/.hermes/bin/new-round.sh factory-19-kanban-board claude 1 --reviewer agy

# Run review-only pass on round 2
~/.hermes/bin/new-round.sh factory-19-kanban-board claude 2 --review-only
```

`new-round.sh` validates card identifiers (`^[a-zA-Z0-9_.-]+$`), checks for duplicate running jobs or crons, creates the executable wrapper, and registers the one-shot with Hermes. If Hermes queries fail, it exits immediately without scheduling.

### Docs↔code drift gate (factory-55b)

Every card round, `factory-job.sh` runs `python -m factory.docs.cli check` right after pytest (log: `<card>.r<N>.docs-drift.log`). Exit `0` = OK; exit `2` = material drift, which is folded into the round's tests rc (`trc`), so the round goes down the same path as a red pytest run: no push or merge, and a fix round is queued. `tests/test_docs_drift.py` runs the same checks under `pytest -q`. To run it by hand, use `ops/hermes/docs-drift-check.sh` (same exit codes; `1` = usage error). For what it checks and how to update its pins and allowlists after an intentional doc or code change, see [docs-code-drift.md](docs-code-drift.md).

---

## 4. Self-Hosted Langfuse Setup

### Setup Script (`ops/setup/langfuse.sh`)

Idempotent setup for self-hosted Langfuse:
```bash
ops/setup/langfuse.sh
```

- **Runtime:** Colima VM configured via LaunchAgent (`brew services start colima`) for persistence across reboots.
- **Port Isolation:** Uses `docker-compose.override.yml` to bind all exposed ports to `127.0.0.1` (`3000` web, `9090`/`9091` MinIO). No LAN or public network exposure.
- **Secrets Management:** Automatically generates cryptographically strong random secrets (`openssl rand -hex`) stored with `chmod 600` in `~/langfuse/.env` and `~/.hermes/secrets/langfuse.env`. Secrets are never echoed to logs or stdout.
- **Engine Support:** `factory/s0/langfuse_scores.py` accepts `hermes`, `strands`, `grok`, `claude`, and `agy` (aliased to `antigravity`). Traces are explicitly created per card (`card-<card_id>`) for UI grouping, and score IDs are formatted as `<trace_id>:r<round>:<metric>` to retain round history across rounds.

---

## 5. Reviewer Resilience & Headless AgY

### Reviewer Fallback Chain
Operational failures during review should never cause the factory to stall or require manual intervention:
1. Primary reviewer runs (defaults to `claude` or `$FACTORY_REVIEWER`).
2. If the review output lacks a valid `VERDICT: APPROVE` or `VERDICT: CHANGES REQUESTED`:
   - If initial reviewer was `agy`: automatically falls back to `claude`.
   - If initial reviewer was `claude` (and fails or quotas out): only when `escalation_engine` is `agy` and the card is class O, fall back to `agy`; otherwise hold for a Claude retry (no agy).
3. The fallback event is recorded in the L0 decision log (`state/learn/decisions.jsonl`) with `row_type: "reviewer_fallback"`.
4. Reviewer output files are preserved as `<review>.md.<reviewer>` so failure messages are never lost.
5. The fallback applies only to the current round. Next-round wrappers export `${FACTORY_REVIEWER:-$ORIG_REVIEWER}` to restore the primary configured reviewer.

### AgY Headless Review & Setup Script (`ops/setup/agy-review.sh`)
To ensure `agy` functions non-interactively without granting dangerous unrestricted execution:
- In `factory-job.sh`, `agy` runs with `agy -p "$PROMPT" --print-timeout 30m` and an explicit read-only prompt.
- Allowed tools and commands (`git status`, `git log`, `git diff`, `git show`, `pytest`, `cat`, `ls`) are pre-approved in `~/.gemini/antigravity-cli/settings.json` using both exact command rules (`command(cmd)`) and wildcard prefix rules (`command(cmd:*)`) to match invocations with flags or arguments.
- **When to run:** Invoked automatically by `ops/install.sh`, or manually when setting up a new host:
  ```bash
  ops/setup/agy-review.sh [--dry-run] [settings_file]
  ```
- **Safety guarantees:**
  - Backs up existing settings to `~/factory-backups/<timestamp>-agy-settings/settings.json` before writing changes.
  - If the existing file has invalid JSON (syntax error, trailing comma), it logs an error and exits non-zero without modifying or resetting settings.
  - Passes all arguments safely without shell string interpolation.

---

## 6. Operational Governance Rule

> [!IMPORTANT]
> **No Hand-Edits in Runtime Directories**
> All changes to factory runtime scripts (`factory-job.sh`, `factory-merge-pr.sh`, `factory-report.sh`, `factory-kanban-sync.sh`, `new-round.sh`) and setup scripts MUST be committed to this repository under `ops/` and merged via a Pull Request.
> Neither Grok Bot nor human operators may directly edit files in `~/.hermes/` on the Mac.
> Deployment must always run through `ops/install.sh`.

---

## 7. Future: Ansible

For complete infrastructure-as-code and idempotent host configuration across machines, see exploration card **`factory-25-ansible-explore`**.
