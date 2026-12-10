"""Always-on scope reminder for coding prompts, and one local scope retry after an empty round.

Two Hermes rounds on 3 Dec 2026 ended empty (rc=0, no commits) after 120 and 205 sandbox read
denials, mostly under ``~/Library``. That was read at the time as the model walking the home
directory; the 6 Dec 2026 audit showed most of those denials are Hermes' own start-up scan of every
process's cwd (see ``hermes_builder.seed_scratch_stamp``), which no longer runs inside a round, so
the count now reflects reads that really came from the round. The round still burned its budget and
the class P cloud fallback was refused, so the card sat behind a ``.failed`` marker.

* :func:`reminder` is the text ``factory-job.sh`` puts at the top and the bottom of every coding
  prompt: stay in the worktree, never read ``~/Library``, ``~/.hermes`` outside the repo, other
  repos, or home rc files. After a round with many denials the text is stronger.
* :func:`wants_local_retry` lets ``coder_fallback.decide`` retry an empty local round once on the
  same local engine (with the strong reminder) when the round had at least
  :func:`threshold` scope denials, instead of going straight to a cloud coder.
"""
from __future__ import annotations

import argparse
import glob
import os
import re
import sys
from typing import Optional

DEFAULT_THRESHOLD = 20
THRESHOLD_ENV = "FACTORY_SCOPE_RETRY_DENIALS"
RETRY_MARK = "SCOPE RETRY (local)"
_DONE_RE = re.compile(r"SCOPE DONE \S+:r(\d+)\b.*?\bdenials=(\d+)")


def threshold() -> int:
    """Scope denials in one empty round that trigger the local retry (env override, min 1)."""
    try:
        return max(1, int(os.environ.get(THRESHOLD_ENV, DEFAULT_THRESHOLD)))
    except ValueError:
        return DEFAULT_THRESHOLD


def round_denials(jobs_dir: Optional[str], card: str, rnd: int) -> int:
    """Scope denials of round ``rnd``: the ``SCOPE DONE ... denials=N`` log line, else 0."""
    if not jobs_dir or rnd < 1:
        return 0
    try:
        with open(os.path.join(jobs_dir, f"{card}.r{rnd}.log"), encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except OSError:
        return 0
    best = 0
    for m in _DONE_RE.finditer(text):
        if int(m.group(1)) == rnd:
            best = max(best, int(m.group(2)))
    return best


def scope_retry_used(jobs_dir: Optional[str], card: str) -> bool:
    """True if a local scope retry was already queued for this card (once per card)."""
    if not jobs_dir:
        return False
    for p in glob.glob(os.path.join(glob.escape(jobs_dir), f"{glob.escape(card)}.r*.note")):
        try:
            with open(p, encoding="utf-8", errors="ignore") as f:
                if RETRY_MARK in f.read():
                    return True
        except OSError:
            continue
    return False


def wants_local_retry(card: str, rnd: int, jobs_dir: Optional[str]) -> int:
    """Denial count if round ``rnd`` qualifies for the one local scope retry, else 0.

    The caller has already checked that the round was an empty round on a local engine.
    """
    n = round_denials(jobs_dir, card, rnd)
    if n < threshold() or scope_retry_used(jobs_dir, card):
        return 0
    return n


def reminder(worktree: str, strong: bool = False, prev_round: int = 0, denials: int = 0) -> str:
    """Scope rules for a coding prompt. ``strong`` adds the previous round's denial count."""
    wt = worktree or "the assigned worktree"
    lines = [
        "SCOPE (hard rule, enforced by the sandbox):",
        f"- Stay in the worktree {wt}. Every file you need is in this repository.",
        "- Never list, glob, find, walk, or read ~/Library (Containers, Caches, DES or anything else), "
        + "~/.hermes outside the repo, other repositories or other card worktrees under ~/code, "
        + "or the home directory and its rc files (~/.bash_profile, ~/.bashrc, ~/.profile, ~/.zshrc).",
        "- Do not search from / or ~. Use paths relative to the worktree root.",
        "- Reads outside the worktree are refused and count against this round.",
        "- Naming (factory-56b): never put the personal agent's name in a new path, flag, doc or code line "
        + "under factory/, docs/, README.md or config/factory-flags.yaml, even when the card id or card text "
        + "contains it; use neutral names such as kb_ or memory_, and import external names from "
        + "factory/external_names.py. tests/test_no_personal_agent_names.py fails the merge otherwise.",
    ]
    if strong:
        what = f"Round r{prev_round} " if prev_round else "The previous round "
        lines += [
            f"- WARNING: {what}ended with no commits after {denials} refused reads outside the worktree. "
            "This round is the last local try. Open only the files the card names, make the change, "
            "run the named tests, and commit. If something seems to be missing, say so in a commit "
            "message instead of searching the host.",
        ]
    return "\n".join(lines)


def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(description="print the scope reminder for a coding prompt")
    p.add_argument("--worktree", required=True)
    p.add_argument("--card", default="")
    p.add_argument("--round", type=int, default=1)
    p.add_argument("--jobs-dir", dest="jobs_dir", default=None)
    a = p.parse_args(argv)
    prev = a.round - 1
    n = round_denials(a.jobs_dir, a.card, prev) if (a.card and prev >= 1) else 0
    print(reminder(a.worktree, strong=n >= threshold(), prev_round=prev, denials=n))
    return 0


if __name__ == "__main__":
    sys.exit(main())
