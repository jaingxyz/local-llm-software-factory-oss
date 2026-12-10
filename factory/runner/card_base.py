"""Parse a card Base: line and choose the worktree start ref.

PRs still target origin/main (FACTORY_BASE). A timeout-split child may set
``Base: wip/timeout-split/<parent>-rN`` so factory-job.sh starts its worktree
from the saved parent WIP branch instead of a clean main.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from typing import Callable, Optional, Sequence

BASE_RE = re.compile(r"Base:\s*([A-Za-z0-9_./-]+)", re.I)
WIP_RE = re.compile(r"^wip/timeout-split/[A-Za-z0-9._-]+-r\d+$")


def parse_base(text: str) -> Optional[str]:
    """Return main or a WIP branch from the first Base: token, else None."""
    # A split child copies its parent's header (target-repo cards say "Base: main.") and
    # then carries its own "Base: wip/timeout-split/..." line, so a WIP base anywhere wins.
    # Only the header (before the first "## " section) is searched for the WIP base, so a
    # review quoted in the body cannot redirect a child; no header match falls back to the whole text.
    text = text or ""
    head = re.split(r"^## ", text, maxsplit=1, flags=re.M)[0]
    first: Optional[str] = None
    for m in BASE_RE.finditer(head if BASE_RE.search(head) else text):
        val = m.group(1).rstrip(".")
        if WIP_RE.fullmatch(val):
            return val
        if first is None:
            first = val if val == "main" else ""
    return first or None


def _origin_has_branch(repo: str, branch: str) -> bool:
    try:
        subprocess.run(
            ["git", "-C", repo, "fetch", "-q", "origin", branch],
            check=False, capture_output=True, timeout=30,
        )
        proc = subprocess.run(
            ["git", "-C", repo, "rev-parse", "--verify", "-q", f"origin/{branch}"],
            check=False, capture_output=True, timeout=15,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def start_ref(
    text: str,
    factory_base: str = "main",
    repo: Optional[str] = None,
    branch_exists: Optional[Callable[[str], bool]] = None,
) -> str:
    """Git ref to pass to ``git worktree add``. Always ``origin/<safe>``."""
    default_base = (factory_base or "main").strip() or "main"
    default = f"origin/{default_base}"
    base = parse_base(text)
    if not base or base == "main" or base == default_base:
        return default
    if branch_exists is not None:
        return f"origin/{base}" if branch_exists(base) else default
    if repo:
        if _origin_has_branch(repo, base):
            return f"origin/{base}"
        # Push may have failed; a local WIP branch still starts the child correctly.
        try:
            proc = subprocess.run(
                ["git", "-C", repo, "rev-parse", "--verify", "-q", f"refs/heads/{base}"],
                check=False, capture_output=True, timeout=15,
            )
            if proc.returncode == 0:
                return base
        except (OSError, subprocess.TimeoutExpired):
            pass
    return default


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Print the worktree start ref for a card")
    p.add_argument("--task", required=True, help="path to the card .md")
    p.add_argument("--repo", default=None)
    p.add_argument("--factory-base", default="main")
    a = p.parse_args(argv)
    try:
        with open(a.task, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        text = ""
    sys.stdout.write(start_ref(text, factory_base=a.factory_base, repo=a.repo))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
