#!/usr/bin/env bash
# memory-provider-recall-check.sh — factory-83 before/after recall check for the garvis MemoryProvider.
#
# Usage:
#   memory-provider-recall-check.sh before   # run BEFORE install-memory-provider.sh install
#   memory-provider-recall-check.sh after    # run AFTER install + idle gateway restart
#
# Runs a fixed set of project-state recall prompts as one-shot Hermes chats
# (`hermes chat -Q -q ...`, a fresh primary session each, so no memory writes are
# triggered by cron/subagent contexts), and records per-prompt wall latency, exit
# code, the reported `hermes memory status` provider line, and the answer, to
#   $HERMES_HOME/handoffs/reports/factory-83-memory-recall-<label>-<ts>.md
# Compare the two reports by hand: if latency or answer quality is materially
# worse, or errors appear, run `install-memory-provider.sh uninstall` and report.
#
# Prompts never ask Hermes to remember anything. $0 (local model). HERMES_BIN
# overrides the hermes executable (tests).

set -euo pipefail

LABEL="${1:-}"
case "$LABEL" in before|after) ;; *) echo "usage: $0 before|after" >&2; exit 2 ;; esac

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
HERMES_BIN="${HERMES_BIN:-hermes}"
TIMEOUT_S="${RECALL_TIMEOUT_S:-300}"
REPORT_DIR="$HERMES_HOME/handoffs/reports"
TS=$(date +%Y%m%d-%H%M%S)
REPORT="$REPORT_DIR/factory-83-memory-recall-$LABEL-$TS.md"
mkdir -p "$REPORT_DIR"

PROMPTS=(
  "Without running any tools that change files: which software-factory card was most recently merged, and what did it change? Answer in 3 sentences."
  "From memory only: what was decided about the factory-job memory path versus Hermes chat memory? One short paragraph."
  "From memory only: which engines are allowed for factory builder/reviewer rounds, and what is the round cap? Be brief."
  "From memory only: what is the rule about restarting the Hermes gateway? One sentence."
)

now_ms() { python3 -c 'import time; print(int(time.time()*1000))'; }

# Capture the full output first: piping straight into `grep -m1` under pipefail
# races (grep exits early, hermes gets SIGPIPE on its next line -> rc 141).
mem_status=$("$HERMES_BIN" memory status 2>&1) || mem_status=""
provider_line=$(printf '%s\n' "$mem_status" | grep -m1 -E '^\s*Provider:' | sed 's/^ *//') || provider_line="(memory status failed)"
status_line=$(printf '%s\n' "$mem_status" | grep -m1 -E '^\s*Status:' | sed 's/^ *//') || status_line=""

{
  echo "# factory-83 memory recall check — $LABEL"
  echo
  echo "- When: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "- $provider_line ${status_line:+($status_line)}"
  echo "- Timeout per prompt: ${TIMEOUT_S}s"
  echo
  echo "| # | latency (s) | exit |"
  echo "|---|---|---|"
} > "$REPORT"

answers=$(mktemp)
total_ms=0
errors=0
i=0
for p in "${PROMPTS[@]}"; do
  i=$((i + 1))
  out=$(mktemp)
  t0=$(now_ms)
  rc=0
  python3 - "$TIMEOUT_S" "$HERMES_BIN" "$p" > "$out" 2>&1 <<'PYEOF' || rc=$?
import subprocess, sys
t, exe, q = int(sys.argv[1]), sys.argv[2], sys.argv[3]
try:
    r = subprocess.run([exe, "chat", "-Q", "-q", q], timeout=t, stdin=subprocess.DEVNULL)
    sys.exit(r.returncode)
except subprocess.TimeoutExpired:
    print(f"TIMEOUT after {t}s"); sys.exit(124)
PYEOF
  t1=$(now_ms)
  dt=$((t1 - t0))
  total_ms=$((total_ms + dt))
  [ "$rc" -ne 0 ] && errors=$((errors + 1))
  printf '| %d | %d.%03d | %d |\n' "$i" $((dt / 1000)) $((dt % 1000)) "$rc" >> "$REPORT"
  {
    echo
    echo "## Prompt $i"
    echo
    echo "> $p"
    echo
    echo '```'
    tail -c 4000 "$out"
    echo '```'
  } >> "$answers"
  rm -f "$out"
done

{
  echo
  printf -- '- Total latency: %d.%03ds over %d prompts; errors: %d\n' $((total_ms / 1000)) $((total_ms % 1000)) "$i" "$errors"
  echo "- Quality: compare answers below with the other report (accuracy about card history/decisions)."
  cat "$answers"
} >> "$REPORT"
rm -f "$answers"

echo "report: $REPORT"
