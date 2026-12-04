"""On-demand start / idle stop of the offline production VM (factory-127).

The headless ``factory-isolated-macos`` VM is no longer kept running all the
time (the KeepAlive LaunchAgent stays disabled; nothing here re-enables it).

``ensure-up`` (called by ``factory.autonomy_guest.gate`` for guest-relevant
cards with a green host suite):

* takes a lease for the card first, so ``idle-stop`` never stops a VM that a
  guest check is booting or using;
* if the VM is already up with the required isolation, returns at once;
* if a ``tart run`` is up but fails the isolation check, blocks (never
  "fixes" or restarts a VM);
* if the VM is down, launches the existing isolated headless path
  (``/bin/bash ~/.hermes/bin/factory-vm-headless.sh``, which refuses a second
  copy and execs ``offline_vm_headless.py`` → ``tart run --net-fd=<discard-only>
  --no-clipboard --no-audio --no-usb-accessories --no-graphics``) detached,
  logging to ``~/Library/Logs/factory-isolated-macos-headless.log``. No tart
  flags are passed from here. A launcher that is already running (VM still
  booting) is never started a second time;
* waits (bounded, default 8 min) for ``isolation_problem()`` to pass and the
  guest agent to answer ``tart exec … /bin/echo PING``. On timeout the lease
  is released and the result is ``blocked`` (fail closed). The VM is left as
  it is for ``idle-stop``.

``idle-stop`` (cron/tick hook, flag ``vm_idle_stop``, default off) asks for a
CLEAN stop when the VM is up, no live lease is held, no ``tart exec`` is
running against the VM and the VM has been unused for N minutes (default 20).
The clean-stop step is pluggable. Findings (2026-11-30): ``kill -USR2 <tart
run>`` (VZVirtualMachine.requestStop) did not shut the guest down within
3 minutes at loginwindow; ``tart stop`` is SIGINT then SIGKILL (a forced
stop); the guest ``factory`` user has no passwordless sudo. So the default
mechanism is report-only. ``guest-sudo-shutdown`` (``sudo -n
/sbin/shutdown -h now`` in the guest via ``tart exec``) becomes usable after a
one-time admin step in the guest (docs/autonomy-policy.md). This module never
sends SIGKILL/SIGINT/USR2, never runs ``tart stop``/``tart delete`` and never
falls back to a forced stop.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import time
from typing import Callable, Dict, List, Optional, Tuple

from factory import autonomy_guest as ag

VM_NAME = ag.VM_NAME
DEFAULT_HEADLESS = "~/.hermes/bin/factory-vm-headless.sh"
LAUNCHER_MARKERS = ("factory-vm-headless.sh", "offline_vm_headless.py")
LOG_PATH = "~/Library/Logs/factory-isolated-macos-headless.log"
DEFAULT_WAIT_S = 480
POLL_S = 5.0
DEFAULT_IDLE_MINUTES = 20.0
# A lease older than this is stale (crashed job): boot wait + suite timeout + margin.
LEASE_STALE_S = DEFAULT_WAIT_S + ag.SUITE_TIMEOUT_S + 3600
SHUTDOWN_TIMEOUT_S = 30

Runner = Callable[..., "subprocess.CompletedProcess"]
CleanStop = Callable[..., Tuple[bool, str]]


# ---------------------------------------------------------------------------
# Lease (jobs/vm-ondemand.lease): {"holders": {card: {"ts", "pid"}}, "last_used": ts}
# ---------------------------------------------------------------------------

def _repo_root() -> str:
    return os.environ.get("FACTORY_DATA_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def lease_path() -> str:
    return os.path.join(_repo_root(), "jobs", "vm-ondemand.lease")


@contextlib.contextmanager
def _locked(path: str):
    import fcntl
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path + ".lock", "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def read_lease(path: Optional[str] = None) -> dict:
    try:
        with open(path or lease_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    holders = data.get("holders")
    data["holders"] = holders if isinstance(holders, dict) else {}
    return data


def _write(data: dict, path: str) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def acquire_lease(card: str, path: Optional[str] = None, *, now: Optional[float] = None,
                  pid: Optional[int] = None) -> dict:
    p = path or lease_path()
    now = time.time() if now is None else now
    with _locked(p):
        data = read_lease(p)
        data["holders"][card] = {"ts": now, "pid": os.getpid() if pid is None else pid}
        data["last_used"] = now
        _write(data, p)
    return data


def release_lease(card: str, path: Optional[str] = None, *, now: Optional[float] = None) -> None:
    p = path or lease_path()
    now = time.time() if now is None else now
    with _locked(p):
        data = read_lease(p)
        data["holders"].pop(card, None)
        data["last_used"] = now
        _write(data, p)


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)  # signal 0: existence check only, sends nothing
    except ProcessLookupError:
        return False
    except (PermissionError, TypeError, ValueError, OverflowError):
        return True
    return True


def live_holders(data: dict, now: Optional[float] = None,
                 alive: Callable[[object], bool] = _pid_alive) -> Tuple[Dict[str, dict], List[str]]:
    """Split lease holders into (live, stale card names)."""
    now = time.time() if now is None else now
    live, stale = {}, []
    for card, h in data.get("holders", {}).items():
        h = h if isinstance(h, dict) else {}
        try:
            age = now - float(h.get("ts", 0))
        except (TypeError, ValueError):
            age = float("inf")
        if age > LEASE_STALE_S or ("pid" in h and not alive(h["pid"])):
            stale.append(card)
        else:
            live[card] = h
    return live, stale


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------

def _ps_output(runner: Runner) -> str:
    return runner(["ps", "-axww", "-o", "command="], capture_output=True, text=True, check=False).stdout or ""


def launcher_running(ps_output: str) -> bool:
    return any(m in line for line in ps_output.splitlines() for m in LAUNCHER_MARKERS)


def guest_exec_active(ps_output: str, vm: str = VM_NAME) -> bool:
    for line in ps_output.splitlines():
        argv = line.split()
        if "exec" in argv and vm in argv:
            i = argv.index("exec")
            if i > 0 and argv[i - 1].endswith("tart"):
                return True
    return False


def tart_state(tart: str, runner: Runner, vm: str = VM_NAME) -> str:
    """``tart get <vm> --format json`` State (lowercase), or "unknown"."""
    try:
        r = runner([tart, "get", vm, "--format", "json"], capture_output=True, text=True,
                   timeout=30, check=False)
        return str(json.loads(r.stdout).get("State", "unknown")).strip().lower()
    except Exception:
        return "unknown"


def _ping(tart: str, runner: Runner) -> bool:
    try:
        r = runner(ag.guest_exec_argv(tart, "/bin/echo", "PING"), capture_output=True,
                   text=True, timeout=ag.PING_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return False
    return r.returncode == 0 and (r.stdout or "").strip() == "PING"


# ---------------------------------------------------------------------------
# ensure-up
# ---------------------------------------------------------------------------

def headless_script() -> str:
    return os.path.expanduser(os.environ.get("FACTORY_VM_HEADLESS") or DEFAULT_HEADLESS)


def launch_headless(script: Optional[str] = None, log: Optional[str] = None,
                    popen: Callable = subprocess.Popen):
    """Start the existing isolated headless launcher, detached. No tart flags here."""
    script = script or headless_script()
    log = os.path.expanduser(log or os.environ.get("FACTORY_VM_LOG") or LOG_PATH)
    os.makedirs(os.path.dirname(log), exist_ok=True)
    with open(log, "a", encoding="utf-8") as lf:
        # The child keeps its own copy of the fd; the parent's handle is closed here.
        return popen(["/bin/bash", script], stdin=subprocess.DEVNULL, stdout=lf,
                     stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)


def ensure_up(card: str, *, tart: Optional[str] = None, runner: Runner = subprocess.run,
              popen: Callable = subprocess.Popen, wait_s: float = DEFAULT_WAIT_S,
              poll_s: float = POLL_S, lease_path_override: Optional[str] = None,
              log: Optional[str] = None, script: Optional[str] = None,
              sleep: Callable[[float], None] = time.sleep,
              clock: Callable[[], float] = time.monotonic,
              pid: Optional[int] = None) -> ag.GuestResult:
    """Make sure the VM is up, isolated and answering; hold the card's lease.

    Returns ``pass`` with the lease held, or ``blocked`` (lease released).
    Never fails open, never stops or reconfigures a VM.
    """
    tart = tart or ag.find_tart()
    if not tart:
        return ag.GuestResult("blocked", "tart not found (set FACTORY_TART)")
    lp = lease_path_override
    acquire_lease(card, lp, pid=pid)

    def blocked(reason: str) -> ag.GuestResult:
        release_lease(card, lp)
        return ag.GuestResult("blocked", reason)

    try:
        ps = _ps_output(runner)
        problem = ag.isolation_problem(ps)
        if problem is None:
            return ag.GuestResult("pass", "VM already up and isolated")
        if not problem.startswith("no running tart VM"):
            return blocked(f"isolation check failed: {problem}")

        proc = None
        if launcher_running(ps):
            how = "launcher already running"
        else:
            state = tart_state(tart, runner)
            if state == "running":
                return blocked(f"tart reports {VM_NAME} running but no isolated tart run process found")
            script = script or headless_script()
            if not os.path.isfile(script):
                return blocked(f"headless launcher not found: {script}")
            try:
                proc = launch_headless(script, log=log, popen=popen)
            except Exception as e:  # noqa: BLE001 — fail closed with the reason
                return blocked(f"failed to launch headless VM: {e}")
            how = "started on demand"

        deadline = clock() + wait_s
        last = "VM did not come up"
        while clock() < deadline:
            sleep(poll_s)
            ps = _ps_output(runner)
            problem = ag.isolation_problem(ps)
            if problem is None:
                if _ping(tart, runner):
                    return ag.GuestResult("pass", f"VM {how}; isolated and guest agent answering")
                last = "guest agent not ready (ping failed)"
                continue
            last = problem
            if not problem.startswith("no running tart VM"):
                return blocked(f"isolation check failed after start: {problem}")
            rc = proc.poll() if proc is not None and hasattr(proc, "poll") else None
            if rc is not None and not launcher_running(ps):
                return blocked(f"headless launcher exited rc={rc} before the VM came up (see {LOG_PATH})")
        return blocked(f"VM did not become ready within {int(wait_s)}s: {last}")
    except Exception as e:  # noqa: BLE001
        return blocked(f"ensure-up error: {e}")


# ---------------------------------------------------------------------------
# idle-stop (clean only)
# ---------------------------------------------------------------------------

REPORT_ONLY_REASON = (
    "clean stop unavailable: kill -USR2 (requestStop) does not shut the guest down at "
    "loginwindow, tart stop is a forced SIGINT+SIGKILL and is never used, and the guest "
    "factory user has no passwordless shutdown; one-time admin setup in docs/autonomy-policy.md")


def report_only_stop(tart: str, runner: Runner = subprocess.run) -> Tuple[bool, str]:
    """Default clean-stop step: does nothing and says why."""
    return False, REPORT_ONLY_REASON


def guest_sudo_shutdown(tart: str, runner: Runner = subprocess.run) -> Tuple[bool, str]:
    """Clean guest shutdown via ``tart exec`` + ``sudo -n /sbin/shutdown -h now``.

    Needs the one-time guest sudoers rule (docs/autonomy-policy.md). ``-n`` means
    no password prompt: without the rule it fails and nothing is stopped.
    """
    argv = ag.guest_exec_argv(tart, "/usr/bin/sudo", "-n", "/sbin/shutdown", "-h", "now")
    try:
        r = runner(argv, capture_output=True, text=True, timeout=SHUTDOWN_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return False, "guest shutdown request timed out; nothing forced"
    if r.returncode != 0:
        err = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()
        return False, (f"clean stop unavailable: guest sudo shutdown failed (exit {r.returncode}: "
                       f"{err[-1][:120] if err else 'no output'}); one-time admin setup in docs/autonomy-policy.md")
    return True, "clean guest shutdown requested (sudo -n shutdown -h now)"


MECHANISMS: Dict[str, CleanStop] = {
    "report-only": report_only_stop,
    "guest-sudo-shutdown": guest_sudo_shutdown,
}


def idle_stop(*, flag_on: Optional[bool] = None, tart: Optional[str] = None,
              runner: Runner = subprocess.run, clean_stop: CleanStop = report_only_stop,
              lease_path_override: Optional[str] = None,
              idle_minutes: float = DEFAULT_IDLE_MINUTES, now: Optional[float] = None,
              alive: Callable[[object], bool] = _pid_alive) -> dict:
    """Ask for a clean stop when idle. Never forced; report-only by default."""
    if flag_on is None:
        from factory.flags import get_flag
        flag_on = get_flag("vm_idle_stop", default="off", allowed=("off", "on")) == "on"
    if not flag_on:
        return {"state": "skip", "reason": "vm_idle_stop flag off"}
    tart = tart or ag.find_tart()
    if not tart:
        return {"state": "skip", "reason": "tart not found"}
    ps = _ps_output(runner)
    problem = ag.isolation_problem(ps)
    if problem is not None and problem.startswith("no running tart VM"):
        return {"state": "skip", "reason": "VM not running"}
    now = time.time() if now is None else now
    data = read_lease(lease_path_override)
    live, stale = live_holders(data, now, alive)
    if live:
        return {"state": "skip", "reason": f"lease held by {', '.join(sorted(live))}", "stale": stale}
    if guest_exec_active(ps):
        return {"state": "skip", "reason": "guest phase active (tart exec running)", "stale": stale}
    last = data.get("last_used")
    try:
        idle_s = now - float(last) if last is not None else None
    except (TypeError, ValueError):
        idle_s = None
    if idle_s is not None and idle_s < idle_minutes * 60:
        return {"state": "skip", "reason": f"used {int(idle_s // 60)} min ago (< {idle_minutes:g} min)",
                "stale": stale}
    ok, reason = clean_stop(tart, runner=runner)
    return {"state": "stop-requested" if ok else "report-only",
            "reason": reason if ok else f"idle; {reason}", "stale": stale}


def status(tart: Optional[str] = None, runner: Runner = subprocess.run) -> dict:
    tart = tart or ag.find_tart()
    if not tart:
        return {"state": "unknown", "reason": "tart not found"}
    ps = _ps_output(runner)
    problem = ag.isolation_problem(ps)
    data = read_lease()
    live, stale = live_holders(data)
    return {"state": "up" if problem is None else "down",
            "reason": problem or "isolated",
            "launcher_running": launcher_running(ps),
            "leases": sorted(live), "stale_leases": stale,
            "last_used": data.get("last_used")}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m factory.vm_ondemand")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("ensure-up", help="start the VM if needed and hold a lease for --card")
    e.add_argument("--card", required=True)
    e.add_argument("--wait-s", type=int, default=DEFAULT_WAIT_S)
    r = sub.add_parser("release", help="release --card's lease")
    r.add_argument("--card", required=True)
    i = sub.add_parser("idle-stop", help="clean stop when idle (flag vm_idle_stop; never forced)")
    i.add_argument("--idle-minutes", type=float, default=DEFAULT_IDLE_MINUTES)
    i.add_argument("--mechanism", choices=sorted(MECHANISMS), default="report-only")
    sub.add_parser("status")
    a = ap.parse_args(argv)
    if a.cmd == "ensure-up":
        # The lease belongs to the calling shell, not this short-lived process.
        res = ensure_up(a.card, wait_s=a.wait_s, pid=os.getppid())
        print(json.dumps({k: v for k, v in res.to_dict().items() if k != "tail"}))
        return 0 if res.ok else 1
    if a.cmd == "release":
        release_lease(a.card)
        print(json.dumps({"released": a.card}))
        return 0
    if a.cmd == "idle-stop":
        print(json.dumps(idle_stop(idle_minutes=a.idle_minutes, clean_stop=MECHANISMS[a.mechanism])))
        return 0
    print(json.dumps(status()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
