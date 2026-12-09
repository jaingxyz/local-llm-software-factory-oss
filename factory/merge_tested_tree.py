"""Test once: skip the post-merge suite when the merged tree is the one the pre-merge pass tested.

The merge helper (``ops/hermes/factory-merge-pr.sh``) runs the target's full suite on a disposable
worktree of ``origin/<base>`` merged with the PR head before ``gh pr merge``. ``record`` saves what
that pass tested: the base SHA (the test merge's first parent), the PR head (its second parent) and
the tree hash. After the merge and the fast-forward, ``check`` compares the merged base tip with that
record. Only when the tip's first parent is the tested base, its second parent is the tested PR head
and its tree is the tested tree is the second run a duplicate; then ``check`` prints ``SKIP_LINE`` and
exits 0. Anything else (base moved, a different tree, not a merge commit, a missing or unreadable
record, a git error) exits 1 with the reason, and the helper runs the suite as before.

CLI::

    python -m factory.merge_tested_tree record --repo DIR --ref HEAD --out FILE
    python -m factory.merge_tested_tree check --repo DIR --ref main --record FILE

Design: docs/design/review-and-merge.md ("Test once"), docs/batched-testing.md.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional, Sequence, Tuple

SKIP_LINE = "post-merge suite skipped: identical to pre-merge tested tree"


class TreeError(RuntimeError):
    """A git query for the merge commit failed."""


@dataclass(frozen=True)
class TestedTree:
    base: str   # first parent of the tested merge: origin/<base> at test time
    head: str   # second parent: the PR head that was tested
    tree: str   # tree hash of the tested merge result

    __test__ = False  # not a pytest class


def _rev(repo: str, spec: str) -> str:
    r = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "--quiet", spec],
                       capture_output=True, text=True, timeout=30, check=False)
    out = r.stdout.strip()
    if r.returncode != 0 or not out:
        raise TreeError(f"cannot resolve {spec}")
    return out


def describe(repo: str, ref: str) -> TestedTree:
    """First parent, second parent and tree of the merge commit at ``ref``."""
    return TestedTree(base=_rev(repo, f"{ref}^1"), head=_rev(repo, f"{ref}^2"), tree=_rev(repo, f"{ref}^{{tree}}"))


def same_tree(merged: TestedTree, tested: TestedTree) -> Tuple[bool, str]:
    """(identical, reason). Identical only when base, head and tree all match the tested pass."""
    if merged.base != tested.base:
        return False, f"base moved: merge first parent {merged.base[:12]} != tested base {tested.base[:12]}"
    if merged.head != tested.head:
        return False, f"PR head differs: merge second parent {merged.head[:12]} != tested head {tested.head[:12]}"
    if merged.tree != tested.tree:
        return False, f"tree differs: merged tree {merged.tree[:12]} != tested tree {tested.tree[:12]}"
    return True, SKIP_LINE


def write_record(path: Path, rec: TestedTree) -> None:
    """Atomic write, so a half-written record never matches."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(asdict(rec), fh)
        fh.write("\n")
    os.replace(tmp, path)


def read_record(path: Path) -> Optional[TestedTree]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rec = TestedTree(base=str(data["base"]), head=str(data["head"]), tree=str(data["tree"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return rec if rec.base and rec.head and rec.tree else None


def check(repo: str, ref: str, record: Path) -> Tuple[bool, str]:
    tested = read_record(record)
    if tested is None:
        return False, f"no readable pre-merge record ({record.name})"
    try:
        merged = describe(repo, ref)
    except TreeError as e:
        return False, f"{ref} is not a readable merge commit ({e})"
    return same_tree(merged, tested)


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m factory.merge_tested_tree")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record", help="record the tested base, head and tree of a test merge")
    r.add_argument("--repo", required=True)
    r.add_argument("--ref", default="HEAD")
    r.add_argument("--out", required=True, type=Path)
    c = sub.add_parser("check", help="exit 0 (and print the skip line) when the merged tip is the tested tree")
    c.add_argument("--repo", required=True)
    c.add_argument("--ref", required=True)
    c.add_argument("--record", required=True, type=Path)
    a = p.parse_args(argv)
    if a.cmd == "record":
        try:
            rec = describe(a.repo, a.ref)
        except TreeError as e:
            print(f"pre-merge tested tree not recorded: {e}", file=sys.stderr)
            return 1
        write_record(a.out, rec)
        print(f"pre-merge tested tree recorded: base {rec.base[:12]} head {rec.head[:12]} tree {rec.tree[:12]}")
        return 0
    ok, why = check(a.repo, a.ref, a.record)
    print(why if ok else f"post-merge suite runs: {why}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
