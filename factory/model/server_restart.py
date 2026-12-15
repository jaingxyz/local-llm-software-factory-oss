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
* idle: the model server is doing no work right now (``busy_reason``, the ONE idle probe; the LoRA
  job's start gate uses it too), and no factory round is running on a local engine. Idle means no
  request in flight, not no open socket: the server's own signal (``GET /v1/status``: num_running
  + num_waiting == 0 and status idle) is used when it answers, and then sockets are not looked at
  (work on the :18000 proxy shows up on :8000). Without that signal, established client sockets on
  :8000 and :18000 count, except those of this process, its descendants and its ancestors (the
  gateway or shell that launched it keeps an idle keep-alive). Unknown counts as busy. Idle needs
  two clean samples 3 s apart. A busy server is never interrupted: the next tick re-checks.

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
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

STATE_FILE = "model-server-restart.json"
INFLIGHT_SAMPLES = 2
INFLIGHT_SAMPLE_GAP_S = 3.0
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

def _run_cmd(cmd: List[str]) -> Any:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)


def inflight_signal(http: Optional[Callable[..., tuple]] = None, port: int = SERVER_PORT) -> Optional[str]:
    """The server's own in-flight signal: '' when it reports idle, a busy reason when it reports
    running or waiting requests, None when the signal is missing, unparsable or the call failed."""
    code, text = (http or _http)(f"http://127.0.0.1:{port}/v1/status", timeout=5)
    if code != 200:
        return None
    try:
        data = json.loads(text)
        running, waiting = data["num_running"], data["num_waiting"]
    except (ValueError, TypeError, KeyError):
        return None
    if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (running, waiting)):
        return None
    status = data.get("status")
    if running + waiting > 0:
        return f":{port} reports {running} request(s) running and {waiting} waiting"
    if isinstance(status, str) and status.strip().lower() != "idle":
        return f":{port} reports status {status.strip()[:40]!r}"
    return ""


def parse_lsof_clients(text: str, port: int) -> List[Tuple[int, str]]:
    """``lsof -nP -iTCP:<port> -sTCP:ESTABLISHED -Fpcn`` -> [(pid, command)] of the clients:
    processes whose connection's remote end is *port*. The server's own accepted sockets
    (local end *port*) are not clients."""
    out: List[Tuple[int, str]] = []
    pid: Optional[int] = None
    cmd = ""
    for line in (text or "").splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:].strip()
        if tag == "p":
            pid, cmd = (int(val) if val.isdigit() else None), ""
        elif tag == "c":
            cmd = val
        elif tag == "n" and pid is not None and "->" in val:
            if val.split("->", 1)[1].rsplit(":", 1)[-1] == str(port) and (pid, cmd) not in out:
                out.append((pid, cmd))
    return out


def _parents(ps_text: str) -> Dict[int, int]:
    parent: Dict[int, int] = {}
    for line in (ps_text or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            parent[int(parts[0])] = int(parts[1])
    return parent


def own_process_tree(root_pid: int, ps_text: str) -> Set[int]:
    """*root_pid* and all its descendants, from ``ps -axo pid=,ppid=`` text."""
    children: Dict[int, List[int]] = {}
    for pid, ppid in _parents(ps_text).items():
        children.setdefault(ppid, []).append(pid)
    tree, todo = {root_pid}, [root_pid]
    while todo:
        for c in children.get(todo.pop(), []):
            if c not in tree:
                tree.add(c)
                todo.append(c)
    return tree


def ancestors(pid: int, ps_text: str) -> Set[int]:
    """Every ancestor of *pid* (the shell or gateway that launched it, and theirs)."""
    parent, out = _parents(ps_text), set()
    p = parent.get(pid, 0)
    while p > 0 and p not in out:
        out.add(p)
        p = parent.get(p, 0)
    return out


def port_clients(port: int, self_pid: int, run: Callable[[List[str]], Any] = _run_cmd,
                 ) -> Optional[List[Tuple[int, str]]]:
    """One socket sample: established clients of *port* other than *self_pid*, its descendants
    and its ancestors (None = unknown: lsof or ps failed)."""
    try:
        res = run(["lsof", "-nP", f"-iTCP:{int(port)}", "-sTCP:ESTABLISHED", "-Fpcn"])
    except Exception:  # noqa: BLE001 -- lsof missing: cannot tell, fail closed
        return None
    rc = getattr(res, "returncode", 1)
    out = str(getattr(res, "stdout", "") or "")
    if rc != 0:
        # lsof exits 1 with no output when nothing matched; anything else is a failed probe.
        quiet = not out.strip() and not str(getattr(res, "stderr", "") or "").strip()
        return [] if rc == 1 and quiet else None
    clients = parse_lsof_clients(out, port)
    if not clients:
        return []
    try:
        ps = run(["ps", "-axo", "pid=,ppid="])
    except Exception:  # noqa: BLE001
        return None
    if getattr(ps, "returncode", 1) != 0:
        return None
    ps_text = str(getattr(ps, "stdout", "") or "")
    mine = own_process_tree(self_pid, ps_text) | ancestors(self_pid, ps_text)
    return [c for c in clients if c[0] not in mine]


def _sample(port: int, self_pid: int, run: Callable[[List[str]], Any], http: Callable[..., tuple]) -> str:
    """One idle sample: the in-flight signal when the server gives one, else sockets."""
    signal = inflight_signal(http, port)
    if signal is not None:
        return signal
    for p in (port, PROXY_PORT):
        clients = port_clients(p, self_pid, run)
        if clients is None:
            return f"cannot tell whether :{p} is idle (no in-flight signal, lsof/ps failed)"
        if clients:
            who = ", ".join(f"{c or '?'} (pid {pid})" for pid, c in clients[:5])
            more = f" and {len(clients) - 5} more" if len(clients) > 5 else ""
            return f":{p} has established client connection(s) from {who}{more}"
    return ""


def busy_reason(self_pid: Optional[int] = None, run: Callable[[List[str]], Any] = _run_cmd,
                http: Optional[Callable[..., tuple]] = None, sleep: Callable[[float], None] = time.sleep,
                samples: int = INFLIGHT_SAMPLES, gap_s: float = INFLIGHT_SAMPLE_GAP_S,
                port: int = SERVER_PORT) -> str:
    """THE idle probe: why the model server is doing work right now ('' when idle).

    Preferred: the server's own in-flight signal (``GET /v1/status``: busy when num_running +
    num_waiting > 0 or status is not idle); then sockets are not looked at, and in-flight work
    on the :18000 proxy shows up there too. Fallback when the signal is missing, unparsable or
    the call fails: established client sockets on *port* and :18000, ignoring this process, its
    descendants and its ancestors (the launcher's keep-alive is not work). Unknown counts as
    busy. Idle needs *samples* clean samples *gap_s* apart; any busy sample returns at once."""
    pid = os.getpid() if self_pid is None else self_pid
    for i in range(max(1, samples)):
        if i:
            sleep(gap_s)
        why = _sample(port, pid, run, http or _http)
        if why:
            return why
    return ""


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
    # idle: '' when the model server is idle, else why it is busy (default: busy_reason over run/http)
    idle: Optional[Callable[[], str]] = None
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
    if deps.idle:
        busy_now = deps.idle()
    else:
        busy_now = busy_reason(
            run=lambda cmd: deps.run(cmd, capture_output=True, text=True, timeout=10),
            http=deps.http, sleep=deps.sleep)
    if busy_now:
        return busy_now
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
