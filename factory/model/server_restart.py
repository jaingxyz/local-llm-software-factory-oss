"""Guarded automatic restart of the local model server on :8000 (docs/oom-guard.md).

``guarded_restart``, ``guarded_stop`` and ``guarded_start`` are the ONLY code paths in the factory
that restart, stop or start the model server (tests/test_memory_pressure.py checks this).
``guarded_restart`` is called by ``factory.memory_pressure.tick`` when memory pressure stays high;
the LoRA job (factory/tuning/job.py) frees :8000 for training with ``guarded_stop`` and always
brings it back with ``guarded_start``. A restart and a stop refuse unless every guard passes:

* not disabled (``FACTORY_MODEL_RESTART=off``);
* no Hermes maintenance lock is held (factory/maintenance/lock.py);
* at most one automatic restart per ``min_gap_s`` (default 3 h), recorded in the state file
  ``<jobs>/model-server-restart.json`` (the attempt is recorded before anything is touched);
* idle: no established TCP connection on :8000 or :18000 (no in-flight model request, which also
  covers a Hermes gateway session talking to the model), and no factory round running on a local
  engine. A busy server is never interrupted: the next tick re-checks.

Method: ``launchctl bootout`` and ``bootstrap`` of the existing LaunchAgent plist (``kickstart``
alone would reuse the old job). The plist is never edited on this path. Verify: within
``verify_s`` (default 180 s) ``GET /v1/models`` on :8000 lists a model and a one-token chat returns
200 on :8000 and on :18000 (the proxy is only called, never restarted). If verification fails, the
current plist is backed up, the last-known-good plist is copied in, the job is reloaded and
re-verified, and an escalation ("model server restart failed") is posted.

``guarded_stop`` runs the same guards (rate limit included), records the attempt first (kind
"stop"), boots out the :8000 LaunchAgent only (never :18000, never edits the plist) and confirms
the port is closed. ``guarded_start`` is the restore half: it is never refused (not by the rate
limit, the idle check or ``FACTORY_MODEL_RESTART=off``) so :8000 can always come back; it
bootstraps the same plist and verifies and rolls back exactly like ``guarded_restart``. A stop and
its start update one record, so together they count as ONE automatic restart for the rate limit.

Settings (env): ``FACTORY_MODEL_SERVER_LABEL``, ``FACTORY_MODEL_SERVER_PLIST``,
``FACTORY_MODEL_SERVER_ROLLBACK_PLIST``, ``FACTORY_MODEL_RESTART`` (off disables).
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

STATE_FILE = "model-server-restart.json"
DEFAULT_LABEL = "com.example.rapidmlx-inkling"
DEFAULT_ROLLBACK = "~/factory-backups/20261205-153058-rapidmlx-headroom/new.plist"
SERVER_PORT = 8000
PROXY_PORT = 18000
LOCAL_ENGINES = ("hermes", "strands")

Runner = Callable[..., Any]


def label() -> str:
    return os.environ.get("FACTORY_MODEL_SERVER_LABEL") or DEFAULT_LABEL


def plist_path() -> str:
    return os.path.expanduser(os.environ.get("FACTORY_MODEL_SERVER_PLIST")
                              or f"~/Library/LaunchAgents/{label()}.plist")


def rollback_plist() -> str:
    return os.path.expanduser(os.environ.get("FACTORY_MODEL_SERVER_ROLLBACK_PLIST") or DEFAULT_ROLLBACK)


# --- probes (read-only) -------------------------------------------------------------------------

def established_connections(port: int, runner: Runner = subprocess.run) -> Optional[int]:
    """Established TCP connections on *port* (None when lsof is unavailable: treated as busy)."""
    try:
        cp = runner(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:ESTABLISHED"],
                    capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if cp.returncode not in (0, 1):  # lsof exits 1 when nothing matches
        return None
    lines = [ln for ln in (cp.stdout or "").splitlines()[1:] if ln.strip()]
    return len(lines)


def local_round_running(jobs_dir: str) -> bool:
    """True when a round whose status says running was started on a local engine."""
    for st in glob.glob(os.path.join(jobs_dir, "*.r*.status")):
        try:
            with open(st, encoding="utf-8", errors="ignore") as fh:
                if not fh.readline().strip().lower().startswith("running"):
                    continue
            with open(st[:-len(".status")] + ".log", encoding="utf-8", errors="ignore") as fh:
                heads = [ln for ln in fh if ln.startswith("=== ")]
        except OSError:
            return True  # a running round we cannot read: assume local, do not restart
        last = heads[-1] if heads else ""
        if not last or any(f"engine={e}" in last for e in LOCAL_ENGINES):
            return True
    return False


def _http(url: str, body: Optional[Dict[str, Any]] = None, timeout: float = 30) -> tuple:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET",
                                 headers={"Content-Type": "application/json"})
    try:
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- fixed loopback URL
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return int(e.code), ""
    except (urllib.error.URLError, OSError, ValueError):
        return 0, ""


def verify(http: Callable[..., tuple] = _http, deadline_s: float = 180, sleep: Callable[[float], None] = time.sleep,
           clock: Callable[[], float] = time.monotonic) -> bool:
    """Poll until :8000 lists a model and a tiny chat returns 200 on :8000 and :18000."""
    end = clock() + deadline_s
    while True:
        code, text = http(f"http://127.0.0.1:{SERVER_PORT}/v1/models")
        model = ""
        if code == 200:
            try:
                data = json.loads(text).get("data") or []
                model = str(data[0].get("id") or "") if data else ""
            except (ValueError, AttributeError, IndexError):
                model = ""
        if model:
            body = {"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1}
            if all(http(f"http://127.0.0.1:{p}/v1/chat/completions", body)[0] == 200
                   for p in (SERVER_PORT, PROXY_PORT)):
                return True
        if clock() >= end:
            return False
        sleep(10)


def port_open(port: int) -> bool:
    """True when something accepts TCP connections on 127.0.0.1:*port*."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


