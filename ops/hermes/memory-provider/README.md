# ops/hermes/memory-provider/ — S6/M4 garvis MemoryProvider plugin for Hermes

A Hermes memory-provider plugin for Hermes chat/agent memory. The factory-job memory
path stays builtin; no factory flags change.

## Files

- `__init__.py` — `GarvisMemoryProvider`, a subclass of the Hermes ABC
  `agent.memory_provider.MemoryProvider` that delegates to the factory core
  `factory.memory.provider.MemoryProvider`. `register(ctx)` is the entry point
  the Hermes loader calls. Only the abstract methods and the hooks garvis uses are
  overridden; the other ABC hooks (`sync_turn`, `shutdown`, ...) are inherited.
- `plugin.yaml` — plugin metadata (`name: garvis`).
- `config_patch.yaml` — the Hermes config change (`memory.provider: garvis`).
- `../install-memory-provider.sh` — installer (install / uninstall / status, `--dry-run`).
- `../memory-provider-recall-check.sh` — before/after recall + latency report.
- `../memory-backfill.py` — one-time import of existing Hermes memories (see Backfill).
- `../apply-skill-memory-provider.py` — adds these steps to the software-factory-ops skill.

## Environment (set by the installer)

The gateway is a LaunchAgent and never sources shell files; it loads
`~/.hermes/.env` at startup (`gateway/run.py` -> `load_hermes_dotenv`). The installer
writes a delimited managed block there:

| Variable | Value |
|---|---|
| `GARVIS_FACTORY_ROOT` | the **main** checkout (first `git worktree list` entry), never a worktree |
| `GARVIS_KB_ROOT` | `~/code/garvis-memory` |
| `GARVIS_FLAGS_PATH` | `<factory root>/config/factory-flags.yaml` |
| `GARVIS_EXTRA_SITE` | factory venv site-packages, appended to `sys.path` (the gateway runtime has `ruamel.yaml` but not PyYAML, which `factory/flags.py` imports) |

Any of them already set in the caller's environment wins (`GARVIS_FACTORY_PYTHON`
picks the venv used for `GARVIS_EXTRA_SITE`). Without this block `is_available()` is
False and Hermes silently stays built-in only.

`is_available()` is True only when all three hold: Hermes `memory.provider` is
`garvis`, `factory` imports, and the KB root exists. `GARVIS_MEMORY_DISABLED`
(truthy) disables the plugin; `unavailable_reason()` names whichever condition failed.
Availability is chat-owned: it does NOT depend on the factory `memory_provider` flag
or `core.mode`. Factory-round recall remains separate and is still governed by the
factory flags (`memory_provider` / `kb_mcp` in `config/factory-flags.yaml`).

## Hook mapping

| Hermes hook                     | Core call                               | Acceptance                     |
|---------------------------------|-----------------------------------------|--------------------------------|
| `initialize(session_id, …)`     | `reset_session()` + `on_session_start()`| prefs pushed once (new session)|
| `system_prompt_block()`         | `get_prompt_prefix()`                   | byte-stable within a session   |
| `prefetch(query)`               | `on_turn(query)`                        | recall per turn                |
| `on_session_switch(…)`          | `reset_session()` + `on_session_start()`| resumed / forked sessions      |
| `get_tool_schemas()` / `handle_tool_call()` | `get_preferences`, `recall`, `remember`, `supersede` | MCP tool surface |
| `on_memory_write(action, target, content, metadata)` | KBServer `remember` / `supersede` / `request_delete` | Hermes memory writes (incl. background review) mirrored with provenance |

`remember` / `supersede` are two-step: without `confirmed: true` the tool
returns the proposal and saves nothing. Writes are refused when Hermes
initializes the provider with `agent_context` other than `primary`
(cron, subagent, flush).

`on_memory_write` mirrors Hermes's own memory writes (target `memory` -> `fact`,
`user` -> `preference`) through the KB single writer, with provenance
(`source` = write origin / tool, `session_id`, `card`, `round`, `model`).
`add` skips exact duplicates, `replace` supersedes the previously mirrored
entry, `remove` only files a request in the KB approval queue. A failing
mirror is logged and never breaks Hermes's own write.

## Activity journal and Plugins page (factory-93)

The provider appends one JSON line per recall (`session_start` preferences, per-turn
`prefetch`: which entries were injected), write (`remember` / `supersede` with the
`confirmed` flag and status; mirrored Hermes writes as `mirror-add/replace/remove`) and
refusal (agent context + reason) to `$HERMES_HOME/garvis-memory/activity.jsonl`
(`GARVIS_ACTIVITY_LOG` overrides). No entry content and no query text; dir 0700, file
0600, one rotation to `.1` at 2 MB; failures are swallowed. The read-only dashboard page
`/garvis-memory` reads it (see `docs/memory-dashboard.md`).

`get_config_schema()` returns read-only status fields for the Plugins page; `save_config`
writes nothing.

## Backfill: import existing Hermes memories (factory-83b)

`on_memory_write` only mirrors NEW writes. Run the backfill once, after the provider
is installed and live, to bring what Hermes already holds into garvis.

