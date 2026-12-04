#!/usr/bin/env python3
"""Write the factory-91 memory admission / graceful degrade rules into the host software-factory-ops skill.

Usage: apply-skill-memory-degrade.py [--dry-run]     (HERMES_HOME overrides ~/.hermes)

Appends a "Memory admission + graceful degrade (factory-91)" section to
$HERMES_HOME/skills/software-factory/software-factory-ops/SKILL.md and a lesson to
references/lessons-learned.md. Backs up both first to $HERMES_HOME/backups/
<name>.bak-before-factory-91-<ts> (backups never in the repo tree).
Idempotent: a SKILL.md that already mentions "factory-91-memory-degrade" is left alone.
Rollback: cp -p the printed backups back. Run once after merge when the factory is idle.
"""
import os
import shutil
import sys
import time

MARK = "factory-91-memory-degrade"
SECTION = """
## Memory admission + graceful degrade (factory-91-memory-degrade)
- Local model calls go through the token proxy :18000, which checks memory headroom (vm_stat,
  memory_pressure, swap, Metal wired headroom) against an estimate for each request before sending
  it to Rapid-MLX :8000. Does not fit => it waits (bounded) then gets 503 `busy: low memory` with
  Retry-After; big-context requests run one at a time (FIFO). Config: `config/memory-admission.yaml`;
  flag `memory_admission` (on|shadow|off). Status: `python -m factory.runner.memory_degrade status`.
- A model OOM is resumable, not an empty round and never a reason to use a cloud/paid coder:
  the builder commits WIP (`... WIP checkpoint ... (factory-91, auto-commit)`) and continues in a
  fresh smaller session with a handoff note (`DEGRADE` lines in the round log). If memory stays
  short the round is `aborted oom-resumable` and r+1 continues on the same local engine.
- Sustained low headroom with refused/OOM requests pauses the factory (`memory-pause.json`,
  orchestrator tick skipped, new rounds `deferred: memory paused`); it resumes by itself and
  re-queues pending rounds when headroom returns. Manual: `python -m factory.runner.memory_degrade
  pause|resume --reason ...`. Never kill Rapid-MLX or the VMs to make room.
- Interactive Hermes chat routes through :18000 only after the idle install
  (`bash ops/hermes/install-memory-admission.sh install`; rollback `... rollback-chat`).
- Rollback: `memory_admission: off`, `memory_degrade: off` (43b/43c breaker + fallback path).
"""
LESSON = ("- [2026-11-22] 'The model ran out of memory during generation' (85 r7, 89 r1) came from a long "
          "builder prompt plus a concurrent chat on a 64 GB host with VMs and swap; Hermes retried 3x and "
          "the round became an empty/timeout round. Rule: admit local requests by memory headroom "
          "(queue/refuse cleanly), checkpoint + continue in a smaller session on OOM, pause/resume on "
          "headroom; never escalate to a paid engine only because of OOM. (evidence: "
          "factory-91-memory-degrade, `factory/runner/memory_admission.py`, `factory/runner/memory_degrade.py`)")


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
        print("skill already has the factory-91 memory degrade rules")
        return 0
    if dry:
        print(f"dry-run: would update {skill} and append a lesson to {lessons}")
        return 0
    ts = time.strftime("%Y%m%d-%H%M%S")
    bdir = os.path.join(hh, "backups")
    os.makedirs(bdir, exist_ok=True)
    for p in (skill, lessons):
        if os.path.isfile(p):
            b = os.path.join(bdir, f"{os.path.basename(p)}.bak-before-factory-91-{ts}")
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
