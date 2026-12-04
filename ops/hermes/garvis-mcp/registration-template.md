# garvis-mcp — MCP registration template (proposed patch)
#
# This file is a PROPOSED PATCH — it is NOT applied to any live ~/.hermes
# configuration.  It documents the exact changes that would register the
# garvis MCP server and its tools (get_preferences, recall, remember,
# supersede) in Hermes when the feature flag `kb_sweep` is set to `on`.
#
# Feature flag: kb_sweep (default: off; renamed in factory-56b)
# Hermes/personal-agent owned — not a factory-job dependency (ops/hermes/HERMES-OWNED.md).
# Rollback: set flag to off, or remove the cron job (wrapper moved to backup).
#
# NOTE: The MCP server module (factory.memory.garvis_mcp) is deferred to
# a future card.  This template documents the intended registration but
# cannot be applied until the server module exists.
#
# ────────────────────────────────────────────────────────────────────────
# 1. MCP server registration (proposed addition to ~/.hermes/config.yaml)
# ────────────────────────────────────────────────────────────────────────
#
#   mcp_servers:
#     garvis:
#       command: "python"
#       args:
#         - "-m"
#         - "factory.memory.garvis_mcp"
#       env:
#         GARVIS_MEMORY_ROOT: "~/code/garvis-memory"
#         FACTORY_FLAGS_PATH: "~/code/local-llm-software-factory/config/factory-flags.yaml"
#
# ────────────────────────────────────────────────────────────────────────
# 2. Skill registration (proposed addition to ~/.hermes/skills.yaml)
# ────────────────────────────────────────────────────────────────────────
#
#   skills:
#     - name: garvis
#       path: "~/code/local-llm-software-factory/ops/hermes/skills/garvis/SKILL.md"
#       mcp_server: garvis
#
# ────────────────────────────────────────────────────────────────────────
# 3. Cron job (proposed — placed in backup, not active)
# ────────────────────────────────────────────────────────────────────────
#
# `hermes cron create` (verified against `hermes cron create --help`):
#   --script must name a script under ~/.hermes/scripts/, and no arguments
#   are passed to it; --no-agent delivers the script's stdout verbatim
#   (empty stdout = silent).  So the sweep mode is chosen by which wrapper
#   is installed.  First deployment — dry-run wrapper:
#
#   cp ops/hermes/garvis-mcp/garvis-sweep-cron-dryrun.sh ~/.hermes/scripts/
#   hermes cron create 1h \
#     --name "garvis-sweep" \
#     --no-agent \
#     --script "garvis-sweep-cron-dryrun.sh" \
#     --deliver local
#
# After validating the dry-run log (~/.hermes/logs/garvis-sweep.log),
# replace the job with the live wrapper:
#
#   cp ops/hermes/garvis-mcp/garvis-sweep-cron-live.sh ~/.hermes/scripts/
#   hermes cron create 1h \
#     --name "garvis-sweep" \
#     --no-agent \
#     --script "garvis-sweep-cron-live.sh" \
#     --deliver local
#
# The digest (counts only) is the job's stdout, delivered to --deliver.
# Rollback: set the feature flag to off (the script exits 0 silently), or
# remove the cron job (move the wrapper out of ~/.hermes/scripts/ to a
# backup location).
#
# Approving deletes/notifications (offline queue, outside the memory repo):
#
#   ls ~/.hermes/garvis-approval-queue/pending/        # one JSON per request
#   cat ~/.hermes/garvis-approval-queue/pending/<id>.json
#   touch ~/.hermes/garvis-approval-queue/approved/<id> # approve that request
#
# Each stale entry gets two requests: action "delete" and action "notify".
# Approve the notify too if you want a notification line in the digest.
# Approvals are single-use and bound to the file's content hash.
#
# ────────────────────────────────────────────────────────────────────────
# 4. Feature flag (config/factory-flags.yaml)
# ────────────────────────────────────────────────────────────────────────
#
#   kb_sweep: off    # off|on  (default off)
#
# ────────────────────────────────────────────────────────────────────────
# 5. Memory types (git-backed Markdown KB)
# ────────────────────────────────────────────────────────────────────────
#
#   ~/code/garvis-memory/
#     policy/       — rules & constraints (exact retrieval)
#     preference/   — user preferences (exact retrieval)
#     fact/         — factual knowledge (exact retrieval)
#     episodic/     — life events / interactions (exact retrieval)
#     trace/        — reasoning traces (exact retrieval)
#
#   Every file is a transaction; every git commit is a transaction.
#   Personal data never leaves the local machine.
