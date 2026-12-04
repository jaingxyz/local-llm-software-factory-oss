#!/bin/bash
# ops/tuning/setup-lora-venv.sh — Recreate the dedicated LoRA trainer venv.
#
# This venv is only for mlx_lm (lora / fuse / generate). It is not the factory
# test/runtime venv (~/.venvs/factory) and must never be the Rapid-MLX :8000
# env (~/.rapid-mlx-*). PyPI mlx_lm 0.32.2 cannot load inkling2_loop; we install
# mlx-lm from jundot/mlx-lm (the head of ml-explore/mlx-lm#2086) at the pinned
# commit below. PyPI has no release with this architecture yet.
#
# Usage: bash ops/tuning/setup-lora-venv.sh
set -euo pipefail

PIN="de9a97b3080b56a8f8de5846c0562c7a84ffba85"
# The fork that carries PR 2086; the commit is also fetchable from ml-explore/mlx-lm.
GIT_SRC="git+https://github.com/jundot/mlx-lm.git"
VENV="${FACTORY_LORA_VENV:-$HOME/.venvs/factory-lora}"
# Prefer the factory interpreter (already runs mlx on this host); fall back to python3.
if [ -x "${FACTORY_PYTHON:-}" ]; then
  PY="$FACTORY_PYTHON"
elif [ -x "$HOME/.venvs/factory/bin/python" ]; then
  PY="$HOME/.venvs/factory/bin/python"
else
  PY="$(command -v python3)"
fi

case "$(cd "$VENV" 2>/dev/null && pwd -P || echo "$VENV")" in
  *'/.rapid-mlx'*|*/.venvs/factory) echo "Refusing to install into $VENV (factory or Rapid-MLX env)"; exit 2 ;;
esac
mkdir -p "$(dirname "$VENV")"
if [ ! -x "$VENV/bin/python" ]; then
  "$PY" -m venv "$VENV"
fi
"$VENV/bin/pip" install -U pip wheel setuptools
"$VENV/bin/pip" install "mlx-lm @ ${GIT_SRC}@${PIN}"
"$VENV/bin/python" -c "import mlx_lm, importlib; from mlx_lm.utils import MODEL_REMAPPING; mt=MODEL_REMAPPING.get('inkling2_loop','inkling2_loop'); importlib.import_module(f'mlx_lm.models.{mt}'); print('ok', mlx_lm.__version__, 'inkling2_loop ->', mt)"
echo "trainer_python: $VENV/bin/python"
