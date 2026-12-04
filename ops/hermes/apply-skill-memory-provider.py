#!/usr/bin/env python3
"""factory-83: write the garvis MemoryProvider install/rollback steps into the host software-factory-ops skill.

Usage: apply-skill-memory-provider.py [--dry-run]     (HERMES_HOME overrides ~/.hermes)

Appends a "Hermes garvis MemoryProvider (factory-83)" section to
$HERMES_HOME/skills/software-factory/software-factory-ops/SKILL.md and a lesson to
references/lessons-learned.md.  Backs up both first to $HERMES_HOME/backups/
<name>.bak-before-factory83-memory-provider-<ts> (backups never in the repo tree).
Idempotent: a SKILL.md that already mentions factory-83 is left alone.
Rollback: cp -p the printed backups back.  Run by hand once the factory is idle.
"""
import os
import shutil
import sys
import time

MARK = "factory-83"
SECTION = """
## Hermes garvis MemoryProvider (factory-83)
Hermes chat/agent memory only; the factory-job path stays builtin. Never flip factory flags for this.
See ops/hermes/memory-provider/README.md in the repo (run everything from the MAIN checkout).
- Install: bash ops/hermes/install-memory-provider.sh install  (idempotent; --dry-run first).
  It copies the plugin to ~/.hermes/plugins/garvis, backs up config.yaml (path + md5 in the marker
  ~/.hermes/plugins/garvis/.garvis-installed), sets memory.provider: garvis by a one-line edit, and writes a
  managed GARVIS_* block into ~/.hermes/.env (the gateway loads it at startup; GARVIS_EXTRA_SITE supplies
  PyYAML, which the gateway runtime lacks).
- Then restart the gateway ONLY when idle and drained, and check `hermes memory status`:
  Provider: garvis, Status: available, built-in MEMORY.md / USER.md still enabled.
  "not available" => check the .env block (install-memory-provider.sh status) and gateway.error.log.
- Rollback: bash ops/hermes/install-memory-provider.sh uninstall, restart when idle, expect
  Provider: (none — built-in only). Uninstall restores the md5-verified pre-install config only if nobody
  edited config.yaml since; otherwise it reverts just the memory.provider line. Run it if recall latency or
  answer quality gets materially worse, or garvis errors show up in gateway.error.log.
- Safety: remember/supersede need confirmed: true; writes are refused outside agent_context primary
  (cron, subagent, flush); only trusted/shared memories are recalled.
"""
LESSON = ("- [2026-11-22] The S6/M4 garvis MemoryProvider merged in October but was never installed. When "
          "switching it on, the env must go where the gateway actually reads it (~/.hermes/.env, not a shell "
          "file), point at the main checkout (never a worktree), and the gateway runtime has no PyYAML. "
          "Fix/rule: factory-83 installer writes a managed .env block incl. GARVIS_EXTRA_SITE; tests must "
          "never build a provider without a tmp kb_root (one test wrote into the live KB). (evidence: "
          "factory-83, `ops/hermes/install-memory-provider.sh`)")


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
        print("skill already has the factory-83 memory-provider steps")
        return 0
    if dry:
        print(f"dry-run: would update {skill} and append a lesson to {lessons}")
        return 0
    ts = time.strftime("%Y%m%d-%H%M%S")
    bdir = os.path.join(hh, "backups")
    os.makedirs(bdir, exist_ok=True)
    for p in (skill, lessons):
        if os.path.isfile(p):
            b = os.path.join(bdir, f"{os.path.basename(p)}.bak-before-factory83-memory-provider-{ts}")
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
