#!/usr/bin/env python3
"""factory-93: write the garvis-memory dashboard page steps into the host software-factory-ops skill.

Usage: apply-skill-garvis-dashboard.py [--dry-run]     (HERMES_HOME overrides ~/.hermes)

Appends a "Garvis memory dashboard page (factory-93)" section to
$HERMES_HOME/skills/software-factory/software-factory-ops/SKILL.md and a lesson to
references/lessons-learned.md.  Backs up both first to $HERMES_HOME/backups/
<name>.bak-before-factory93-garvis-dashboard-<ts> (backups never in the repo tree).
Idempotent: a SKILL.md that already mentions factory-93 is left alone.
Rollback: cp -p the printed backups back.  Run by hand once the factory is idle.
"""
import os
import shutil
import sys
import time

MARK = "factory-93"
_DASH = f"http://127.0.0.1:{os.environ.get('HERMES_DASHBOARD_PORT', '9120')}"
SECTION = f"""
## Garvis memory dashboard page (factory-93)
Read-only page at {_DASH}/garvis-memory (sibling dashboard plugin garvis-memory; dashboard auth).
Override the port with HERMES_DASHBOARD_PORT (default 9120). Port 9119 is the Hermes web app, not the dashboard.
See docs/memory-dashboard.md in the repo (run from the MAIN checkout).
- Install only when idle: ops/hermes/factory-wait-for-idle-then.sh -- bash ops/hermes/install-garvis-memory-plugin.sh install
  (backs up a previous install to ~/.hermes/backups/garvis-memory-plugin-<ts>/), then reload ONLY the dashboard:
  launchctl kickstart -k gui/$UID/com.example.hermes-dashboard. Never edit ~/.hermes/config.yaml for it.
- Recalls / writes / refusals come from the provider activity journal ~/.hermes/garvis-memory/activity.jsonl
  (type/name, status, reason; never content or queries). It needs the factory-93 provider: reinstall with
  install-memory-provider.sh install and restart the gateway when idle. Until then those tables are empty.
- Plugins page: garvis shows read-only status fields (get_config_schema); Save writes nothing.
- No edits or deletions from the page. Rollback: install-garvis-memory-plugin.sh uninstall + dashboard reload.
"""
LESSON = ("- [2026-11-23] A Hermes dashboard manifest takes ONE tab (a dict); a list is silently ignored, so a "
          "second page needs a sibling plugin. Dashboard plugin APIs must take filesystem roots from installer "
          "config, never from the query string. (evidence: factory-93, "
          "`ops/hermes/plugins/garvis-memory-dashboard/dashboard/plugin_api.py`)")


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
        print("skill already has the factory-93 garvis dashboard steps")
        return 0
    if dry:
        print(f"dry-run: would update {skill} and append a lesson to {lessons}")
        return 0
    ts = time.strftime("%Y%m%d-%H%M%S")
    bdir = os.path.join(hh, "backups")
    os.makedirs(bdir, exist_ok=True)
    for p in (skill, lessons):
        if os.path.isfile(p):
            b = os.path.join(bdir, f"{os.path.basename(p)}.bak-before-factory93-garvis-dashboard-{ts}")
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
