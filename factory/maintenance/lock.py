"""Pause the factory while a Hermes maintenance job runs (docs/oom-guard.md, "Hermes maintenance pause").

Hermes maintenance jobs (memory consolidation / dreaming, skill curation, memory pruning, weekly
maintenance, or any cron tagged ``maintenance``) are wrapped by ``run``, which holds a shared lock
file while the job runs::

    python -m factory.maintenance.lock run --job NAME -- <command> [args...]

The lock is a JSON file (``$FACTORY_MAINTENANCE_LOCK``, default
``$HERMES_HOME/handoffs/state/maintenance.lock``) with the job name, pid and start time. While it
is held:

* ``check`` returns 6, so scripts/factory-kanban-orchestrator.sh starts nothing this tick (and the
  guarded model-server restart does not run);
* ``gate`` (factory-job.sh's entry gate) returns 6: the round does not start, it is recorded as
  pending and re-queued by the first ``check`` after the lock is released;
* factory-requests.py treats the factory as busy and factory-merge-pr.sh waits before merging;
* stall escalation and the idle watchdog report "paused" instead of "stuck".

A round already running is not stopped. A lock whose pid is dead or that is older than
``$FACTORY_MAINTENANCE_LOCK_MAX_S`` (default 2 h) is ignored and logged (``maintenance-lock.log``
next to the lock). Maintenance jobs are discovered from the Hermes cron list (names or tags that
look like maintenance) plus the extra names in config/maintenance-jobs.txt.

CLI::

    python -m factory.maintenance.lock check                      # rc 0 clear (re-queues deferred), 6 held
    python -m factory.maintenance.lock held                       # rc 0 clear, 6 held (read-only)
    python -m factory.maintenance.lock gate --card C --round N --engine E   # rc 0 go, 6 deferred
    python -m factory.maintenance.lock run --job NAME -- CMD...   # rc = CMD's rc
    python -m factory.maintenance.lock jobs [--cron-jobs PATH]    # discovered maintenance job names
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

from factory.external_names import DREAMING_CRON_NAME
from factory.runner.lora_pause import _pid_alive

LOCK_ENV = "FACTORY_MAINTENANCE_LOCK"
MAX_AGE_ENV = "FACTORY_MAINTENANCE_LOCK_MAX_S"
DEFAULT_MAX_AGE_S = 2 * 3600
EXIT_HELD = 6
REPO_ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST_PATH = REPO_ROOT / "config" / "maintenance-jobs.txt"
MAINTENANCE_RE = re.compile(r"maint|dream|curat|prun|consolidat", re.IGNORECASE)
_LOCK = threading.Lock()


def lock_path() -> Path:
    raw = os.environ.get(LOCK_ENV)
    if raw:
        return Path(raw).expanduser()
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    return home / "handoffs" / "state" / "maintenance.lock"


def max_age_s() -> float:
    try:
        return float(os.environ.get(MAX_AGE_ENV) or DEFAULT_MAX_AGE_S)
    except ValueError:
        return float(DEFAULT_MAX_AGE_S)


def _log(path: Path, msg: str, now: float) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.parent / "maintenance-lock.log", "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))} {msg}\n")
    except OSError:
        pass


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(data, sort_keys=True, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


@contextlib.contextmanager
def _flock(path: Path) -> Iterator[None]:
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path) + ".flock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def acquire(job: str, path: Optional[Path] = None, pid: Optional[int] = None,
            now: Callable[[], float] = time.time) -> Dict[str, Any]:
    """Write the lock for *job* (owned by *pid*, default this process). Raises OSError."""
    p = path or lock_path()
    d = {"job": job, "pid": pid or os.getpid(), "started": now()}
    _write_json(p, d)
    return d


def release(path: Optional[Path] = None, pid: Optional[int] = None) -> bool:
    """Remove the lock if it is ours (same pid, or any when *pid* is None). Returns True if removed."""
    p = path or lock_path()
    d = _read_json(p)
    if d is None:
        return False
    if pid is not None and int(d.get("pid") or 0) != pid:
        return False
    try:
        p.unlink()
    except OSError:
        return False
    return True


def held(path: Optional[Path] = None, now: Callable[[], float] = time.time,
         pid_alive: Callable[[int], bool] = _pid_alive, max_age: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """The lock record while a live, fresh maintenance job holds it; stale locks are logged and ignored."""
    p = path or lock_path()
    d = _read_json(p)
    if d is None:
        return None
    t = now()
    try:
        pid, started = int(d.get("pid") or 0), float(d.get("started") or 0)
    except (TypeError, ValueError):
        _log(p, f"ignored unreadable maintenance lock {d!r}", t)
        return None
    limit = max_age_s() if max_age is None else max_age
    if not pid_alive(pid):
        _log(p, f"ignored stale maintenance lock job={d.get('job')} pid={pid}: pid not running", t)
        return None
    if t - started >= limit:
        _log(p, f"ignored stale maintenance lock job={d.get('job')} pid={pid}: older than {int(limit)}s", t)
        return None
    return d


def describe(d: Dict[str, Any]) -> str:
    return f"paused: Hermes maintenance ({d.get('job') or 'unknown job'})"


# --- deferred rounds -----------------------------------------------------------------------------

def _pending_path(path: Optional[Path] = None) -> Path:
    p = path or lock_path()
    return p.with_name("maintenance-pending.json")


def defer_round(card: str, rnd: int, engine: str, reviewer: Optional[str] = None,
                path: Optional[Path] = None, now: Callable[[], float] = time.time) -> None:
    pp = _pending_path(path)
    with _flock(pp):
        d = _read_json(pp) or {}
        items = [i for i in d.get("pending") or [] if isinstance(i, dict)]
        if not any((i.get("card"), int(i.get("round", -1))) == (card, int(rnd)) for i in items):
            items.append({"card": card, "round": int(rnd), "engine": engine,
                          "reviewer": reviewer or "claude", "kind": "rerun", "ts": now()})
        _write_json(pp, {"pending": items})


def requeue_pending(requeue: Callable[[Dict[str, Any]], bool], path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Re-queue rounds deferred while the lock was held; items that fail stay pending."""
    pp = _pending_path(path)
    with _flock(pp):
        d = _read_json(pp) or {}
        items = [i for i in d.get("pending") or [] if isinstance(i, dict)]
        if not items:
            return []
        done, left = [], []
        for item in items:
            try:
                ok = bool(requeue(item))
            except Exception:  # noqa: BLE001 - one bad item must not drop the others
                ok = False
            (done if ok else left).append(item)
        _write_json(pp, {"pending": left})
    return done


