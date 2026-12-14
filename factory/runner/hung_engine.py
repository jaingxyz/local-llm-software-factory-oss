"""Hung build-engine detection and recovery (docs/stall-retry-compaction.md "Hung engine").

The long stall check (factory/runner/stall.py) waits FACTORY_STALL_MINUTES (host: 100) for
a new commit or a worktree change, which is right for a slow engine that is still working.
It is far too long for an engine that has gone silent: a provider-retry message followed by
nothing, with no connection to the model endpoint.  This module catches that case in minutes.

Progress (resets the hung timer) is only:
  * growth of the round's engine output stream(s) ``<jobs>/<card>.r<N>.*.out``, or
  * a new commit or a change of the worktree fingerprint.
The round log (``<card>.r<N>.log``) is never read: host-hook, sampler and guard lines there
are not engine progress.

Hung = no progress for ``hung_engine_minutes`` (config/factory-flags.yaml, default 10) AND
  * the engine's last output line is a provider retry / unavailable message, or
  * a local engine (hermes, strands) holds no established connection to its model port.
When neither can be observed (no output stream and no local endpoint), nothing is reported
and the long stall threshold applies as before.

On hung, ``recover`` (called by the factory-job.sh watchdog after it has stopped the engine
tree) decides: the first hang of a card in an hour queues the next round on the same engine
through a ``fix_round`` request (handoffs/requests; the request processor applies the round cap
and the auto cap policy); a hang of that automatic retry round, or a second hang within the
hour, holds the card through the inbox hold path and posts one ``stalled`` check-in.
The model server is never restarted from here.

CLI (all phases print one word and never raise):
  python -m factory.runner.hung_engine check   --card C --round N --engine E --jobs-dir J --worktree W
  python -m factory.runner.hung_engine stop    --pid P [--exclude-pid X] [--grace S]
  python -m factory.runner.hung_engine recover --card C --round N --engine E --jobs-dir J --tasks-dir T
check exits 5 when hung (prints "hung <reason>"), else 0 ("ok ...").
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from factory.flags import load_flags

FLAG = "hung_engine_minutes"
DEFAULT_MINUTES = 10.0
HUNG_STATUS = "aborted hung-engine"
HUNG_EXIT = 5
RETRY_WINDOW_S = 3600  # at most one automatic retry per card per hour
STOP_GRACE_S = 15
LOCAL_ENGINES = ("hermes", "strands")
DEFAULT_PORT = 8000
CHECKIN_STATUS = "stalled"
_CARD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Provider retry / unavailable lines (Hermes: "Provider temporarily unavailable - retrying
# automatically in 60s (cycle 1/5)"; similar wording from other engines).
RETRY_RE = re.compile(
    r"provider\s+(temporarily\s+)?unavailable|retrying\s+automatically|"
    r"service\s+(temporarily\s+)?unavailable|overloaded.{0,40}retry|retrying\s+in\s+\d+\s*s",
    re.I)

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def _run(cmd: Sequence[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=20, check=False)


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------

def hung_minutes(flags_path: Optional[str] = None) -> float:
    """``hung_engine_minutes`` from the flags file; default 10; 0 or less disables detection."""
    try:
        raw = load_flags(flags_path).get(FLAG)
    except Exception:
        raw = None
    if raw is False:  # YAML `off`
        return 0.0
    if raw is None or raw is True:
        return DEFAULT_MINUTES
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_MINUTES
    if val != val or val > 24 * 60:  # NaN or absurd
        return DEFAULT_MINUTES
    return val


def _valid_card(card: str) -> bool:
    return bool(_CARD_RE.match(card or "")) and ".." not in card


# ---------------------------------------------------------------------------
# observation
# ---------------------------------------------------------------------------

def engine_outputs(jobs_dir: str, card: str, rnd: int) -> List[Path]:
    """The round's engine output streams (``<card>.r<N>.*.out``), never the round log."""
    d = Path(jobs_dir)
    if not d.is_dir():
        return []
    return sorted(p for p in d.glob(f"{card}.r{rnd}.*.out") if p.is_file())


def output_size(paths: Sequence[Path]) -> int:
    total = 0
    for p in paths:
        try:
            total += p.stat().st_size
        except OSError:
            pass
    return total


def last_output_line(paths: Sequence[Path]) -> str:
    """Last non-empty line of the most recently written output stream (ANSI stripped)."""
    newest, mt = None, -1.0
    for p in paths:
        try:
            m = p.stat().st_mtime
        except OSError:
            continue
        if m >= mt:
            newest, mt = p, m
    if newest is None:
        return ""
    try:
        with open(newest, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 8192))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    for line in reversed(tail.replace("\r", "\n").splitlines()):
        line = _ANSI_RE.sub("", line).strip()
        if line:
            return line[:400]
    return ""


