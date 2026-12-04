# Hermes / personal-agent owned ops (not factory-job dependencies)

The software factory builds and ships with builtin memory only
(factory-56a: `memory_provider: builtin`, `personal_memory: off`,
`kb_sweep: off`). The personal agent and Hermes are separate agents from the
factory. Nothing below is called by `ops/hermes/factory-job.sh`, and none of
it is a factory feature.

These files still live in this repo **temporarily** because moving them is a
Hermes packaging job, not a factory card (factory-56b). They keep their
original names because those names are wired into live Hermes state
(`$HERMES_HOME/plugins/garvis/`, `memory.provider: garvis`, cron job names,
`GARVIS_*` env vars) — renaming them here would break Hermes learning.

| Path | What it is | Owner |
|------|------------|-------|
| `ops/hermes/memory-provider/` | Hermes memory-provider plugin (provider id `garvis`); delegates to `factory.memory.provider` only when `memory_provider: kb` | Hermes |
| `ops/hermes/install-memory-provider.sh`, `ops/hermes/install-garvis-memory-plugin.sh`, `ops/hermes/apply-skill-memory-provider.py`, `ops/hermes/memory-provider-recall-check.sh`, `ops/hermes/memory-backfill.py` | Install / check / backfill tooling for that plugin | Hermes |
| `ops/hermes/plugins/garvis-memory-dashboard/`, `ops/hermes/apply-skill-garvis-dashboard.py` | Hermes dashboard page for the KB plugin | Hermes |
| `ops/hermes/garvis-sweep.sh`, `ops/hermes/garvis-mcp/` | KB sweep cron + MCP registration template (flag `kb_sweep`) | personal agent |
| `ops/hermes/skills/garvis/` | Personal-agent Hermes skill (local-only, class P) | personal agent |
| `ops/memory/enable-memory.sh`, `ops/memory/disable-memory.sh` | Switch Hermes onto / off the KB provider | Hermes |
| `ops/memory/*dreaming*` | Nightly dreaming job over the KB (`factory.memory.dreaming`) | personal agent |

The external KB directory is located via `$KB_MEMORY_ROOT` (older name still
honoured); its default path and the other external names live in
`factory/external_names.py`, the only file under `factory/` allowed to spell
them (`tests/test_no_personal_agent_names.py`).

## Punch-list (future Hermes-side card, not factory)

1. Move the rows above into a Hermes/personal-agent owned repo or
   `$HERMES_HOME`-managed package; leave a one-line pointer here.
2. If the plugin is renamed there, migrate `memory.provider`, the plugin dir
   and the `GARVIS_*` env block in `$HERMES_HOME` in the same change.
3. After that, drop the legacy names from `factory/external_names.py`
   (legacy env var, legacy `memory_provider` value) and from
   `ops/lib/toolchain.sh`.
4. factory-56b: the core now reports mode `kb` (the older flag value is read
   as `kb`). A plugin copy installed before 56b only accepts the older mode,
   so reinstall it (`install-memory-provider.sh install`) before switching
   `memory_provider` off `builtin` again. Live value is `builtin`, so nothing
   changes today.
5. When the legacy interpreter env var is dropped from `ops/lib/toolchain.sh`
   (item 3), also drop it from the comments and "no usable python3" error
   messages in `ops/hermes/new-round.sh`, `ops/hermes/factory-boot-recover.sh`,
   `ops/install.sh`, `ops/setup/{agy-review,kb-init,langfuse,launchagents}.sh`
   and `ops/tuning/promote-adapter.sh`. The two scripts `factory-job.sh`
   calls directly (`factory-merge-pr.sh`, `factory-report.sh`) are already
   clean and guarded by `tests/test_no_personal_agent_names.py`.
6. `ops/tuning/promote-adapter.sh`, `ops/tuning/rollback-adapter.sh` and
   `ops/setup/kb-init.sh` still default to the legacy KB env var / hardcoded
   external directory rather than `$KB_MEMORY_ROOT`. They work today (the
   tuning job exports both names); switch them to
   `${KB_MEMORY_ROOT:-${<legacy>:-<default>}}` when the tuning/KB ops move.

## Behaviour note (factory-56b)

The KB root is resolved by `kb_root_from_env()` in `factory/external_names.py`:
`$KB_MEMORY_ROOT` first, then the legacy env var, then the default directory.
Before 56b the dreaming job, LoRA job, `loop_progress` and `PersonalMemory`
read only the legacy env var. If an environment sets **both** to different
paths, those jobs now follow `$KB_MEMORY_ROOT`. No live environment sets
`KB_MEMORY_ROOT` today, so the resolved path is unchanged.