# --- the guarded path ---------------------------------------------------------------------------

@dataclass
class Deps:
    run: Runner = subprocess.run
    http: Callable[..., tuple] = _http
    connections: Callable[[int], Optional[int]] = established_connections
    local_round: Optional[Callable[[], bool]] = None
    maintenance: Optional[Callable[[], Optional[Dict[str, Any]]]] = None
    wired_mb: Callable[[], Optional[int]] = lambda: None
    escalate: Callable[[str], Any] = lambda msg: None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    now: Callable[[], float] = time.time
    uid: int = field(default_factory=os.getuid)
    port_open: Callable[[int], bool] = port_open


@dataclass
class Result:
    action: str      # refused | restarted | rolled-back | failed | stopped (guarded_stop)
    reason: str
    record: Optional[Dict[str, Any]] = None


def load_state(jobs_dir: str) -> Dict[str, Any]:
    try:
        with open(os.path.join(jobs_dir, STATE_FILE), encoding="utf-8") as fh:
            d = json.load(fh)
        if isinstance(d, dict):
            d.setdefault("restarts", [])
            return d
    except (OSError, ValueError):
        pass
    return {"restarts": []}


def _save_state(jobs_dir: str, d: Dict[str, Any]) -> None:
    os.makedirs(jobs_dir, exist_ok=True)
    path = os.path.join(jobs_dir, STATE_FILE)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(d, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _launchctl(deps: Deps, *args: str) -> int:
    cp = deps.run(["launchctl", *args], capture_output=True, text=True, timeout=60)
    return int(getattr(cp, "returncode", 1) or 0)


def _reload(deps: Deps, plist: str) -> None:
    """bootout then bootstrap the same plist (bootout fails harmlessly when the job is not loaded)."""
    _bootout(deps)
    deps.sleep(3)
    _bootstrap(deps, plist)


def _bootout(deps: Deps) -> None:
    _launchctl(deps, "bootout", f"gui/{deps.uid}/{label()}")


def _bootstrap(deps: Deps, plist: str) -> None:
    _launchctl(deps, "bootstrap", f"gui/{deps.uid}", plist)


def refusal(jobs_dir: str, deps: Deps, min_gap_s: float) -> str:
    """Why a restart may not run right now ('' when every guard passes)."""
    if (os.environ.get("FACTORY_MODEL_RESTART") or "on").strip().lower() == "off":
        return "automatic restart disabled (FACTORY_MODEL_RESTART=off)"
    maint = deps.maintenance() if deps.maintenance else _maintenance_held()
    if maint:
        return f"Hermes maintenance is running ({maint.get('job')})"
    restarts: List[Dict[str, Any]] = load_state(jobs_dir)["restarts"]
    if restarts and deps.now() - float(restarts[-1].get("ts") or 0) < min_gap_s:
        return f"rate-limited: last automatic restart was under {int(min_gap_s // 3600)} h ago"
    for port in (SERVER_PORT, PROXY_PORT):
        n = deps.connections(port)
        if n is None:
            return f"cannot tell whether :{port} is idle"
        if n > 0:
            return f"{n} in-flight request(s) on :{port}"
    busy = deps.local_round() if deps.local_round else local_round_running(jobs_dir)
    if busy:
        return "a factory round is running on the local model"
    return ""


def _maintenance_held() -> Optional[Dict[str, Any]]:
    from factory.maintenance import lock
    return lock.held()


def _record_attempt(jobs_dir: str, deps: Deps, reason: str, **extra: Any) -> tuple:
    """Append a record and save it before anything is touched (the rate limit holds even if we
    crash). Returns (state, record)."""
    rec: Dict[str, Any] = {"ts": deps.now(), "reason": reason, "wired_before_mb": deps.wired_mb(), **extra}
    state = load_state(jobs_dir)
    state["restarts"].append(rec)
    _save_state(jobs_dir, state)
    return state, rec


def _verify_or_roll_back(rec: Dict[str, Any], deps: Deps, plist: str, rollback: str, verify_s: float,
                         backup_dir: Optional[str]) -> str:
    """Verify the freshly loaded server; on failure back up the plist, copy the last-known-good one
    in, reload, re-verify and escalate. Returns restarted | rolled-back | failed."""
    if verify(deps.http, verify_s, deps.sleep, deps.clock):
        return "restarted"
    outcome = "failed"
    rec["rolled_back"] = False
    if os.path.isfile(rollback):
        bdir = backup_dir or os.path.join(os.path.expanduser("~/.hermes"), "backups")
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(deps.now()))
        try:
            os.makedirs(bdir, exist_ok=True)
            if os.path.isfile(plist):
                shutil.copy2(plist, os.path.join(bdir, f"{os.path.basename(plist)}.bak-before-rollback-{stamp}"))
            shutil.copy2(rollback, plist)
            _reload(deps, plist)
            rec["rolled_back"] = True
            outcome = "rolled-back" if verify(deps.http, verify_s, deps.sleep, deps.clock) else "failed"
        except OSError as e:
            rec["rollback_error"] = f"{type(e).__name__}"
    deps.escalate("model server restart failed: it did not answer within "
                  f"{int(verify_s)} s after an automatic restart; "
                  + ("the last known-good settings were restored and it answers again"
                     if outcome == "rolled-back" else
                     "restoring the last known-good settings did not bring it back; it needs the owner"))
    return outcome


