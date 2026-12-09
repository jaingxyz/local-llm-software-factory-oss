# factory-64: per-card engine scope

> **Card**: `factory-64-per-card-engine-scope` · **Engine allowlist**: claude, strands ·
> **Reviewer**: claude · **Base**: `main`
>
> Enforced for the build engines `factory-job.sh` launches: **claude, strands, hermes** (via the
> scope launcher below). **agy** is dispatched before the launcher and keeps its factory-62 safe-mode
> `--sandbox --settings` allowlist, unchanged. This card does not flip antigravity or parallel_slots
> and adds no permission-skip flag (that is factory-67).

## The gate

`ops/hermes/factory-job.sh`, after `cd "$WT"`:

1. **Worktree identity.** The wrapper exports `FACTORY_WORKTREE="$HOME/code/factory-wt/<card>"`
   (`factory/runner/wrappers.py`, `ops/hermes/new-round.sh`). If it is set and differs from `$WT`,
   the round is refused: `SCOPEDENIED: FACTORY_WORKTREE=… does not match worktree …`, status
   `aborted scope-denied`, `rep needs-action`, rc 2.
2. **Launcher.** claude/strands/hermes rounds start only through `scope_launch`, which runs
   `python -m factory.runner.scope run …` from the installed checkout `$R` (an engine cannot edit it),
   falling back to the card branch only if `$R` predates factory-64.

`factory.runner.scope.run_engine` then refuses (rc 2, engine never started) unless:

* the engine is one of claude/strands/hermes;
* the worktree is the canonical `$HOME/code/factory-wt/<card>` and exists;
* the launch cwd (`$PWD` of the job) is inside it;
* `/usr/bin/sandbox-exec` exists.

If all hold, the engine runs with **cwd = the worktree** under a per-round Seatbelt profile
(`$J/<card>.r<N>.scope.sb`). The launcher is `exec`ed by `scope_launch`, so the job watchdog's
`pkill -P` reaches it, and it forwards TERM/INT/HUP to the engine.

## What each engine may touch

**Seatbelt profile (all three engines, OS-enforced, children included).** Rules are applied in
order and later rules win. Reads under `$HOME` are **deny-by-default**: an explicit allowlist is
re-opened, and the secrets list is denied again last so it also wins inside an allowed dir.

| | Allowed | Denied |
|---|---|---|
| Read under `$HOME` | the worktree; `$R/.git`; the card's own `$J/<card>.*` files; toolchains `~/.venvs`, `~/.hermes/tools` (base Python of the factory venv), `~/.local/bin`, `~/.local/share/uv`, `~/.pyenv`, `~/.nvm`, `~/.rustup`, `~/.cargo/bin`; git config `~/.gitconfig*`, `~/.config/git`; the engine's own state dir (claude: `~/.claude` (but in `~/.claude/projects` only this worktree's transcript dir; no `history.jsonl`; in `file-history/`, `todos/`, `session-env/`, `debug/`, `paste-cache/` only this round's own `--session-id` entries), `~/.claude.json*`, `~/.config/claude`, `~/.local/{state,share}/claude`, `~/.cache/claude`, `~/Library/Caches/claude-cli-nodejs`, `~/Library/Keychains` (see residual risk); hermes: `~/.hermes` except `handoffs/` (only its own job files); strands: none; its `XDG_CACHE_HOME` is a temp dir); stat (metadata only) of the allowed paths' parent dirs | **everything else under `$HOME`**: other repos and worktrees, other cards' job files and reports, `~/.hermes` (except for hermes), other sessions' claude transcripts, dotfiles, documents. Always denied (last rule): `~/.hermes/secrets`, `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config/gh`, `~/.config/gcloud`, `~/.netrc`, `~/.git-credentials`, `~/.npmrc`, `~/.pypirc`, `~/.kube`, `~/.docker`, `~/.password-store`, `~/.gemini/oauth_creds.json`, `~/.cache/huggingface/token`, `~/Library/Keychains` (not for claude); `~/.hermes/.env`, `auth.json`, `vault` (except hermes) |
| Read outside `$HOME` | system paths (`/usr`, `/System`, `/opt/homebrew`, `/Library`, temp dirs, …) | — |
| Write | the worktree (not its `.git` pointer file); in `$R/.git` only `objects/`, the card's own `refs/heads/card/<card>` + reflog (the `refs/heads/card/` and `logs/refs/heads/card/` directories are not writable themselves, so a round cannot rmdir, rename or symlink them: the launcher pre-creates them outside the sandbox before every engine/step launch, because git prunes empty ref dirs once branches are packed and a round that cannot create them cannot commit; if an unsandboxed process prunes them mid-round the commit fails closed, as before) and the worktree's admin dir `worktrees/<card>/` (minus `commondir`, `gitdir`, `config.worktree`, `locked`); the card's own `$J/<card>.*` files, temp dirs, `/dev`; claude: `~/.claude/{todos,shell-snapshots,statsig,file-history,session-env,sessions,debug,plans,paste-cache,telemetry,cache,tasks}`, its own `~/.claude/projects/<worktree>`, the top-level `~/.claude/.credentials*`, `.last-*`, `.oauth_refresh*`, `mcp-needs-auth-cache*` files, `~/.claude.json*`, `~/.local/state/claude`, `~/.cache/claude`, `~/Library/Caches/claude-cli-nodejs`; hermes: `~/.hermes` minus `secrets/ scripts/ bin/ lib/ config/ config.yaml handoffs/ tools/ cron/ skills/ memories/ plugins/ plugin-data/ hooks/ profiles/ hermes-agent/ python-overlays/ vm-tools/ sandboxes/ platforms/ pairing/ installs/ gateway* kanban* vault .env auth.json SOUL.md*` and top-level `*.sh|*.py|*.pth|*.command` | everything else, in particular anything a later **unsandboxed** process loads or runs: `$R/.git/{hooks,config,info}`, other refs, `$WT/.git`; `~/.claude/settings*.json`, `CLAUDE.md`, `hooks/`, `commands/`, `agents/`, `skills/`, `plugins/`, `chrome/` (Chrome's native-messaging host), `scheduled-tasks/`, `~/.local/share/claude` (the claude binaries; the auto-updater is disabled for the round), `~/.config/claude`; `~/.hermes/tools` (base Python of the factory venv), cron jobs, skills, memories, plugins, the kanban DB |
| Network | loopback; unix sockets only under `/private/{var/run,tmp,var/folders}` (DNS, syslog, test sockets) and not launchd listeners (ssh-agent); claude also TCP 443 | all other outbound, unix sockets under `$HOME` (e.g. `~/.hermes/gateway.sock`) |
| Exec | — | `/usr/bin/open`, `/usr/bin/osascript`, `/bin/launchctl`, `/usr/bin/shortcuts`, `/usr/bin/automator` (they hand work to processes outside the sandbox); `/usr/bin/security` for strands/hermes |

