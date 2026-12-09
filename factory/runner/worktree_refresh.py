"""Refresh an unused card worktree to its start ref before the first round.

Timeout-split pre-creates child worktrees from a parent WIP. factory-job.sh only
runs ``git worktree add`` when the directory is missing, so an unused tree can
sit on a stale commit until the first round starts. If the card has no round
history, no unique commits, and a clean tree, move it to the card base
(``card_base`` / origin/main) and log that. Never reset a worktree that has
commits, uncommitted changes, or round history.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from typing import List, Optional, Sequence, Tuple

# Current-round files factory-job.sh has already created when it reaches the
# worktree step (exec >> log, echo running > status). These are not history.
_CURRENT_OK = (".log", ".status")
# Launch markers the orchestrator writes before factory-job.sh runs.
_LAUNCH_OK = (".started", ".state")
_ROUND_FILE_RE = re.compile(r"^(.+)\.r(\d+)\.(.+)$")


def _git(worktree: str, args: Sequence[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", worktree, *args],
        capture_output=True, text=True, timeout=timeout, check=False,
    )


def history_files(jobs_dir: str, card: str, current_round: int) -> List[str]:
    """Job files that mean this card already has round history.

    Ignores ``<card>.started`` / ``<card>.state`` and the current round's
    ``.log`` and ``.status``, which exist at first start before this check.
    """
    if not jobs_dir or not os.path.isdir(jobs_dir) or not card:
        return []
    prefix = card + "."
    out: List[str] = []
    try:
        names = os.listdir(jobs_dir)
    except OSError:
        return []
    for name in names:
        if not name.startswith(prefix):
            continue
        rest = name[len(prefix):]
        if name in (card + s for s in _LAUNCH_OK) or rest in ("started", "state"):
            continue
        m = _ROUND_FILE_RE.match(name)
        if m and m.group(1) == card:
            rnd, suffix = int(m.group(2)), "." + m.group(3)
            if rnd == current_round and suffix in _CURRENT_OK:
                continue
        out.append(name)
    return sorted(out)


def is_clean(worktree: str) -> bool:
    try:
        cp = _git(worktree, ["status", "--porcelain"])
    except (OSError, subprocess.TimeoutExpired):
        return False
    return cp.returncode == 0 and not (cp.stdout or "").strip()


def unique_commit_count(worktree: str, start_ref: str) -> Optional[int]:
    """Commits on HEAD not in *start_ref*, or None if git could not answer."""
    if not start_ref:
        return None
    try:
        cp = _git(worktree, ["rev-list", "--count", f"{start_ref}..HEAD"])
    except (OSError, subprocess.TimeoutExpired):
        return None
    if cp.returncode != 0:
        return None
    try:
        return int((cp.stdout or "").strip())
    except ValueError:
        return None


def head_sha(worktree: str) -> Optional[str]:
    try:
        cp = _git(worktree, ["rev-parse", "HEAD"])
    except (OSError, subprocess.TimeoutExpired):
        return None
    sha = (cp.stdout or "").strip()
    return sha if cp.returncode == 0 and sha else None


def resolve_ref(worktree: str, ref: str) -> Optional[str]:
    try:
        cp = _git(worktree, ["rev-parse", ref])
    except (OSError, subprocess.TimeoutExpired):
        return None
    sha = (cp.stdout or "").strip()
    return sha if cp.returncode == 0 and sha else None


def decide(worktree: str, start_ref: str, jobs_dir: str, card: str,
           current_round: int) -> Tuple[str, str]:
    """-> (action, reason). action is refresh, keep, or fresh (already at the base)."""
    if current_round != 1:
        return "keep", f"round history (starting r{current_round})"
    prior = history_files(jobs_dir, card, current_round)
    if prior:
        shown = ", ".join(prior[:6])
        extra = f" (+{len(prior) - 6} more)" if len(prior) > 6 else ""
        return "keep", f"round history ({shown}{extra})"
    if not worktree or not os.path.isdir(worktree):
        return "keep", "worktree missing"
    if not is_clean(worktree):
        return "keep", "uncommitted changes"
    n = unique_commit_count(worktree, start_ref)
    if n is None:
        return "keep", f"could not compare HEAD to {start_ref}"
    if n > 0:
        return "keep", f"{n} unique commit(s) not in {start_ref}"
    here, want = head_sha(worktree), resolve_ref(worktree, start_ref)
    if here and want and here == want:
        return "fresh", f"already at {start_ref}"
    return "refresh", f"unused worktree, no rounds, no unique commits, clean, behind {start_ref}"


def fetch_and_reset(worktree: str, start_ref: str) -> Tuple[bool, str]:
    """Fetch origin (best-effort) and reset --hard to *start_ref*. -> (ok, detail)."""
    try:
        remotes = _git(worktree, ["remote"])
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"fetch failed: {type(e).__name__}"
    if remotes.returncode == 0 and "origin" in remotes.stdout.split():
        try:
            fetch = _git(worktree, ["fetch", "origin"], timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, f"fetch failed: {type(e).__name__}"
        if fetch.returncode != 0:
            err = (fetch.stderr or fetch.stdout or "fetch failed").strip().splitlines()
            return False, f"fetch failed: {err[-1] if err else 'fetch failed'}"
    old = head_sha(worktree) or "unknown"
    try:
        reset = _git(worktree, ["reset", "--hard", start_ref])
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"reset failed: {type(e).__name__}"
    if reset.returncode != 0:
        err = (reset.stderr or reset.stdout or "reset failed").strip().splitlines()
        return False, f"reset failed: {err[-1] if err else 'reset failed'}"
    new = head_sha(worktree) or "unknown"
    return True, f"old={old[:12]} new={new[:12]} start_ref={start_ref}"


def run(worktree: str, start_ref: str, jobs_dir: str, card: str,
        current_round: int) -> str:
    """Decide, maybe reset, and return the job-log line (never raises)."""
    try:
        action, reason = decide(worktree, start_ref, jobs_dir, card, current_round)
    except Exception as e:  # noqa: BLE001 — fail closed, never abort the round
        return f"WORKTREE KEEP worktree={worktree} reason=decide failed: {type(e).__name__}"
    if action == "fresh":
        return f"WORKTREE FRESH worktree={worktree} already at {start_ref}"
    if action != "refresh":
        return f"WORKTREE KEEP worktree={worktree} reason={reason}"
    try:
        ok, detail = fetch_and_reset(worktree, start_ref)
    except Exception as e:  # noqa: BLE001
        return f"WORKTREE KEEP worktree={worktree} reason=reset failed: {type(e).__name__}"
    if not ok:
        return f"WORKTREE KEEP worktree={worktree} reason={detail}"
    return f"WORKTREE REFRESH worktree={worktree} {detail} ({reason})"


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Refresh an unused card worktree to its start ref")
    p.add_argument("--worktree", required=True)
    p.add_argument("--start-ref", required=True, dest="start_ref")
    p.add_argument("--jobs-dir", required=True, dest="jobs_dir")
    p.add_argument("--card", required=True)
    p.add_argument("--round", type=int, required=True)
    a = p.parse_args(argv)
    print(run(a.worktree, a.start_ref, a.jobs_dir, a.card, a.round))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