def guarded_restart(reason: str, jobs_dir: str, deps: Optional[Deps] = None, min_gap_s: float = 3 * 3600,
                    verify_s: float = 180, plist: Optional[str] = None, rollback: Optional[str] = None,
                    backup_dir: Optional[str] = None) -> Result:
    """Restart the :8000 model server if every guard passes; verify, roll back on failure."""
    deps = deps or Deps()
    why = refusal(jobs_dir, deps, min_gap_s)
    if why:
        return Result("refused", why)
    plist = plist or plist_path()
    rollback = rollback or rollback_plist()
    state, rec = _record_attempt(jobs_dir, deps, reason)
    _reload(deps, plist)
    rec["outcome"] = _verify_or_roll_back(rec, deps, plist, rollback, verify_s, backup_dir)
    rec["wired_after_mb"] = deps.wired_mb()
    state["restarts"][-1] = rec
    _save_state(jobs_dir, state)
    return Result(rec["outcome"], reason, rec)


def guarded_stop(reason: str, jobs_dir: str, deps: Optional[Deps] = None, min_gap_s: float = 3 * 3600,
                 stop_s: float = 60) -> Result:
    """Stop the :8000 model server (bootout only) if every guard passes; confirm the port closed.

    Returns refused (nothing touched), stopped, or failed (the bootout ran but :8000 still accepts
    connections after *stop_s*; the caller must still call ``guarded_start``)."""
    deps = deps or Deps()
    why = refusal(jobs_dir, deps, min_gap_s)
    if why:
        return Result("refused", why)
    state, rec = _record_attempt(jobs_dir, deps, reason, kind="stop")
    _bootout(deps)
    end = deps.clock() + stop_s
    while deps.port_open(SERVER_PORT) and deps.clock() < end:
        deps.sleep(2)
    closed = not deps.port_open(SERVER_PORT)
    rec["outcome"] = "stopped" if closed else "failed"
    state["restarts"][-1] = rec
    _save_state(jobs_dir, state)
    return Result(rec["outcome"],
                  reason if closed else f":{SERVER_PORT} still open {int(stop_s)} s after the stop", rec)


