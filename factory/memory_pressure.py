"""Memory-pressure detector for the local model host (docs/oom-guard.md, "Memory pressure").

``tick`` runs from scripts/factory-kanban-orchestrator.sh before every orchestrator tick. It reads

* recent round statuses in the jobs dir: a card whose latest rounds stopped for memory
  (``aborted oom-resumable`` or ``deferred: low memory``) ``oom_streak`` times in a row, and
* host memory: wired pages (``vm_stat``) as a fraction of RAM (``sysctl hw.memsize``). A missing
  tool means "unknown", never pressure.

and reports ``ok``, ``elevated``, ``critical`` or ``unknown`` with a short reason:

* ``critical``: wired memory at or above ``wired_frac`` of RAM for ``wired_ticks`` ticks in a row;
* ``elevated``: wired memory above the limit for fewer ticks, or a card on a memory-stop streak;
* ``ok``: host readable and none of the above; ``unknown``: host unreadable and no status evidence.

When the level is ``elevated`` or ``critical`` the tick

1. appends one line with the evidence to ``<jobs>/memory-pressure.log`` (only when the evidence
   changes, so a steady state does not flood the log);
2. leaves routing to the existing memory-stop path (factory/runner/coder_fallback.py and
   factory/runner/memory_degrade.py): two memory stops in a row send the next round to Claude, and
   while the level is ``critical`` a single memory stop already does, and no local continuation is
   queued (it waits behind the memory pause instead). Back at ``ok`` local rounds resume by themselves;
3. posts one plain check-in sentence (no card ids), de-duplicated: an unchanged note is not
   posted again;
4. asks factory/model/server_restart.py for a guarded restart of the :8000 model server when
   wired memory stayed high for ``restart_after_s`` or a card hit the memory-stop streak. That
   module is the only restart path and refuses unless the server is idle, the rate limit allows
   it and no Hermes maintenance runs.

A restart with a *smaller memory budget* (a plist change) is never done here: the note only
proposes it, and an approval file placed by a person (``<handoffs>/approvals/restart-model-server.ok``)
is only reported, never acted on.

Thresholds live in ``DEFAULTS`` and can be overridden with ``FACTORY_MEMORY_PRESSURE_<KEY>``
environment variables (for example ``FACTORY_MEMORY_PRESSURE_WIRED_FRAC=0.9``).

CLI::

    python -m factory.memory_pressure tick     [--jobs-dir J]   # rc 0 always
    python -m factory.memory_pressure status   [--jobs-dir J]   # plain-language status lines
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from factory.runner import memory_admission as ma

STATE_FILE = "memory-pressure.json"
LOG_FILE = "memory-pressure.log"
APPROVAL_FILE = os.path.join("approvals", "restart-model-server.ok")
MEMORY_STOP_STATUSES = ("aborted oom-resumable", "deferred: low memory")
CHECKIN_STATUS = "memory pressure"
ENV_PREFIX = "FACTORY_MEMORY_PRESSURE_"
DEFAULTS: Dict[str, float] = {
    "oom_streak": 2,              # memory-stopped rounds in a row on one card => elevated
    "wired_frac": 0.85,           # wired memory as a fraction of RAM counted as high
    "wired_ticks": 3,             # ticks in a row above wired_frac => critical
    "recent_s": 6 * 3600,         # only round statuses written in this window count
    "fresh_s": 15 * 60,           # a stored level older than this is not used for routing
    "restart_after_s": 600,       # wired memory high this long => guarded restart may run
    "restart_gap_s": 3 * 3600,    # at most one automatic restart per this many seconds
    "verify_s": 180,              # restart verification window
}
LEVELS = ("ok", "unknown", "elevated", "critical")
_STATUS_RE = re.compile(r"^(?P<card>.+)\.r(?P<round>\d+)\.status$")

Runner = Callable[..., Any]


def config(env: Optional[Dict[str, str]] = None) -> Dict[str, float]:
    env = os.environ if env is None else env
    cfg = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        raw = env.get(ENV_PREFIX + key.upper())
        if raw in (None, ""):
            continue
        try:
            val = float(raw)
        except ValueError:
            continue
        if val > 0:
            cfg[key] = val if isinstance(default, float) else int(val)
    return cfg


def default_jobs_dir() -> str:
    return os.path.join(os.path.expanduser("~/.hermes"), "handoffs", "jobs")


# --- inputs -------------------------------------------------------------------------------------

@dataclass
class Host:
    wired_mb: Optional[int] = None
    total_mb: Optional[int] = None

    @property
    def wired_frac(self) -> Optional[float]:
        if self.wired_mb is None or not self.total_mb:
            return None
        return self.wired_mb / self.total_mb


def read_host(runner: Runner = subprocess.run) -> Host:
    """Read-only: wired memory (vm_stat) and RAM size (sysctl). Missing tools give None fields."""
    def out(argv: List[str]) -> str:
        try:
            return runner(argv, capture_output=True, text=True, timeout=5).stdout or ""
        except (OSError, subprocess.SubprocessError, AttributeError):
            return ""
    _, wired = ma.parse_vm_stat(out(["vm_stat"]))
    mem = ma.parse_sysctl_int(out(["sysctl", "hw.memsize"]), "hw.memsize")
    return Host(wired_mb=wired, total_mb=mem // ma.MiB if mem else None)


def _first_line(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            return fh.readline().strip().lower()
    except OSError:
        return ""


def memory_stop_streaks(jobs_dir: str, now: float, recent_s: float) -> Dict[str, int]:
    """Per card with a recent status: how many of its latest rounds in a row stopped for memory."""
    latest: Dict[str, int] = {}
    for path in glob.glob(os.path.join(jobs_dir, "*.r*.status")):
        m = _STATUS_RE.match(os.path.basename(path))
        try:
            fresh = now - os.path.getmtime(path) <= recent_s
        except OSError:
            continue
        if m and fresh:
            card, rnd = m.group("card"), int(m.group("round"))
            latest[card] = max(rnd, latest.get(card, 0))
    out: Dict[str, int] = {}
    for card, rnd in latest.items():
        n = 0
        while rnd >= 1 and _first_line(os.path.join(jobs_dir, f"{card}.r{rnd}.status")).startswith(MEMORY_STOP_STATUSES):
            n += 1
            rnd -= 1
        if n:
            out[card] = n
    return out


# --- assessment ---------------------------------------------------------------------------------

@dataclass
class Assessment:
    level: str
    reason: str                                       # detailed (log, status)
    summary: str = ""                                 # stable wording for the de-duplicated note
    cards: List[str] = field(default_factory=list)   # cards on a memory-stop streak (log only)
    wired_frac: Optional[float] = None
    wired_ticks: int = 0
    wired_since: Optional[float] = None
    restart_due: bool = False
    ts: float = 0.0


def assess(jobs_dir: str, host: Host, state: Dict[str, Any], cfg: Dict[str, float], now: float) -> Assessment:
    """One tick's assessment; ``state`` holds the previous tick's wired counters."""
    frac = host.wired_frac
    high = frac is not None and frac >= float(cfg["wired_frac"])
    ticks = int(state.get("wired_ticks") or 0) + 1 if high else 0
    since = (state.get("wired_since") or now) if high else None
    streaks = memory_stop_streaks(jobs_dir, now, float(cfg["recent_s"]))
    cards = sorted(c for c, n in streaks.items() if n >= int(cfg["oom_streak"]))
    parts, summary = [], []
    if high:
        parts.append(f"wired memory has been at {frac:.0%} of RAM (limit {float(cfg['wired_frac']):.0%}) "
                     f"for {ticks} check{'s' if ticks != 1 else ''}")
        summary.append(f"the model server's wired memory has stayed above {float(cfg['wired_frac']):.0%} of RAM")
    if cards:
        worst = max(streaks[c] for c in cards)
        who = "a card" if len(cards) == 1 else f"{len(cards)} cards"
        parts.append(f"{who} stopped for lack of memory {worst} rounds in a row")
        summary.append(f"{who} stopped for lack of memory {worst} rounds in a row")
    if high and ticks >= int(cfg["wired_ticks"]):
        level = "critical"
    elif high or cards:
        level = "elevated"
    elif frac is None:
        level = "unknown"
        parts.append("host memory could not be read (vm_stat or sysctl unavailable)")
    else:
        level = "ok"
        parts.append(f"wired memory at {frac:.0%} of RAM")
    due = level in ("elevated", "critical") and (
        bool(cards) or (since is not None and now - float(since) >= float(cfg["restart_after_s"])))
    return Assessment(level=level, reason="; ".join(parts), summary=" and ".join(summary), cards=cards, wired_frac=frac, wired_ticks=ticks,
                      wired_since=since, restart_due=due, ts=now)


# --- state, log, notes --------------------------------------------------------------------------

def load_state(jobs_dir: str) -> Dict[str, Any]:
    try:
        with open(os.path.join(jobs_dir, STATE_FILE), encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(jobs_dir: str, d: Dict[str, Any]) -> None:
    os.makedirs(jobs_dir, exist_ok=True)
    path = os.path.join(jobs_dir, STATE_FILE)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(d, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def critical(jobs_dir: str, now: Optional[float] = None, cfg: Optional[Dict[str, float]] = None) -> bool:
    """True while the last tick (recent enough) saw critical pressure. Used by the routing path."""
    cfg = cfg or config()
    st = load_state(jobs_dir)
    t = time.time() if now is None else now
    try:
        fresh = t - float(st.get("ts") or 0) <= float(cfg["fresh_s"])
    except (TypeError, ValueError):
        return False
    return fresh and st.get("level") == "critical"


def approval_present(jobs_dir: str) -> bool:
    return os.path.isfile(os.path.join(os.path.dirname(os.path.abspath(jobs_dir)), APPROVAL_FILE))


def pressure_note(a: Assessment, approved: bool = False) -> str:
    """One plain sentence, no card ids; empty when there is nothing to say."""
    if a.level not in ("elevated", "critical"):
        return ""
    tail = (" (an approval file is present; the factory only reports it and does not change the budget)"
            if approved else "")
    return (f"Memory pressure is {a.level}: {a.summary}, so Claude is handling the next round instead of "
            f"the local model, and restarting the model server with a smaller memory budget needs the "
            f"owner's approval{tail}.")


def _log(jobs_dir: str, a: Assessment, now: float) -> None:
    os.makedirs(jobs_dir, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    wired = f"{a.wired_frac:.3f}" if a.wired_frac is not None else "unknown"
    with open(os.path.join(jobs_dir, LOG_FILE), "a", encoding="utf-8") as fh:
        fh.write(f"{stamp} level={a.level} wired_frac={wired} wired_ticks={a.wired_ticks} "
                 f"cards={','.join(a.cards) or '-'} reason={a.reason}\n")


def status_lines(jobs_dir: str, maintenance: Optional[Dict[str, Any]] = None) -> List[str]:
    """factory-status lines: memory pressure, the last automatic restart, a maintenance pause."""
    from factory.maintenance import lock
    from factory.model import server_restart
    st = load_state(jobs_dir)
    lines = [st.get("note") or f"Memory: {st.get('level') or 'unknown'}"
             + (f" ({st['reason']})." if st.get("reason") else ".")]
    restarts = server_restart.load_state(jobs_dir)["restarts"]
    if restarts and restarts[-1].get("outcome"):
        lines.append(server_restart.describe(restarts[-1]))
    held = maintenance if maintenance is not None else lock.held()
    if held:
        lines.append(f"Factory {lock.describe(held)}.")
    return lines


# --- tick ---------------------------------------------------------------------------------------

def _post_checkin(msg: str, status: str = CHECKIN_STATUS) -> bool:
    from factory.kanban.idle_watchdog import send_idle_checkin
    return send_idle_checkin(msg, status=status)


def _escalate(msg: str) -> None:
    from factory.runner.memory_degrade import _report
    _post_checkin(msg, status="model server restart failed")
    _report("needs-action", msg, None)


def _new_trigger(jobs_dir: str, a: Assessment, now: float, restart_after_s: float) -> bool:
    """The restart trigger must be newer than the last automatic restart: a memory-stop streak
    (or a wired-memory episode) that an earlier restart already answered does not count again."""
    from factory.model import server_restart
    restarts = server_restart.load_state(jobs_dir)["restarts"]
    last = float(restarts[-1].get("ts") or 0) if restarts else 0.0
    since = a.wired_since
    if since is not None and now - float(since) >= restart_after_s and float(since) > last:
        return True
    for card in a.cards:
        for path in glob.glob(os.path.join(jobs_dir, f"{glob.escape(card)}.r*.status")):
            try:
                fresh = os.path.getmtime(path) > last
            except OSError:
                continue
            if fresh and _first_line(path).startswith(MEMORY_STOP_STATUSES):
                return True
    return False


def tick(jobs_dir: str, cfg: Optional[Dict[str, float]] = None, host: Optional[Host] = None,
         now: Optional[float] = None, post: Callable[[str], Any] = _post_checkin,
         restart: Optional[Callable[[str], Any]] = None,
         maintenance: Optional[Callable[[], Optional[Dict[str, Any]]]] = None) -> Assessment:
    """Assess, log, post a de-duplicated check-in, and ask for a guarded restart when due."""
    from factory.maintenance import lock
    from factory.model import server_restart
    cfg = cfg or config()
    t = time.time() if now is None else now
    state = load_state(jobs_dir)
    a = assess(jobs_dir, host or read_host(), state, cfg, t)
    if a.level in ("elevated", "critical") and (a.level, a.summary, a.cards) != (
            state.get("level"), state.get("summary"), state.get("cards")):
        _log(jobs_dir, a, t)
    note = pressure_note(a, approval_present(jobs_dir))
    if not note and state.get("note"):
        note_out = "Memory pressure has cleared, so local rounds run on the local model again."
    else:
        note_out = note
    restart_line = ""
    if a.restart_due and _new_trigger(jobs_dir, a, t, float(cfg["restart_after_s"])):
        if restart is None:
            deps = server_restart.Deps(maintenance=maintenance, escalate=_escalate,
                                       wired_mb=lambda: read_host().wired_mb)
            res = server_restart.guarded_restart(a.reason, jobs_dir, deps, min_gap_s=float(cfg["restart_gap_s"]),
                                                 verify_s=float(cfg["verify_s"]))
        else:
            res = restart(a.reason)
        if getattr(res, "record", None):
            restart_line = server_restart.describe(res.record)
    held = (maintenance or lock.held)()
    maint_line = f"Factory {lock.describe(held)}." if held else ""
    # De-duplicate per part: an unchanged note or maintenance line is not posted again; a restart
    # line exists only on the tick that restarted, so it is posted once.
    posted = dict(state.get("posted") or {})
    new = []
    for key, line in (("note", note_out), ("maintenance", maint_line)):
        if line != posted.get(key):
            posted[key] = line
            if line:
                new.append(line)
    if restart_line:
        new.append(restart_line)
    if new:
        post(" ".join(new))
    state.update(asdict(a), note=note, posted=posted)
    save_state(jobs_dir, state)
    return a


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="factory memory-pressure detector")
    ap.add_argument("cmd", choices=("tick", "status"))
    ap.add_argument("--jobs-dir", default=None)
    a = ap.parse_args(argv)
    jobs = a.jobs_dir or default_jobs_dir()
    if a.cmd == "status":
        print("\n".join(status_lines(jobs)))
        return 0
    try:
        res = tick(jobs)
    except Exception as exc:  # noqa: BLE001 - never break the orchestrator tick
        print(f"memory_pressure tick error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 0
    if res.level in ("elevated", "critical"):
        print(f"memory pressure {res.level}: {res.reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
