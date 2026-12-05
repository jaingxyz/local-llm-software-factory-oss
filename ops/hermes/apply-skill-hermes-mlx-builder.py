#!/usr/bin/env python3
"""Write the Hermes-on-MLX local-builder rules into the host software-factory-ops skill.

Usage: apply-skill-hermes-mlx-builder.py [--dry-run]     (HERMES_HOME overrides ~/.hermes)

Appends a "Local builder: Hermes on MLX (direct, replaces factory-88)" section to
$HERMES_HOME/skills/software-factory/software-factory-ops/SKILL.md and a lesson to
references/lessons-learned.md.  Backs up both first to $HERMES_HOME/backups/
<name>.bak-before-direct-hermes-mlx-<ts> (backups never in the repo tree).
Idempotent: a SKILL.md that already mentions "direct-hermes-mlx-builder" is left alone.
Rollback: cp -p the printed backups back; or set engine: strands in
config/factory-flags.yaml (restores today's Strands-first defaults). Run once after
merge when the factory is idle.
"""
import os
import shutil
import sys
import time

MARK = "direct-hermes-mlx-builder"
SECTION = """
## Local builder: Hermes on MLX (direct, replaces factory-88)
The live local coding engine is the `engine` flag in the *installed* checkout's
`config/factory-flags.yaml` (`hermes` | `strands`), honored by
`factory/kanban/engine_choice.py:choose_engine` (not only `factory/engine/engine_select.py`).
Current default is `engine: hermes`. Rollback: set `engine: strands` (no
`strands.broken` marker required).
- When `engine: hermes`, new round-1 and local retries start as `fj-<card>-hermes-rN.sh`.
  A card allowlist that omits hermes (e.g. `claude, strands`) still gets hermes.
  A paid-only allowlist (agy and/or claude, no local engine) is honored so the $0 budget gate can refuse those engines.
  Strands runs only if the flag is `strands` or the allowlist names only `strands`.
  Class-P never goes to agy.
- Job command (unchanged in `ops/hermes/factory-job.sh`): 
  `hermes chat --query-file "$P" --oneshot --yolo --max-turns 120 --run-budget 2700 --in "$WT"`.
  It inherits `~/.hermes/config.yaml`: Rapid-MLX at `http://127.0.0.1:8000/v1`,
  model `qwen3.6-35b-4bit`. Do not override the model or endpoint from the job.
- No automatic hermes→strands recovery while the flag is hermes
  (`auto_recovery.decide` is a no-op; `active_fallback_chain()` / `HERMES_FALLBACK_CHAIN` walks hermes→claude (agy only if escalation_engine is agy) (`CODER_FALLBACK_CHAIN` remains the historical hermes→strands map used when `engine: strands`)).
  Escalation to Claude after N failed local rounds (`escalate_after_one_round`) is unchanged.
- `fix_round` and auto-cap accept `engine: hermes`. Overlap uses the same local builder;
  Hermes has no OverlapPauseHook, so a pause falls back to the existing SIGSTOP path.
"""
LESSON = ("- [2026-11-22] Strands came back empty on nearly every card, so the maintainer asked to "
          "switch the local builder to Hermes on MLX :8000 directly (not via card 88). "
          "Fix/rule: `engine: hermes` is the live default, `choose_engine` honors it from "
          "the installed checkout, and hermes failures escalate to Claude rather than bounce "
          "to Strands. Rollback = set `engine: strands`. (evidence: direct-hermes-mlx-builder, "
          "`factory/kanban/engine_choice.py`)")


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
        print("skill already has the direct-hermes-mlx-builder rules")
        return 0
    if dry:
        print(f"dry-run: would update {skill} and append a lesson to {lessons}")
        return 0
    ts = time.strftime("%Y%m%d-%H%M%S")
    bdir = os.path.join(hh, "backups")
    os.makedirs(bdir, exist_ok=True)
    for p in (skill, lessons):
        if os.path.isfile(p):
            b = os.path.join(bdir, f"{os.path.basename(p)}.bak-before-direct-hermes-mlx-{ts}")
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
