#!/bin/bash
# Usage: factory-report.sh <card> <event> <summary...>   (push report to Grok Bot webhook; never prints secrets)
# Python/Git resolution: ops/lib/toolchain.sh (FACTORY_PYTHON, FACTORY_GIT).
# Standing autonomy policy (factory-57, docs/autonomy-policy.md): ping the maintainer only for new spend, security or
# isolation changes, a round cap reached, or test regressions; other events are only logged locally
# (http=suppressed). Classifier: factory/autonomy_policy.py via ops/hermes/factory-autonomy-notify.py.
# Fails open: if the helper is missing, errors, or prints bad JSON, the event is pinged.
# Rollback: git show 6d722b2:ops/hermes/factory-report.sh > ~/.hermes/bin/factory-report.sh
_d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _c in "$_d/../lib/toolchain.sh" "$_d/lib/toolchain.sh" "$_d/../ops/lib/toolchain.sh" \
  "${HOME:-}/.hermes/lib/toolchain.sh" "${HOME:-}/code/local-llm-software-factory/ops/lib/toolchain.sh"; do
  [ -f "$_c" ] && . "$_c" && break
done
unset _d _c
# factory-61: the old factory-kanban-sync.sh variant is archived in ops/hermes/retired/ (not run).
# factory-75: ops/hermes/factory-kanban-sync.sh is the maintained copy. This hook is its ONLY install
# path: it copies it to ~/.hermes/bin/ when the two differ, then runs the installed copy. The whole block
# is skipped while kanban_claim_lane is on.
# The installed script also checks kanban_claim_lane at the shell level (safety net).
_KFL="${FACTORY_FLAGS:-$HOME/code/local-llm-software-factory/config/factory-flags.yaml}"
if ! grep -qE '^kanban_claim_lane:[[:space:]]*on([[:space:]]|$)' "$_KFL" 2>/dev/null; then
  # Install the maintained copy to the host mirror location (idempotent).
  _SYNC_SRC="${FACTORY_REPO:-$HOME/code/local-llm-software-factory}/ops/hermes/factory-kanban-sync.sh"
  if [ -x "$_SYNC_SRC" ]; then
    mkdir -p "$HOME/.hermes/bin"
    # Only copy if the installed version differs (avoids unnecessary rewrites).
    if [ ! -f "$HOME/.hermes/bin/factory-kanban-sync.sh" ] || \
       ! cmp -s "$_SYNC_SRC" "$HOME/.hermes/bin/factory-kanban-sync.sh"; then
      cp -f "$_SYNC_SRC" "$HOME/.hermes/bin/factory-kanban-sync.sh" 2>/dev/null
      chmod +x "$HOME/.hermes/bin/factory-kanban-sync.sh" 2>/dev/null
    fi
    ( perl -e "alarm 240; exec @ARGV" "$HOME/.hermes/bin/factory-kanban-sync.sh" >>"$HOME/.hermes/handoffs/jobs/kanban-sync.log" 2>&1 || true ) </dev/null >/dev/null 2>&1 &
  fi
fi
unset _KFL
ENVF="$HOME/.hermes/secrets/grokbot-webhook.env"
[ -f "$ENVF" ] || exit 0
set -a; source "$ENVF"; set +a
card=$1 ev=$2; shift 2
summary="$*"
LOG="$HOME/.hermes/handoffs/jobs/report-sent.log"
PY="$(factory_python)" || exit 0
# Repo copy is the source of truth; the ~/.hermes/bin copy is only a fallback.
NOTIFY="${FACTORY_REPO:-$HOME/code/local-llm-software-factory}/ops/hermes/factory-autonomy-notify.py"
[ -f "$NOTIFY" ] || NOTIFY="$HOME/.hermes/bin/factory-autonomy-notify.py"
if [ -f "$NOTIFY" ]; then
  DEC=$("$PY" "$NOTIFY" decide "$card" "$ev" "$summary" 2>/dev/null) || DEC=""
  read -r PING REASON < <("$PY" -c '
import json, sys
try:
    d = json.loads(sys.argv[1])
    assert isinstance(d, dict) and "ping" in d
except Exception:
    print("1 policy-helper-error"); sys.exit()
print(("1" if d["ping"] else "0") + " " + (d.get("reason") or "none"))' "$DEC")
  [ -n "$PING" ] || { PING=1; REASON=policy-helper-error; }
  if [ "$PING" != "1" ]; then
    echo "$(date '+%F %T') $card $ev http=suppressed reason=${REASON:-none}" >> "$LOG"
    exit 0
  fi
else
  REASON="policy-helper-missing"
fi
HOST="$(hostname -s 2>/dev/null || hostname || echo unknown)"
BODY=$("$PY" -c 'import json,sys; print(json.dumps({"board":"software-factory","feature":sys.argv[1],"status":sys.argv[2],"summary":sys.argv[3][:900],"host":sys.argv[4]}))' "$card" "$ev" "$summary" "$HOST")
CODE=$(curl -s -o /dev/null -w '%{http_code}' -m 20 -X POST "$GROKBOT_WEBHOOK_URL" -H "Content-Type: application/json" -H "Authorization: Bearer $GROKBOT_WEBHOOK_KEY" -H "X-Webhook-Key: $GROKBOT_WEBHOOK_KEY" -d "$BODY")
echo "$(date '+%F %T') $card $ev http=$CODE reason=${REASON:-unfiltered}" >> "$LOG"
