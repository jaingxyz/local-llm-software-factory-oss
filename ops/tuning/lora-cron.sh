#!/bin/bash
# ops/tuning/lora-cron.sh — Weekly QLoRA fine-tuning cron job for Qwen.
#
# Usage: bash ops/tuning/lora-cron.sh [--dry-run]
#        LORA_DRY_RUN=1 bash ops/tuning/lora-cron.sh
#        bash ops/tuning/lora-cron.sh --eval-only <adapter-id>
#        LORA_EVAL_ONLY=<adapter-id> bash ops/tuning/lora-cron.sh
#
# --eval-only (factory-100) evaluates an adapter that was already trained
# (e.g. adapter-20261127-1): fuse if needed, serve it on the lora-candidate
# port, eval vs whatever :8000 serves, record the eval, and promote only if
# it beats the baseline by PROMOTION_MARGIN (0.05) under the standing
# approval, with auto-rollback.  No training, no pair-count gate, :8000 is
# never stopped.  Exit 0 evaluated, 1 bad id / missing weights / error,
# 2 factory busy.
#
# Idle gates (factory-100) ignore only this LoRA run (this process tree and
# cron 16583f8854d4 / qwen-lora-weekly).  A nested `hermes cron list` that
# fails is retried, then read from $HERMES_HOME/cron/jobs.json; a live
# factory-job.sh, an fj- cron, a running round status or dreaming still
# blocks.  The collector / factory-job pause is held from training through
# candidate serve / eval and released after the candidate is stopped.
#
# This script is called by Hermes cron (e.g. Sat ~01:00 PT).
# It delegates execution to the job module, which verifies:
#   1. qwen_lora flag is on (config/factory-flags.yaml)
#   2. >= 133 new review/fix pairs since last training
#   3. The factory is idle (no active rounds, no garvis-dreaming)
#
# Otherwise it logs a skip reason and exits 0 (no retry needed).
#
# factory-99: training runs beside the live :8000 server (never stopped or
# unloaded).  The job pauses the metrics collector and factory jobs, then
# runs a GPU pre-flight per config-ladder rung.  The pre-flight fails closed:
# a no-fit or a missing measurement is a clean skip with exit 0.  After a Metal
# OOM it retries the next smaller rung, and it releases the pause on every path.
#
# --dry-run (or LORA_DRY_RUN=1, for the argument-less Hermes wrapper) checks
# the import, the gates, the endpoints and the promotion state, writes a
# report to $HERMES_HOME/handoffs/reports/, and changes nothing: no training,
# no fuse, no serving change, no promotion.  It also reports the GPU fit: the
# :8000 footprint, the ceiling, each rung's estimate, and a FIT / NO FIT verdict.
#
# Hermes runs cron scripts from its own working directory, so `python -m
# factory.tuning.job` must not rely on the cwd: this script cds to the repo
# and puts it on PYTHONPATH (15 Nov 2026: ModuleNotFoundError: factory).
#
# Exit codes: 0 = ran or skipped (no retry), 1 = setup error (repo, Python or
# import), 2 = factory busy (retry later).

set -euo pipefail

# Python/Git resolution: ops/lib/toolchain.sh (FACTORY_PYTHON, GARVIS_VENV_PYTHON, FACTORY_GIT).
_d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _c in "$_d/../lib/toolchain.sh" "$_d/lib/toolchain.sh" "$_d/../ops/lib/toolchain.sh" \
  "${HOME:-}/.hermes/lib/toolchain.sh" "${HOME:-}/code/local-llm-software-factory/ops/lib/toolchain.sh"; do
  [ -f "$_c" ] && . "$_c" && break
done
unset _c
if [ -z "${_FACTORY_TOOLCHAIN_LOADED:-}" ]; then
  echo "$0: toolchain.sh not found" >&2
  exit 1
fi

