# S6 — Memory on (M2..M5)

**Ownership.** Turning personal memory on is a Hermes / personal-agent
action, not part of factory build/ship. Since factory-56a the factory runs
with builtin memory (`memory_provider: builtin`, `personal_memory: off`,
`kb_sweep: off`), and the enable/disable-memory scripts are listed in
[`ops/hermes/HERMES-OWNED.md`](../ops/hermes/HERMES-OWNED.md) as
Hermes-owned ops that live in this repo only temporarily.

## What "on" means

Enabling personal memory switches five feature flags from their defaults:

| Flag | Before | After | Meaning |
|------|--------|-------|---------|
| `personal_memory` | `off` | `readonly` | PersonalMemory (read-only adapter) is usable |
| `kb_sweep` | `off` | `on` | KB MCP registration + cron sweep active |
| `kb_mcp` | `off` | `on` | KB MCP server (`factory.kb.server`) active |
| `memory_provider` | `builtin` | `kb` | MemoryProvider plugin uses the KB |
| `worker_kb` | `off` | `on` | Worker KB read enabled (cloud engines get skills scanned) |

Memory data is class P — local engines only (strands, hermes).
Cloud engines (agy, cloud) get scanned skills only; no personal data leaves the machine.

## Run order

1. **Update flags** — `config/factory-flags.yaml`.
2. **Run enable-memory.sh** — `ops/memory/enable-memory.sh` (idempotent, safe to rerun).
   - Backs up `~/.hermes/config.yaml` before any edit.
   - Initialises the external KB directory at `$KB_MEMORY_ROOT` (local git repo, no remote).
   - Installs the Hermes KB memory-provider plugin.
   - Edits `~/.hermes/config.yaml` (YAML-aware, round-trip preserving).
   - Registers the personal-agent skill.
   - Installs the KB sweep cron (dry-run wrapper).
   - Prints the exact Hermes restart command.
3. **Restart Hermes** — `hermes gateway restart` (printed by enable-memory.sh).
4. **Validate** — check that Hermes `memory.provider` names the plugin,
   the plugin is installed, and the KB repo exists with no remote.

## Rollback

Run `ops/memory/disable-memory.sh` (also idempotent):

1. Restores `memory.provider: builtin` in `~/.hermes/config.yaml`.
2. Removes the KB MCP server entry from `mcpServers` in config.
3. Removes/pauses the KB sweep cron job.
4. Moves the installed plugin directory under `~/.hermes/plugins/` to a backup dir (never deletes).
5. Prints instructions to set the five flags back to off/default:

```
personal_memory: off
kb_sweep:        off
kb_mcp:          off
memory_provider: builtin
worker_kb:       off
```

The KB repo at `$KB_MEMORY_ROOT` is **never deleted** by either script.

### --restore-backup

`disable-memory.sh --restore-backup <path>` restores from a specific backup file
instead of editing in-place. With no argument, it auto-detects the newest backup.
This is the recommended rollback path when you want to revert to the exact config
state before enablement.

## Warnings

- **Live sweep wrapper:** the live KB sweep cron wrapper (see
  `ops/hermes/HERMES-OWNED.md`) performs real deletes (no dry-run). **Do NOT
  install or run it** until a separate manual step validates the dry-run job.
  It must not be installed until the operator explicitly copies it to
  `~/.hermes/scripts/`.
- **REPO_ROOT in symlinks:** The enable script writes `REPO_ROOT` into the skill
  symlink and the `KB_FLAGS_PATH` and factory-root env vars. The script must
  run from the main checkout (not a detached worktree), because relative paths
  resolve against `$PWD`.

## Files

| File | Purpose |
|------|---------|
| `config/factory-flags.yaml` | The five flags (flipped on 2026-10-30, back to off/builtin in factory-56a) |
| `ops/memory/enable-memory.sh` | Idempotent enablement script |
| `ops/memory/disable-memory.sh` | Idempotent rollback script |
| `tests/test_memory_switch.py` | Tests for both scripts (temp HOME, no real ~/.hermes) |
| `docs/s6-memory-on.md` | This document |

## Costs

$0 (local filesystem operations only).  No personal data is committed to this repository.
