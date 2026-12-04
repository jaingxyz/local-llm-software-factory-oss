#!/bin/bash
# ops/lib/model_choice.sh — installer model choice (factory-130), sourced by ops/install.sh.
# Choice tokens: qwen35b (default) | inkling2mini | small. The id and context window come from
# factory/model/served.py (python -m factory.model.served choice <token>), never from this file.
# The result goes to $HOME/.hermes/factory-model.env as FACTORY_MODEL_ID / FACTORY_MODEL_CONTEXT.

MODEL_CHOICE_DEFAULT="qwen35b"

# model_choice_pick [FLAG]: the --model value if given, else $FACTORY_MODEL_CHOICE, else a
# numbered prompt on a TTY (Enter = default), else qwen35b. Prints the token; returns non-zero
# on an invalid prompt answer.
model_choice_pick() {
  local c="${1:-}"
  if [ -n "$c" ]; then echo "$c"; return 0; fi
  if [ -n "${FACTORY_MODEL_CHOICE:-}" ]; then echo "$FACTORY_MODEL_CHOICE"; return 0; fi
  if [ -t 0 ]; then
    { echo "Model choice:"
      echo "  1) Qwen 35B (default)"
      echo "  2) Inkling 2 Mini"
      echo "  3) Small low-memory model"
    } >&2
    local answer
    read -r -p "Choice [1]: " answer >&2
    case "$answer" in
      ""|1) echo "qwen35b" ;;
      2) echo "inkling2mini" ;;
      3) echo "small" ;;
      *) echo "invalid model choice: $answer (expected 1, 2, 3 or Enter)" >&2; return 1 ;;
    esac
    return
  fi
  echo "$MODEL_CHOICE_DEFAULT"
}

# model_choice_lookup PYTHON REPO_ROOT TOKEN: prints "<model id> <context>" (non-zero on failure).
model_choice_lookup() {
  PYTHONPATH="$2${PYTHONPATH:+:$PYTHONPATH}" "$1" -m factory.model.served choice "$3"
}

# model_choice_write FILE MODEL_ID CONTEXT: writes the two keys to FILE (via a temp file + mv).
model_choice_write() {
  local file=$1 tmp
  mkdir -p "$(dirname "$file")"
  tmp="$file.tmp.$$"
  if [ -f "$file" ]; then
    grep -vE '^FACTORY_MODEL_(ID|CONTEXT)=' "$file" > "$tmp" || true
  else
    : > "$tmp"
  fi
  printf 'FACTORY_MODEL_ID=%s\nFACTORY_MODEL_CONTEXT=%s\n' "$2" "$3" >> "$tmp"
  mv "$tmp" "$file"
}
