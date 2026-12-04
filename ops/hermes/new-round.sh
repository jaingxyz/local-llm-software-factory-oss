#!/bin/bash
# new-round.sh — start a new factory card round via Hermes cron one-shot.
# Usage: new-round.sh <card> <engine> <round> [--reviewer agy|claude] [--review-only]
# Writes the wrapper script in ~/.hermes/scripts/ and creates the Hermes cron job.
# factory-63 (docs/runner-wrappers.md): the wrapper only hands the round to factory-detach.sh and exits in ~1s;
# the detached factory-run-round.sh sources ~/.hermes/config/factory-stall.env and execs factory-job.sh.
# Refuses (rc 2) a round the card's runtime round cap does not allow (factory-runtime-cap.py, fail closed).
# Refuses if the card already has a running job or scheduled cron.
set -euo pipefail
export PATH="$PATH:$HOME/.local/bin:/opt/homebrew/bin"
# Python/Git resolution: ops/lib/toolchain.sh (FACTORY_PYTHON, GARVIS_VENV_PYTHON, FACTORY_GIT).
_d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _c in "$_d/../lib/toolchain.sh" "$_d/lib/toolchain.sh" "$_d/../ops/lib/toolchain.sh" \
  "${HOME:-}/.hermes/lib/toolchain.sh" "${HOME:-}/code/local-llm-software-factory/ops/lib/toolchain.sh"; do
  [ -f "$_c" ] && . "$_c" && break
done
unset _d _c
if [ -z "${_FACTORY_TOOLCHAIN_LOADED:-}" ]; then
  echo "$0: toolchain.sh not found" >&2
  exit 1
fi

reviewer="agy"
mode="build"
positionals=()

while [ $# -gt 0 ]; do
  case "$1" in
    --reviewer)
      if [ $# -lt 2 ]; then
        echo "Error: --reviewer requires an argument (agy|claude)" >&2
        exit 2
      fi
      reviewer="$2"
      shift 2
      ;;
    --reviewer=*)
      reviewer="${1#*=}"
      shift
      ;;
    --review-only)
      mode="review-only"
      shift
      ;;
    -h|--help)
      echo "Usage: new-round.sh <card> <engine> <round> [--reviewer agy|claude] [--review-only]"
      exit 0
      ;;
    *)
      positionals+=("$1")
      shift
      ;;
  esac
done

if [ ${#positionals[@]} -lt 3 ]; then
  echo "Usage: new-round.sh <card> <engine> <round> [--reviewer agy|claude] [--review-only]" >&2
  exit 2
fi

card="${positionals[0]}"
engine="${positionals[1]}"
round="${positionals[2]}"

# Validate card name
if ! [[ "$card" =~ ^[a-zA-Z0-9_.-]+$ ]]; then
  echo "Error: invalid card name '$card' (alphanumeric, hyphens, underscores, dots only)" >&2
  exit 2
fi

# Validate engine
case "$engine" in
  agy|hermes|strands|claude) ;;
  *)
    echo "Error: invalid engine '$engine' (allowed: agy, hermes, strands, claude)" >&2
    exit 2
    ;;
esac

# Validate round
if ! [[ "$round" =~ ^[0-9]+$ ]] || [ "$round" -lt 1 ]; then
  echo "Error: round must be a positive integer, got '$round'" >&2
  exit 2
fi

# Validate reviewer
case "$reviewer" in
  agy|claude) ;;
  *)
    echo "Error: invalid reviewer '$reviewer' (allowed: agy, claude)" >&2
    exit 2
    ;;
esac

# Check that hermes is available
if ! command -v hermes >/dev/null 2>&1; then
  echo "Error: 'hermes' command not found on PATH" >&2
  exit 1
fi

# 0. Runtime round-cap gate (same script and semantics as factory-job.sh's entry gate; fail closed)
capgate=""
for c in "$(dirname "${BASH_SOURCE[0]}")/factory-runtime-cap.py" "$HOME/.hermes/bin/factory-runtime-cap.py"; do
  [ -f "$c" ] && { capgate="$c"; break; }
