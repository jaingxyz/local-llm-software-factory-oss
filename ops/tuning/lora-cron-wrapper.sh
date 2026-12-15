#!/bin/bash
# lora-cron-wrapper.sh — Hermes cron entry point for lora-cron.sh
# (qwen-lora-weekly, cron 16583f8854d4).  `hermes cron create --script` only
# accepts bare scripts under ~/.hermes/scripts/ and passes no arguments:
#
#   cp ops/tuning/lora-cron-wrapper.sh ~/.hermes/scripts/
#
# With --no-agent, Hermes delivers this script's stdout verbatim.
#
# Dry-run (no training, no promotion):  LORA_DRY_RUN=1 bash lora-cron-wrapper.sh
#
# Eval-only (factory-100; evaluate an already-trained adapter, no training):
#   LORA_EVAL_ONLY=adapter-20261127-1 bash lora-cron-wrapper.sh
#   (same as: bash ops/tuning/lora-cron.sh --eval-only adapter-20261127-1)
# Same idle check (ignores only this run), pause, margin, standing approval
# and auto-rollback as the weekly run.  Run it only when the factory is idle.
#
# FACTORY_LORA_STANDING_APPROVAL: the maintainer approved first LoRA promotion as
# standing on 26 Nov 2026 11:05 AM PT (factory-54; earlier L4 note 16 Nov
# 2026 10:16-10:17 PM PST via factory-66).  Promotion still requires a
# recorded eval that beats the base model by PROMOTION_MARGIN (0.05), and
# auto-rollback on regression, a failed health check or a failed chat smoke
# check.  Set to 0 for report only (evaluate and report, never promote).
# Every run ends with one check-in.  Training gate is MIN_PAIRS (133).
set -euo pipefail
FACTORY_ROOT="${FACTORY_ROOT:-$HOME/code/local-llm-software-factory}"
export FACTORY_ROOT
export FACTORY_LORA_STANDING_APPROVAL="${FACTORY_LORA_STANDING_APPROVAL:-1}"
exec bash "$FACTORY_ROOT/ops/tuning/lora-cron.sh" "$@"
