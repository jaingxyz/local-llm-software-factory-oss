# ops/lib/hermes_find.sh — resolve the Hermes Agent CLI (factory-116). Bash; source it, do not execute it.
#
#   . ops/lib/hermes_find.sh
#   hb="$(resolve_hermes_bin)" || { echo "Hermes CLI not found" >&2; exit 1; }
#
# Candidates, in order (the first that is an executable file and answers `--version` wins):
#   1. $HERMES_BIN (caller override, if non-empty)
#   2. $HOME/.hermes/hermes-agent/venv/bin/hermes     (older upstream installer layout, reference host)
#   3. $HOME/.hermes/hermes-agent/.hermes/bin/hermes  (upstream installer, v0.23.5)
#   4. $HOME/.local/bin/hermes                        (v0.23.5 launcher that execs 3)
#   5. command -v hermes                              (anything else on PATH)
# Prints the resolved path and returns 0; returns 1 (nothing printed) when no candidate works.
# hermes_bin_candidates prints the searched paths, one per line (for error messages).
# Installed to ~/.hermes/lib/hermes_find.sh by ops/install.sh, next to toolchain.sh.

[ -n "${_FACTORY_HERMES_FIND_LOADED:-}" ] && return 0
_FACTORY_HERMES_FIND_LOADED=1

hermes_bin_candidates() {
  [ -n "${HERMES_BIN:-}" ] && printf '%s\n' "$HERMES_BIN"
  if [ -n "${HOME:-}" ]; then
    printf '%s\n' "$HOME/.hermes/hermes-agent/venv/bin/hermes" \
      "$HOME/.hermes/hermes-agent/.hermes/bin/hermes" \
      "$HOME/.local/bin/hermes"
  fi
  command -v hermes 2>/dev/null || true
}

resolve_hermes_bin() {
  local c
  while IFS= read -r c; do
    [ -n "$c" ] && [ -f "$c" ] && [ -x "$c" ] || continue
    if "$c" --version </dev/null >/dev/null 2>&1; then
      printf '%s\n' "$c"
      return 0
    fi
  done < <(hermes_bin_candidates)
  return 1
}
