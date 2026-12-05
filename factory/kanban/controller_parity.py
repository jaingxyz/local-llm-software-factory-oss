"""S7 live parity check: the dispatcher's start pick vs the Rust controller's.

Reads the live state (inbox ``queue.json``, ``tasks/`` specs and markers,
``jobs/`` markers, ``scripts/`` wrappers, factory flags, cost caps), computes
the ordered ready set and its first card (the *start pick*) both ways, and prints
``MATCH`` or a diff of card names only.

* **Python** is ``factory.kanban.start_pick.start_pick`` — the same selection the
  tick runs (``is_card_eligible`` + ``order_eligible``), side-effect free.
* **Rust** is the binary with ``--dry-run``, ``--shadow`` pointed at a temp
  file, and a temp copy of the tasks dir.  It only reports the first card, so
  the full ready set is drained by adding a temp ``<card>.hold`` for each card
  it returns until it returns none.

The merged set: by default each side computes its own from ``git log --merges
main`` in ``--repo-root`` plus the ``jobs/<card>.merged`` / ``tasks/<card>.done``
markers (``get_merged_cards_from_git`` vs the binary's twin), so the Rust merge
parsing is checked too.  ``check(..., merged_cards=...)`` gives both sides the
same set instead (tests).  Not modelled on either side: the board column and
live crons (none are passed).

Strictly read-only; the controller flag is only read, never set.

Exit codes: 0 match, 1 divergence, 2 error (no cargo, build/binary failure).

Usage::

    python -m factory.kanban.controller_parity --live [--hermes-home PATH] [--repo-root PATH]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from typing import Dict, List, Optional, Set, Tuple

from factory.flags import REPO_ROOT, get_flag
from factory.inbox.processor import load_queue
from factory.kanban.cards import get_merged_cards_from_git, merged_marker_cards
from factory.kanban.start_pick import ready_set

TARGET_DIR = os.path.join(tempfile.gettempdir(), "factory-cell-controller-target")


def target_dir(repo_root: str = REPO_ROOT) -> str:
    """Per-checkout cargo target dir.

    A single shared dir lets one worktree's (older) build sit in
    ``release/factory-cell-controller`` while cargo considers another worktree's
    sources fresh and does not re-uplift, so tests ran a stale binary.
    """
    # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1 -- non-security identifier, not used for integrity
    tag = hashlib.sha1(os.path.realpath(repo_root).encode(), usedforsecurity=False).hexdigest()[:10]
    return f"{TARGET_DIR}-{tag}"
# tasks/ files the selection reads (specs and markers); everything else is not copied.
_TASK_SUFFIXES = (".md", ".hold", ".failed", ".done")


class ParityError(Exception):
    """The check could not run (rc 2)."""


def live_paths(hermes_home: str, repo_root: str) -> Dict[str, str]:
    """Live state file paths, as the dispatcher resolves them."""
    handoffs = os.path.join(hermes_home, "handoffs")
    inbox = os.path.join(handoffs, "inbox")
    return {
        "inbox_dir": inbox,
        "queue": os.path.join(inbox, "state", "queue.json"),
        "waiting": os.path.join(inbox, "state", "waiting.json"),
        "tasks_dir": os.path.join(handoffs, "tasks"),
        "jobs_dir": os.path.join(handoffs, "jobs"),
        "scripts_dir": os.path.join(hermes_home, "scripts"),
        "flags": os.path.join(repo_root, "config", "factory-flags.yaml"),
        "caps": os.path.join(repo_root, "config", "cost-caps.yaml"),
    }


def build_binary(repo_root: str = REPO_ROOT) -> str:
    """Build the Rust binary (into a temp target dir) if needed; return its path."""
    if shutil.which("cargo") is None:
        raise ParityError("cargo not available; cannot build Rust binary")
    manifest = os.path.join(repo_root, "controller", "Cargo.toml")
    if not os.path.exists(manifest):
        raise ParityError(f"missing {manifest}")
    proc = subprocess.run(
        ["cargo", "build", "--release", "--quiet", "--manifest-path", manifest],
        env=dict(os.environ, CARGO_TARGET_DIR=target_dir(repo_root)),
        capture_output=True, text=True, timeout=600,
    )
    if proc.returncode != 0:
        raise ParityError(f"cargo build failed: {proc.stderr.strip()[-500:]}")
    return os.path.join(target_dir(repo_root), "release", "factory-cell-controller")


def _orchestrator_on(flags_path: str) -> bool:
    return get_flag("kanban_orchestrator", "off", flags_path, ("off", "on")) == "on"


def python_merged(paths: Dict[str, str], repo_root: str) -> Set[str]:
    """The dispatcher's merged set for these paths."""
    return get_merged_cards_from_git(repo_root, jobs_dir=paths["jobs_dir"], tasks_dir=paths["tasks_dir"])


def python_ready_set(paths: Dict[str, str], merged_cards: Set[str]) -> List[str]:
    """The tick's ordered ready set (``start_pick.ready_set``); empty when the orchestrator is off."""
    if not _orchestrator_on(paths["flags"]):
        return []
    return ready_set(paths["tasks_dir"], paths["jobs_dir"], paths["scripts_dir"],
                     load_queue(paths["inbox_dir"]), merged_cards)