The launcher also sets `PYTHONNOUSERSITE=1` so Python does not probe `~/.local/lib`, drops
secret-looking environment variables (`LANGFUSE_*`, `*SECRET*`, `*TOKEN`, `*API_KEY*`, `*PASSW*`,
`SSH_AUTH_SOCK`, …; claude keeps only `CLAUDE_CODE_OAUTH_TOKEN`/`ANTHROPIC_API_KEY`), passes the
profile inline (`sandbox-exec -p`, the `.sb` file is an audit copy), starts the engine in its own
process group and kills that group when the engine exits, so nothing it backgrounded keeps editing
the worktree while the job tests and reviews it. For claude it snapshots the `~/.claude.json` keys
that make a later claude start a server or skip a prompt (`mcpServers`, `enabledMcpjsonServers`,
`disabledMcpjsonServers`, `enableAllProjectMcpServers`, `hasTrustDialogAccepted`, `allowedTools`,
top level and per project); any change made during the round is reverted and logged as a
`tamper-reverted` denial (an alert).

## After the engine: nothing engine-written runs unsandboxed

An engine can write the worktree, so every later job step that would execute worktree content is
either sandboxed or takes its code from the installed checkout `$R`:

| Job step | Before | Now |
|---|---|---|
| pytest (`$S.tests.log`) | `$PY -m pytest` in `$WT`, full home + network (a planted `conftest.py` ran unsandboxed) | `scoped_step tests …`: `scope.py exec` runs it under the **job** profile |
| docs-drift check | `$PY -m factory.docs.cli` in `$WT` (imports the branch's `factory`) | `scoped_step docs …`, job profile |
| reviewer's pytest | allowed `Bash($PY -m pytest:*)`, unsandboxed | only the `scope.py exec --step review-tests … -- env … pytest …` command is allowed |
| reviewer `claude -p` | loaded `$WT/.claude/settings*.json` (project hooks) and MCP config | `--setting-sources user --strict-mcp-config` |
| helper modules (preflight, decider/selftune shadow, headroom, agy_safe/agy_probe, stall-check, coder_fallback, escalation_route, oom_health, telemetry, wired sampler, reviewer-fallback log, postflight) | `$PY -m factory…` with cwd `$WT` imported the branch's code (stall-check even ran *during* the engine round) | the job exports `PYTHONSAFEPATH=1 PYTHONPATH=$R FACTORY_DATA_ROOT=$WT` right after the round-cap gate: no cwd/script dir on `sys.path`, so the same lines load `$R`'s code; their flags/state stay in `$WT` as before. kanban and the guest gate keep `FACTORY_DATA_ROOT=$R` |
| guest-gate JSON parsing | `$PY -c 'import json…'` with cwd `$WT` (a planted `json.py` would load) | `$PY -I -c` |
| scope launcher | `cd $SCOPE_ROOT && $PY -m factory.runner.scope` | same, with `PYTHONPATH=$SCOPE_ROOT` |
| `git` in the job | `$R/.git/hooks`, `config` (e.g. `core.fsmonitor`) and `$WT/.git` were engine-writable | not writable (table above) |

The **job** profile is the engine read allowlist without any engine state dir, writes only to the
worktree, the card's job files and temp dirs, loopback network only, no hand-off execs, and the
same secret-env stripping; the sandboxed engine and steps get the job's original `PYTHONPATH`
back (`FACTORY_PYTHONPATH_ORIG`) and no `PYTHONSAFEPATH`/`FACTORY_DATA_ROOT`, so they work on the
worktree's code. cargo gets `CARGO_NET_OFFLINE=true`, reads of `~/.cargo/{registry,git,env}` and
writes of its cache-lock files only (`~/.cargo/credentials*` is in the secrets list). `scope.py exec` is stdlib-only and run by path with `python -P`, so
nothing is imported from the worktree; its denials go to the job log (`SCOPE DONE
factory-scope:<card>:r<N>:<step> …`) and the card report, never to the step's own output (the job
reads the pytest count from the last line). An alert in the tests/docs step sends `rep needs-action` (step alerts: network/exec denials, and
write denials under `$HOME`; a test probing a path like `/nonexistent` is logged only).
macOS refuses a nested `sandbox-exec` under a profile with deny rules, so the tests that drive the
real sandbox (marked `REAL_SANDBOX` in `tests/test_factory_scope.py`) skip inside the job step and
the reviewer's sandboxed run; run the suite on the host after changing the profile.
`FACTORY_DATA_ROOT` is read by `factory/flags.py`, `factory/runner/stall.py` and
`factory/breaker/{store,review,notifications}.py`; `auto_recovery` always uses its code dir for code.