def gate(card: str, rnd: int, engine: str, reviewer: Optional[str] = None, path: Optional[Path] = None,
         now: Callable[[], float] = time.time, pid_alive: Callable[[int], bool] = _pid_alive) -> int:
    """factory-job.sh entry gate: 0 = start, EXIT_HELD = deferred until maintenance ends."""
    d = held(path, now=now, pid_alive=pid_alive)
    if d is None:
        return 0
    defer_round(card, rnd, engine, reviewer=reviewer, path=path, now=now)
    return EXIT_HELD


def check(path: Optional[Path] = None, now: Callable[[], float] = time.time,
          pid_alive: Callable[[int], bool] = _pid_alive,
          requeue: Optional[Callable[[Dict[str, Any]], bool]] = None) -> int:
    """Controller tick check: EXIT_HELD while held; once clear, re-queue rounds deferred meanwhile."""
    d = held(path, now=now, pid_alive=pid_alive)
    if d is not None:
        print(f"factory {describe(d)}")
        return EXIT_HELD
    if requeue is None:
        from factory.runner.memory_degrade import queue_round
        requeue = queue_round
    for item in requeue_pending(requeue, path):
        print(f"maintenance over: re-queued {item['card']} r{item['round']}")
    return 0


# --- discovery ------------------------------------------------------------------------------------

def _allowlist(path: Optional[Path] = None) -> List[str]:
    try:
        text = (path or ALLOWLIST_PATH).read_text(encoding="utf-8")
    except OSError:
        return []
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def is_maintenance_job(job: Dict[str, Any], extra: Optional[List[str]] = None) -> bool:
    name = str(job.get("name") or "")
    if name.startswith("fj-"):
        return False  # factory round crons are never maintenance
    tags = job.get("tags") or []
    if isinstance(tags, str):
        tags = [tags]
    if any("maintenance" in str(t).lower() for t in tags):
        return True
    return name in (extra or []) or name == DREAMING_CRON_NAME or bool(MAINTENANCE_RE.search(name))


def discover_jobs(cron_jobs: Optional[str] = None, allowlist: Optional[Path] = None) -> List[str]:
    """Maintenance job names from the Hermes cron list plus the allowlist file."""
    path = cron_jobs or str(Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")) / "cron" / "jobs.json")
    extra = _allowlist(allowlist)
    names = set(extra)
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = []
    jobs = data.get("jobs") if isinstance(data, dict) else data
    for j in jobs if isinstance(jobs, list) else []:
        if isinstance(j, dict) and is_maintenance_job(j, extra):
            names.add(str(j.get("name")))
    return sorted(n for n in names if n)


def run(job: str, cmd: List[str], path: Optional[Path] = None,
        runner: Callable[..., Any] = subprocess.run) -> int:
    """Hold the lock for the whole maintenance command and release it in ``finally``."""
    p = path or lock_path()
    acquire(job, p)
    try:
        cp = runner(cmd)
        return int(getattr(cp, "returncode", 1) or 0)
    finally:
        release(p, pid=os.getpid())


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Hermes maintenance pause for the factory")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("held")
    g = sub.add_parser("gate")
    g.add_argument("--card", required=True)
    g.add_argument("--round", type=int, required=True)
    g.add_argument("--engine", required=True)
    r = sub.add_parser("run")
    r.add_argument("--job", required=True)
    r.add_argument("command", nargs=argparse.REMAINDER)
    j = sub.add_parser("jobs")
    j.add_argument("--cron-jobs", default=None)
    a = ap.parse_args(argv)
    if a.cmd == "check":
        return check()
    if a.cmd == "held":  # read-only (factory-merge-pr.sh): no re-queue side effect
        d = held()
        if d:
            print(f"factory {describe(d)}")
        return EXIT_HELD if d else 0
    if a.cmd == "gate":
        rc = gate(a.card, a.round, a.engine, reviewer=os.environ.get("FACTORY_REVIEWER") or None)
        if rc:
            d = held() or {}
            print(f"MAINTENANCE deferred {a.card} r{a.round}: {describe(d)}; re-queued when it ends")
        return rc
    if a.cmd == "jobs":
        print("\n".join(discover_jobs(a.cron_jobs)))
        return 0
    cmd = a.command[1:] if a.command[:1] == ["--"] else list(a.command)
    if not cmd:
        ap.error("run needs a command after --")
    return run(a.job, cmd)


if __name__ == "__main__":
    sys.exit(main())