def _copy_tasks(src: str, dst: str) -> None:
    os.makedirs(dst, exist_ok=True)
    try:
        names = os.listdir(src)
    except OSError:
        return
    for n in names:
        p = os.path.join(src, n)
        if n.endswith(_TASK_SUFFIXES) and os.path.isfile(p):
            shutil.copyfile(p, os.path.join(dst, n))


def rust_ready_set(
    binary: str,
    paths: Dict[str, str],
    scratch: str,
    repo_root: str,
    merged_cards: Optional[Set[str]] = None,
) -> List[str]:
    """Ordered Rust ready set, drained one ``next_card`` at a time on temp holds."""
    tasks = os.path.join(scratch, "rust-tasks")
    _copy_tasks(paths["tasks_dir"], tasks)
    cmd = [binary, "--repo-root", repo_root,
           "--queue", paths["queue"], "--waiting", paths["waiting"],
           "--tasks-dir", tasks, "--jobs-dir", paths["jobs_dir"], "--scripts-dir", paths["scripts_dir"],
           "--flags", paths["flags"], "--caps", paths["caps"],
           "--shadow", os.path.join(scratch, "shadow.jsonl"), "--dry-run"]
    if merged_cards is not None:
        cmd += ["--merged-cards", json.dumps(sorted(merged_cards))]
    ready: List[str] = []
    n_specs = sum(1 for n in os.listdir(tasks) if n.endswith(".md"))
    for _ in range(n_specs + 1):
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise ParityError(f"Rust binary failed: {proc.stderr.strip()[-500:]}")
        try:
            card = json.loads(proc.stdout).get("next_card")
        except (ValueError, AttributeError) as e:
            raise ParityError(f"Rust binary output not JSON: {e}")
        if not card:
            return ready
        if card in ready:
            raise ParityError(f"Rust binary returned {card} twice")
        ready.append(card)
        open(os.path.join(tasks, f"{card}.hold"), "w").close()
    raise ParityError("Rust ready set did not terminate")


def diff_sets(py: List[str], rust: List[str]) -> Tuple[int, str]:
    """Compare two ordered ready sets; return (rc, message of card names only).

    The start pick is each list's first card; a ready-set match implies a
    start-pick match.
    """
    py_pick, rust_pick = (py[0] if py else None), (rust[0] if rust else None)
    if py == rust:
        return 0, f"MATCH (start pick: {py_pick or 'none'}; {len(py)} ready: {', '.join(py) or 'none'})"
    lines = ["DIVERGENCE"]
    if py_pick != rust_pick:
        lines.append(f"  start pick python: {py_pick or 'none'}; rust: {rust_pick or 'none'}")
    only_py = [c for c in py if c not in rust]
    only_rust = [c for c in rust if c not in py]
    if only_py:
        lines.append("  only python: " + ", ".join(only_py))
    if only_rust:
        lines.append("  only rust:   " + ", ".join(only_rust))
    if not only_py and not only_rust:
        lines.append("  order python: " + ", ".join(py))
        lines.append("  order rust:   " + ", ".join(rust))
    return 1, "\n".join(lines)


def check(
    paths: Dict[str, str],
    merged_cards: Optional[Set[str]] = None,
    binary: Optional[str] = None,
    repo_root: str = REPO_ROOT,
) -> Tuple[int, str]:
    """Run the parity check against ``paths``; never writes outside a temp dir.

    ``merged_cards`` None: each side reads git in ``repo_root`` itself.  Given:
    both sides use it as the git part of the merged set (markers still count).
    """
    try:
        binary = binary or build_binary(repo_root)
        if merged_cards is None:
            py_merged = python_merged(paths, repo_root)
        else:
            py_merged = set(merged_cards) | merged_marker_cards(paths["jobs_dir"], paths["tasks_dir"])
        with tempfile.TemporaryDirectory(prefix="fcc-parity-") as scratch:
            py = python_ready_set(paths, py_merged)
            rust = rust_ready_set(binary, paths, scratch, repo_root, merged_cards)
    except ParityError as e:
        return 2, f"ERROR: {e}"
    except (OSError, subprocess.SubprocessError) as e:
        return 2, f"ERROR: {e}"
    return diff_sets(py, rust)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--live", action="store_true", help="check the live HERMES_HOME state files")
    ap.add_argument("--hermes-home", default=None,
                    help="HERMES_HOME (default: $HERMES_HOME or ~/.hermes)")
    ap.add_argument("--repo-root", default=REPO_ROOT,
                    help="repo with config/, the controller crate and main's merges (default: this repo)")
    args = ap.parse_args(argv)
    if not args.live:
        ap.print_help()
        return 2
    home = args.hermes_home or os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    rc, msg = check(live_paths(home, args.repo_root), repo_root=args.repo_root)
    print(msg)
    return rc


if __name__ == "__main__":
    sys.exit(main())
