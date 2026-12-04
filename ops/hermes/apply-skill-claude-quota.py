#!/usr/bin/env python3
"""factory-85: write the Claude quota window rules into the host software-factory-ops skill.

Usage: apply-skill-claude-quota.py [--dry-run]     (HERMES_HOME overrides ~/.hermes)

Appends a "Claude quota window (factory-85)" section to
$HERMES_HOME/skills/software-factory/software-factory-ops/SKILL.md and a lesson to
references/lessons-learned.md.  Backs up both first to $HERMES_HOME/backups/
<name>.bak-before-factory85-claude-quota-<ts> (backups never in the repo tree).
Idempotent: a SKILL.md that already mentions factory-85 is left alone.
Rollback: cp -p the printed backups back.  Run by hand once the factory is idle.
"""
import os
import shutil
import sys
import time

MARK = "factory-85"
SECTION = """
## Claude quota window (factory-85)
See docs/engine-fallback.md "Claude quota window" in the repo.
- Claude out until T: `python -m factory.runner.engine_quota set-exhausted --until 23:00` (also 11pm, +90m, ISO;
  HH:MM = next such time PT). `status` shows it; `clear` ends it early. State: ~/.hermes/state/engines/claude-quota.json
  (shared by every job; NOT in the repo/worktree).
- Jobs also detect it: a failed claude -p with a usage/rate-limit message opens the window (reset parsed from the
  message, else +1h). Auth errors are not quota. After `until` the next Claude call is the re-probe; success clears it.
- While active: class O reviews and claude build/fix rounds run on agy (factory-62 safe mode, no skip flag), no
  Claude call; class P, or a card whose Engine allowlist omits agy, waits (hold=claude-quota / needs-action), never agy. Rows: reviewer_fallback / engine_fallback.
- agy APPROVEs in the window (route hermes-cron-agy-quota-window, "reviewed by agy (Claude quota out)") may merge for
  class O with agy allowlisted only; each is queued for a read-only Claude re-review (`engine_quota rereview list|run`) that runs after
  the window, posts a PR comment and writes tasks/<card>-rereview-fix.md on any BLOCKING (queue that card).
"""
LESSON = ("- [2026-11-21] Claude's subscription quota ran out mid-evening; jobs kept calling Claude per review "
          "(wasted call, then agy, then factory-71 HOLD) and escalation rounds still picked Claude. Fix/rule: "
          "factory-85 quota window: set-exhausted --until <reset>, agy for class O meanwhile, class P waits, Claude "
          "re-reviews agy-approved merges afterwards. (evidence: factory-85, `factory/runner/engine_quota.py`)")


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
        print("skill already has the factory-85 Claude quota window rules")
        return 0
    if dry:
        print(f"dry-run: would update {skill} and append a lesson to {lessons}")
        return 0
    ts = time.strftime("%Y%m%d-%H%M%S")
    bdir = os.path.join(hh, "backups")
    os.makedirs(bdir, exist_ok=True)
    for p in (skill, lessons):
        if os.path.isfile(p):
            b = os.path.join(bdir, f"{os.path.basename(p)}.bak-before-factory85-claude-quota-{ts}")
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
