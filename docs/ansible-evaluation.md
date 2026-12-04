# Ansible Evaluation: Converting Factory Ops to Ansible Playbook

## 1. What Maps Cleanly

### Homebrew (Brewfile)
- **Mapping:** `ops/Brewfile` → `homebrew` module (idempotent, `state: present`).
- **Packages:** colima, docker, docker-compose, gh, git, python@3.14.
- **Idempotency:** `homebrew` module checks installed packages; no-op if already present.
- **`--check` support:** Reports what would be installed without installing.
- **Note:** Requires `community.general` collection (`ansible-galaxy collection install community.general`) on top of `ansible-core`.

### File/Template Deployment
- **Mapping:** `ops/hermes/*.sh` → `copy` module (src → `~/.hermes/scripts/`, `~/.hermes/bin/`).
- **Idempotency:** `copy` compares checksums; no-op if identical.
- **`--check` support:** Shows diffs without writing.

### Permissions (chmod)
- **Mapping:** `chmod +x` on installed scripts → `file` module (`mode: '0755'`).
- **Mapping:** `chmod 600` on secrets files → `file` module (`mode: '0600'`).
- **Idempotency:** `file` module checks current mode.

### Directory Creation
- **Mapping:** `mkdir -p` calls → `file` module (`state: directory`).
- **Idempotency:** No-op if directory exists.

## 2. What Does Not Map Cleanly (or Requires Significant Effort)

### Langfuse Setup (`ops/setup/langfuse.sh`)
- **Cloning git repo:** `git` module works, but the script also:
  - Creates a Colima VM (`colima start`) — no Ansible module.
  - Runs `docker compose up -d` — no built-in module (community collection `community.docker` exists but is heavy).
  - Waits for HTTP health check (`curl` loop) — no built-in module.
  - Generates random secrets (`openssl rand`) — must use `community.general.random_password` or similar.
- **Effort:** High. Would need custom tasks or a shell script wrapper.

### Orchestrator Cron (Hermes CLI)
- **Mapping:** `hermes cron create` — no Ansible module for the Hermes CLI.
- **Effort:** High. Would need a custom module or shell wrapper.

### LaunchAgent Bootstrap (`launchctl bootstrap/bootout`)
- **Mapping:** Writing plists is fine, but `launchctl bootstrap`/`bootout` is macOS-specific.
- **Idempotency:** Would need a shell task to check if the agent is loaded (`launchctl print`) and conditionally bootout/bootstrap.
- **`--check` support:** Partial — can show what would be loaded but cannot verify live state without running on the target.

### agy-review.sh (JSON manipulation)
- **Mapping:** Reading/writing JSON with permission merging → `community.general.json` module or `template`.
- **Effort:** Medium. The idempotent merge logic (add missing rules, preserve existing) can be replicated with `json` module + `set_fact`.

### kb-init.sh (Knowledge Base)
- **Mapping:** `git init`, directory creation, README — all map to `git` and `file` modules.
- **Effort:** Low. Straightforward.

### Backup Logic
- **Current:** Shell scripts create timestamped backups before overwriting.
- **Ansible:** `copy` module's `backup: true` creates `<file>.<pid>.<timestamp>~` (not `.bak-<timestamp>` as the shell scripts do). This is a behavioral difference — the shell scripts create `~/factory-backups/<ts>-install/` with subdirectories mirroring the destination structure.
- **Effort:** Low — `copy` module's `backup: true` handles basic backup, but not the structured backup that `install.sh` creates.

## 3. Idempotency and --check/--diff Behavior

| Feature | Idempotent? | --check works? | --diff works? |
|---------|-------------|----------------|---------------|
| `homebrew` | Yes | Yes | No (does not produce a meaningful diff) |
| `copy` (scripts) | Yes | Yes | Yes (shows diff) |
| `copy` (content from lookup+replace) | Yes | Yes | Yes (shows diff) |
| `file` (permissions) | Yes | Yes | Yes |
| `git` (clone) | Yes | Yes | Yes |
| `community.docker` (compose) | Partial | Partial | Partial |
| Shell tasks (hermes, launchctl) | Varies | Partial | No (shell output) |

**Key insight:** The existing shell scripts are already idempotent (they check before writing). An Ansible playbook would wrap them in `shell`/`command` tasks with `check_mode` support, but the scripts themselves handle idempotency. The value of Ansible is in declarative state management, not in replacing idempotent scripts.

## 4. Secrets Handling

- **Rule:** Never commit secrets. Reference `~/.hermes/secrets/` paths.
- **Ansible approach:** Use `ansible-vault` for any secrets in the playbook, or reference existing files on the target (e.g., `src: "{{ ansible_env.HOME }}/.hermes/secrets/langfuse.env"`).
- **Current state:** The existing scripts generate secrets at install time (`openssl rand -hex`) and store them with `chmod 600`. Ansible can replicate this with `community.general.random_password` and `copy` with `mode: '0600'`.
- **Recommendation:** Keep secrets on the target machine; do not version-control them. Use `ansible-vault` for any playbook-level secrets.

## 5. Effort Estimate