def guarded_start(reason: str, jobs_dir: str, deps: Optional[Deps] = None, verify_s: float = 180,
                  plist: Optional[str] = None, rollback: Optional[str] = None,
                  backup_dir: Optional[str] = None) -> Result:
    """Bring :8000 back after ``guarded_stop``. Never refused; verify, roll back on failure.

    Updates the stop's record (a stop plus its start is ONE automatic restart); a start with no
    open stop record gets a record of its own."""
    deps = deps or Deps()
    plist = plist or plist_path()
    rollback = rollback or rollback_plist()
    state = load_state(jobs_dir)
    last = state["restarts"][-1] if state["restarts"] else {}
    if last.get("kind") == "stop" and "restore" not in last:
        rec = last
    else:
        state, rec = _record_attempt(jobs_dir, deps, reason, kind="start")
    _bootstrap(deps, plist)
    rec["restore"] = rec["outcome"] = _verify_or_roll_back(rec, deps, plist, rollback, verify_s, backup_dir)
    rec["wired_after_mb"] = deps.wired_mb()
    state["restarts"][-1] = rec
    _save_state(jobs_dir, state)
    return Result(rec["outcome"], reason, rec)


def describe(rec: Dict[str, Any]) -> str:
    """One plain sentence about a restart record."""
    def gb(v: Any) -> str:
        return f"{int(v) / 1024:.1f} GB" if isinstance(v, (int, float)) else "unknown"
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(rec.get("ts") or 0)))
    wired = f"wired memory {gb(rec.get('wired_before_mb'))} before, {gb(rec.get('wired_after_mb'))} after"
    out = rec.get("outcome")
    if out == "stopped":
        return f"The model server was stopped automatically at {when} because {rec.get('reason')} ({wired})."
    if out == "restarted":
        return f"The model server was restarted automatically at {when} because {rec.get('reason')} ({wired})."
    if out == "rolled-back":
        return (f"An automatic model server restart at {when} did not come back, so the last known-good "
                f"settings were restored and it answers again ({wired}).")
    return f"An automatic model server restart at {when} failed and needs the owner ({wired})."
