#!/usr/bin/env python3
"""factory-81: write the batched-testing rules into the host software-factory-ops skill.

Usage: apply-skill-batched-testing.py [--dry-run]     (HERMES_HOME overrides ~/.hermes)

Appends a "Batched testing (factory-81)" section to
$HERMES_HOME/skills/software-factory/software-factory-ops/SKILL.md and a lesson to
references/lessons-learned.md.  Backs up both first to $HERMES_HOME/backups/
<name>.bak-before-factory81-batched-testing-<ts> (backups never in the repo tree).
Idempotent: a SKILL.md that already mentions factory-81 is left alone.
Rollback: cp -p the printed backups back.  Run by hand once the factory is idle.
"""
import os
import shutil
import sys
import time

MARK = "factory-81"
SECTION = """
## Batched testing (factory-81)
See docs/batched-testing.md in the repo.
- Per round, factory-job.sh runs only the tests the branch diff affects (`factory.runner.test_batching
  select`: changed tests, tests importing a changed module directly or transitively, tests naming a changed
  file). The log line is `TESTS rc=N mode=affected|full Ns ...`; the affected list is `<card>.r<N>.tests.affected`.
- Full suite instead when the diff touches a conftest.py, any non-test file under tests/, pyproject/setup/
  pytest.ini/tox.ini/requirements*.txt, factory/runner/, ops/lib/ or the job/merge/round scripts; when the
  mapping is unsure; when the selection is > 40% of the suite; or when the mapper fails.
- The Claude reviewer does NOT rerun the full suite: it reads `<card>.r<N>.tests.log` and may run targeted
  test files through the scoped review-tests step.
- The merge gate (factory-merge-pr.sh) still runs the full suite on origin/main + PR head; a red run blocks
  the merge. A failure seen only at merge goes back to the card as a fix round, same as before.
- Round telemetry rows carry tests_mode, tests_s and tests_count for the 58 dashboard.
"""
LESSON = ("- [2026-11-21] The ~3,650-test suite (4.5-5.5 min) ran up to three times per round (job step, "
          "reviewer rerun, merge gate). Fix/rule: factory-81 batched testing: per-round affected tests only "
          "(full on conftest/fixtures/config/runner changes, unsure mapping or > 40%), the reviewer reads the "
          "job's test log instead of rerunning, and the merge gate keeps the one full run. (evidence: "
          "factory-81, `factory/runner/test_batching.py`)")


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
        print("skill already has the factory-81 batched-testing rules")
        return 0
    if dry:
        print(f"dry-run: would update {skill} and append a lesson to {lessons}")
        return 0
    ts = time.strftime("%Y%m%d-%H%M%S")
    bdir = os.path.join(hh, "backups")
    os.makedirs(bdir, exist_ok=True)
    for p in (skill, lessons):
        if os.path.isfile(p):
            b = os.path.join(bdir, f"{os.path.basename(p)}.bak-before-factory81-batched-testing-{ts}")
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
