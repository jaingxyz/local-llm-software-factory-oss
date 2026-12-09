#!/usr/bin/env python3
"""factory-82: write the token-ledger / metrics-tab rules into the host software-factory-ops skill.

Usage: apply-skill-token-ledger.py [--dry-run]     (HERMES_HOME overrides ~/.hermes)

Appends a "Token ledger and metrics tab (factory-82)" section to
$HERMES_HOME/skills/software-factory/software-factory-ops/SKILL.md and a lesson to
references/lessons-learned.md.  Backs up both first to $HERMES_HOME/backups/
<name>.bak-before-factory82-token-ledger-<ts> (backups never in the repo tree).
Idempotent: a SKILL.md that already mentions factory-82 is left alone.
Rollback: cp -p the printed backups back.  Run by hand once the factory is idle.
"""
import os
import shutil
import sys
import time

MARK = "factory-82"
_DASH = f"http://127.0.0.1:{os.environ.get('HERMES_DASHBOARD_PORT', '9120')}"
SECTION = f"""
## Token ledger and metrics tab (factory-82)
See docs/token-ledger.md and docs/factory-metrics-dashboard.md in the repo.
The dashboard port is 9120 by default (HERMES_DASHBOARD_PORT); 9119 is the Hermes web app.
- Factory metrics tab: {_DASH}/factory-metrics (install/re-install with
  ops/hermes/install-factory-metrics-plugin.sh install, then kickstart com.example.hermes-dashboard).
  Its Tokens section shows tokens per card and round: local Qwen vs Claude vs agy, builder vs reviewer,
  plus tokens per merged card / per approved round, approval rate, median hours to merge, local share.
- Ledger: <repo>/state/engine-token-ledger.jsonl (factory-job.sh pins FACTORY_METRICS_STATE_DIR=$R/state).
  Local rows come from the :18000 token proxy (LaunchAgent com.example.factory-token-proxy;
  ops/hermes/install-token-proxy.sh status). Claude rows come from `claude -p --output-format json` usage
  (scoped builder + reviewer), and agy rows are `missing` unless agy prints usage. Counts are never estimated.
- Proxy down => Strands logs `TOKEN PROXY DOWN` and uses :8000 directly; never a reason to fail or hold a
  round. Restart: launchctl kickstart -k gui/$(id -u)/com.example.factory-token-proxy.
- Rows marked "(backfilled)" are rebuilt at read time from job logs (Strands `Session complete` lines,
  <card>.rN.claude.json); live ledger rows win for the same card/round/engine/role.
- Hermes's own model calls are only in the ledger if config.yaml points the local provider at
  http://127.0.0.1:18000/tag/hermes/-/-/v1 (operator step: back up config, restart gateway only when idle).
"""
LESSON = ("- [2026-11-22] The factory-58 tab and factory-59 proxy merged but were never installed or started, "
          "so no token data existed for weeks. Fix/rule: factory-82 ships installers (plugin + proxy "
          "LaunchAgent) and a go-live checklist; Claude usage comes from the CLI's JSON usage block, and past "
          "rounds are backfilled from job logs and labelled. (evidence: factory-82, "
          "`factory/metrics/tokens_view.py`, `ops/hermes/install-token-proxy.sh`)")


def main(argv):
    dry = "--dry-run" in argv
    hh = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    base = os.path.join(hh, "skills", "software-factory", "software-factory-ops")
    skill = os.path.join(base, "SKILL.md")
    lessons = os.path.join(base, "references", "lessons-learned.md")
    if not os.path.isfile(skill):
        print(f"skip: no {skill}")
        return 0
    text = open(skill, encoding="utf-8").read()
    if MARK in text:
        print("skill already has the factory-82 token-ledger rules")
        return 0
    if dry:
        print(f"dry-run: would update {skill} and append a lesson to {lessons}")
        return 0
    ts = time.strftime("%Y%m%d-%H%M%S")
    bdir = os.path.join(hh, "backups")
    os.makedirs(bdir, exist_ok=True)
    for p in (skill, lessons):
        if os.path.isfile(p):
            b = os.path.join(bdir, f"{os.path.basename(p)}.bak-before-factory82-token-ledger-{ts}")
            shutil.copy2(p, b)
            print(f"backup {b}")
    with open(skill + ".part", "w", encoding="utf-8") as f:
        f.write(text.rstrip("\n") + "\n" + SECTION)
    os.replace(skill + ".part", skill)
    os.makedirs(os.path.dirname(lessons), exist_ok=True)
    prev = open(lessons, encoding="utf-8").read() if os.path.isfile(lessons) else ""
    with open(lessons, "a", encoding="utf-8") as f:
        f.write(("\n" if prev and not prev.endswith("\n") else "") + LESSON + "\n")
    print(f"updated {skill} and {lessons}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
