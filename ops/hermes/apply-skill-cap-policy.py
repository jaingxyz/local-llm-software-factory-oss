#!/usr/bin/env python3
"""factory-80: write the auto cap raise policy into the host software-factory-ops skill.

Usage: apply-skill-cap-policy.py [--dry-run]     (HERMES_HOME overrides ~/.hermes)

Edits $HERMES_HOME/skills/software-factory/software-factory-ops/SKILL.md and
references/lessons-learned.md.  Backs up both first to $HERMES_HOME/backups/
<name>.bak-before-factory80-auto-cap-<ts> (skill rule 10: backups never in the repo tree).
Idempotent: a SKILL.md that already mentions factory-80 is left alone.
Rollback: cp -p the printed backups back.  Normally run by install-factory-requests.sh --with-skill.
"""
import os
import re
import shutil
import sys
import time

MARK = "factory-80"
RULE3_RE = re.compile(r"^3\. Respect each card's `Round cap: N`\..*$", re.M)
RULE3 = ("3. Respect each card's `Round cap: N`. Hermes raises a cap by itself only through the factory-80 "
         "auto cap policy in `factory-requests.py` (docs/auto-cap-raise.md): +1 at a time, at most 2 auto "
         "raises per card, never above cap 5, never for spend / cloud_cell / chotu / security-hold cards "
         "without an approval on record. When the auto raises are used up the card is held with a re-scope "
         "report, and only then is the maintainer asked.")
NEVER_RE = re.compile(r"^- Never raise caps\.$", re.M)
NEVER = "- Never raise caps by hand; only the factory-80 auto cap policy raises them (see rule 3)."
SECTION = """
## Auto cap raise (factory-80)
Standing approval (the maintainer, 16 Nov 2026 10:17 PM PST) covers one-off cap raises within spend caps.
`factory-requests.py` applies it on every 5-min pass, so do not post "please approve the cap raise":
- Trigger: the card used its last round (a fix_round for round cap+1, or the scan of cards whose last
  round finished within 24 h). Latest round CHANGES REQUESTED and converging (BLOCKING/MAJOR count not
  growing) or mechanical (syntax, rebase, environment), or an empty/broken round.
- Action: back up the task file, cap +1 with an `## Auto cap raise` section, report in
  `handoffs/reports/*-auto-cap-raise.md`, event `auto-fixed` (never pings), next fix_round queued.
- Limits: 2 auto raises per card, never above cap 5. After that (or if diverging): `.hold`, a re-scope
  report, then `blocked: needs the maintainer`.
- Excluded without an approval on record (`approved_by` on the request, `Auto cap raise: approved` in the
  task header, or `handoffs/approvals/<card>*` with `categories: [cap_raise]`): spend, cloud_cell, chotu,
  security-hold, HUMAN/BUDGET GATE cards and cards that say "Do not raise caps".
- Race: raise_cap requests are processed before fix_round requests in each pass; a raise_cap whose
  to_cap is already in force is a no-op.
- "needs the maintainer" is only for human decisions: product/scope, destructive, spend beyond caps, exhausted
  auto raises.
- Rollback of the policy alone: `FACTORY_AUTO_CAP_RAISE=0` in `~/.hermes/scripts/factory-requests.sh`.
"""
LESSON = ("- [2026-11-21] Cards 68 and 60 sat blocked on \"please approve the cap raise\" although the standing "
          "approval covered it, and 68's first fix round raced its own cap raise. Fix/rule: Hermes raises caps "
          "itself via the factory-80 auto cap policy (max 2 per card, cap <= 5, excluded spend/cloud/chotu/"
          "security cards), raise_cap is processed before fix_round, and the maintainer is asked only after the auto "
          "raises are used up and the card is held for re-scope. (evidence: factory-80, "
          "`ops/hermes/factory-requests.py`)")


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
        print("skill already has the factory-80 policy")
        return 0
    new = RULE3_RE.sub(lambda _: RULE3, text, count=1)
    new = NEVER_RE.sub(lambda _: NEVER, new)
    new = new.rstrip("\n") + "\n" + SECTION
    if dry:
        print(f"dry-run: would update {skill} and append a lesson to {lessons}")
        return 0
    ts = time.strftime("%Y%m%d-%H%M%S")
    bdir = os.path.join(hh, "backups")
    os.makedirs(bdir, exist_ok=True)
    for p in (skill, lessons):
        if os.path.isfile(p):
            b = os.path.join(bdir, f"{os.path.basename(p)}.bak-before-factory80-auto-cap-{ts}")
            shutil.copy2(p, b)
            print(f"backup {b}")
    with open(skill + ".part", "w", encoding="utf-8") as f:
        f.write(new)
    os.replace(skill + ".part", skill)
    os.makedirs(os.path.dirname(lessons), exist_ok=True)
    with open(lessons, "a", encoding="utf-8") as f:
        f.write(("\n" if os.path.isfile(lessons) and not open(lessons).read().endswith("\n") else "") + LESSON + "\n")
    print(f"updated {skill} and {lessons}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