- Code: `factory/memory/hermes_backfill.py`; CLI: `ops/hermes/memory-backfill.py`.
- Sources (read-only, never modified or disabled): `~/.hermes/memories/MEMORY.md`
  (-> `fact`), `USER.md` (-> `preference`), and the same two built-in stores under
  every `~/.hermes/profiles/<name>/memories/`. Entries are split on Hermes's `\n§\n`
  delimiter exactly like `MemoryStore._parse_entries`.
- Export: source files are backed up first (byte-verified) to
  `state/memory/exports/hermes-memory-<ts>.sources/`, then the snapshot
  `state/memory/exports/hermes-memory-<ts>.json` is written (dirs 0700, files 0600;
  `state/memory/` is gitignored).
- Import: one `KBServer.remember` per entry (the KB single writer: lock + one git
  commit per entry), author and provenance `source=hermes-backfill`, plus
  `export_id`, `hermes_store`, `content_sha256`. Filenames use the same
  `hermes-<target>-<sha12>` scheme as `on_memory_write`, so an entry already mirrored
  live is a duplicate. Exact duplicates (same name, or same whitespace-normalized
  content already in that memory type, or repeated in the export) are skipped, so
  re-running is a no-op.
- Class P refusal: the KB is already a class-P store, so here "class-P content" means
  content that must not be kept in memory at all — private keys, cloud/API tokens,
  `password:`/`api key=`-style credentials, SSNs, Luhn-valid card numbers, and
  entries Hermes itself replaced with `[BLOCKED: …]`. They are refused at export (the
  snapshot keeps only hash + reason) and re-checked at import; counted under
  `refused_class_p`, never written.
- Verify: a sample (default 5) of the imported entries is queried through
  `MemoryProvider.on_turn` with limit 5 — the exact call the plugin's `prefetch()`
  makes — and each must come back. The run also checks the source files' sha256
  is unchanged.
- Report: `state/memory/backfill-report.json` — counts (`exported`, `imported`,
  `skipped_duplicate`, `refused_class_p`, `errors`) total and per store, refusal
  reasons, imported filenames, recall result, backup paths. No entry content.

```sh
cd ~/code/local-llm-software-factory
PY=~/.venvs/factory/bin/python
$PY ops/hermes/memory-backfill.py run --dry-run   # counts only; writes nothing
$PY ops/hermes/memory-backfill.py run             # export + import + verify + report
$PY ops/hermes/memory-backfill.py run             # re-run: everything skipped_duplicate
```

Exit codes: 0 ok, 1 error (KB/flag/path, or any entry failed), 2 verification
failed (a sampled entry not recalled, or a source file changed during the run).
`--snapshot FILE` imports an earlier export instead of exporting again.

Rollback (removes ONLY entries whose provenance `source` is `hermes-backfill`, in one
KB commit through `KBServer.remove_by_source`; files are restored if the commit fails;
entries mirrored live or written by hand stay):

```sh
$PY ops/hermes/memory-backfill.py rollback --dry-run   # list what would go
$PY ops/hermes/memory-backfill.py rollback
```

If Hermes later replaced a backfilled entry, the live mirror's `_vN` version (other
source) stays after rollback and is still recalled.

## Install (operator, from the main checkout, factory idle)

```sh
cd ~/code/local-llm-software-factory
bash ops/hermes/memory-provider-recall-check.sh before     # baseline report
bash ops/hermes/install-memory-provider.sh install --dry-run
bash ops/hermes/install-memory-provider.sh install
# restart the Hermes gateway only when idle and drained, then:
hermes memory status      # Provider: garvis, Status: available ✓,
                          # Built-in MEMORY.md / USER.md still enabled ✓
bash ops/hermes/memory-provider-recall-check.sh after      # compare with the baseline
python3 ops/hermes/apply-skill-memory-provider.py          # skill steps (backs up first)
```

What install does (idempotent; same plugin source => "Nothing to do"):
1. Copies the plugin to `~/.hermes/plugins/garvis/` (staged then swapped; a copy
   error aborts before config or `.env` change).
2. Backs up `config.yaml` to `~/.hermes/plugins/.garvis-backup/` and records the
   backup path, its md5, the post-install md5 and the previous `provider:` line in the
   marker `~/.hermes/plugins/garvis/.garvis-installed` (written last).
3. Sets `memory.provider: garvis` with a one-line edit (comments, ordering and
   `memory_enabled` / `user_profile_enabled` untouched).
4. Backs up `.env` (mode 600) and writes the managed GARVIS block (values never printed
   except the paths above).

A re-install after the plugin source changes keeps the FIRST install's backup, so
rollback still returns to the pre-garvis config.

## Rollback

```sh
bash ops/hermes/install-memory-provider.sh uninstall
# restart the gateway only when idle and drained, then:
hermes memory status      # Provider: (none — built-in only)
```

Uninstall restores the md5-verified pre-install `config.yaml` only if the live file
is unchanged since install; otherwise it reverts just the `memory.provider` line and
keeps later edits. It removes the managed `.env` block and the plugin directory.
Run it if the after-report shows materially worse latency or recall, or garvis errors
appear in `~/.hermes/logs/gateway.error.log`. `install-memory-provider.sh status`
shows the current state.