| Component | Effort | Notes |
|-----------|--------|-------|
| Brewfile → `homebrew` module | Low | 5-10 lines |
| Scripts → `copy` module | Low | 10-15 lines |
| Templates → `copy` + `lookup('file')` + `replace()` | Low | 15-20 lines (3 templates) |
| Permissions → `file` module | Low | 5 lines |
| Langfuse setup | High | Custom shell tasks, docker compose, health wait |
| Orchestrator cron | High | Custom shell task for Hermes CLI |
| LaunchAgent bootstrap | Medium | Shell task for `launchctl` |
| agy-review.sh | Medium | JSON merge logic |
| kb-init.sh | Low | `git` + `file` modules |
| **Total** | **Medium-High** | **~2-3 days for full playbook** |

## 6. Recommendation: **Defer** (not reject)

### Rationale

**Arguments for adopting Ansible:**
- Declarative, version-controlled infrastructure state.
- `--check`/`--diff` provides pre-flight validation.
- Reusable across machines (if needed in the future).
- Standard tooling (widely known, good documentation).

**Arguments for deferring:**
- The existing shell scripts are **already idempotent** with `--dry-run` support.
- The scripts handle edge cases (missing dependencies, conditional logic) that Ansible modules don't cover (Hermes CLI, Colima, `launchctl`).
- The playbook would be a thin wrapper around shell scripts, adding complexity without significant benefit.
- Ansible is **not installed** on this machine (no `ansible-playbook`), adding a dependency.
- The existing test suite (1830 tests) validates the scripts thoroughly; adding Ansible tests would duplicate effort.
- The Langfuse setup (the most complex component) would still require shell tasks.
- The launchagent templates use `@PLACEHOLDER@` substitution (not Jinja), requiring a workaround (`lookup('file')` + `replace()`) instead of the natural `template` module.

**When to reconsider:**
- If the factory needs to deploy to multiple machines consistently.
- If a team member prefers Ansible over shell scripts.
- If the existing scripts grow beyond the current ~15 scripts.

**Verdict:** Defer. The existing idempotent scripts with `--dry-run` are sufficient for a single-machine, macOS-only setup. Revisit if multi-machine deployment becomes a requirement.

## 7. Prototype Playbook

A minimal prototype (`ops/ansible/`) is included that covers:
- Brewfile package installation.
- Hermes script deployment (matching `ops/install.sh` layout: scripts in `~/.hermes/scripts/`, most scripts in `~/.hermes/bin/`).
- LaunchAgent plist generation for `com.example.factory-boot-recover` (using `lookup('file')` + `replace()` to handle `@PLACEHOLDER@` substitution).
- Rapid-MLX and the chosen model's `:8000` service (factory-132), the same way `ops/setup/launchagents.sh --with-rapidmlx` and `docs/SETUP.md` sections 3 and 3.2 do it. The chosen model comes from `FACTORY_MODEL_ID` / `FACTORY_MODEL_CONTEXT` (env, then `~/.hermes/factory-model.env`), else from the single `:8000` endpoint in `config/model-endpoints.yaml`. An id containing `inkling` selects Rapid-MLX 1.1.3 in `~/.rapid-mlx-1.1.3`, the `~/.local/bin/rapid-mlx-inkling` launcher and `com.example.rapidmlx-inkling`. Any other id selects Rapid-MLX 0.15.7 in `~/.rapid-mlx`, `~/.local/bin/rapid-mlx` and `com.example.rapidmlx`. A missing or unsafe model id or context stops the play. The plist is written only when it is missing (`copy force: false`), only at the chosen label's path, and is never loaded with `launchctl`. The other model's plist is never touched. `tests/test_ansible_prototype.py` runs this play offline and checks that its plist is byte-identical to the helper's for the Qwen, Inkling-env and `factory-model.env` choices.

The prototype is **runnable only with `--check`** (enforced by a `pre_tasks` guard in the playbook itself). It demonstrates the mapping but does not attempt to replicate the full Langfuse or orchestrator cron logic (those would require shell tasks).

### LaunchAgents not covered by the prototype

`ops/setup/launchagents.sh` renders two more agents beyond boot-recover and the chosen `:8000` model service. The prototype leaves both out on purpose, because a faithful Jinja port would cost more than the whole prototype:

- **`com.example.rapidmlx-chotu`**: the script picks the *single* endpoint in `config/model-endpoints.yaml` (falling back to the repo copy when `MODEL_ENDPOINTS` is unset) whose `base_url` port is 8001. It skips the agent when there are zero or several such endpoints. It builds `<model> --port 8001 <serve_args>`, rejects unsafe characters, XML-escapes every value, and validates the result with `plistlib`. In Ansible this needs `urlsplit` parsing of `base_url`, count checks and per-argument validation. That fits a custom filter plugin or a Python helper better than a Jinja chain, and Jinja chains tend to break quietly (an earlier round of this prototype rendered `None`).
- **`com.example.factory-page`**: the script finds exactly one `serve.py` under `~/.hermes` or the repo (`SERVE_PY` pins it), quotes the command, escapes it, and checks for leftover `@X@` placeholders and plist validity. Porting this needs a `find` task, an ambiguity check and the same validation.

If the factory adopts Ansible later, the cheapest path is to keep `launchagents.sh` and call it from a `command` task with `--dry-run` under `ansible_check_mode`, instead of re-implementing its logic.

