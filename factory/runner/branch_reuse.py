"""Start a card worktree on a card branch that already exists.

factory-job.sh creates ``card/<card>`` with ``git worktree add -b``. That fails
when the branch is already there, which happens for timeout-split children: the
split seeds ``card/<child>`` from the parent's WIP commit ("carry partial work
forward"). This module reuses such a branch without ever resetting it:

* branch not checked out anywhere, and its tip is an ancestor of the start ref or
  descends from it: attach a worktree to it (``create`` when the branch is missing).
* branch checked out in a clean worktree directory named for the card but in the
  wrong place (older splits pre-created children flat under the worktree root
  while target repos use ``<root>/<target>/<card>``): ``git worktree move`` it.
* branch registered to a directory that no longer exists: ``worktree add --force``
  (no prune, nothing deleted).
* anything else (diverged branch, dirty or unrelated checkout): refuse with a reason.

Never deletes, resets, or force-moves a branch.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import List, Optional, Sequence


@dataclass
class Plan:
    action: str  # create | attach | attach-force | move | refuse
    reason: str = ""
    other: str = ""  # path of the existing checkout (move / attach-force)


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=60, check=False)


def _rev(repo: str, ref: str) -> Optional[str]:
    p = _git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None


def _is_ancestor(repo: str, a: str, b: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", a, b).returncode == 0


def _checkout_of(repo: str, branch: str) -> Optional[str]:
    """Path of the worktree that has *branch* checked out, if any."""
    p = _git(repo, "worktree", "list", "--porcelain")
    path = None
    for line in p.stdout.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line.strip() == f"branch refs/heads/{branch}":
            return path
    return None


def plan(repo: str, branch: str, worktree: str, start_ref: str) -> Plan:
    tip = _rev(repo, f"refs/heads/{branch}")
    if tip is None:
        return Plan("create")
    seed = _rev(repo, start_ref)
    if seed is None:
        return Plan("refuse", f"start ref {start_ref} does not resolve")
    if not (_is_ancestor(repo, tip, seed) or _is_ancestor(repo, seed, tip)):
        return Plan("refuse", f"{branch} has diverged from {start_ref}; not resetting it")
    other = _checkout_of(repo, branch)
    if other is None:
        return Plan("attach")
    if not os.path.isdir(other):
        return Plan("attach-force", other=other)  # stale registration (dir gone), including at worktree itself
    if os.path.realpath(other) == os.path.realpath(worktree):
        return Plan("refuse", f"{branch} is already registered at {worktree}")
    card = branch.split("/", 1)[-1]
    if os.path.basename(os.path.normpath(other)) != card:
        return Plan("refuse", f"{branch} is checked out at {other}")
    if _git(other, "status", "--porcelain").stdout.strip():
        return Plan("refuse", f"{branch} is checked out at {other} with uncommitted changes; not moving it")
    return Plan("move", other=other)


def ensure_worktree(repo: str, card: str, worktree: str, start_ref: str, out=sys.stderr) -> int:
    branch = f"card/{card}"
    p = plan(repo, branch, worktree, start_ref)
    if p.action == "refuse":
        print(f"branch_reuse: refused: {p.reason}", file=out)
        return 1
    os.makedirs(os.path.dirname(os.path.normpath(worktree)), exist_ok=True)
    if p.action == "create":
        cmd: List[str] = ["worktree", "add", "-q", "-b", branch, worktree, start_ref]
    elif p.action == "move":
        print(f"branch_reuse: moving clean pre-created worktree {p.other} -> {worktree}", file=out)
        cmd = ["worktree", "move", p.other, worktree]
    elif p.action == "attach-force":
        print(f"branch_reuse: {branch} was registered at missing {p.other}; attaching at {worktree}", file=out)
        cmd = ["worktree", "add", "-q", "--force", worktree, branch]
    else:
        behind = _rev(repo, f"refs/heads/{branch}") != _rev(repo, start_ref) and _is_ancestor(repo, f"refs/heads/{branch}", start_ref)
        print(f"branch_reuse: reusing existing {branch} (not reset{'; it is behind ' + start_ref if behind else ''}) at {worktree}", file=out)
        cmd = ["worktree", "add", "-q", worktree, branch]
    r = _git(repo, *cmd)
    if r.returncode != 0:
        print(f"branch_reuse: git {' '.join(cmd[:2])} failed: {(r.stderr or r.stdout).strip()}", file=out)
        return 1
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Create or reuse a card worktree")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--card", required=True)
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--start-ref", required=True)
    a = ap.parse_args(argv)
    return ensure_worktree(a.repo, a.card, a.worktree, a.start_ref)


if __name__ == "__main__":
    raise SystemExit(main())
