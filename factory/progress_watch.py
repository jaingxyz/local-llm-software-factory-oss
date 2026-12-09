"""Merge-progress watch: flags a factory that is busy but not getting anything merged.

The older watches look at activity: is a job running, did a ``jobs/`` status file change in the
last 30 minutes. A card that times out, is split into smaller cards, and is retried keeps
rewriting those files, so activity watches call it healthy while nothing ships. On 4 Dec 2026 one
card family (a card, then its split children, then their children) ran about seven hours with no
merge and the queue grew from 4 to 8 cards.

This watch measures progress instead: the time of the newest card merge, and what the factory has
done *since* then.

* ``status=ok``: a card (or a hand-made merge on main) merged within ``--hours`` (default 3), or nothing is queued or running.
* ``status=no-progress``: nothing has merged for ``--hours`` and a card is queued or running.
  The report names the card family that keeps retrying or splitting (rounds that ended failed,
  aborted or empty, and split children created since the last merge), when there is one.

A merge in progress counts as progress (2026-12-08): a live, progressing ``factory-merge-pr.sh`` (any
card, any target repo) makes the verdict ``ok``, and a live ``jobs/<card>.merge-pending`` marker counts
as the last merge until the ``.merged`` marker is written.  On 8 Dec 2026 the watch said "nothing merged
for 3h" at 16:07 while a Plumerize card had merged on GitHub at 15:49; its ``.merged`` marker was only
written at 16:08.  A hung merge helper (no progress for an hour) does not count.

Limits: a factory that is paused on purpose (kill switch, low-memory pause, cron disabled) with cards
queued for more than ``--hours`` is also reported as no-progress; the report is a prompt to look, not proof of a
loop. Only timeout splits (task text carrying ``hermes_timeout_split``) count as split children.

Card families: a split child adds one ``-<letter>`` to its parent's id, so
``x-147-recall-c-a-a`` belongs to the family ``x-147-recall``.

CLI::

    python -m factory.progress_watch --jobs-dir J --tasks-dir T --queue-file Q [--repo R]
        [--hours 3] [--now TS] [--json]

Exit 0 = ok, 3 = no-progress, 2 = usage error. Read-only: it writes nothing.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

DEFAULT_HOURS = 3.0
_SPLIT_SUFFIX = re.compile(r"^(?P<root>.+?)(?:-[a-z])+$")
_ROUND_STATUS = re.compile(r"^(?P<card>.+)\.r(?P<n>\d+)\.status$")
BAD_ROUND = ("failed", "aborted")  # a round status that starts with one of these made no progress


def family_root(card: str) -> str:
    """The card family: the id without its trailing split letters (``-a``, ``-c-a``, ...)."""
    m = _SPLIT_SUFFIX.match(card)
    return m.group("root") if m else card


def last_merge(jobs_dir: str, repo: Optional[str] = None,
               tasks_dir: Optional[str] = None) -> Tuple[Optional[float], Optional[str]]:
    """(time, source) of the newest card merge: the latest of ``jobs/*.merged`` markers (every card, any
    target repo), ``jobs/<card>.merge-pending`` markers and the ``.merge-pending.cleared-<ts>`` files they
    are renamed to (the merge script exited 0 and the merge is done in the target repo, but ``.merged``
    is only written by a later orchestrator tick), ``tasks/*.done`` markers and the newest merge commit on
    the factory repo main (merges made by hand or from a ``direct/`` branch leave no marker).  Generic: no
    repo names, no per-project config.  A merge-pending marker that never resolves (fail-closed target
    lookup) still counts once, from its own mtime, so it can delay a no-progress report by at most one
    ``--hours`` window."""
    stamps: List[Tuple[float, str]] = []
    for d, pat, label in ((jobs_dir, "*.merged", "jobs"), (jobs_dir, "*.merge-pending", "jobs"),
                          (jobs_dir, "*.merge-pending.cleared-*", "jobs"),
                          (tasks_dir, "*.done", "tasks")):
        if not d:
            continue
        for p in Path(d).glob(pat):
            try:
                if not p.name.startswith("."):
                    stamps.append((p.stat().st_mtime, f"{label}/{p.name}"))
            except OSError:
                continue
    if repo:
        try:
            out = subprocess.run(["git", "-C", repo, "log", "--first-parent", "--merges", "-1",
                                  "--format=%ct", "main"], capture_output=True, text=True,
                                 timeout=30, check=False).stdout.strip()
            if out:
                stamps.append((float(out), "factory repo git log"))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return max(stamps) if stamps else (None, None)


def last_merge_time(jobs_dir: str, repo: Optional[str] = None,
                    tasks_dir: Optional[str] = None) -> Optional[float]:
    return last_merge(jobs_dir, repo, tasks_dir)[0]


NO_MERGE_PROC_ENV = "FACTORY_PROGRESS_WATCH_NO_MERGE_PROC"  # set (e.g. in tests) to skip the process check


def merge_helper_running(jobs_dir: str, now: float, proc_runner=None) -> Optional[str]:
    """Detail string when a ``factory-merge-pr.sh`` (any card) is alive and progressing, else None.
    A hung merge helper (no progress for an hour) returns None so the stall is still reported.  If the
    helper's age cannot be read (``ps`` fails), merge_aware treats it as progressing.
    Uses the shared merge-aware check (factory/merge_aware.py, PR #292).  Set
    ``FACTORY_PROGRESS_WATCH_NO_MERGE_PROC=1`` to skip the check (tests that must not see the host)."""
    if proc_runner is None and os.environ.get(NO_MERGE_PROC_ENV, "").strip() not in ("", "0"):
        return None
    try:
        from factory.merge_aware import merge_activity
        busy, _hung = merge_activity(jobs_dir, now, proc_runner=proc_runner, check_tick_lock=False)
    except Exception as e:  # never crash the watch, but leave a trace
        print(f"progress watch: merge-helper check unavailable ({type(e).__name__}: {e})", file=sys.stderr)
        return None
    if busy is not None and busy.kind == "merge-running" and busy.busy:
        return busy.detail
    return None


def queued_cards(queue_file: str) -> List[str]:
    try:
        data = json.loads(Path(queue_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    cards = data.get("cards", []) if isinstance(data, dict) else []
    return [str(c.get("card")) for c in cards if isinstance(c, dict) and c.get("card")]


def _created(p: Path) -> float:
    st = p.stat()
    return float(getattr(st, "st_birthtime", st.st_mtime))


def _is_timeout_split(task_file: Path) -> bool:
    """True for a card the runner split after a Hermes timeout or stall (not a slice planned at intake)."""
    try:
        return "hermes_timeout_split" in task_file.read_text(encoding="utf-8", errors="replace")[:6000]
    except OSError:
        return False


def families_since(jobs_dir: str, tasks_dir: Optional[str], since: float) -> Dict[str, Dict[str, Any]]:
    """Per card family: rounds run, rounds that made no progress, and split children created since ``since``."""
    fams: Dict[str, Dict[str, Any]] = {}

    def fam(name: str) -> Dict[str, Any]:
        return fams.setdefault(name, {"family": name, "rounds": 0, "bad_rounds": 0,
                                      "split_children": 0, "cards": set()})

    for p in Path(jobs_dir).glob("*.r*.status"):
        m = _ROUND_STATUS.match(p.name)
        if not m:
            continue
        try:
            if p.stat().st_mtime <= since:
                continue
            first = p.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        card = m.group("card")
        f = fam(family_root(card))
        f["rounds"] += 1
        f["cards"].add(card)
        if first.startswith(BAD_ROUND):
            f["bad_rounds"] += 1
    if tasks_dir:
        for p in Path(tasks_dir).glob("*.md"):
            card = p.name[:-3]
            root = family_root(card)
            if root == card:
                continue
            try:
                if _created(p) > since and _is_timeout_split(p):
                    f = fam(root)
                    f["split_children"] += 1
                    f["cards"].add(card)
            except OSError:
                continue
    for f in fams.values():
        f["cards"] = sorted(f["cards"])
    return fams


def worst_family(fams: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    loops = [f for f in fams.values() if f["bad_rounds"] >= 2 or f["split_children"] >= 1]
    return max(loops, key=lambda f: (f["bad_rounds"] + f["split_children"], f["rounds"]), default=None)


def check(jobs_dir: str, tasks_dir: Optional[str], queue_file: str, repo: Optional[str] = None,
          hours: float = DEFAULT_HOURS, now: Optional[float] = None,
          running: Optional[bool] = None, proc_runner=None) -> Dict[str, Any]:
    """The verdict as a dict. ``running`` is whether a factory job is running (None = unknown).
    ``proc_runner`` is for tests of the merge-helper process check."""
    now = time.time() if now is None else now
    merged, merged_src = last_merge(jobs_dir, repo, tasks_dir)
    queue = queued_cards(queue_file)
    res: Dict[str, Any] = {"status": "ok", "hours_threshold": hours, "queue": len(queue),
                           "last_merge_ts": merged, "last_merge_source": merged_src,
                           "hours_since_merge": None, "merge_helper": None, "family": None,
                           "summary": ""}
    helper = merge_helper_running(jobs_dir, now, proc_runner)
    res["merge_helper"] = helper
    if merged is None and helper is None:
        res["summary"] = "no merge on record yet; progress watch has nothing to compare"
        return res
    age_h = (now - merged) / 3600.0 if merged is not None else 0.0
    res["hours_since_merge"] = round(age_h, 2) if merged is not None else None
    if helper is not None and (merged is None or age_h >= hours):
        res["summary"] = (f"{helper}; a merge in progress counts as progress"
                          + (f" (last recorded merge {age_h:.1f}h ago)" if merged is not None else ""))
        return res
    if not queue and not running:
        res["summary"] = f"nothing queued or running; last merge {age_h:.1f}h ago"
        return res
    if age_h < hours:
        res["summary"] = f"last merge {age_h:.1f}h ago (under the {hours:g}h line); {len(queue)} queued"
        return res
    res["status"] = "no-progress"
    w = worst_family(families_since(jobs_dir, tasks_dir, merged))
    res["family"] = w
    base = f"nothing merged for {age_h:.1f}h with {len(queue)} card(s) queued"
    if w:
        base += (f"; card family {w['family']} keeps looping: {w['rounds']} round(s) run, "
                 f"{w['bad_rounds']} ended failed/aborted/empty, {w['split_children']} split child card(s) "
                 "created since the last merge")
    res["summary"] = base + ". A running job log does not mean progress; fix the loop, not the symptom."
    return res


def _job_running() -> Optional[bool]:
    try:
        out = subprocess.run(["ps", "-axo", "command"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return bool(re.search(r"factory-job\.sh \S+ \S+ \d+", out))


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="flag a factory with no merges while cards keep retrying/splitting")
    ap.add_argument("--jobs-dir", required=True)
    ap.add_argument("--tasks-dir")
    ap.add_argument("--queue-file", required=True)
    ap.add_argument("--repo")
    ap.add_argument("--hours", type=float, default=DEFAULT_HOURS)
    ap.add_argument("--now", type=float, default=None)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    res = check(a.jobs_dir, a.tasks_dir, a.queue_file, a.repo, a.hours, a.now, _job_running())
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"progress watch: {res['status']}: {res['summary']}")
    return 3 if res["status"] == "no-progress" else 0


if __name__ == "__main__":
    sys.exit(main())
