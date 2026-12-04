#!/usr/bin/env python3
"""Write the factory-90 Hermes builder rules into the host software-factory-ops skill.

Usage: apply-skill-hermes-builder-profile.py [--dry-run]     (HERMES_HOME overrides ~/.hermes)

Appends a "Hermes builder profile + resume (factory-90)" section to
$HERMES_HOME/skills/software-factory/software-factory-ops/SKILL.md and a lesson to
references/lessons-learned.md. Backs up both first to $HERMES_HOME/backups/
<name>.bak-before-factory-90-<ts> (backups never in the repo tree).
Idempotent: a SKILL.md that already mentions "factory-90-hermes-builder" is left alone.
Rollback: cp -p the printed backups back. Run once after merge when the factory is idle.
"""
import os
import shutil
import sys
import time

MARK = "factory-90-hermes-builder"
SECTION = """
## Hermes builder profile + resume (factory-90-hermes-builder)
- Factory Hermes rounds run in the factory-only profile `factory-builder`
  (`~/.hermes/profiles/factory-builder/config.yaml`, written by
  `python -m factory.runner.hermes_builder install`; never edit `~/.hermes/config.yaml` for builder settings).
  It has its own standalone idle-exit gateway (no MCP servers, no plugins, no memory writes),
  `reasoning_effort: low`, `context_length: 131072` and a 20-strike loop watchdog.
  Command: `hermes -p factory-builder chat --query-file P --oneshot --yolo --max-turns 120
  --run-budget 2700 --in WT -t file,terminal,todo --reasoning low` (built by `factory/runner/scope.py:hermes_argv`).
- Profile missing => the legacy default-profile command (log line `HERMES BUILDER ... not installed`).
  Rollback: `python -m factory.runner.hermes_builder disable`.
- A gateway disconnect / watchdog exit (rc 75) is not an empty round: if the session made tool calls
  it is resumed (`--resume <id>`), else relaunched; at most 2 times within the 2700 s budget.
  Look for `RESUME` lines in the round log; `EMPTY ROUND` still means nothing changed after that.
- `hermes_builder_proxy: on` (default off) routes builder calls through the token proxy :18000.
"""
LESSON = ("- [2026-11-22] Hermes 'empty rounds' on 83b r1/r2 were the default gateway's liveness "
          "watchdog exiting 75 during long local prefills (79k / 23k-token turns), not broken tool "
          "calling (r1 made 23 tool calls). Fix/rule: factory rounds use the standalone factory-builder "
          "profile (no MCP/plugins, reasoning low) and resume interrupted sessions instead of declaring "
          "an empty round. (evidence: factory-90-hermes-builder, `factory/runner/hermes_builder.py`)")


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
        print("skill already has the factory-90 hermes builder rules")
        return 0
    if dry:
        print(f"dry-run: would update {skill} and append a lesson to {lessons}")
        return 0
    ts = time.strftime("%Y%m%d-%H%M%S")
    bdir = os.path.join(hh, "backups")
    os.makedirs(bdir, exist_ok=True)
    for p in (skill, lessons):
        if os.path.isfile(p):
            b = os.path.join(bdir, f"{os.path.basename(p)}.bak-before-factory-90-{ts}")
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