done
PY="$(factory_python)" || { echo "Error: no usable python3 (set FACTORY_PYTHON or GARVIS_VENV_PYTHON)" >&2; exit 1; }
if [ -z "$capgate" ] || ! "$PY" "$capgate" "$HOME/.hermes/handoffs/tasks/$card.md" "$round"; then
  echo "Refusing: round cap gate does not allow $card r$round (gate=${capgate:-missing})" >&2
  exit 2
fi

# 1. Guard against duplicate running jobs
jobs_dir="$HOME/.hermes/handoffs/jobs"
if [ -d "$jobs_dir" ]; then
  for sf in "$jobs_dir/${card}".r*.status; do
    if [ -f "$sf" ] && grep -q "^running" "$sf" 2>/dev/null; then
      echo "Refusing: card '$card' already has a running job ($(basename "$sf"))" >&2
      exit 1
    fi
  done
fi

# 2. Guard against duplicate cron jobs (filter active only, exact card name match)
if ! cron_list=$(hermes cron list 2>&1); then
  echo "Error: failed to query hermes cron list: $cron_list" >&2
  exit 1
fi

if [ -n "$cron_list" ]; then
  has_active_cron=$("$PY" -c '
import sys, re

card = sys.argv[1]
name_pat = re.compile(r"^fj-" + re.escape(card) + r"-r\d+$")
script_pat = re.compile(r"^fj-" + re.escape(card) + r"-(agy|hermes|strands|claude)-r\d+\.sh$")

active = False
found = False

for line in sys.stdin:
    raw = line.strip()
    if not raw:
        continue
    # Job header line, e.g. "8fab333cf253 [active]" or "8fab333cf253 [completed]"
    m_header = re.match(r"^[a-f0-9]+\s+\[(.*?)\]", raw, re.IGNORECASE)
    if m_header:
        status = m_header.group(1).lower()
        active = "active" in status and "inactive" not in status
        continue

    # Name: field
    m_name = re.search(r"^Name:\s*(\S+)", raw, re.IGNORECASE)
    if m_name and active and name_pat.match(m_name.group(1)):
        found = True
        break

    # Script: field (secondary check)
    m_script = re.search(r"^Script:\s*(\S+)", raw, re.IGNORECASE)
    if m_script and active and script_pat.match(m_script.group(1)):
        found = True
        break

    # Execution status line
    m_exec = re.search(r"^Execution:\s*(\S+)", raw, re.IGNORECASE)
    if m_exec:
        exec_status = m_exec.group(1).lower()
        if exec_status in ("finished", "completed", "done", "failed", "stopped"):
            active = False

sys.exit(0 if found else 1)
' "$card" <<< "$cron_list" && echo "yes" || true)

  if [ "$has_active_cron" = "yes" ]; then
    echo "Refusing: card '$card' already has an active Hermes cron job" >&2
    exit 1
  fi
fi

# 3. Write wrapper script
scripts_dir="$HOME/.hermes/scripts"
mkdir -p "$scripts_dir"
wrapper="$scripts_dir/fj-${card}-${engine}-r${round}.sh"

# Same text as factory/runner/wrappers.py (tests/test_runner_wrappers.py checks it); $HOME stays literal.
# factory-64: also export FACTORY_WORKTREE for per-card scope enforcement.
{
  echo '#!/bin/bash'
  echo '# factory-63 detached round (docs/runner-wrappers.md): factory-detach.sh starts the round in its own session; this cron script exits in ~1s.'
  echo "export FACTORY_REVIEWER=$reviewer"
  echo 'export FACTORY_WORKTREE="$HOME/code/factory-wt/'"$card"'"'
  printf 'exec "$HOME/.hermes/bin/factory-detach.sh" fj-%s-%s-r%s /bin/bash "$HOME/.hermes/bin/factory-run-round.sh" %s %s %s %s\n' \
    "$card" "$engine" "$round" "$card" "$engine" "$round" "$mode"
} > "$wrapper"
chmod +x "$wrapper"
echo "Created wrapper: $wrapper"

# 4. Schedule Hermes cron one-shot
hermes cron create 1m --name "fj-${card}-r${round}" --no-agent --script "$(basename "$wrapper")" --repeat 1 --deliver local
echo "Scheduled Hermes cron: fj-${card}-r${round}"
