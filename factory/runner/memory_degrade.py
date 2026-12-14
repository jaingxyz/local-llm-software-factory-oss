"""Graceful degrade for local rounds under memory pressure (factory-91, docs/oom-guard.md).

Flag ``memory_degrade`` (config/factory-flags.yaml, installed checkout; off | on, default on).

1. OOM is resumable. A local builder session that ends in "ran out of memory" is not an empty
   round and not a reason to escalate to a cloud coder. (The token proxy's 503 "busy: low memory"
   is an admission refusal, not a model OOM: a fresh session would be refused the same way; see
   ``admission_starved`` / ``round_cause``, docs/oom-guard.md "Admission gate and fail fast".) ``session_oom`` classifies it; ``scope.run_hermes`` then
   checkpoints (WIP commit in the worktree), waits for headroom (bounded) and continues in a fresh,
   smaller Hermes session with a handoff note (``handoff_prompt``) instead of resuming the
   over-full one. Every step prints a ``DEGRADE`` line in the round log.
2. Round level. If the round still ends in OOM (fresh sessions used up, or memory stayed short),
   factory-job.sh commits the WIP, marks the round ``aborted oom-resumable engine=E`` and calls
   ``round-oom``: the continuation round r+1 on the same local engine is queued now when there is
   headroom, otherwise the factory is paused with r+1 recorded as pending. After two
   ``aborted oom-resumable`` rounds in a row, ``round-oom`` checkpoints but does not queue or
   pend a local r+1; factory-job.sh then marks the round and the exit trap's ``coder_fallback``
   walks the fallback chain (typically claude).
3. Pause / resume (like the breaker, but for the host). ``tick`` (run by
   scripts/factory-kanban-orchestrator.sh before every orchestrator tick) pauses the factory when
   headroom stays below ``resume_headroom_mb`` for ``pause_after_s`` with a refused request or an
   OOM in the last ``event_window_s``; while paused the orchestrator tick is skipped and
   factory-job.sh's ``gate`` defers new rounds (status ``deferred: memory paused``, recorded as
   pending). Once headroom is back (>= ``resume_headroom_mb``) the factory resumes by itself and
   re-queues every pending round. Pause and resume post a status through factory-report.sh.
   Nothing here ever stops the MLX server or a VM.
4. Memory pressure (factory/memory_pressure.py). While its last tick reported ``critical``, a single
   memory stop already leaves the local engine (when a cloud target exists), otherwise the
   continuation is pended (never queued locally), and neither ``tick`` nor a local round's ``gate``
   ends the pause until the level drops.

State: ``<state>/memory-pause.json``; events: ``<state>/memory-events.jsonl`` (shared with the
proxy). ``<state>`` = ``$FACTORY_METRICS_STATE_DIR`` or ``<repo>/state``.

CLI::

    python -m factory.runner.memory_degrade status
    python -m factory.runner.memory_degrade gate --card C --round N --engine E   # rc 0 go, 6 deferred
    python -m factory.runner.memory_degrade tick                                 # rc 0 run, 6 paused
    python -m factory.runner.memory_degrade classify-round --log C.rN.log [--rc N]  # rc 0 = OOM-ended
    python -m factory.runner.memory_degrade round-oom --card C --round N --engine E --worktree WT
        # rc 0 continuation queued/pending, or local streak left to coder_fallback;
        # 2 none (round cap / cron failure), 3 flag off
    python -m factory.runner.memory_degrade defer --card C --round N --engine E [--reason R]
        # preflight headroom abort: pending + pause; rc 0, or 3 flag off (old 43e fallback)
    python -m factory.runner.memory_degrade pause --reason TEXT | resume --reason TEXT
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
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from factory.runner import memory_admission as ma

FLAG = "memory_degrade"
PAUSE_FILENAME = "memory-pause.json"
OOM_RESUMABLE_STATUS = "aborted oom-resumable"
DEFERRED_STATUS = "deferred: memory paused"
EXIT_PAUSED = 6
EXIT_OFF = 3  # round-oom with memory_degrade off: factory-job.sh keeps the old (empty round / 43c) path
TAIL_LINES = 30
GIVE_UP_MARK = "DEGRADE GIVE-UP"
REPORT_CARD = "factory-memory"
# A model OOM as Hermes / Strands print it. Only the last TAIL_LINES lines of a session are looked
# at, and (see session_oom) only when the session did not end cleanly. The proxy's 503 "busy: low
# memory" is an admission refusal, not a model OOM: a fresh session would be refused the same way,
# so it is reported as cause=admission-refused (ADMISSION_REFUSED_RE) instead.
OOM_SESSION_RE = re.compile(
    r"ran out of memory|kIOGPUCommandBufferCallbackErrorOutOfMemory|"
    r"EventLoopException\([^\n]{0,300}?(?:out[ _-]?of[ _-]?memory|\bOOM\b)", re.IGNORECASE)
ADMISSION_REFUSED_RE = re.compile(r"busy: low memory", re.IGNORECASE)
STARVED_MARK = "ADMISSION-STARVED"
# Round causes (status line cause=, factory-status "local rounds 7d").
CAUSES = ("admission-starved", "admission-refused", "budget-expired", "no-edit", "noop-verified", "oom", "stall")
BUDGET_EXPIRED_RC = 254   # Hermes --run-budget ran out
NOT_PROCESSED = "Request was not processed"
BAK_RE = re.compile(r"(\.bak([^a-zA-Z0-9][^/]*)?$|\.orig$|\.moved-[^/]*$)")

Runner = Callable[..., Any]


def enabled(flags_path: Optional[str] = None) -> bool:
    from factory.flags import get_flag, installed_flags_path
    return get_flag(FLAG, default="on", path=flags_path or installed_flags_path(),
                    allowed=("off", "on")) == "on"


# --- classification ------------------------------------------------------------------------

def tail(text: str, n: int = TAIL_LINES) -> str:
    return "\n".join((text or "").splitlines()[-n:])


def session_oom(rc: int, text: str) -> bool:
    """A builder session that ended in a model OOM / memory refusal (retry with smaller context).

    rc 0 counts only when Hermes said it gave up on the request ("Request was not processed")."""
    t = tail(text)
    if not OOM_SESSION_RE.search(t):
        return False
    return rc != 0 or NOT_PROCESSED in t


def classify_round(log_text: str, rc: Optional[int] = None) -> bool:
    """True when a round log's engine section ends in OOM (after degrade attempts).

    Only the latest session counts: the section starts after the last ENGINE START or
    ``DEGRADE fresh-session`` line (oom_health.engine_section), so a round whose first session
    OOMed but whose fresh session finished is not OOM-ended. ``DEGRADE GIVE-UP`` (printed after
    the last session) stays the explicit signal."""
    from factory.runner import oom_health
    section = oom_health.engine_section(log_text)
    if GIVE_UP_MARK in section:
        return True
    if oom_health.classify_round_log(log_text) == "oom":
        return True
    # The engine section ends with the job's own lines (ENGINE EXIT, SCOPE DONE ...): look a little
    # further back, still only near the end.
    lines = [l for l in section.splitlines() if not l.startswith(("ENGINE EXIT", "SCOPE DONE", "RESUME", "DEGRADE"))]
    return session_oom(1 if rc is None else rc, "\n".join(lines))


def admission_starved(rows: List[Dict[str, Any]], card: str, rnd: int, tool_calls: int, after: int,
                      text: str = "") -> Optional[str]:
    """Why a running local session is starved by memory admission, or None.

    Starved = at least *after* proxy refusals (``refused`` events tagged with this card and round,
    or ``busy: low memory`` lines in the session output, whichever is more) with no ``admitted``
    event and no tool call. *rows* are memory events since the session started."""
    refused = admitted = 0
    for r in rows:
        if str(r.get("card") or "") != card or str(r.get("round") or "") != str(rnd):
            continue
        if r.get("kind") == "refused":
            refused += 1
        elif r.get("kind") == "admitted":
            admitted += 1
    refused = max(refused, len(ADMISSION_REFUSED_RE.findall(text or "")))
    if after > 0 and refused >= after and admitted == 0 and int(tool_calls or 0) == 0:
        return f"refused={refused} admitted=0 tool_calls=0"
    return None


_STATUS_NAME_RE = re.compile(r".+\.r\d+\.status$")
_LOCAL_ENGINE_RE = re.compile(r"\bengine=(hermes|strands)\b")
_CAUSE_RE = re.compile(r"\bcause=([a-z-]+)")


def local_rounds(jobs_dir: str, days: int = 7, now: Callable[[], float] = time.time) -> Tuple[int, Dict[str, int]]:
    """(productive, {cause: n}) for finished local (hermes/strands) rounds whose status file
    changed in the last *days*. Productive = ``done`` without cause=noop-verified; empty = an
    ``failed empty round``, ``aborted oom-resumable`` or ``done ... cause=noop-verified`` round
    (cause from the line; ``no-edit`` when an older line has none)."""
    since = now() - days * 86400
    productive, empty = 0, {}
    try:
        names = os.listdir(jobs_dir)
    except OSError:
        return 0, {}
    for name in names:
        if not _STATUS_NAME_RE.fullmatch(name):
            continue
        path = os.path.join(jobs_dir, name)
        try:
            if os.path.getmtime(path) < since:
                continue
            with open(path, encoding="utf-8", errors="ignore") as fh:
                st = fh.read().strip().lower()
        except OSError:
            continue
        if not _LOCAL_ENGINE_RE.search(st):
            continue
        m = _CAUSE_RE.search(st)
        cause = m.group(1) if m else None
        if st.startswith("done") and cause != "noop-verified":
            productive += 1
        elif st.startswith(("done", "failed empty round", OOM_RESUMABLE_STATUS)):
            cause = cause or ("oom" if st.startswith(OOM_RESUMABLE_STATUS) else "no-edit")
            empty[cause] = empty.get(cause, 0) + 1
    return productive, empty


def local_rounds_line(jobs_dir: str, days: int = 7, now: Callable[[], float] = time.time) -> str:
    """factory-status line: ``local rounds 7d: productive N, empty N by cause (...)``."""
    productive, empty = local_rounds(jobs_dir, days, now)
    by = ", ".join(f"{k} {v}" for k, v in sorted(empty.items(), key=lambda kv: (-kv[1], kv[0])))
    return f"local rounds {days}d: productive {productive}, empty {sum(empty.values())} by cause" + (
        f" ({by})" if by else "")


def round_cause(log_text: str, rc: Optional[int] = None) -> str:
    """cause= for a local round that ended without a change (status line and metrics)."""
    from factory.runner import oom_health
    section = oom_health.engine_section(log_text, tail=400)
    if STARVED_MARK in section:
        return "admission-starved"
    if classify_round(log_text, rc):
        return "oom"
    if ADMISSION_REFUSED_RE.search(section):
        return "admission-refused"
    if rc == BUDGET_EXPIRED_RC:
        return "budget-expired"
    return "no-edit"


# --- checkpoint and handoff ----------------------------------------------------------------

def _git(runner: Runner, wt: str, *args: str) -> subprocess.CompletedProcess:
    return runner(["git", "-C", wt, *args], capture_output=True, text=True, timeout=60)


def checkpoint(wt: str, card: str, rnd: int, note: str = "WIP checkpoint before memory degrade",
               runner: Runner = subprocess.run) -> Tuple[Optional[str], str]:
    """Commit everything uncommitted in *wt* (plain ``git add -A``, .gitignore respected) as a WIP
    commit. Returns (sha or None, detail). Refused (like factory-job.sh auto_commit) while the
    repo tracks backup files."""
    try:
        st = _git(runner, wt, "status", "--porcelain")
        if st.returncode != 0:
            return None, f"git status rc={st.returncode}"
        if not (st.stdout or "").strip():
            head = _git(runner, wt, "rev-parse", "--short", "HEAD")
            return None, f"clean (HEAD {(head.stdout or '').strip() or '?'})"
        tracked = _git(runner, wt, "ls-files")
        bak = [p for p in (tracked.stdout or "").splitlines() if BAK_RE.search(p)]
        if bak:
            return None, f"refused: backup files tracked ({' '.join(bak[:3])})"
        if _git(runner, wt, "add", "-A").returncode != 0:
            return None, "git add failed"
        cm = _git(runner, wt, "commit", "-q", "-m", f"{card} r{rnd}: {note} (factory-91, auto-commit)")
        if cm.returncode != 0:
            return None, f"git commit rc={cm.returncode}"
        head = _git(runner, wt, "rev-parse", "--short", "HEAD")
        return (head.stdout or "").strip() or None, "committed"
    except Exception as exc:  # never fail the round on a checkpoint
        return None, f"error {type(exc).__name__}"


def recent_commits(wt: str, n: int = 8, runner: Runner = subprocess.run) -> str:
    try:
        cp = _git(runner, wt, "log", "--oneline", f"-{n}")
        return (cp.stdout or "").strip()
    except Exception:
        return ""


HANDOFF = """\
--- HANDOFF (factory-91 memory degrade, fresh session {attempt}) ---
The previous session of this round ran out of model memory ({reason}). Its work is committed
(checkpoint {sha}); recent commits:
{log}
This is a fresh, smaller session: do not start over and do not redo finished work. Run
`git status` and `git log --oneline -8` first, then continue the task from where it stopped.
Keep tool output small to save memory: read files in ranges, use `head`/`tail`/`grep -n`, run
single test files rather than the whole suite until the end, and avoid printing large files.
Commit your work on this branch as you go (git add/commit only; never push, never switch branches).
"""


def handoff_prompt(original: str, attempt: int, reason: str, sha: Optional[str], log: str) -> str:
    return (original.rstrip("\n") + "\n\n"
            + HANDOFF.format(attempt=attempt, reason=reason, sha=sha or "none: nothing new to commit",
                             log=log or "(none)"))


def handoff_note(card: str, rnd: int, engine: str, sha: Optional[str], log: str) -> str:
    """Note for the continuation round r+1 (factory-job.sh appends $J/<card>.r<N>.note to the prompt)."""
    return (f"# factory-91 continuation note for {card} round {rnd + 1}\n"
            f"Round {rnd} on {engine} ran out of model memory and was stopped with its work committed "
            f"(checkpoint {sha or 'none'}). There is no review of r{rnd}. Continue the card from the "
            f"branch state: run `git status` and `git log --oneline -8` first, do not redo finished work.\n"
            f"Recent commits:\n{log or '(none)'}\n"
            "Keep tool output small (file ranges, head/tail/grep -n, single test files until the end).\n")


def wait_for_headroom(cfg: Dict[str, Any], max_wait_s: float,
                      probe_fn: Callable[[], ma.MemorySnapshot] = ma.probe,
                      sleep: Callable[[float], None] = time.sleep,
                      clock: Callable[[], float] = time.monotonic) -> Tuple[bool, ma.MemorySnapshot]:
    """Poll until headroom >= resume_headroom_mb and the admission predicate (ma.check, the same
    fits() the proxy and factory-job.sh use) admits a request, or *max_wait_s* passes. A probe
    that cannot be read fails open."""
    want = int(cfg["resume_headroom_mb"])
    deadline = clock() + max(0.0, max_wait_s)
    while True:
        dec, snap = ma.check(0, cfg, probe_fn)
        if snap.headroom_mb is None or (snap.headroom_mb >= want and dec.fits):
            return True, snap
        left = deadline - clock()
        if left <= 0:
            return False, snap
        sleep(min(float(cfg["gate_interval_s"]), left))


# --- pause state ---------------------------------------------------------------------------

_LOCK = threading.Lock()


class PauseStore:
    """``memory-pause.json``. Every load/modify/save runs under ``lock()``: ``gate``
    (factory-job.sh), ``tick`` (orchestrator cron), ``round-oom`` and ``defer`` are separate
    processes, so a thread lock alone would let a resume (which clears ``pending``) race a process
    adding a pending round and lose it."""

    def __init__(self, directory: Optional[str] = None, events: Optional[ma.EventLog] = None):
        self.dir = directory or ma.state_dir()
        self.path = os.path.join(self.dir, PAUSE_FILENAME)
        self.lock_path = self.path + ".lock"
        self.events = events or ma.EventLog(self.dir)

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """Exclusive across threads (``_LOCK``) and processes (``fcntl.flock`` on a sidecar file,
        released by the kernel if the holder dies). Not re-entrant."""
        with _LOCK:
            os.makedirs(self.dir, exist_ok=True)
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)  # closing the descriptor drops the flock

    def load(self) -> Dict[str, Any]:
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict):
                d.setdefault("pending", [])
                return d
        except (OSError, ValueError):
            pass
        return {"paused": False, "pending": []}

    def save(self, d: Dict[str, Any]) -> None:
        os.makedirs(self.dir, exist_ok=True)
        tmp = self.path + f".tmp{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, sort_keys=True, indent=1)
        os.replace(tmp, self.path)

    def add_pending(self, d: Dict[str, Any], item: Dict[str, Any]) -> None:
        key = (item["card"], int(item["round"]))
        if not any((p.get("card"), int(p.get("round", -1))) == key for p in d["pending"]):
            d["pending"].append(item)


def _report(event: str, msg: str, runner: Optional[Runner]) -> None:
    rep = os.path.expanduser("~/.hermes/bin/factory-report.sh")
    cmd = [rep if os.path.exists(rep) else "factory-report.sh", REPORT_CARD, event, msg]
    try:
        (runner or subprocess.run)(cmd, capture_output=True, text=True, timeout=60)
    except Exception:
        pass


def pause(store: PauseStore, reason: str, snap: Optional[ma.MemorySnapshot] = None,
          report: Optional[Runner] = None, now: Callable[[], float] = time.time) -> bool:
    """Pause new rounds. Returns True when this call changed the state."""
    with store.lock():
        d = store.load()
        if d.get("paused"):
            return False
        d.update(paused=True, since=now(), reason=reason, short_since=None,
                 headroom_mb=snap.headroom_mb if snap else None)
        store.save(d)
    store.events.append("pause", reason=reason, headroom_mb=snap.headroom_mb if snap else None)
    print(f"DEGRADE PAUSE factory paused: {reason}")
    _report("needs-action", f"factory PAUSED (memory): {reason}; new rounds wait, work in flight is committed; "
                            "resumes by itself when memory headroom returns (never kills MLX or VMs)", report)
    return True


def resume(store: PauseStore, reason: str, snap: Optional[ma.MemorySnapshot] = None,
           report: Optional[Runner] = None, requeue: Optional[Callable[[Dict[str, Any]], bool]] = None,
           now: Callable[[], float] = time.time) -> List[Dict[str, Any]]:
    """Clear the pause and re-queue pending rounds. Returns the pending items that were re-queued."""
    with store.lock():
        d = store.load()
        if not d.get("paused"):
            return []
        pending = list(d.get("pending") or [])
        since = d.get("since")
        d.update(paused=False, resumed=now(), reason="", short_since=None, pending=[])
        store.save(d)
    done, left = [], []
    for item in pending:
        ok = False
        try:
            ok = bool(requeue(item)) if requeue else False
        except Exception:
            ok = False
        (done if ok else left).append(item)
    if left:
        with store.lock():
            d = store.load()
            for item in left:
                store.add_pending(d, item)
            store.save(d)
    paused_s = int(now() - since) if since else None
    store.events.append("resume", reason=reason, headroom_mb=snap.headroom_mb if snap else None,
                        paused_s=paused_s, requeued=len(done), left=len(left))
    print(f"DEGRADE RESUME factory resumed: {reason}; requeued={len(done)} left={len(left)}")
    names = ", ".join(f"{i['card']} r{i['round']}" for i in done) or "none"
    _report("auto-fixed", f"factory RESUMED (memory headroom back: {reason}) after {paused_s or 0}s; "
                          f"re-queued {names}" + (f"; {len(left)} could not be queued" if left else ""), report)
    return done


# --- queueing ------------------------------------------------------------------------------

def _hh() -> str:
    return os.path.expanduser("~/.hermes")


def queue_round(item: Dict[str, Any], jobs_dir: Optional[str] = None, scripts_dir: Optional[str] = None,
                runner: Optional[Runner] = None) -> bool:
    """(Re)queue a round: fj- wrapper + 1-minute one-shot Hermes cron (factory-63 detached
    wrapper); a continuation also gets its handoff note. Returns True when the cron was created."""
    from factory.runner import wrappers
    jobs_dir = jobs_dir or os.path.join(_hh(), "handoffs", "jobs")
    scripts_dir = scripts_dir or os.path.join(_hh(), "scripts")
    card, rnd, engine = item["card"], int(item["round"]), item["engine"]
    if item.get("note"):
        try:
            os.makedirs(jobs_dir, exist_ok=True)
            with open(os.path.join(jobs_dir, f"{card}.r{rnd}.note"), "w", encoding="utf-8") as fh:
                fh.write(item["note"])
        except OSError:
            pass
    wrapper = wrappers.write_wrapper(scripts_dir, card, engine, rnd, reviewer=item.get("reviewer") or "claude")
    cmd = ["hermes", "cron", "create", "1m", "--name", f"fj-{card}-r{rnd}", "--no-agent",
           "--script", os.path.basename(wrapper), "--repeat", "1", "--deliver", "local"]
    try:
        cp = (runner or subprocess.run)(cmd, capture_output=True, text=True, timeout=120)
        return int(getattr(cp, "returncode", 1) or 0) == 0
    except Exception:
        return False


def _round_cap(card: str, tasks_dir: Optional[str]) -> int:
    from factory.runner import coder_fallback
    return coder_fallback._round_cap(card, tasks_dir)


def round_oom(card: str, rnd: int, engine: str, wt: str, store: PauseStore, cfg: Dict[str, Any],
              jobs_dir: Optional[str] = None, scripts_dir: Optional[str] = None, tasks_dir: Optional[str] = None,
              probe_fn: Callable[[], ma.MemorySnapshot] = ma.probe, runner: Runner = subprocess.run,
              queue: Callable[..., bool] = queue_round, report: Optional[Runner] = None,
              reviewer: Optional[str] = None) -> str:
    """A local round ended in OOM after its degrade attempts: checkpoint, then continue in r+1
    (now if headroom is back, else pause with r+1 pending). Returns the action taken."""
    sha, detail = checkpoint(wt, card, rnd, "WIP checkpoint after OOM", runner=runner)
    print(f"DEGRADE checkpoint round={rnd} sha={sha or '-'} {detail}")
    store.events.append("checkpoint", card=card, round=rnd, engine=engine, sha=sha, detail=detail)
    nxt = rnd + 1
    cap = _round_cap(card, tasks_dir)
    if nxt > cap:
        store.events.append("degrade", card=card, round=rnd, engine=engine, action="cap", cap=cap)
        print(f"DEGRADE round cap {cap} reached; no continuation round")
        return "cap"
    # This round's status is written only after we return, so count it on top of earlier
    # oom-resumable statuses. After OOM_STREAK_LIMIT in a row, leave r+1 to coder_fallback
    # (do not queue or pend a local continuation, and do not pause the factory, so a cloud
    # coder can start). The streak is per card: host memory is shared across local engines.
    # While factory/memory_pressure.py reports critical, one memory stop is enough to leave the local
    # engine, and a card that cannot leave waits behind the memory pause instead of looping locally.
    from factory.runner import coder_fallback
    critical = coder_fallback.pressure_critical(jobs_dir)
    if jobs_dir:
        prior = coder_fallback.oom_resumable_streak(jobs_dir, card, rnd - 1)
        if ((prior + 1 >= coder_fallback.OOM_STREAK_LIMIT or critical)
                and coder_fallback.can_escape_oom_to_cloud(card, engine, tasks_dir, worktree=wt)):
            # Do not write {card}.r{nxt}.note here: is_already_launched treats that file as
            # "already queued", and the exit trap's coder_fallback would then skip Claude.
            store.events.append("degrade", card=card, round=rnd, engine=engine, action="fallback",
                                next_round=nxt, streak=prior + 1)
            print(f"DEGRADE continuation r{nxt} leaves the local engine after {prior + 1} "
                  f"memory-stopped rounds")
            return "fallback"
    item = {"card": card, "round": nxt, "engine": engine, "reviewer": reviewer or "claude", "kind": "continue",
            "note": handoff_note(card, rnd, engine, sha, recent_commits(wt, runner=runner)), "ts": time.time()}
    snap = probe_fn()
    short = critical or (snap.headroom_mb is not None and snap.headroom_mb < int(cfg["resume_headroom_mb"]))
    # Decide and record under the lock: a tick/gate resume in between (which clears pending) must
    # not drop this continuation.
    with store.lock():
        d = store.load()
        paused = bool(d.get("paused"))
        if short or paused:
            store.add_pending(d, item)
            store.save(d)
    if short or paused:
        if not paused:
            why = ("memory pressure is critical" if critical else
                   f"headroom is {snap.headroom_mb}MB < {cfg['resume_headroom_mb']}MB")
            pause(store, f"{card} r{rnd} ran out of memory and {why}", snap, report=report)
        store.events.append("degrade", card=card, round=rnd, engine=engine, action="pending", next_round=nxt)
        print(f"DEGRADE continuation r{nxt} pending until memory headroom returns")
        return "pending"
    ok = queue(item, jobs_dir=jobs_dir, scripts_dir=scripts_dir)
    store.events.append("degrade", card=card, round=rnd, engine=engine, action="continue" if ok else "queue-failed",
                        next_round=nxt)
    print(f"DEGRADE continuation r{nxt} on {engine} {'queued' if ok else 'NOT queued (cron create failed)'}")
    return "queued" if ok else "queue-failed"


def defer(card: str, rnd: int, engine: str, reason: str, store: PauseStore,
          probe_fn: Callable[[], ma.MemorySnapshot] = ma.probe, report: Optional[Runner] = None,
          reviewer: Optional[str] = None) -> None:
    """A round that could not start for lack of memory (preflight headroom): record it as pending
    and pause, so it re-runs on resume instead of falling back to a cloud coder."""
    with store.lock():
        d = store.load()
        store.add_pending(d, {"card": card, "round": rnd, "engine": engine, "reviewer": reviewer or "claude",
                              "kind": "rerun", "ts": time.time()})
        store.save(d)
    store.events.append("deferred", card=card, round=rnd, engine=engine, reason=reason)
    snap = probe_fn()
    pause(store, f"{card} r{rnd}: {reason}", snap, report=report)
    print(f"DEGRADE deferred {card} r{rnd}: {reason}; pending until memory headroom returns")


# --- gate / tick ---------------------------------------------------------------------------

def gate(card: str, rnd: int, engine: str, store: PauseStore, cfg: Dict[str, Any],
         probe_fn: Callable[[], ma.MemorySnapshot] = ma.probe, sleep: Callable[[float], None] = time.sleep,
         clock: Callable[[], float] = time.monotonic, report: Optional[Runner] = None,
         requeue: Optional[Callable[[Dict[str, Any]], bool]] = None, reviewer: Optional[str] = None,
         jobs_dir: Optional[str] = None) -> int:
    """factory-job.sh entry gate: 0 = run the round, EXIT_PAUSED = deferred (recorded as pending).
    With *jobs_dir*, a local round does not end the pause while memory pressure is critical."""
    if not store.load().get("paused"):
        return 0
    from factory.runner import coder_fallback, oom_health
    hold_local = oom_health.is_local(engine) and coder_fallback.pressure_critical(jobs_dir)
    ok, snap = (False, probe_fn()) if hold_local else wait_for_headroom(cfg, float(cfg["gate_wait_s"]),
                                                                        probe_fn, sleep, clock)
    if ok:
        base = requeue or queue_round

        def requeue_others(item: Dict[str, Any]) -> bool:
            # This very round is starting now: drop its pending entry instead of queueing a duplicate.
            if item.get("card") == card and int(item.get("round", -1)) == rnd:
                return True
            return base(item)

        resume(store, f"headroom {snap.headroom_mb}MB at {card} r{rnd} start", snap, report=report,
               requeue=requeue_others)
        return 0
    with store.lock():
        d = store.load()
        if not d.get("paused"):  # resumed meanwhile by a tick
            return 0
        store.add_pending(d, {"card": card, "round": rnd, "engine": engine, "reviewer": reviewer or "claude",
                              "kind": "rerun", "ts": time.time()})
        store.save(d)
    store.events.append("deferred", card=card, round=rnd, engine=engine, headroom_mb=snap.headroom_mb)
    print(f"DEGRADE deferred {card} r{rnd}: factory paused (memory), headroom {snap.headroom_mb}MB")
    return EXIT_PAUSED


def tick(store: PauseStore, cfg: Dict[str, Any], probe_fn: Callable[[], ma.MemorySnapshot] = ma.probe,
         now: Callable[[], float] = time.time, report: Optional[Runner] = None,
         requeue: Optional[Callable[[Dict[str, Any]], bool]] = None, jobs_dir: Optional[str] = None) -> int:
    """Periodic check: pause after sustained shortage with real refusals/OOMs; resume when headroom
    is back. Returns EXIT_PAUSED while paused (the orchestrator tick is skipped), else 0.
    With *jobs_dir*, a pause does not end while factory/memory_pressure.py reports critical."""
    snap = probe_fn()
    head = snap.headroom_mb
    want = int(cfg["resume_headroom_mb"])
    d = store.load()
    if d.get("paused"):
        from factory.runner import coder_fallback
        if (head is None or head >= want) and not coder_fallback.pressure_critical(jobs_dir):
            resume(store, f"headroom {head}MB >= {want}MB", snap, report=report, requeue=requeue or queue_round)
            return 0
        return EXIT_PAUSED
    t = now()
    if head is None or head >= want:
        if d.get("short_since"):
            with store.lock():
                d = store.load()
                d["short_since"] = None
                store.save(d)
        return 0
    since = d.get("short_since")
    if not since:
        with store.lock():
            d = store.load()
            d["short_since"] = t
            store.save(d)
        return 0
    if t - float(since) < float(cfg["pause_after_s"]):
        return 0
    recent = [e for e in store.events.read(since=t - float(cfg["event_window_s"]))
              if e.get("kind") in ("refused", "oom")]
    if not recent:
        return 0
    pause(store, f"headroom {head}MB < {want}MB for {int(t - float(since))}s with {len(recent)} "
                 f"refused/OOM request(s) in {int(cfg['event_window_s'])}s", snap, report=report)
    return EXIT_PAUSED


# --- factory-99: weekly LoRA training pause ------------------------------------------------

def _lora_training_hold(a: argparse.Namespace, reviewer: Optional[str]) -> bool:
    """While weekly LoRA training holds factory/runner/lora_pause.py, ``tick`` skips the
    orchestrator and ``gate`` defers the round (pending, re-queued when training ends).
    Checked before the memory_degrade flag: the pause belongs to the LoRA job, not to this flag.
    A broken pause file never blocks rounds (rc as before)."""
    try:
        from factory.runner import lora_pause
        tp = lora_pause.TrainingPause()
        if a.cmd == "tick":
            d = tp.held()
            if d:
                print(f"LORA PAUSE tick skipped: {lora_pause.describe(d)}")
            return bool(d)
        if tp.defer_round(a.card, a.round, a.engine, reviewer=reviewer):
            print(f"LORA PAUSE deferred {a.card} r{a.round}: weekly LoRA training is running; "
                  "re-queued automatically when it ends")
            return True
    except Exception as e:  # noqa: BLE001
        print(f"LORA PAUSE check failed ({type(e).__name__}: {e}); not paused")
    return False


# --- CLI -----------------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="factory-91 memory graceful degrade")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("tick")
    g = sub.add_parser("gate")
    for p in (g,):
        p.add_argument("--card", required=True)
        p.add_argument("--round", type=int, required=True)
        p.add_argument("--engine", required=True)
    c = sub.add_parser("classify-round")
    c.add_argument("--log", required=True)
    c.add_argument("--rc", type=int, default=None)
    rcz = sub.add_parser("round-cause")
    rcz.add_argument("--log", required=True)
    rcz.add_argument("--rc", type=int, default=None)
    lr = sub.add_parser("local-rounds")
    lr.add_argument("--jobs-dir", default=None)
    lr.add_argument("--days", type=int, default=7)
    r = sub.add_parser("round-oom")
    r.add_argument("--card", required=True)
    r.add_argument("--round", type=int, required=True)
    r.add_argument("--engine", required=True)
    r.add_argument("--worktree", required=True)
    r.add_argument("--jobs-dir", default=None)
    r.add_argument("--tasks-dir", default=None)
    r.add_argument("--scripts-dir", default=None)
    for name in ("pause", "resume"):
        p = sub.add_parser(name)
        p.add_argument("--reason", default="manual")
    df = sub.add_parser("defer")
    df.add_argument("--card", required=True)
    df.add_argument("--round", type=int, required=True)
    df.add_argument("--engine", required=True)
    df.add_argument("--reason", default="memory headroom insufficient")
    a = ap.parse_args(argv)
    store = PauseStore()
    cfg = ma.load_config()
    reviewer = os.environ.get("FACTORY_REVIEWER") or None
    if a.cmd == "status":
        print(json.dumps({"enabled": enabled(), "pause": store.load(), "admission": ma.read_state()},
                         sort_keys=True))
        return 0
    if a.cmd in ("tick", "gate") and _lora_training_hold(a, reviewer):
        return EXIT_PAUSED
    if a.cmd == "round-cause":
        try:
            with open(a.log, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            text = ""
        print(round_cause(text, a.rc))
        return 0
    if a.cmd == "local-rounds":
        print(local_rounds_line(a.jobs_dir or os.path.join(_hh(), "handoffs", "jobs"), days=a.days))
        return 0
    if a.cmd == "classify-round":
        try:
            with open(a.log, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            text = ""
        oom = classify_round(text, a.rc)
        print(f"memory_degrade class={'oom' if oom else 'none'}")
        return 0 if oom else 1
    if a.cmd == "pause":
        pause(store, a.reason, ma.probe())
        return 0
    if a.cmd == "resume":
        resume(store, a.reason, ma.probe(), requeue=queue_round)
        return 0
    if not enabled():
        print(f"memory_degrade off: {a.cmd} skipped")
        return EXIT_OFF if a.cmd in ("round-oom", "defer") else 0
    if a.cmd == "defer":
        defer(a.card, a.round, a.engine, a.reason, store, reviewer=reviewer)
        return 0
    if a.cmd == "tick":
        return tick(store, cfg, jobs_dir=os.path.join(_hh(), "handoffs", "jobs"))
    if a.cmd == "gate":
        return gate(a.card, a.round, a.engine, store, cfg, reviewer=reviewer,
                    jobs_dir=os.path.join(_hh(), "handoffs", "jobs"))
    act = round_oom(a.card, a.round, a.engine, a.worktree, store, cfg, jobs_dir=a.jobs_dir,
                    scripts_dir=a.scripts_dir, tasks_dir=a.tasks_dir, reviewer=reviewer)
    return 0 if act in ("queued", "pending", "fallback") else 2


if __name__ == "__main__":
    sys.exit(main())