def is_retry_line(line: str) -> bool:
    return bool(line) and bool(RETRY_RE.search(line))


def endpoint_connected(port: int, runner: Runner = _run) -> Optional[bool]:
    """True/False: some client holds an ESTABLISHED TCP connection to ``port``.

    None when it cannot be observed (lsof missing or failing): the caller then never calls
    the round hung on this ground.  Read-only; the server is never touched."""
    try:
        cp = runner(["lsof", "-nP", f"-iTCP:{int(port)}", "-sTCP:ESTABLISHED"])
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    out = cp.stdout or ""
    if cp.returncode not in (0, 1):
        return None
    if cp.returncode == 1 and not out.strip():
        return False  # lsof: nothing matched
    suffix = f":{int(port)}"
    for line in out.splitlines()[1:]:
        for tok in line.split():
            if "->" in tok and tok.split("->", 1)[1].endswith(suffix):
                return True
    return False


def _git(worktree: Optional[str], *args: str) -> Optional[str]:
    if not worktree or not os.path.isdir(worktree):
        return None
    try:
        cp = subprocess.run(["git", "-C", worktree, *args], capture_output=True, text=True,
                            timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return cp.stdout if cp.returncode == 0 else None


def worktree_state(worktree: Optional[str]) -> Optional[str]:
    """HEAD plus the worktree fingerprint (factory.runner.stall), or None."""
    head = (_git(worktree, "rev-parse", "HEAD") or "").strip()
    try:
        from factory.runner.stall import worktree_fingerprint
        fp = worktree_fingerprint(worktree)
    except Exception:
        fp = None
    if not head and fp is None:
        return None
    return f"{head}:{fp}"


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------

def state_path(jobs_dir: str, card: str, rnd: int) -> Path:
    return Path(jobs_dir) / f"{card}.r{rnd}.hung.json"


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.part")
    tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def check(card: str, rnd: int, engine: str, jobs_dir: str, *, worktree: Optional[str] = None,
          now: Optional[float] = None, minutes: Optional[float] = None,
          flags_path: Optional[str] = None, port: int = DEFAULT_PORT,
          wt_state: Any = None, connected: Any = "live",
          runner: Runner = _run) -> Dict[str, Any]:
    """One observation. Returns {"hung": bool, "reason": str, "idle_s": float}.

    ``wt_state`` / ``connected`` (True, False or None = not observable) may be injected
    (tests); otherwise they are read live."""
    now = time.time() if now is None else now
    minutes = hung_minutes(flags_path) if minutes is None else minutes
    if minutes <= 0:
        return {"hung": False, "reason": "disabled", "idle_s": 0.0}
    outs = engine_outputs(jobs_dir, card, rnd)
    size = output_size(outs)
    wts = worktree_state(worktree) if wt_state is None else wt_state
    sp = state_path(jobs_dir, card, rnd)
    st = _read_json(sp)
    if not st:
        # First look: the engine's last write is the last progress we can prove (the watchdog
        # ticks every few minutes, so "now" would add a tick to the detection time).
        mtimes = []
        for o in outs:
            try:
                mtimes.append(o.stat().st_mtime)
            except OSError:
                pass
        start = min(now, max(mtimes)) if mtimes else now
        st = {"first_seen": now, "last_progress": start, "size": size, "wt": wts}
    else:
        if size > int(st.get("size", 0)) or (wts is not None and wts != st.get("wt")):
            st["last_progress"] = now
        # A new resume stream can restart smaller; keep the newest size as the baseline.
        st["size"], st["wt"] = size, wts if wts is not None else st.get("wt")
    st["checked"] = now
    _write_json(sp, st)
    idle = now - float(st.get("last_progress", now))
    if idle < minutes * 60:
        return {"hung": False, "reason": "progress", "idle_s": idle}
    mins = int(idle // 60)
    last = last_output_line(outs)
    if is_retry_line(last):
        return {"hung": True, "idle_s": idle,
                "reason": f"engine silent {mins}m after a provider retry message"}
    if engine in LOCAL_ENGINES:
        conn = endpoint_connected(port, runner) if connected == "live" else connected
        if conn is False:
            return {"hung": True, "idle_s": idle,
                    "reason": f"no engine output for {mins}m and no connection to the model endpoint"}
        return {"hung": False, "idle_s": idle,
                "reason": "idle but endpoint connected" if conn else "idle; endpoint not observable"}
    return {"hung": False, "idle_s": idle, "reason": "idle; no local endpoint to observe"}


# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------

def _children_map(runner: Runner) -> Dict[int, List[int]]:
    kids: Dict[int, List[int]] = {}
    try:
        cp = runner(["ps", "-axo", "pid=,ppid="])
    except (OSError, subprocess.SubprocessError):
        return kids
    for line in (cp.stdout or "").splitlines():
        parts = line.split()
        if len(parts) != 2 or not all(x.isdigit() for x in parts):
            continue
        kids.setdefault(int(parts[1]), []).append(int(parts[0]))
    return kids


def descendants(pid: int, exclude: Sequence[int] = (), runner: Runner = _run) -> List[int]:
    """Descendants of ``pid`` (not pid itself); an excluded pid and its subtree are skipped."""
    kids = _children_map(runner)
    skip = set(exclude)
    out: List[int] = []
    stack = [c for c in kids.get(pid, []) if c not in skip]
    while stack:
        p = stack.pop()
        if p in out:
            continue
        out.append(p)
        stack.extend(c for c in kids.get(p, []) if c not in skip)
    return out


def ancestors(pid: int, stop_at: int, runner: Runner = _run) -> List[int]:
    """``pid`` and its ancestors up to (not including) ``stop_at``; just [pid] when unrelated."""
    parent: Dict[int, int] = {}
    for pp, kids in _children_map(runner).items():
        for k in kids:
            parent[k] = pp
    chain, cur = [pid], pid
    while cur in parent and parent[cur] not in (stop_at, 0, 1) and len(chain) < 64:
        cur = parent[cur]
        chain.append(cur)
    return chain


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def stop_tree(pid: int, exclude: Sequence[int] = (), grace: float = STOP_GRACE_S,
              runner: Runner = _run, kill: Callable[[int, int], None] = os.kill,
              alive: Callable[[int], bool] = _alive, sleep: Callable[[float], None] = time.sleep,
              ) -> Dict[str, List[int]]:
    """TERM every descendant of ``pid`` (minus ``exclude`` subtrees), KILL survivors after ``grace``.

    ``pid`` itself (the job) is left alone; the watchdog ends it afterwards so its EXIT trap runs."""
    procs = descendants(pid, exclude, runner)
    termed, killed = [], []
    for p in procs:
        try:
            kill(p, signal.SIGTERM)
            termed.append(p)
        except (ProcessLookupError, PermissionError):
            pass
    waited = 0.0
    while termed and waited < grace and any(alive(p) for p in termed):
        sleep(1.0)
        waited += 1.0
    for p in termed:
        if alive(p):
            try:
                kill(p, signal.SIGKILL)
                killed.append(p)
            except (ProcessLookupError, PermissionError):
                pass
    return {"termed": termed, "killed": killed}


# ---------------------------------------------------------------------------
# recover
# ---------------------------------------------------------------------------

def record_path(jobs_dir: str, card: str) -> Path:
    return Path(jobs_dir) / f"{card}.hung-retries.json"


def _post_checkin(summary: str, status: str = CHECKIN_STATUS) -> bool:
    """One check-in through the deployed grokbot-checkin.sh (``<status> <summary>``); when the
    script is not installed, the same webhook through factory.kanban.idle_watchdog."""
    script = os.environ.get("FACTORY_CHECKIN_SCRIPT") or os.path.expanduser(
        "~/.hermes/bin/grokbot-checkin.sh")
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("FACTORY_CHECKIN_SCRIPT"):
        return False  # never the live channel from tests
    if os.path.isfile(script) and os.access(script, os.X_OK):
        try:
            cp = subprocess.run([script, status, summary[:900]], capture_output=True, text=True,
                                timeout=60, check=False)
            return cp.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    from factory.kanban.idle_watchdog import send_idle_checkin
    return send_idle_checkin(summary, status=status)


def _hold(card: str, tasks_dir: str, inbox_dir: str, reason: str) -> None:
    from factory.inbox.processor import apply_decision
    from factory.inbox.schema import Decision
    apply_decision(Decision(hold=[card]), "hung-engine", tasks_dir, inbox_dir)
    with open(os.path.join(tasks_dir, f"{card}.hold"), "a", encoding="utf-8") as f:
        f.write(f"held by hung-engine watchdog at {time.strftime('%F %T')}\nreason: {reason}\n")


def _request_fix_round(card: str, rnd: int, engine: str, requests_dir: str, reason: str) -> str:
    rid = f"hung-engine-{time.strftime('%Y%m%d-%H%M%S')}-{card}-r{rnd}"
    body = (f"id: {rid}\naction: fix_round\ncard: {card}\nround: {rnd}\nengine: {engine}\n"
            f"reviewer: claude\nfrom: hung-engine\nnote: {json.dumps(reason[:300])}\n")
    os.makedirs(requests_dir, exist_ok=True)
    part = os.path.join(requests_dir, f".{rid}.yaml.part")
    dest = os.path.join(requests_dir, f"{rid}.yaml")
    with open(part, "w", encoding="utf-8") as f:
        f.write(body)
    os.replace(part, dest)
    return dest


def recover(card: str, rnd: int, engine: str, jobs_dir: str, tasks_dir: str, *,
            reason: str = "hung engine", requests_dir: Optional[str] = None,
            inbox_dir: Optional[str] = None, now: Optional[float] = None,
            post: Callable[[str, str], bool] = lambda s, st: _post_checkin(s, st)) -> str:
    """Decide and act after a hung round was stopped. Returns 'retry', 'hold' or 'skip'."""
    now = time.time() if now is None else now
    handoffs = os.path.dirname(os.path.abspath(jobs_dir))
    requests_dir = requests_dir or os.path.join(handoffs, "requests")
    inbox_dir = inbox_dir or os.path.join(handoffs, "inbox")
    rp = record_path(jobs_dir, card)
    rec = _read_json(rp)
    retries = [r for r in rec.get("retries", []) if isinstance(r, dict)]
    if any(r.get("hung_round") == rnd for r in retries) or rec.get("held_round") == rnd:
        return "skip"  # already handled (idempotent)
    retry_hung = any(r.get("next_round") == rnd for r in retries)
    recent = any(now - float(r.get("at", 0)) < RETRY_WINDOW_S for r in retries)
    if retry_hung or recent:
        why = (f"build engine {engine} hung again ({reason}) after an automatic retry; "
               "card held for a look")
        _hold(card, tasks_dir, inbox_dir, why)
        rec["held_round"] = rnd
        rec["held_at"] = now
        _write_json(rp, rec)
        post(f"A card's build engine hung twice in a row ({engine}: {reason}); the card is held.",
             CHECKIN_STATUS)
        return "hold"
    _request_fix_round(card, rnd + 1, engine, requests_dir,
                       f"automatic retry after a hung engine in r{rnd} ({reason})")
    retries.append({"hung_round": rnd, "next_round": rnd + 1, "at": now, "engine": engine})
    rec["retries"] = retries
    _write_json(rp, rec)
    return "retry"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Hung build-engine watchdog")
    p.add_argument("phase", choices=("check", "stop", "recover"))
    p.add_argument("--card", default="")
    p.add_argument("--round", type=int, default=0, dest="rnd")
    p.add_argument("--engine", default="hermes")
    p.add_argument("--jobs-dir", default="")
    p.add_argument("--tasks-dir", default="")
    p.add_argument("--worktree", default=None)
    p.add_argument("--flags-path", default=None)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--reason", default="hung engine")
    p.add_argument("--pid", type=int, default=0)
    p.add_argument("--exclude-pid", type=int, action="append", default=[])
    p.add_argument("--grace", type=float, default=STOP_GRACE_S)
    try:
        a = p.parse_args(argv)
    except SystemExit:
        print("ok bad-args")
        return 0
    try:
        if a.phase == "stop":
            if a.pid <= 1:
                print("skip")
                return 0
            # The caller chain (the job's watchdog subshell) and this process are never stopped.
            excl = list(a.exclude_pid) + ancestors(os.getpid(), a.pid)
            res = stop_tree(a.pid, excl, max(0.0, min(a.grace, 120.0)))
            print(f"stopped term={len(res['termed'])} kill={len(res['killed'])}")
            return 0
        if not _valid_card(a.card) or a.rnd < 1 or not a.jobs_dir or not re.fullmatch(r"[a-z]{1,20}", a.engine):
            print("ok bad-args")
            return 0
        if a.phase == "check":
            res = check(a.card, a.rnd, a.engine, a.jobs_dir, worktree=a.worktree,
                        flags_path=a.flags_path, port=a.port)
            if res["hung"]:
                print(f"hung {res['reason']}")
                return HUNG_EXIT
            print(f"ok {res['reason']}")
            return 0
        if not a.tasks_dir:
            print("skip")
            return 0
        print(recover(a.card, a.rnd, a.engine, a.jobs_dir, a.tasks_dir, reason=a.reason))
        return 0
    except Exception:
        traceback.print_exc(file=sys.stderr)
        print("ok error")
        return 0


if __name__ == "__main__":
    sys.exit(main())