# The repo that holds the factory package: this script's checkout, else
# $FACTORY_ROOT, else the default clone.
_repo_ok() { [ -n "${1:-}" ] && [ -f "$1/factory/__init__.py" ] && [ -f "$1/factory/tuning/job.py" ]; }
REPO_ROOT=""
for _r in "$(cd "$_d/../.." 2>/dev/null && pwd)" "${FACTORY_ROOT:-}" \
  "${HOME:-}/code/local-llm-software-factory"; do
  if _repo_ok "$_r"; then REPO_ROOT="$_r"; break; fi
done
unset _d _r
if [ -z "$REPO_ROOT" ]; then
  echo "Error: factory repo not found (set FACTORY_ROOT to the local-llm-software-factory checkout)"
  exit 1
fi
cd "$REPO_ROOT"
export PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}"
export FACTORY_ROOT="$REPO_ROOT"

DRY_RUN=0
for _a in "$@"; do [ "$_a" = "--dry-run" ] && DRY_RUN=1; done
case "${LORA_DRY_RUN:-}" in
  1|true|yes|on) [ "$DRY_RUN" = 1 ] || set -- --dry-run "$@"; DRY_RUN=1 ;;
esac
# factory-100: LORA_EVAL_ONLY=<adapter-id> (argument-less wrapper) ==
# --eval-only <adapter-id>.  A dry-run wins; it never evaluates.
if [ "$DRY_RUN" = 0 ] && [ -n "${LORA_EVAL_ONLY:-}" ] && [ "${1:-}" != "--eval-only" ]; then
  set -- --eval-only "$LORA_EVAL_ONLY"
fi

# Resolve flags path if provided via FLAGS_PATH or HERMES_HOME
if [ -z "${FLAGS_PATH:-}" ]; then
    if [ -n "${HERMES_HOME:-}" ] && [ -f "${HERMES_HOME}/factory-flags.yaml" ]; then
        export FLAGS_PATH="${HERMES_HOME}/factory-flags.yaml"
    fi
fi

# Use the configured factory interpreter, not a bare python3 on PATH.
GARVIS_VENV_PYTHON="$(factory_python)" || {
    echo "Skipped: no usable Python (set GARVIS_VENV_PYTHON or FACTORY_PYTHON)"
    exit 1
}

# Fail loudly (exit 1) if the job module still cannot be imported.
if ! _err="$("$GARVIS_VENV_PYTHON" -c 'import factory.tuning.job' 2>&1)"; then
    echo "Error: factory.tuning.job not importable from $REPO_ROOT with $GARVIS_VENV_PYTHON:"
    printf '%s\n' "$_err" | tail -n 3
    exit 1
fi

# Verify mlx_lm imports in the chosen venv before attempting training
# (the dry-run reports it instead of stopping).
# mlx_lm lives in trainer_python when set (a dedicated venv); otherwise the job interpreter.
if TRAINER_PY="$("$GARVIS_VENV_PYTHON" -m factory.tuning.job config get trainer_python)"; then
    TRAINER_PY="${TRAINER_PY:-$GARVIS_VENV_PYTHON}"
elif [ "$DRY_RUN" = 1 ]; then
    echo "warning: trainer_python is missing or unusable; dry-run will report it" >&2
    TRAINER_PY="$GARVIS_VENV_PYTHON"
else
    echo "Skipped: trainer_python is missing or unusable (config/lora.yaml)"
    exit 0
fi
if [ "$DRY_RUN" = 0 ] && ! "$TRAINER_PY" -c "import mlx_lm" >/dev/null 2>&1; then
    echo "Skipped: mlx_lm module not importable in $TRAINER_PY (trainer_python / required for QLoRA fine-tuning)"
    exit 0
fi

# Not exec: the EXIT trap lifts the LORA PAUSE (factory/runner/lora_pause.py) if the job died
# without releasing it (SIGKILL, segfault).  The job's own finally releases it on every other
# path, and a pause held by a live process is never touched.  The job ends every weekly and
# eval-only run with one check-in and a Result line in the LoRA report.
_release_pause() {
    "$GARVIS_VENV_PYTHON" -m factory.runner.lora_pause release-stale >&2 || true
}
trap _release_pause EXIT
rc=0
"$GARVIS_VENV_PYTHON" -m factory.tuning.job "$@" || rc=$?
exit "$rc"
