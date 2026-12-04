#!/bin/bash
# verify-install.sh — report which docs/SETUP.md sections are installed on this machine (factory-113).
#
# Usage: bash ops/setup/verify-install.sh [--online] [--require-model]
#
# Prints one line per SETUP section:   §<n> <title>: PASS|FAIL|SKIP — <detail>
# followed by indented detail lines for each check in that section.
#
# Required sections: §1 prerequisites, §2 clone/Brewfile/venv, §4 Hermes, §5 factory scripts.
# Optional sections: §3 model endpoint (SKIP when not probed, not configured or not reachable; a small machine or
#                    test VM cannot serve the model) and §6.2 frontier CLI (SKIP when none is chosen).
# Exit 0 only when every required section passes. Exit 1 otherwise; exit 2 on a usage error.
#
# Read-only: installs nothing, starts or stops nothing, changes no config, prints no secrets.
# No network calls unless --online is given; --online only probes the configured model endpoint's /models URL.
# --require-model makes §3 a required section (FAIL instead of SKIP when the endpoint is not reachable).
#
# Environment overrides (tests use these): HERMES_BIN (default ~/.hermes/hermes-agent/venv/bin/hermes),
# FACTORY_REPO (default ~/code/local-llm-software-factory), FACTORY_PY (default ~/.venvs/factory/bin/python).
# Bash 3.2 compatible (macOS /bin/bash).

set -u

usage() {
  cat <<'EOF'
Usage: bash ops/setup/verify-install.sh [--online] [--require-model]

Checks each docs/SETUP.md section's verify lines and prints PASS/FAIL/SKIP per section:
  §1   Prerequisites: Command Line Tools, Homebrew, gh, git, python3.14   (required)
  §2   Clone, Brewfile, factory venv imports                             (required)
  §3   Model endpoint (only probed with --online; SKIP if absent)        (optional)
  §4   Hermes: binary + version, gateway status, the 4 factory crons     (required)
  §5   Factory scripts installed under ~/.hermes                         (required)
  §6.2 Frontier CLI choice (SKIP when none is chosen)                    (optional)

  --online         probe the configured model endpoint (the only network call)
  --require-model  treat §3 as required (FAIL when the endpoint is not reachable)

Exit 0 when every required section passes, 1 otherwise, 2 on a usage error.
EOF
}

ONLINE=0
REQUIRE_MODEL=0
for arg in "$@"; do
  case "$arg" in
    --online) ONLINE=1 ;;
    --require-model) REQUIRE_MODEL=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "verify-install: unknown option: $arg" >&2; usage >&2; exit 2 ;;
  esac
done

REPO="${FACTORY_REPO:-$HOME/code/local-llm-software-factory}"
HERMES_BIN="${HERMES_BIN:-$HOME/.hermes/hermes-agent/venv/bin/hermes}"
FACTORY_PY="${FACTORY_PY:-$HOME/.venvs/factory/bin/python}"
HERMES_HOME_DIR="$HOME/.hermes"
# brew must not reach the network while checking (it auto-updates by default). Only `brew --version` and
# `brew list` are run: both read the local prefix/Cellar. `brew bundle check` is NOT used, because it resolves
# formulae (which may refresh the API cache or, with HOMEBREW_NO_INSTALL_FROM_API, clone homebrew/core).
export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_ANALYTICS=1

REQUIRED_FAILED=0
PASS_N=0
FAIL_N=0
SKIP_N=0
MODEL_OK=0
FRONTIER_OK=0

# Per-section accumulators.
_sec_fail=0
_sec_details=""

