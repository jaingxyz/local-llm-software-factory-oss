"""Merge-aware busy checks for the stall alerts (direct/stall-check-merge-aware, 2026-12-07).

Both stall alerts -- the factory-86 stall escalation (``factory.runner.stall_escalate``) and the
factory-74 idle-queue watchdog (``factory.kanban.idle_watchdog``, plus the host-only
``factory-idle-queue-ping.sh``) -- only counted a running ``factory-job.sh`` round as work.  After a
card is approved the orchestrator tick runs ``factory-merge-pr.sh`` itself, and that merge runs the
full test suite twice (10-15 min each).  While it runs, no ``factory-job.sh`` exists and the tick
cannot finish, so its ``last_run_at`` goes stale.  Every weekend alert that fired during a merge was
false.

This module answers, read-only, "is the factory busy with a merge or about to merge?":

* ``merge-running``      a ``factory-merge-pr.sh`` process is alive.  Busy unless the merge has
                         made no progress (no merge/test log written) for ``MERGE_HUNG_S`` (60 min):
                         then it is hung and the stall alert must fire (``merge-hung``).
* ``merge-log-recent``   a ``jobs/<card>.merge-<ts>*.log`` was written in the last
                         ``MERGE_LOG_RECENT_S`` (20 min) and no merge process is alive: the gap
                         between merge attempts or the bookkeeping right after one.
* ``approved-awaiting-merge`` a queued card is approved and waiting for the merge step, and was
                         approved less than ``APPROVED_GRACE_S`` (15 min) ago.
* ``orchestrator-tick-running`` the orchestrator tick holds its lock
                         (``$TMPDIR/factory-kanban-orchestrator.lock.d``) for at least
                         ``TICK_BUSY_MIN_S`` (10 min: a normal short tick does not count) and less
                         than ``TICK_HUNG_S`` (60 min).  An older lock is stale and ignored.

``pr_merged_on_github`` answers whether a card's PR is merged on GitHub, for a ``.failed`` marker
written after "merged on GitHub but not fast-forwarded".
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

Runner = Callable[[List[str]], Any]

MERGE_LOG_RECENT_S = 20 * 60
MERGE_HUNG_S = 60 * 60
APPROVED_GRACE_S = 15 * 60
TICK_HUNG_S = 60 * 60
# A normal tick is short; only a tick that has held its lock longer than this (and is merging or
# otherwise busy) counts as work.  Shorter locks are ignored so a real stall is not hidden or flapped.
TICK_BUSY_MIN_S = 10 * 60
GITHUB_CACHE_S = 10 * 60
GITHUB_CACHE_KEEP_S = 24 * 60 * 60   # prune cache entries older than a day (merged ones included)
GITHUB_LOOKUPS_PER_PASS = 3          # live gh calls per process; more .failed cards wait for the cache
QUEUE_CHANGE_GRACE_S = 15 * 60

ORCH_LOCK_NAME = "factory-kanban-orchestrator.lock.d"

# A real merge-helper process: the shell running the script (optionally via an interpreter), with
# the script as a whole word.  Agent prompts that merely mention the script do not match.
_MERGE_PROC_RE = re.compile(
    r"^\s*(\d+)\s+(?:(?:\S*/)?(?:bash|sh|zsh|dash)\s+(?:-[A-Za-z]+\s+)*)?(?:\S*/)?factory-merge-pr\.sh(?:\s+(\S+))?\s*$"
)
_MERGE_LOG_RE = re.compile(r"^(.+)\.merge-(\d{8}-\d{6})(?:\.[A-Za-z0-9_-]+)*\.log$")


@dataclass
class Busy:
    kind: str                 # merge-running | merge-hung | merge-log-recent | approved-awaiting-merge
                              # | queue-recently-changed | orchestrator-tick-running
    detail: str
    busy: bool = True         # False for merge-hung: a stall, not work


def _run(cmd: List[str], runner: Optional[Runner], timeout: int = 20) -> Tuple[int, str]:
    if runner is not None:
        res = runner(cmd)
        return getattr(res, "returncode", 0), (getattr(res, "stdout", "") or "")
    p = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
    return p.returncode, p.stdout or ""


def _mtime(path: str) -> Optional[float]:
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


# --- merge helper process ---------------------------------------------------------------------

def _parse_etime(text: str) -> Optional[float]:
    """ps etime ([[dd-]hh:]mm:ss) to seconds."""
    t = text.strip()
    days = 0
    if "-" in t:
        d, _, t = t.partition("-")
        days = int(d)
    parts = [int(x) for x in t.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return days * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def process_elapsed_s(pid: int, runner: Optional[Runner] = None) -> Optional[float]:
    try:
        rc, out = _run(["ps", "-o", "etime=", "-p", str(pid)], runner)
        return _parse_etime(out) if rc == 0 and out.strip() else None
    except Exception:
        return None


def merge_processes(runner: Optional[Runner] = None) -> List[Tuple[int, str]]:
    """[(pid, card-or-url)] of live factory-merge-pr.sh processes.  Errors => [] (unknown)."""
    try:
        rc, out = _run(["pgrep", "-lf", "factory-merge-pr.sh"], runner)
    except Exception:
        return []
    if rc != 0:  # 1 = no match; anything else = unknown
        return []
    found = []
    for line in out.splitlines():
        m = _MERGE_PROC_RE.match(line)
        if m and int(m.group(1)) != os.getpid() and "pgrep" not in line and "grep " not in line:
            found.append((int(m.group(1)), m.group(2) or ""))
    return found


# --- merge logs -------------------------------------------------------------------------------

def merge_logs(jobs_dir: str) -> Dict[str, List[Tuple[float, float, str]]]:
    """card -> [(attempt start epoch from the file name, newest mtime of the attempt's logs, path)]."""
    attempts: Dict[Tuple[str, str], List[Any]] = {}
    for p in glob.glob(os.path.join(jobs_dir, "*.merge-*.log")):
        m = _MERGE_LOG_RE.match(os.path.basename(p))
        if not m:
            continue
        mt = _mtime(p)
        if mt is None:
            continue
        key = (m.group(1), m.group(2))
        try:
            start = time.mktime(time.strptime(m.group(2), "%Y%m%d-%H%M%S"))
        except (ValueError, OverflowError):
            start = mt
        cur = attempts.get(key)
        if cur is None or mt > cur[1]:
            attempts[key] = [start, mt, p]
    out: Dict[str, List[Tuple[float, float, str]]] = {}
    for (card, _), (start, mt, p) in attempts.items():
        out.setdefault(card, []).append((start, mt, p))
    for v in out.values():
        v.sort()
    return out


def _attempt_failed(path: str) -> bool:
    """True when the attempt's main merge log ends with a FAIL: line (failed fast, e.g. conflicts or
    a GitHub outage).  Repeated failing attempts must not keep the factory looking busy."""
    base = os.path.basename(path)
    m = _MERGE_LOG_RE.match(base)
    if not m:
        return False
    main = os.path.join(os.path.dirname(path), f"{m.group(1)}.merge-{m.group(2)}.log")
    try:
        with open(main, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 8192))
            lines = [ln.strip() for ln in f.read().decode("utf-8", "replace").splitlines() if ln.strip()]
    except OSError:
        return False
    return bool(lines) and lines[-1].startswith("FAIL:")


def newest_merge_log(jobs_dir: str, skip_failed: bool = False) -> Optional[Tuple[float, str]]:
    best: Optional[Tuple[float, str]] = None
    for attempts in merge_logs(jobs_dir).values():
        for _, mt, p in attempts:
            if skip_failed and _attempt_failed(p):
                continue
            if best is None or mt > best[0]:
                best = (mt, p)
    return best


# --- orchestrator tick lock -------------------------------------------------------------------

def orchestrator_lock_dirs() -> List[str]:
    override = os.environ.get("FACTORY_ORCH_LOCK_DIRS")
    if override is not None:
        return [d for d in override.split(os.pathsep) if d]
    cands = []
    for base in (os.environ.get("TMPDIR"), "/tmp"):
        if base:
            d = os.path.join(base, ORCH_LOCK_NAME)
            if d not in cands:
                cands.append(d)
    return cands


def orchestrator_tick_lock_age(now: float, lock_dirs: Optional[List[str]] = None) -> Optional[float]:
    """Seconds the orchestrator tick lock has existed (None when no lock)."""
    ages = []
    for d in lock_dirs if lock_dirs is not None else orchestrator_lock_dirs():
        mt = _mtime(d)
        if mt is not None:
            ages.append(max(0.0, now - mt))
    return min(ages) if ages else None


# --- approved, awaiting merge -----------------------------------------------------------------

def approved_awaiting_merge(queue: List[Dict[str, Any]], tasks_dir: str, jobs_dir: str,
                            scripts_dir: str, merged_cards: set) -> List[Tuple[str, float]]:
    """[(card, approved_at)] for queued cards whose derived state is approved (awaiting merge).

    ``approved_at`` is the mtime of the newest round status file (written when the round ended
    approved)."""
    from factory.kanban.cards import derive_card_state
    from factory.runner.stall_escalate import latest_rounds

    rounds = latest_rounds(jobs_dir)
    out = []
    for entry in queue:
        card = entry.get("card") if isinstance(entry, dict) else str(entry)
        if not card or card in merged_cards:
            continue
        try:
            state = derive_card_state(card, tasks_dir, jobs_dir, merged_cards)[0]
        except Exception:
            continue
        if state != "approved":
            continue
        n = rounds.get(card)
        t = _mtime(os.path.join(jobs_dir, f"{card}.r{n}.status")) if n else None
        if t is not None:
            out.append((card, t))
    return out


def _entry_ts(entry: Dict[str, Any]) -> Optional[float]:
    try:
        return time.mktime(time.strptime(str(entry.get("ts")), "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return None


# --- combined ---------------------------------------------------------------------------------

def _card_from_arg(arg: str) -> str:
    return "" if arg.startswith("http") else arg


def _process_progress_age(pid: int, card: str, logs: Dict[str, List[Tuple[float, float, str]]], now: float,
                          runner: Optional[Runner]) -> Optional[float]:
    """Seconds since this merge helper last made progress.

    Progress is the newest log of the helper's own card (all cards when the card is unknown), but
    never earlier than the process start (ps etime): a merge that just started has made progress
    "now" even if the previous merge log is old.  None = unknown (treated as progressing)."""
    elapsed = process_elapsed_s(pid, runner)
    if elapsed is None:
        return None  # unknown process age: do not call it hung
    started = now - elapsed
    last = started
    cards = [card] if card else list(logs)
    for c in cards:
        for start, mt, _ in logs.get(c, []):
            if mt >= started - 60:  # written by this attempt (the log opens seconds after exec)
                last = max(last, mt)
    return max(0.0, now - last)


def merge_activity(jobs_dir: str, now: float, *, queue: Optional[List[Dict[str, Any]]] = None,
                   tasks_dir: Optional[str] = None, scripts_dir: Optional[str] = None,
                   merged_cards: Optional[set] = None, proc_runner: Optional[Runner] = None,
                   lock_dirs: Optional[List[str]] = None,
                   check_tick_lock: bool = True) -> Tuple[Optional[Busy], Optional[Busy]]:
    """(busy, hung).  ``busy`` is set when a merge / tick / approved-grace makes the factory busy.
    ``hung`` is set when a merge process is alive but has made no progress for MERGE_HUNG_S."""
    procs = merge_processes(proc_runner)
    logs = merge_logs(jobs_dir)
    hung: Optional[Busy] = None
    if procs:
        running_ok = []
        for pid, arg in procs:
            card = _card_from_arg(arg)
            progress = _process_progress_age(pid, card, logs, now, proc_runner)
            if progress is not None and progress >= MERGE_HUNG_S:
                hung = Busy("merge-hung", f"merge helper (pid {pid}{', ' + arg if arg else ''}) has made no "
                                          f"progress for {int(progress // 60)} min", busy=False)
            else:
                running_ok.append(arg or f"pid {pid}")
        if running_ok:
            # Another helper is progressing: keep hung=None so one stuck helper does not raise a
            # stall while a sibling merge is still working.
            return Busy("merge-running", "merge helper running for " + ", ".join(sorted(set(running_ok)))), None
    else:
        newest = newest_merge_log(jobs_dir, skip_failed=True)
        if newest is not None and now - newest[0] <= MERGE_LOG_RECENT_S:
            return Busy("merge-log-recent",
                        f"merge log {os.path.basename(newest[1])} written {int((now - newest[0]) // 60)} min ago"), hung
    if check_tick_lock:
        lock_age = orchestrator_tick_lock_age(now, lock_dirs)
        if lock_age is not None and TICK_BUSY_MIN_S <= lock_age < TICK_HUNG_S:
            return Busy("orchestrator-tick-running",
                        f"orchestrator tick running (lock held {int(lock_age // 60)} min)"), hung
    if queue:
        stamps = [t for t in (_entry_ts(e) for e in queue if isinstance(e, dict)) if t is not None]
        if stamps and 0 <= now - max(stamps) < QUEUE_CHANGE_GRACE_S:
            return Busy("queue-recently-changed",
                        f"a card entered the queue {int((now - max(stamps)) // 60)} min ago"), hung
    if queue and tasks_dir:
        for card, t in approved_awaiting_merge(queue, tasks_dir, jobs_dir, scripts_dir or "",
                                               merged_cards or set()):
            if 0 <= now - t < APPROVED_GRACE_S:
                return Busy("approved-awaiting-merge",
                            f"{card} approved {int((now - t) // 60)} min ago, awaiting merge"), hung
    return None, hung


# --- GitHub: is the card's PR merged? ---------------------------------------------------------

_gh_live_lookups = [0]


def reset_gh_budget() -> None:
    """Start a new pass: live gh lookups are capped per pass, not per process lifetime."""
    _gh_live_lookups[0] = 0


def _cache_path(jobs_dir: str) -> str:
    return os.path.join(jobs_dir, ".stall-gh-merged-cache.json")


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _cache_load(jobs_dir: str) -> Dict[str, Any]:
    try:
        with open(_cache_path(jobs_dir), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def pr_merged_on_github(card: str, repo_dir: str, jobs_dir: str, now: Optional[float] = None,
                        runner: Optional[Runner] = None, use_cache: bool = True) -> Optional[bool]:
    """True when a merged PR's head branch is ``card/<card>``.

    Checks the local ``origin/main`` ref first (no network), then ``gh pr list``.  None = unknown
    (gh failed).  Results are cached for GITHUB_CACHE_S in ``jobs/.stall-gh-merged-cache.json``."""
    now = time.time() if now is None else now
    cache = _cache_load(jobs_dir) if use_cache else {}
    hit = cache.get(card)
    if isinstance(hit, dict) and hit.get("merged") is True:
        return True  # merged stays merged
    if isinstance(hit, dict) and now - _num(hit.get("ts")) < GITHUB_CACHE_S:
        return hit.get("merged")

    result: Optional[bool] = None
    try:
        from factory.kanban.cards import get_merged_cards_from_git, is_dep_merged
        if is_dep_merged(card, get_merged_cards_from_git(repo_dir, runner=runner, ref="origin/main")):
            result = True
    except Exception:
        pass
    if result is None and runner is None and _gh_live_lookups[0] >= GITHUB_LOOKUPS_PER_PASS:
        return None  # budget spent this pass: unknown, so the .failed marker is treated normally
    if result is None:
        if runner is None:
            _gh_live_lookups[0] += 1
        try:
            rc, out = _run(["gh", "pr", "list", "--state", "merged", "--limit", "5", "--head",
                            f"card/{card}", "--json", "headRefName"], runner, timeout=30)
            if rc == 0:
                prs = json.loads(out or "[]")
                result = any(str(pr.get("headRefName") or "") == f"card/{card}"
                             for pr in (prs if isinstance(prs, list) else []))
        except Exception:
            result = None
    if use_cache and result is not None:
        cache = {k: v for k, v in cache.items()
                 if isinstance(v, dict) and now - _num(v.get("ts")) < GITHUB_CACHE_KEEP_S}
        cache[card] = {"merged": result, "ts": now}
        try:
            tmp = f"{_cache_path(jobs_dir)}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cache, f)
            os.replace(tmp, _cache_path(jobs_dir))
        except OSError:
            pass
    return result