**Per-engine tool/command allowlist:**

* **claude**: `--permission-mode acceptEdits --settings $J/<card>.r<N>.claude-settings.json
  --setting-sources "" --strict-mcp-config` replaces `--dangerously-skip-permissions` (and `--add-dir $J`).
  `--setting-sources ""` loads no user, project or local settings, so a `$WT/.claude/settings*.json`
  written by the engine (or user-level hooks/plugins) cannot widen the allowlist. Allowed: Read of
  `$WT/**` and `$J/<card>.*`, Edit/Write of `$WT/**`, TodoWrite, the card's pytest command, `bash -n`,
  `git status|diff|log|show|add|commit|rev-parse|ls-files|fetch|merge`, and (factory-109, below)
  `git rm`, `git mv`, `git update-index --chmod`, `chmod +x|-x|u+x|u-x|a+x|a-x|ug+x` behind the
  worktree-scope hook. Denied: WebFetch, WebSearch, git
  push/checkout/switch/reset/rebase/clean/config/remote/worktree, `git fetch --upload-pack`/`-u`, curl, wget, ssh, gh, security,
  sudo, rm; Read/Edit of the secrets list, `~/.hermes/.env`, `~/.hermes/config.yaml` and of every
  other repo/worktree under `~/code`. No MCP servers. Anything not allowed is auto-denied in `-p`
  mode and logged.
* **strands**: the in-process guards (`inside()` path check, `_BLOCK` command check in
  `factory/engine/strands_session.py`) were already scoped to the worktree; they now also record
  each refusal. factory-109: `run_shell` also runs the worktree-scope check below.