_begin() { _sec_fail=0; _sec_details=""; }
_ok()    { _sec_details="${_sec_details}    ok   $1
"; }
_bad()   { _sec_fail=1; _sec_details="${_sec_details}    FAIL $1
"; }

# _end <id> <title> <required:1|0> [skip-reason]
_end() {
  local id="$1" title="$2" required="$3" skip="${4:-}" result summary
  if [ -n "$skip" ]; then
    result=SKIP; summary="$skip"; SKIP_N=$((SKIP_N + 1))
  elif [ "$_sec_fail" -eq 0 ]; then
    result=PASS; summary="all checks passed"; PASS_N=$((PASS_N + 1))
  else
    result=FAIL; summary="see failed checks below"; FAIL_N=$((FAIL_N + 1))
    [ "$required" -eq 1 ] && REQUIRED_FAILED=1
  fi
  [ "$required" -eq 1 ] || title="$title (optional)"
  printf '%s %s: %s — %s\n' "$id" "$title" "$result" "$summary"
  [ -n "$_sec_details" ] && printf '%s' "$_sec_details"
  return 0
}

# ---------------------------------------------------------------- §1 Prerequisites
check_s1() {
  _begin
  local clt
  if clt=$(xcode-select -p 2>/dev/null) && [ -n "$clt" ] && [ -d "$clt" ]; then
    _ok "Command Line Tools: $clt"
  else
    _bad "Command Line Tools: xcode-select -p found none (SETUP §1.1 step 1)"
  fi
  if command -v brew >/dev/null 2>&1 && brew --version 2>/dev/null | head -1 | grep -q '^Homebrew'; then
    _ok "Homebrew: $(brew --version 2>/dev/null | head -1)"
  else
    _bad "Homebrew: brew not found on PATH (SETUP §1.1 step 2)"
  fi
  local t
  for t in gh git python3.14; do
    if command -v "$t" >/dev/null 2>&1; then _ok "$t: $(command -v "$t")"
    else _bad "$t: not found on PATH (SETUP §1.1 step 3)"; fi
  done
  _end "§1" "Prerequisites" 1
}

# ---------------------------------------------------------------- §2 Clone, Brewfile, venv
check_s2() {
  _begin
  if [ -d "$REPO" ] && git -C "$REPO" rev-parse --git-dir >/dev/null 2>&1; then
    _ok "clone: $REPO"
  else
    _bad "clone: $REPO is not a git checkout (SETUP §2 step 5)"
  fi
  if [ -f "$REPO/ops/Brewfile" ]; then
    if command -v brew >/dev/null 2>&1; then
      # Compare Brewfile names with what is installed locally (reads the Cellar/Caskroom only; no network).
      local formulae casks kind name want missing="" n=0
      formulae=$(brew list --formula -1 2>/dev/null)
      casks=$(brew list --cask -1 2>/dev/null)
      while read -r kind name; do
        name=${name#\"}; name=${name%%\"*}; name=${name##*/}
        [ -n "$name" ] || continue
        n=$((n + 1))
        if [ "$kind" = cask ]; then want="$casks"; else want="$formulae"; fi
        printf '%s\n' "$want" | grep -qxF "$name" || missing="$missing $name"
      done <<EOF
$(grep -E '^[[:space:]]*(brew|cask)[[:space:]]+"' "$REPO/ops/Brewfile" | sed -E 's/^[[:space:]]*//')
EOF
      if [ -z "$missing" ]; then
        _ok "Brewfile: all $n brew/cask entries installed (brew list)"
      else
        _bad "Brewfile: not installed:$missing (SETUP §2 step 6)"
      fi
    else
      _bad "Brewfile: brew not found on PATH (SETUP §2 step 6)"
    fi
  else
    _bad "Brewfile: $REPO/ops/Brewfile missing"
  fi
  if [ -x "$FACTORY_PY" ]; then
    if "$FACTORY_PY" -c 'import strands, yaml, pytest' >/dev/null 2>&1; then
      _ok "venv: $FACTORY_PY imports strands, yaml, pytest"
    else
      _bad "venv: import strands, yaml, pytest failed (SETUP §2 step 7)"
    fi
  else
    _bad "venv: $FACTORY_PY not found (SETUP §2 step 7)"
  fi
  _end "§2" "Clone, Brewfile, venv" 1
}

# Print the active endpoint's base_url from config/model-endpoints.yaml (empty when not configured).
model_base_url() {
  local f="$REPO/config/model-endpoints.yaml"
  [ -f "$f" ] || return 0
  awk '
    /^MODEL_ENDPOINT:/ { active=$2; gsub(/["'\'']/, "", active); next }
    /^endpoints:/ { inside=1; next }
    inside && /^  [A-Za-z0-9_.-]+:[[:space:]]*$/ { cur=$1; sub(/:$/, "", cur); next }
    inside && active != "" && cur == active && /^    base_url:/ { u=$2; gsub(/["'\'']/, "", u); print u; exit }
  ' "$f"
}

# ---------------------------------------------------------------- §3 Model endpoint
check_s3() {
  _begin
  local req="$REQUIRE_MODEL" url
  url=$(model_base_url)
  if [ -z "$url" ]; then
    if [ "$req" -eq 1 ]; then
      _bad "model endpoint not configured in config/model-endpoints.yaml"
      _end "§3" "Model endpoint" 1
    else
      _end "§3" "Model endpoint" 0 "not configured (no active endpoint in config/model-endpoints.yaml)"
    fi
    return
  fi
  if [ "$ONLINE" -ne 1 ]; then
    if [ "$req" -eq 1 ]; then
      _bad "endpoint $url not probed: --require-model needs --online"
      _end "§3" "Model endpoint" 1
    else
      _end "§3" "Model endpoint" 0 "not probed ($url); run with --online to check it"
    fi
    return
  fi
  if command -v curl >/dev/null 2>&1 && curl -sf -m 5 "${url%/}/models" 2>/dev/null | grep -q '"data"'; then
    MODEL_OK=1
    _ok "endpoint $url answers /models"
    _end "§3" "Model endpoint" "$req"
  elif [ "$req" -eq 1 ]; then
    _bad "endpoint $url not reachable (SETUP §3)"
    _end "§3" "Model endpoint" 1
  else
    _end "§3" "Model endpoint" 0 "no model reachable at $url (expected on a small machine or test VM)"
  fi
}

# ---------------------------------------------------------------- §4 Hermes
check_s4() {
  _begin
  if [ -x "$HERMES_BIN" ]; then
    local ver
    ver=$("$HERMES_BIN" --version 2>/dev/null | head -1)
    if [ -n "$ver" ]; then _ok "hermes: $ver"
    else _bad "hermes: $HERMES_BIN --version printed nothing"; fi

    # The free-text `hermes gateway status` wording is not pinned, so every result names the rule that decided
    # it. When the text is not recognised, fall back to the launchd job state (label ai.hermes.gateway, SETUP §4.2;
    # `launchctl print` is read-only).
    local gs first hit lc
    gs=$("$HERMES_BIN" gateway status 2>&1 | head -5)
    first=$(printf '%s\n' "$gs" | grep -v '^[[:space:]]*$' | head -1)
    if hit=$(printf '%s\n' "$gs" | grep -oiE 'unloaded|not (running|loaded|installed|active)|stopped|inactive' | head -1) \
        && [ -n "$hit" ]; then
      _bad "gateway: \"$first\" [matched negative pattern '$hit'] (SETUP §4.2)"
    elif hit=$(printf '%s\n' "$gs" | grep -oiE 'running|loaded|active' | head -1) && [ -n "$hit" ]; then
      _ok "gateway: \"$first\" [matched '$hit']"
    elif command -v launchctl >/dev/null 2>&1 \
        && lc=$(launchctl print "gui/$(id -u)/ai.hermes.gateway" 2>/dev/null) \
        && printf '%s\n' "$lc" | grep -qE '^[[:space:]]*state = running'; then
      _ok "gateway: launchctl gui/$(id -u)/ai.hermes.gateway state = running [status text not recognised: \"$first\"]"
    else
      _bad "gateway: status not recognised (\"$first\") and launchd job ai.hermes.gateway not running (SETUP §4.2)"
    fi

    local crons c missing=""
    crons=$("$HERMES_BIN" cron list 2>/dev/null)
    for c in factory-kanban-orchestrator factory-status-reaper factory-requests factory-retro; do
      printf '%s\n' "$crons" | grep -qE "(^|[^A-Za-z0-9_-])${c}([^A-Za-z0-9_-]|$)" || missing="$missing $c"
    done
    if [ -z "$missing" ]; then _ok "crons: all 4 factory crons present"
    else _bad "crons: missing:$missing (SETUP §4.4)"; fi
  else
    _bad "hermes: $HERMES_BIN not found (SETUP §4.1)"
    _bad "gateway: not checked without the hermes binary"
    _bad "crons: not checked without the hermes binary"
  fi
  _end "§4" "Hermes" 1
}

# ---------------------------------------------------------------- §5 Factory scripts
check_s5() {
  _begin
  local f missing="" n=0
  for f in lib/toolchain.sh scripts/factory-job.sh scripts/factory-status-reaper.sh scripts/new-round.sh \
           bin/new-round.sh bin/factory-merge-pr.sh bin/factory-review-merge-gate.sh bin/factory-report.sh \
           bin/factory-boot-recover.sh bin/factory-wait-for-idle-then.sh bin/factory-detach.sh \
           bin/factory-run-round.sh bin/factory-memgate.sh bin/factory-runtime-cap.py; do
    n=$((n + 1))
    [ -f "$HERMES_HOME_DIR/$f" ] || missing="$missing ~/.hermes/$f"
  done
  if [ -z "$missing" ]; then _ok "all $n files from the ops/install.sh FILES table are installed"
  else _bad "missing:$missing (SETUP §5)"; fi
  _end "§5" "Factory scripts" 1
}

# ---------------------------------------------------------------- §6.2 Frontier CLI
check_s62() {
  _begin
  local all out line found=0
  if [ ! -x "$FACTORY_PY" ] || [ ! -d "$REPO/factory" ]; then
    _end "§6.2" "Frontier CLI" 0 "status unavailable (no venv or checkout)"
    return
  fi
  # Reads config only; never probes sign-in (factory.runner.frontier_cli.status_lines). The first line says
  # which CLIs are chosen; one "frontier CLI <name>: binary found|binary not found" line follows per CLI.
  all=$(cd "$REPO" && PYTHONPATH="$REPO" "$FACTORY_PY" -m factory.runner.frontier_cli status 2>/dev/null)
  out=$(printf '%s\n' "$all" | head -1)
  if [ -z "$out" ]; then
    _end "§6.2" "Frontier CLI" 0 "status unavailable"
    return
  fi
  if printf '%s' "$out" | grep -q 'none configured'; then
    _end "§6.2" "Frontier CLI" 0 "$out"
    return
  fi
  _ok "$out"
  while IFS= read -r line; do
    case "$line" in
      "frontier CLI "*": binary found"*) found=1; _ok "${line%%;*}" ;;
      "frontier CLI "*": binary not found"*|"frontier CLI "*": unknown adapter"*) _bad "${line%%;*}" ;;
    esac
  done <<EOF
$all
EOF
  if [ "$found" -eq 1 ]; then
    FRONTIER_OK=1
    _sec_fail=0
    _end "§6.2" "Frontier CLI" 0
  else
    _sec_fail=1
    _end "§6.2" "Frontier CLI" 0
  fi
}

check_s1
check_s2
check_s3
check_s4
check_s5
check_s62

echo
if [ "$MODEL_OK" -eq 1 ] || [ "$FRONTIER_OK" -eq 1 ]; then
  echo "End-to-end card: an engine is available (model endpoint or opted-in frontier CLI)."
else
  echo "End-to-end card: not possible here yet. It needs a reachable model endpoint (§3) or an opted-in frontier CLI (§6.2)."
fi
echo "Summary: PASS=$PASS_N FAIL=$FAIL_N SKIP=$SKIP_N"
if [ "$REQUIRED_FAILED" -eq 0 ]; then
  echo "Result: all required sections passed."
  exit 0
fi
echo "Result: a required section failed."
exit 1
