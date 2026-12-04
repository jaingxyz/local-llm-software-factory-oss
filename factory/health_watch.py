"""Post-merge health watch (factory-143).

Runs on the 5-minute status-reaper tick (``ops/hermes/factory-status-reaper.sh``) once a
``jobs/<card>.merged`` marker exists. Two triggers:

* idle with queue: a live (not held, not merged) card is queued, the newest merge is at
  least 30 minutes old, and no factory round status was written since that merge;
* repeated merged-path failure: the same failure signature was recorded at least twice
  (``--record-failure``; the merge helper records post-merge pytest failures on main).

The offending card is the newest ``*.merged`` marker for the idle trigger, and the card of
the first recorded failure with the repeated signature for the failure trigger. The revert
is a normal PR: a branch from ``origin/main`` in a temporary worktree, ``git revert -m 1``
of the card's ``merge_commit`` (from its ``.merged`` marker), a plain push, ``gh pr
create`` and ``gh pr merge --merge`` pinned to the revert commit. No force-push, no branch
delete, and the main checkout is never switched. Then the card is held through the inbox
hold path (which also drops it from the queue, so the rest resumes) with the reason, and a
``jobs/<card>.reverted`` marker keeps later ticks from reverting it again.

CLI::

    python -m factory.health_watch --tasks-dir T --jobs-dir J --inbox-dir I --repo R \
        [--now TS] [--idle-seconds 1800] [--failure-threshold 2] [--dry-run]
    python -m factory.health_watch --jobs-dir J --record-failure --card C --signature SIG

Exit 0 = healthy (or failure recorded). Exit 1 = reverted. Exit 2 = trigger fired but the
revert could not complete, or usage error.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from factory.inbox.processor import apply_decision, load_queue
from factory.inbox.schema import Decision

IDLE_SECONDS = 30 * 60
DEFAULT_FAILURE_THRESHOLD = 2
GIT_TIMEOUT_S = 300

Runner = Callable[..., Any]  # runner(cmd, cwd=None) -> object with returncode/stdout


def _run(cmd: List[str], cwd: Optional[str] = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False,
                          timeout=GIT_TIMEOUT_S)


def read_marker(path: Path) -> Dict[str, Any]:
    """Parse a ``<card>.merged`` marker into {card, path, mtime, merge_commit}."""
    mc = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("merge_commit="):
            mc = line.split("=", 1)[1].strip() or None
            break
    return {"card": path.name[: -len(".merged")], "path": str(path),
            "mtime": path.stat().st_mtime, "merge_commit": mc}


def newest_merged_marker(jobs_dir: str) -> Optional[Dict[str, Any]]:
    markers = []
    for p in Path(jobs_dir).glob("*.merged"):
        try:
            markers.append(read_marker(p))
        except OSError:
            continue
    return max(markers, key=lambda m: m["mtime"], default=None)


def merged_failures(jobs_dir: str) -> List[Dict[str, Any]]:
    """All recorded post-merge failures, oldest first."""
    out: List[Tuple[float, Dict[str, Any]]] = []
    for p in Path(jobs_dir).glob("*.merged-fail-*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("signature") and data.get("card"):
            out.append((float(data.get("t", p.stat().st_mtime)), data))
    return [d for _, d in sorted(out, key=lambda x: x[0])]


def repeated_failure(jobs_dir: str, threshold: int) -> Optional[Tuple[str, str, int]]:
    """(offending card, signature, count) for the first signature seen ``threshold`` times.

    The offending card is the card of the first failure with that signature: the merge
    after which the failure first appeared. Cards already reverted are ignored."""
    first: Dict[str, str] = {}
    count: Dict[str, int] = {}
    for d in merged_failures(jobs_dir):
        sig = d["signature"]
        first.setdefault(sig, d["card"])
        count[sig] = count.get(sig, 0) + 1
    for sig, n in count.items():
        card = first[sig]
        if n >= threshold and not _reverted(jobs_dir, card):
            return card, sig, n
    return None


def _reverted(jobs_dir: str, card: str) -> bool:
    """True once a revert was done or attempted; a failed attempt is not retried every tick."""
    return any((Path(jobs_dir) / f"{card}.{s}").exists() for s in ("reverted", "revert-failed"))


def _has_merged_marker(card: str, jobs_dir: str) -> bool:
    return (Path(jobs_dir) / f"{card}.merged").exists()


def live_queue(inbox_dir: str, tasks_dir: str, jobs_dir: str) -> List[str]:
    """Queued cards that could still start: not held, merged, or failed, and not waiting on ``after``.

    A card with an active ``.failed`` marker, or whose sequential ``after`` predecessor
    has not merged, cannot start. Counting either as live would let a blocked queue
    look like a post-merge stall and revert a healthy merge.
    """
    from factory.kanban.cards import is_failed_marker_active

    live: List[str] = []
    for e in load_queue(inbox_dir):
        card = e["card"]
        if (Path(tasks_dir) / f"{card}.hold").exists() or _has_merged_marker(card, jobs_dir):
            continue
        if is_failed_marker_active(card, tasks_dir, jobs_dir, set()):
            continue
        after = (e.get("after") or "").strip()
        if after and not _has_merged_marker(after, jobs_dir):
            continue
        live.append(card)
    return live


def _entry_ts(entry: Dict[str, Any]) -> Optional[float]:
    """Queue entry ``ts`` (local "%Y-%m-%d %H:%M:%S", as save_queue callers write it) as epoch."""
    try:
        return time.mktime(time.strptime(str(entry.get("ts")), "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return None


def queued_since(inbox_dir: str, cards: List[str]) -> Optional[float]:
    """When the oldest of ``cards`` entered the queue (None if no entry carries a ts)."""
    live = set(cards)
    stamps = [t for e in load_queue(inbox_dir) if e["card"] in live
              for t in [_entry_ts(e)] if t is not None]
    return min(stamps) if stamps else None


def job_started_since(jobs_dir: str, since: float) -> bool:
    """A factory round writes jobs/<card>.rN.status when it starts; any newer one counts."""
    for p in Path(jobs_dir).glob("*.r*.status"):
        try:
            if p.stat().st_mtime >= since:
                return True
        except OSError:
            continue
    return False


def revert_branch_name(card: str, ts: str) -> str:
    return f"revert/{card}-{ts}"


def _rc(proc: Any) -> int:
    rc = getattr(proc, "returncode", proc)
    return rc if isinstance(rc, int) else 0


def revert_via_pr(card: str, repo: str, merge_commit: str, reason: str, *,
                  runner: Runner = _run, ts: Optional[str] = None,
                  workdir: Optional[str] = None) -> Tuple[bool, str]:
    """Open and merge a revert PR for ``merge_commit``. Returns (ok, detail).

    The branch is cut from origin/main in a temporary worktree, so the main checkout stays
    on main. gh runs inside that worktree, so it targets this repo. The merge is pinned to
    the revert commit (``--match-head-commit``) and keeps the branch."""
    ts = ts or time.strftime("%Y%m%d-%H%M%S")
    branch = revert_branch_name(card, ts)
    wt = os.path.join(workdir or tempfile.mkdtemp(prefix="factory-revert-"), "wt")
    steps: List[Tuple[List[str], Optional[str]]] = [
        (["git", "-C", repo, "fetch", "-q", "origin", "main"], None),
        (["git", "-C", repo, "worktree", "add", "-q", "-b", branch, wt, "origin/main"], None),
        (["git", "-C", wt, "revert", "-m", "1", "--no-edit", merge_commit], None),
        (["git", "-C", wt, "push", "origin", f"{branch}:refs/heads/{branch}"], None),
        (["gh", "pr", "create", "--base", "main", "--head", branch,
          "--title", f"Revert {card} after a failed post-merge health check",
          "--body", f"Automatic revert by the post-merge health watch.\n\nReason: {reason}\n\n"
                    f"<!-- factory-card: {card} -->"], wt),
    ]
    try:
        for cmd, cwd in steps:
            proc = runner(cmd, cwd=cwd)
            if _rc(proc):
                return False, f"rc={_rc(proc)} on: {' '.join(cmd[:4])}"
        head = runner(["git", "-C", wt, "rev-parse", "HEAD"], cwd=None)
        sha = str(getattr(head, "stdout", "") or "").strip()
        if _rc(head) or not sha:
            return False, "cannot resolve the revert commit"
        merge = ["gh", "pr", "merge", branch, "--merge", "--match-head-commit", sha]
        proc = runner(merge, cwd=wt)
        if _rc(proc):
            return False, f"rc={_rc(proc)} on: gh pr merge {branch}"
        return True, f"reverted {merge_commit[:7]} via {branch} ({sha[:7]})"
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"revert raised {type(e).__name__}: {e}"
    finally:
        try:
            runner(["git", "-C", repo, "worktree", "remove", "--force", wt], cwd=None)
        except (OSError, subprocess.SubprocessError):
            pass


def hold_card(card: str, tasks_dir: str, inbox_dir: str, reason: str) -> str:
    """Hold ``card`` through the inbox hold path (drops it from the queue) and record why."""
    apply_decision(Decision(hold=[card]), "health-watch", tasks_dir, inbox_dir)
    path = Path(tasks_dir) / f"{card}.hold"
    with path.open("a", encoding="utf-8") as f:
        f.write(f"held by health watch at {time.strftime('%F %T')}\nreason: {reason}\n")
    return str(path)


def check(*, tasks_dir: str, jobs_dir: str, inbox_dir: str, now: float,
          idle_seconds: int = IDLE_SECONDS,
          failure_threshold: int = DEFAULT_FAILURE_THRESHOLD) -> Dict[str, Any]:
    """Decide without side effects: {status, reason, offending}. status: healthy|idle|failures."""
    hit = repeated_failure(jobs_dir, failure_threshold)
    if hit:
        card, sig, n = hit
        return {"status": "failures", "offending": card,
                "reason": f"merged code path failed {n} times with the same signature ({sig}) "
                          f"since {card} merged"}
    merged = newest_merged_marker(jobs_dir)
    if merged is None:
        return {"status": "healthy", "offending": None, "reason": "no merge recorded"}
    card = merged["card"]
    if _reverted(jobs_dir, card):
        return {"status": "healthy", "offending": None, "reason": f"{card} already reverted"}
    queued = live_queue(inbox_dir, tasks_dir, jobs_dir)
    if not queued:
        return {"status": "healthy", "offending": None, "reason": "no live cards queued"}
    # Idle is measured from when the queue had a live card after the merge, not from the merge
    # itself: a card queued after a quiet night is not a stall.
    since = max(merged["mtime"], queued_since(inbox_dir, queued) or merged["mtime"])
    if now - since < idle_seconds or job_started_since(jobs_dir, merged["mtime"]):
        return {"status": "healthy", "offending": None, "reason": "queue is moving"}
    mins = int((now - since) // 60)
    return {"status": "idle", "offending": card,
            "reason": f"{len(queued)} card(s) queued and no factory job started for {mins} "
                      f"minutes after {card} merged"}


def maybe_revert_and_hold(*, tasks_dir: str, jobs_dir: str, inbox_dir: str, repo: str,
                          now: float, idle_seconds: int = IDLE_SECONDS,
                          failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
                          runner: Runner = _run, dry_run: bool = False,
                          workdir: Optional[str] = None) -> Dict[str, Any]:
    res = check(tasks_dir=tasks_dir, jobs_dir=jobs_dir, inbox_dir=inbox_dir, now=now,
                idle_seconds=idle_seconds, failure_threshold=failure_threshold)
    res.update(hold_path=None, resumed=False)
    if res["status"] == "healthy":
        return res
    card = res["offending"]
    marker = Path(jobs_dir) / f"{card}.merged"
    try:
        merge_commit = read_marker(marker)["merge_commit"]
    except OSError:
        merge_commit = None
    if dry_run:
        res["reason"] += " (dry run)"
        return res
    if merge_commit:
        ok, detail = revert_via_pr(card, repo, merge_commit, res["reason"], runner=runner,
                                   workdir=workdir)
    else:
        ok, detail = False, f"no merge_commit in {marker.name}"
    if not ok:
        res.update(status="revert-failed", reason=f"{res['reason']}; {detail}")
        (Path(jobs_dir) / f"{card}.revert-failed").write_text(
            f"when={time.strftime('%F %T')}\nreason={res['reason']}\n", encoding="utf-8")
        return res
    (Path(jobs_dir) / f"{card}.reverted").write_text(
        f"when={time.strftime('%F %T')}\nmerge_commit={merge_commit}\n{detail}\nreason={res['reason']}\n",
        encoding="utf-8")
    res["hold_path"] = hold_card(card, tasks_dir, inbox_dir, f"{res['reason']}; {detail}")
    res.update(status="reverted", resumed=True, reason=f"{res['reason']}; {detail}")
    return res


def record_merged_failure(jobs_dir: str, card: str, signature: str, note: str = "",
                          now: Optional[float] = None) -> str:
    """Record one post-merge failure. The same signature recorded twice fires the watch."""
    t = time.time() if now is None else now
    path = Path(jobs_dir) / f"{card}.merged-fail-{t:.6f}.json"
    path.write_text(json.dumps({"card": card, "signature": signature, "note": note, "t": t}),
                    encoding="utf-8")
    return str(path)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Post-merge health watch")
    ap.add_argument("--jobs-dir", required=True)
    ap.add_argument("--tasks-dir")
    ap.add_argument("--inbox-dir")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--now", type=float, default=None)
    ap.add_argument("--idle-seconds", type=int, default=IDLE_SECONDS)
    ap.add_argument("--failure-threshold", type=int, default=DEFAULT_FAILURE_THRESHOLD)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--record-failure", action="store_true")
    ap.add_argument("--card", default="")
    ap.add_argument("--signature", default="")
    ap.add_argument("--note", default="")
    args = ap.parse_args(argv)

    if args.record_failure:
        if not (args.card and args.signature):
            print("--card and --signature are required with --record-failure", file=sys.stderr)
            return 2
        print(f"recorded merged-path failure: {record_merged_failure(args.jobs_dir, args.card, args.signature, args.note)}")
        return 0
    if not (args.tasks_dir and args.inbox_dir):
        print("--tasks-dir and --inbox-dir are required", file=sys.stderr)
        return 2
    res = maybe_revert_and_hold(
        tasks_dir=args.tasks_dir, jobs_dir=args.jobs_dir, inbox_dir=args.inbox_dir,
        repo=args.repo, now=time.time() if args.now is None else args.now,
        idle_seconds=args.idle_seconds, failure_threshold=args.failure_threshold,
        dry_run=args.dry_run)
    print(f"health watch: {res['status']}: {res['reason']}")
    if res["status"] == "healthy":
        return 0
    return 1 if res["status"] == "reverted" else 2


if __name__ == "__main__":
    sys.exit(main())