* **hermes**: `-t file,terminal,todo` (no web, browser or delegation toolsets; MCP servers it
  starts inherit the profile, so they get no outbound network); its pre-existing `--yolo` approval bypass is bounded by the Seatbelt profile.
  factory-90: with the `factory-builder` profile installed the command is `hermes -p factory-builder chat ... -t file,terminal,todo --reasoning low` (no MCP servers or plugins in that profile). The launcher ensures the gateway before each launch and may resume the session (`RESUME` lines, `factory/runner/scope.py:run_hermes`).
  Gap found 2026-11-22 (Hermes v0.23.3): the `hermes` wrapper takes write locks and leases under `~/.hermes/installs/` at boot (`pm-runtime/.prepare.lock`, `.install.lock`, `.leases/`). The chat client also talks to the profile gateway over `<profile>/gateway.sock`. The profile denies both, so a scoped launch exited `install state is not writable` before the model was called.
  factory-114 fixes this without widening the profile. `HERMES_WRITE_DENY` still has `installs`, `gateway` and `profiles`, and `UNIX_SOCKET_ALLOW_RE` is unchanged. A scoped builder round works like this (`HERMES SCOPED` lines in the log):
  1. **Install prepare, locks and lease outside the sandbox; the bootstrap's install hooks stubbed inside.** The runtime command itself is not enough. `hermes --print-runtime-command` prints `[store_python, "-I", "-c", "...; import hermes_bootstrap; ...; runpy.run_module('hermes_cli.main', ...)"]`. Importing `hermes_bootstrap` runs `prepare_launch` and `activate_dependencies`, which take `pm-runtime/.prepare.lock`, `.install.lock` and a generation lease. Those writes are denied inside the sandbox. So the launcher splits the command:
     * The launcher resolves the command unsandboxed, as the install owner (`hermes_builder.resolve_runtime`). The wrapper itself is never accepted as the runtime.
     * An **activation holder** runs unsandboxed, as the install owner (`hermes_builder.activate_outside`, log `$J/<card>.rN.hermes.activate.log`). It runs the command's own code up to the `runpy.run_module` statement, so Hermes' bootstrap prepares, locks and leases the selected generation exactly as it does for any Hermes process. It then reports the activated `sys.path` and environment changes and blocks on stdin. It lives until `run_hermes` returns, so the lease is held for the whole round. It is then released (stdin closed; Hermes' exit handlers drop the lease).
     * Inside the sandbox, the gateway and the chat client run the **same interpreter and flags with entry code** (`hermes_builder.entry_argv`). The entry restores that `sys.path`. Hermes v0.23.3 imports `hermes_bootstrap` from its own modules (`hermes_cli/main.py` and `gateway/run.py` with a `ModuleNotFoundError` guard, `agent/process_bootstrap.py` with an unguarded `from hermes_bootstrap import _happy_eyeballs_create_connection`), so the module must load. The entry therefore imports it itself, after replacing its install hooks with no-ops (`hermes_builder.BOOTSTRAP_STUBS`: `hermes_cli.venv_sync.prepare_launch`/`recover_if_needed`, `pm.environments.activate_dependencies`/`recover_if_needed`, `hermes_cli.runtime_state.recover_if_needed`, and `runtime_lock` as a no-op context manager). Its helpers stay importable and its per-process setup (`install_happy_eyeballs_socket_connect`, `export_scratch_tmp_env`) still runs in each sandboxed process. A Python audit hook in the entry refuses any write, mkdir, rename or remove under `~/.hermes/installs`. So a hook missing from the stub list fails closed with a clear `HERMES SCOPED install-write-refused` line instead of a bare install-state error. Seatbelt stays the boundary; the audit hook is only there for the message. The entry routes Hermes' own self-spawns (`hermes_cli._launchers.runtime_command`) back to itself, then runs the same module (`hermes_cli.main`). `<home>/bin/hermes` is a shim to the same entry and comes first on `PATH`, so a `hermes` spawned inside the sandbox doesn't boot through the wrapper either.
     * If the command can't be resolved, doesn't have that shape, or the activation fails, the round is **refused** (rc 2, `HERMES SCOPED launch refused`). It never falls back to the wrapper inside the sandbox.

     Residual risk: this is verified only against a fixture with the same boot shape. That fixture reproduces the import sites named above. There was no live Hermes run from this card, and the stub list follows the call chain the card and the round-2 review describe, not a line-by-line read of `hermes_bootstrap.py`. Two failure modes remain possible on the installed v0.23.3 or a later Hermes, and both fail closed. First, the bootstrap may reach an install write through a hook not in `BOOTSTRAP_STUBS`; that shows `install-write-refused` plus Hermes' install-state message. Second, a caller may need a real return value from a stubbed hook (the stubs return `None`), which shows an exception in the engine output. Either one needs a line in `BOOTSTRAP_STUBS` or another launcher change, never a wider profile. The first real scoped Hermes round is the live check.
  2. **Scoped Hermes home outside `~/.hermes`.** Each round gets `/private/tmp/factory-hermes-<hash of home, card, round>/` (`hermes_builder.prepare_scoped_home`). It is mode 0700, must be owned by the user and must not be a symlink, since it sits in a shared temp dir. It gets a copy of the builder profile's `config.yaml` (no credentials) and nothing else. `HERMES_HOME` points at it, and `HERMES_DISABLE_LAZY_INSTALLS=1` is set. The gateway socket (`gateway.sock`, which matches `UNIX_SOCKET_ALLOW_RE`), `state.db`, locks, logs and sessions all land there, under the existing temp-dir write allow. Resumes in the same round reuse that home. Homes older than 3 days are pruned when a later scoped round starts (`hermes_builder.prune_scoped_homes`). Only `factory-hermes-<hash>` dirs owned by the user are pruned, never symlinks and never the current round's home. They hold `state.db` and session logs, which also sit in the job's `.hermes*.out` files.
  3. **The gateway runs under the same sandbox (a deliberate deviation from the card text, which said "unsandboxed `ensure_gateway`").** Hermes runs the agent's turns and tools in the gateway, so an unsandboxed gateway would run the agent's terminal and file tools outside Seatbelt. The launcher therefore starts the gateway with the same `sandbox-exec` prefix and entry as the chat client: `gateway run --quiet --idle-exit`, then waits for the scoped home's `gateway.sock`. It does **not** run `hermes gateway ensure` inside the sandbox. On macOS that command probes launchd with `launchctl print` first; Seatbelt denies `/bin/launchctl` (not the absent-service code 113), and Hermes exits 7 `state=inaccessible` `reason_code=service_manager_unavailable` without ever reaching `spawn_unmanaged_gateway` (factory-114c; evidence: `factory-smoke-hermes-114b` on 0702ac3). It does not fall back to an unsandboxed gateway, and it does not widen Seatbelt or `HERMES_WRITE_DENY` to allow launchctl or `~/.hermes/gateway.sock`. factory-job's `scope_launch` starts the launcher with cwd=`$R` (SCOPE_ROOT) so it loads the installed checkout; the profile allows the card worktree and `$R/.git` but not `$R` itself. A sandboxed `gateway run` that inherits that cwd dies at `hermes_bootstrap` import (`os.getcwd()` raises `PermissionError`; the bootstrap only catches `FileNotFoundError`), exits 1 (`state=exited`), and the client then reports `service_manager_unavailable` (evidence: factory-112 r1 on b06de84; the 114c smoke passed because it `cd`'d into the worktree first). The scoped ensure therefore passes `cwd` = the card worktree to `Popen` (falling back to the scoped home) and must not inherit the launcher cwd.

  The unscoped launch (`python -m factory.runner.scope hermes`, no sandbox prefix) keeps `hermes -p factory-builder`. Tests: `tests/test_hermes_scoped_launch.py`, against a fake Hermes with the real boot shape. That fake has a wrapper and a `runtime_command` with `import hermes_bootstrap`. Its bootstrap calls `prepare_launch` and `activate_dependencies` (`prepare_runtime`, `runtime_lock`, a lease under a fake `installs/<key>`), then runs per-process setup and exports a helper. Its `hermes_cli/main.py` and `gateway/run.py` start with Hermes' guarded `import hermes_bootstrap`, and its `agent/process_bootstrap.py` does the unguarded `from hermes_bootstrap import ...`. The launcher's scoped ensure starts `gateway run` under the prefix (the fixture's `gateway run` serves the socket). The test checks that every process imports the bootstrap and that each sandboxed one ran the per-process setup. Only the activation holder activates (prepare, locks, lease). The lease is held during the round and released after it, and a tool write to `installs` from the gateway is refused. A separate probe test checks that the audit hook refuses installs writes but not reads, and that without the stubs the bootstrap's hook does run. It also checks that the client connects to the temp-dir socket. The real-Seatbelt case adds three checks. The plain runtime command dies on the installs lock (negative control). The sandboxed gateway can't write `~/.hermes/profiles`. Nothing sandboxed writes `~/.hermes/{installs,gateway,profiles}`. That case is skipped when the tests themselves run inside a sandbox (the job's test step); run it on the host.

  **Hermes coding launch — learnings (factory-123, 2026-11-29).**
  * Lock-file sandbox block, then unsandboxed prepare (factory-114, PR #166, 0a74e7d). A sandboxed Hermes client cannot write `~/.hermes/installs/.../pm-runtime/.prepare.lock` because `HERMES_WRITE_DENY` includes `installs` (and `gateway`, `profiles`) — that is intentional. The original "Hermes cannot code" failure (2-second in-sandbox `.prepare.lock` PermissionError, factory-48c / factory-53a r1, 2026-11-24) was this. factory-114 moved prepare/activate off the denied path: unsandboxed `resolve_runtime` + `activate_outside`, a per-round scoped home under `/private/tmp/factory-hermes-<hash>` with only the factory-builder `config.yaml` copied in, and a sandboxed entry with `BOOTSTRAP_STUBS` plus an install-write audit hook. The client socket is the scoped home's `gateway.sock` (allowed by `UNIX_SOCKET_ALLOW_RE` under `/private/tmp` or `/private/var/folders`, not `$HOME`). Do not widen Seatbelt, `UNIX_SOCKET_ALLOW_RE`, or `HERMES_WRITE_DENY` to fix this.
  * HERMES_HOME ordering bug (factory-114b, PR #167, 0702ac3). factory-114 set `HERMES_HOME` to the empty scoped home *before* unsandboxed `resolve_runtime` / `activate_outside`; activation then looked at a temp home with only `config.yaml` (no committed install) and exited rc=1: `hermes: no dependency environment is committed for this install; run \`hermes pm repair\``. Evidence: `~/.hermes/handoffs/jobs/factory-smoke-hermes-114.r1.log` and `.r1.hermes.activate.log` on main 0a74e7d at 9:33 PM PT 2026-11-29; `SCOPE DONE` rc=2. Do not "fix" that by running `hermes pm repair` or writing under `~/.hermes/installs`. The fix (PR #167, `factory/runner/scope.py` `run_hermes`, `tests/test_hermes_scoped_launch.py::test_activation_uses_real_home_client_uses_scoped_home`): keep unsandboxed resolve/activate on the real `HERMES_HOME=<spec.home>/.hermes`, and give only the sandboxed client (and `ensure_gateway`) the `/private/tmp` scoped home and its `gateway.sock`. A post-merge smoke on 0702ac3 at 10:24:50 PM PT (`~/.hermes/handoffs/jobs/factory-smoke-hermes-114b.r1.log` and `factory-smoke-hermes-114b.detached.log`) showed the activation bug is gone: `HERMES SCOPED home=/private/tmp/factory-hermes-39e81090f65a socket=.../gateway.sock runtime=.../python3`, `HERMES SCOPED activated outside the sandbox (pid 16871); sandboxed entry=... with hermes_bootstrap install hooks stubbed`, and an empty activate log (no `pm repair` message).
  * Smoke the Hermes launch on new main before switching queued Engine lines.
    After a launcher change lands on main, run `python -m factory.runner.scope run --engine hermes`
    (with the usual `--card/--round/--prompt-file/--python/--jobs-dir/--repo/--worktree` arguments)
    in a disposable local worktree of the new main. Do not push that smoke branch.
    Do not switch queued cards to `Engine: hermes (fallback: claude).` until that smoke reaches a
    successful sandboxed Hermes coding path (at minimum activation plus a working builder/gateway,
    and ideally a trivial in-worktree write). If the smoke fails, leave Engine lines as they are,
    keep the evidence in `~/.hermes/handoffs/jobs/`, and file or extend a follow-up.
    This practice caught the 114b ordering bug after #166 and avoided flipping 112, 113, 115–121
    onto a still-broken launch; after #167 it again avoided a flip (activation passed, but the
    builder gateway did not).
    Post-114c status: the bar has been met. Two smokes on 2026-11-29 passed with activation,
    `HERMES BUILDER profile=factory-builder gateway=ready ensure-rc=0 state=ready`, and a trivial
    in-worktree write: `factory-smoke-hermes-114c.{detached.log,r1.log,HERMES_SMOKE.txt}`
    (`SMOKE EXIT rc=0 23:00:06 PST`, `HERMES_SMOKE.txt` = `ok`) and `factory-smoke-hermes-114d.*`
    (`SMOKE EXIT rc=0 23:42:01 PST`, `HERMES_SMOKE.txt` written in the worktree and confirmed in
    its `.hermes.out`), all under `~/.hermes/handoffs/jobs/`. Those manual smokes `cd`'d into the
    worktree first, so factory-112 r1 on b06de84 then exposed the cwd bug (launcher cwd `$R` is not
    readable inside the sandbox) that ed42926 fixed. After a launcher change, prefer a job-launched
    smoke (cwd=`$R`, as `scope_launch` runs it) over a manual one, since it is the stronger check.
  * Follow-on observed after 114b (resolved by factory-114c; do not re-litigate). After activation succeeded, the 114b smoke exited rc=1 in ~4s with `HERMES BUILDER profile=factory-builder gateway=not-ready ensure-rc=7 state=inaccessible`; the client reported `Gateway inaccessible: service_manager_unavailable`; no `HERMES_SMOKE.txt` was written; and Seatbelt denied `process-exec* target=/bin/launchctl` (one denial, one alert). At that time `ensure_gateway` started `gateway ensure` under the same sandbox as the chat client, with `HERMES_HOME` at the scoped `/private/tmp` home. This was resolved by factory-114c (a8dd7a3): the scoped path now starts `gateway run --quiet --idle-exit` under the sandbox instead of `gateway ensure`, and 09ab09d strips supervisor env from that run. A follow-up from factory-112 r1 (ed42926) passes the card worktree as cwd to the gateway Popen (the launcher's own cwd `$R` is not readable inside the sandbox), and factory-124 (355d543) added the unscoped fallback for headless gateway ensure. Keep the warning not to widen `UNIX_SOCKET_ALLOW_RE` or to run `hermes pm repair` to fix this class of issue.

  * State.db holder scan inside the sandbox (2026-12-01). Sandboxed Hermes enumerates every process's open file descriptors (`persistence.sqlite._state.holders.foreign_state_db_holders`, `dbfile._iter_darwin_fd_targets`) to see who holds `state.db`. Under Seatbelt that stats other apps' files under `$HOME` (Chrome, Mail, WhatsApp, Photos, …). Evidence: factory-126 r1 logged 833 unique home-Library denials (811 from python3.14, almost all `file-read`) and then hit the 50-minute watchdog; factory-123 r1 completed with 1,047 similar denials in about 10 minutes; factory-127 r1 showed the same burst from the first second (thousands of `file-read-metadata` lines). These are not the model retrying one blocked tool. Do not widen Seatbelt to `$HOME/Library`. The scoped entry stubs that walk (`BOOTSTRAP_STUBS` in `factory/runner/hermes_builder.py`). A scoped round's `state.db` is unique to the round, but the gateway, the chat client and resumes share it under `/private/tmp/factory-hermes-*`. `foreign_state_db_holders` is stubbed with kind `holders`: it parses `$HERMES_HOME/gateway.pid` as Hermes writes it (a JSON record with `pid`, falling back to a bare integer) and returns that live pid when it is not the caller. Self, a dead pid, a missing or unreadable pid file, or an unset `HERMES_HOME` all return an unknown holder (the same fail-closed behaviour as a real scan failure, not an all-clear). The gateway cannot see chat-client holders, so it must not get an empty list and treat the store as quiet; FTS rebuild and VACUUM therefore stay deferred in a throwaway scoped home. The other two iterators stay empty, so `count_db_holders` may report 0 rather than unknown. Tests: `tests/test_hermes_scoped_launch.py::test_entry_stubs_state_db_holder_scans_without_the_fd_walk`.

* **agy**: unchanged factory-62 `--sandbox --settings` allowlist (worktree only, no network tools).
  factory-67 adds a flag-gated (`agy_skip_permissions: vm`, default off) skip-permissions path that
  runs only inside the isolated Tart VM and only after this card's worktree/cwd checks pass; see
  `docs/agy-skip-permissions-vm.md`.

**factory-109: `git rm`, `git mv`, `chmod`, `git update-index --chmod` inside the worktree.**
Cards 101, 102 and 107 came back as empty rounds because review findings asked for exactly these
mechanical fixes (executable bits on setup scripts, `git rm` of stray/scratch files). They are now
allowed when **every target stays inside the card's own worktree**. `factory/runner/scope_cmd.py`
(`check()`, stdlib only) decides each command line. It splits the line on `&&`, `||`, `;` and `|`
and checks each `git rm|mv|update-index` and `chmod`:

* targets are resolved against the command's cwd. `chmod` and `update-index` targets are resolved
  through symlinks, since `chmod` follows them. `git rm`/`git mv` act on a symlink itself, so only
  its parent dir is resolved. Globs are expanded and each match is checked. A target is refused when
  it is outside the worktree, under the worktree's `.git`, or under a sensitive home path
  (`~/.hermes`, `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config`, `~/.claude*`, `~/Library`, `~/.netrc`,
  `~/.git-credentials`, …);
* `chmod` modes are octal without setuid/setgid/sticky (`& 07000`) or other-write (`& 002`), or
  symbolic `[ugoa]*[+-][rwxX]+` (comma list). `s`, `t`, `=` and `+w` for others (`o`, `a` or no
  who) are refused. Options (`-R`, `-h`, `--reference`) are refused too;
* `git update-index` needs `--chmod=+x|-x` and allows only `--add`/`-q` besides it;
* refused because the gate cannot see the target statically: `$`-expansion, backticks, `~`,
  redirections or subshells in the command, a `cd`/`pushd`/subshell anywhere on the line, git
  pathspec magic (`:/…`), `--pathspec-from-file`, and git global options before the subcommand
  (`-C`, `-c`, `--git-dir`, `--work-tree`, …).

Enforcement per engine:

* **claude**: the settings allow `Bash(git rm:*)` etc. (`SCOPED_FILE_CMDS` in `scope.py`). The same
  settings file adds a `PreToolUse` hook (matcher `Bash`) that runs `scope_cmd.py` inline as
  `$PY -I -c <source> <worktree> <home>`. It is inline because the installed checkout `$R` is not
  readable inside the sandbox, and the settings are read once at start, so an engine edit of the
  `$J` copy has no effect. On a refusal the hook exits 2, Claude sees the reason, and a `tool=Bash
  reason=factory-109 …` row goes to `$FACTORY_SCOPE_DENIALS`. That row is an alert, so it sends
  `rep needs-action`. Plain `rm` stays denied.
* **strands**: `run_shell` calls `check()` after `_BLOCK` and records refusals the same way.
* **hermes**: no command-level hook (`--yolo`). Its writes stay bounded by the Seatbelt profile
  when scoped.

The Seatbelt profile is unchanged and stays the backstop: `chmod` is a `file-write*` operation, so
a mode change outside the worktree is kernel-denied whatever the command check says. Live check
still owed: the claude hook relies on `--settings` hooks loading under `--setting-sources ""`.
Confirm a refused `chmod +x ~/.hermes/x` in the next one-round claude check (Smoke test below).
Until then, the Seatbelt profile still denies any write it misses.

Residual risk (documented, not closed here):

* claude keeps reads of `~/Library/Keychains` and outbound TCP 443 to any host, because it
  authenticates through the login keychain and talks to the API. Code it runs through the allowed
  pytest command *inside the engine round* inherits both (it can still read nothing else under
  `$HOME`). The job's own and the reviewer's pytest run under the job profile (no network).
* Loopback TCP is open to every engine (the local model on `:8000`, test servers), so a local
  service that acts on unauthenticated loopback requests is reachable. Unix sockets under `$HOME`
  (the hermes gateway socket) are not.
* `~/.claude/shell-snapshots/` and `sessions/` stay readable to claude (it needs to write and read
  back its own entries, whose names are not known in advance); they hold shell aliases/functions
  and session metadata, not file contents.
* Rollout: while `$R` predates factory-64, the launcher and `scope.py exec` come from the card
  branch, which the engine can edit. After the merge both come from `$R`.
* The profile's base is `(allow default)`: Mach IPC (`mach-lookup`) is not restricted, so a process
  that speaks to a system service directly (rather than through the denied `open`/`osascript`/
  `launchctl` binaries) could still ask it to act outside the sandbox. hermes runs `--yolo` with a
  terminal toolset, so this applies to it most. Closing it needs a deny-default profile and is left
  for a later card.
* hermes may read its own state under `~/.hermes` (sessions, memories, databases), but not other
  cards' handoffs or `~/.hermes/secrets`.

## Smoke test (r4, before reinstalling `factory-job.sh`; r5 additions below)

On the host, the real profiles were generated for this card and run under `/usr/bin/sandbox-exec`:
the factory venv Python, `import factory…`, `git status` and `git log` work under the strands profile;
`~/.zsh_history`, `~/.claude.json`, `~/code/local-llm-software-factory` and the `$J` listing
are denied, the card's own `$J` prompt is readable, and `/usr/bin/open` is denied. A real
`claude -p` round under the claude profile with the generated `--settings` and
`--setting-sources ""` authenticated (keychain), answered, and its Read of `~/.zshrc` was refused
both by the settings (`permission_denials`) and by Seatbelt. Its only non-read kernel denial was the
deliberate `open` probe. Repeat this one-round check per engine after any profile change.

r5: the card's full test suite was run on the host through `scope.py exec --step tests` (job
profile): 3133 passed, 45 skipped, 0 failed, no alerts (the real-sandbox tests skip there, see above); the docs-drift step passed the same way. Unsandboxed: 3165 passed, 13 skipped. The r5 claude write narrowing
(`~/.claude` allowlist, `--session-id`) has not yet been exercised by a live `claude -p` round:
repeat the one-round check above before reinstalling `factory-job.sh`, and widen
`CLAUDE_WRITE_DIRS` if a write denial shows up for a dir claude needs.

## Logging of refusals

After the engine exits, the launcher collects:

* Seatbelt kernel denials tagged `factory-scope:<card>:r<N>` (from `log show`);
* claude `permission_denials` (from `--output-format json`, kept in `$J/<card>.r<N>.claude.json`;
  the `result` text is printed to the job log);
* strands refusals (`$FACTORY_SCOPE_DENIALS`, `$J/<card>.r<N>.scope-denials.jsonl`).

Each one becomes a `SCOPEDENIED: factory-scope:<card>:r<N> engine=<e> …` line in the job log
(`$J/<card>.r<N>.log`), and together they are written to the card report
`~/.hermes/handoffs/reports/<YYYYmmdd-HHMMSS>-<card>-r<N>-scope-denials.md`. Sandbox
denials are de-duplicated (stat probes folded into reads; >3 paths in one directory become one
summary line) and the job log shows at most 40 lines per round (the report keeps all of them).
The launcher ends with `SCOPE DONE … denials=N alerts=M`; when M > 0 (a refused tool call, or an
OS-level write/network/exec denial) `factory-job.sh` sends
`rep needs-action "… out-of-scope action(s) refused …"`. Read denials alone (claude probes `~/.ssh`,
`~/.aws` and `~/code` at start-up) are logged and reported without a ping. Launch refusals (wrong cwd,
mismatch, no sandbox) are logged and reported the same way.

**Read denials are not proof the model made them.** At start-up Hermes prunes its scratch dir; that
pass walks every same-user process's cwd, and inside the sandbox it logged about 115 read denials
(`~/Library/Containers/<app>/Data`, other repos under `~/code`) in the first second of each round. A
round's own tool calls never left the worktree (one audited round: 176 tool calls, none outside it).
The scoped Hermes home therefore gets a future-dated `cache/scratch/.last_prune` stamp
(`hermes_builder.seed_scratch_stamp`), so Hermes skips that pass. The report groups per-app container
probes into one line, and a Hermes round ends its job-log section with
`HERMES TOOLCALLS total=N outside_worktree=N library=N`, read from the round's own session store. The
timeout-split evidence drops the read-denial total so a reviewer cannot read it as the model walking the host.

## Rollout

`$R` is used first. A round whose `$R` and branch both predate factory-64 has no launcher; it
logs `SCOPE UNAVAILABLE … legacy launch`, sends `rep needs-action`, and starts the engine the old
way, so in-flight cards are not aborted. This path is never silent. After the merge, `$R` has the
launcher, so every round is scoped.

## Rollback (one command)

```bash
git revert -m 1 <merge commit of the factory-64 PR>   # on main, then merge that revert as usual
```

Then reinstall the repo copy of `ops/hermes/factory-job.sh` to `~/.hermes/scripts` the usual way
(between jobs, never while one runs). Wrappers already written under `~/.hermes/scripts/fj-*.sh`
need no change: their `export FACTORY_WORKTREE=…` line is harmless to the old `factory-job.sh`.
Flags are unchanged; no flag flip is needed.

## Tests

`tests/test_factory_scope.py` (mocked, no live model or network):

* the real factory-64 block of `factory-job.sh` run with stub engines: cwd outside the worktree
  → `LAUNCH_RC=2`, engine never runs, card report written; `FACTORY_WORKTREE` mismatch → rc 2;
* launcher refusals: cwd outside, env mismatch, non-canonical worktree, unknown engine, no sandbox;
* in-scope claude/strands/hermes launches: `sandbox-exec -p <profile>`, cwd = worktree, no skip flag,
  claude `--settings` + `--strict-mcp-config`, hermes toolsets;
* denials from claude, strands and Seatbelt reach the job log and the card report;
* the real engine-dispatch branch of `factory-job.sh`, executed with a stub `scope_launch`: alerts
  and launch refusals ping `rep needs-action`, a clean round does not, the engine is never launched
  raw, and a missing launcher takes the logged legacy path;
* profile/settings content (HOME deny-by-default, secrets denied last, exec denies, claude
  `--setting-sources ""` and path-limited Read/Edit), strands guards recording refusals, and (macOS)
  each engine's real profile under real `sandbox-exec` with temp dirs not writable: worktree and
  `$J/<card>.*` read/write allowed; reads of `$HOME/<file>`, `$HOME` listing, `~/.git-credentials`,
  secrets, other cards' job files, the `$J` listing and other repos denied; writes to `$HOME` and
  other cards' job files denied; `/usr/bin/open` denied; claude only: `~/.claude.json` write and its
  own transcript dir allowed, other sessions' transcripts denied;
* r5, real sandbox, every engine + the job profile: writes to `$R/.git/{hooks,config,info}`, other
  refs, `commondir`, `$WT/.git` (write and delete), `~/.claude/settings.json` (also via `mv`),
  `CLAUDE.md`, `hooks/`, `skills/`, `chrome/chrome-native-host`, `~/.local/share/claude/versions`,
  `~/.hermes/{tools,cron,skills,memories}`, `kanban.db` and top-level scripts are denied; git
  objects, the card's ref, and its admin dir are writable; for Claude only, `refs/remotes/origin/*` (plus reflogs) are also writable so `git fetch origin` can update remote-tracking refs (`git merge` still only needs the card ref, objects, and the worktree/admin dir). A post-fetch `git gc --auto` may try to write `packed-refs` or `gc.log` and be denied (harmless; it can show up in the job log). Other engines cannot write origin tracking refs; claude may write `todos/` and
  `.credentials.json` and read only its own `--session-id` file history; hermes may write
  `sessions/`;
* r5 job side: the real `scoped_step` of `factory-job.sh` runs a planted script that can't read
  `$HOME` or connect out, and its output and rc pass through; `run_step` refusals, inline profile,
  secret-env stripping and denials only in the job log; the job exports
  `PYTHONSAFEPATH`/`PYTHONPATH=$R`/`FACTORY_DATA_ROOT` before any helper, and with them a planted
  `factory` package in the cwd is never imported; `~/.claude.json` tamper revert; leftover engine
  background processes are killed; the reviewer flags and sandboxed test command.

`tests/test_scope_cmd.py` (factory-109, fixture-only tmp home/worktree):

* allowed in the worktree: `git rm` (including `-- -cf` and the card-107 scratch files), `git mv`,
  `chmod +x|-x|755|0644`, globs, `git update-index --chmod=±x`, chained with `&&`;
* denied: targets outside the worktree, under `~/.hermes` or `~/.ssh`, reached through symlinks,
  in `.git`, or given with `~`/`$`/backticks; pathspec magic; `git -C`/`--work-tree`; `cd` on the
  same line;
* denied: setuid/setgid/sticky (`u+s`, `+t`, `4755`, `2755`, `1777`), world-writable (`777`,
  `666`, `o+w`, `a+w`, `+w`), `=` modes, `-R`, `--reference`;
* the claude settings carry the allow rules and the Bash `PreToolUse` hook. The real hook command,
  run as a subprocess, exits 0 or 2 and records an alerting denial. strands `run_shell` refuses and
  records.

## Scope reminder in every coding prompt, and one local scope retry

Two Hermes rounds on 3 Dec 2026 ended empty (rc=0, no commits) after 120 and 205 refused reads, mostly
under `~/Library`. The sandbox did its job, but the model spent the round walking the home directory, and
the class P cloud fallback was refused, so each card stopped behind a `.failed` marker.

- **Always-on reminder.** `factory-job.sh` puts the output of `python -m factory.runner.scope_reminder`
  at the top and the bottom of every coding prompt: stay in the worktree; never read `~/Library`,
  `~/.hermes` outside the repo, other repositories or card worktrees, or home rc files. When the previous
  round of the card logged at least `FACTORY_SCOPE_RETRY_DENIALS` (default 20) denials in its
  `SCOPE DONE ... denials=N` line, the reminder adds a warning with that count.
- **One local retry.** When a local (Hermes/Strands) round is an empty round with at least that many
  denials, `coder_fallback.decide` queues the next round on the same local engine instead of a cloud
  coder. Its note carries `SCOPE RETRY (local)`, which caps the retry at once per card; a later empty
  round takes the usual fallback path. The engine allowlist and round cap still apply. Few or no denials
  keep the old behaviour.
- **Request processor.** `factory-requests.py` no longer treats a bare interactive `agy` session (a
  person's terminal) as a running factory engine; factory agy runs always pass arguments.
- **Naming rule.** The reminder also says never to put the personal agent's name in new paths, flags,
  docs or code under the factory path, even when the card id contains it (the factory-56b guard
  `tests/test_no_personal_agent_names.py` fails the merge otherwise). A deferral report named after its
  card hit this on 4 Dec 2026.
