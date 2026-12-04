#!/usr/bin/env python3
"""factory-84: write the overlap-during-review rules into the host software-factory-ops skill.

Usage: apply-skill-overlap.py [--dry-run]     (HERMES_HOME overrides ~/.hermes)

Appends an "Overlap during review (factory-84)" section to
$HERMES_HOME/skills/software-factory/software-factory-ops/SKILL.md and a lesson to
references/lessons-learned.md.  Backs up both first to $HERMES_HOME/backups/
<name>.bak-before-factory84-overlap-<ts> (backups never in the repo tree).
Idempotent: a SKILL.md that already mentions factory-84 is left alone.
Rollback: cp -p the printed backups back.  Run by hand once the factory is idle.
"""
import os
import shutil
import sys
import time

MARK = "factory-84"
SECTION = """
## Overlap during review (factory-84)
See docs/overlap-during-review.md in the repo. Flag `overlap` off|shadow|on (default off; on needs the maintainer).
- While the single in-flight card is in its Claude review (`jobs/<card>.r<N>.reviewing`), the tick may start ONE
  overlap round: next eligible card, local strands only, not depending on the reviewed card, not
  held/spend/cloud_cell/security, memgate strands passing. Record: `jobs/overlap.json`; never two.
- When the review lands the overlap is paused (hold by the reviewed card): APPROVE => held through the merge-gate
  suites (factory-merge-pr.sh releases on exit); CHANGES REQUESTED / empty round => held until the fix round
  reaches review (or ends with nothing queued). Kill switch on / memgate failing => `__guard__` hold.
- Pause = worktree checkpoint (`refs/factory/overlap/<card>-r<N>`, worktree untouched) + safe point
  (`<wt>/.factory/overlap.pause`, Strands blocks before its next model/tool call) else SIGSTOP of the engine/pytest
  subtree after 60 s. Never kill an overlap round; resume = remove pause file + SIGCONT.
- Paused time is excluded from JOB_LIMIT and the stall check. Inspect: `python -m factory.kanban.overlap status`;
  manual hold: `... pause --holder <card>` / `... release --holder <card>`.
- Telemetry: round rows carry overlap/overlap_s/overlap_paused_s/overlap_pauses; events in
  $HERMES_HOME/state/overlap-events.jsonl.
"""
LESSON = ("- [2026-11-21] Claude reviews (10-20 min) left the local Qwen idle. Fix/rule: factory-84 overlap during "
          "review: one local strands overlap round of the next independent card, paused (safe point, else SIGSTOP; "
          "never killed) when the review lands so the fix round / merge gate goes first; paused time excluded from "
          "watchdog and stall. (evidence: factory-84, `factory/kanban/overlap.py`)")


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
        print("skill already has the factory-84 overlap rules")
        return 0
    if dry:
        print(f"dry-run: would update {skill} and append a lesson to {lessons}")
        return 0
    ts = time.strftime("%Y%m%d-%H%M%S")
    bdir = os.path.join(hh, "backups")
    os.makedirs(bdir, exist_ok=True)
    for p in (skill, lessons):
        if os.path.isfile(p):
            b = os.path.join(bdir, f"{os.path.basename(p)}.bak-before-factory84-overlap-{ts}")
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
