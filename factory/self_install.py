"""Post-merge self-install: keep the factory's installed scripts in step with main.

The live factory runs installed copies (``$HERMES_HOME/bin``, ``scripts``, ``lib``), not the files
in this repo. A merged change to one of them did nothing until someone ran its installer by
hand. This module compares every installed copy named in the component map
(``ops/hermes/installed-components.json``) with the file on ``origin/main`` and, for each one
that differs, runs that component's own guarded installer:

* only when idle: the shared busy guard (``factory/busy_guard.py``, also run by every installer,
  exit 3 = busy) decides. The component is recorded as pending, with the process that made the
  factory busy, and retried on a later tick; ``--force-busy`` is never passed;
* the installer keeps its backup, syntax check and md5 verify; after it, a health check runs
  (``syntax`` by default; ``request-dry-run`` processes one sample request in a scratch home);
* a failed health check restores the installer's backup and sends one check-in alert; the same
  component is not retried at the same main commit;
* installs from the checkout only when the checkout file equals the ``origin/main`` blob, so a
  checkout on another branch is never installed;
* ``manual`` components (LaunchAgent plists, config.yaml, model servers) and any destination that
  looks like one are never installed; a change on main is listed as "needs manual install"
  until acknowledged with ``ack``.

Every install attempt is logged to ``$HERMES_HOME/state/self-install.log.jsonl`` with the old and
new md5 and the main commit.

CLI::

    python -m factory.self_install run    --repo R [--hermes-home H] [--ref origin/main]
    python -m factory.self_install status --repo R [--hermes-home H] [--ref origin/main]
    python -m factory.self_install ack    --repo R [--hermes-home H] [--ref origin/main]

``run`` exits 0 when everything is in sync or pending, 1 when an install failed or was rolled back.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from factory.busy_guard import BUSY_RC, describe, factory_busy

MAP_REL = "ops/hermes/installed-components.json"
STATE_NAME = "self-install.json"
LOG_NAME = "self-install.log.jsonl"
INSTALL_TIMEOUT_S = 300
HEALTH_TIMEOUT_S = 60
ALERT_STATUS = "factory self-install failed"
# Destinations that always need a person, whatever the map says.
MANUAL_DEST_RE = re.compile(r"(\.plist$|LaunchAgents|config\.ya?ml$|flags|secret|\.env$|sudo)", re.I)
ALLOWED_DEST_RE = re.compile(r"^(bin|scripts|lib)/[A-Za-z0-9._-]+$")
INSTALLER_RE = re.compile(r"^ops/hermes/install-[A-Za-z0-9._-]+\.sh$")
SAFE_REL_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


# --- map -------------------------------------------------------------------------------------

def _safe_rel(rel: Any) -> bool:
    return (isinstance(rel, str) and bool(SAFE_REL_RE.match(rel)) and not rel.startswith("/")
            and ".." not in rel.split("/"))


def load_map(repo: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(auto components, manual components). An entry that fails validation, or whose
    destination is a plist/config/flags/secret path, is treated as manual (fail closed)."""
    data = json.loads((Path(repo) / MAP_REL).read_text(encoding="utf-8"))
    auto: List[Dict[str, Any]] = []
    manual: List[Dict[str, Any]] = []
    for c in data.get("components") or []:
        if not isinstance(c, dict) or not isinstance(c.get("name"), str) or not _safe_rel(c.get("src")):
            continue
        dest = c.get("dest")
        inst = c.get("installer")
        ok = (not c.get("manual") and isinstance(dest, str) and _safe_rel(dest)
              and ALLOWED_DEST_RE.match(dest) and not MANUAL_DEST_RE.search(dest)
              and not MANUAL_DEST_RE.search(c["src"])
              and isinstance(inst, list) and inst and all(isinstance(a, str) for a in inst)
              and INSTALLER_RE.match(inst[0]))
        if ok:
            auto.append(c)
        else:
            manual.append({"name": c["name"], "src": c["src"],
                           "manual": c.get("manual") or "outside the self-install rules"})
    return auto, manual


# --- git and files ---------------------------------------------------------------------------

def _git(repo: str, *args: str) -> Optional[bytes]:
    try:
        p = subprocess.run(["git", "-C", repo, *args], capture_output=True, check=False, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def main_blob(repo: str, ref: str, rel: str) -> Optional[bytes]:
    return _git(repo, "show", f"{ref}:{rel}")


def main_commit(repo: str, ref: str) -> str:
    out = _git(repo, "rev-parse", "--short", ref)
    return out.decode().strip() if out else "unknown"


def _md5_bytes(b: Optional[bytes]) -> Optional[str]:
    return hashlib.md5(b).hexdigest() if b is not None else None  # noqa: S324 - integrity only


def _read(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except OSError:
        return None


def hermes_home(explicit: Optional[str] = None) -> str:
    return explicit or os.environ.get("HERMES_HOME") or os.path.join(os.path.expanduser("~"), ".hermes")


# --- drift -----------------------------------------------------------------------------------

def drift(repo: str, hh: str, ref: str, auto: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One record per auto component: status in-sync / drift / not-installed / missing-on-main."""
    out = []
    for c in auto:
        want = main_blob(repo, ref, c["src"])
        have = _read(Path(hh) / c["dest"])
        if want is None:
            status = "missing-on-main"
        elif have is None:
            status = "not-installed"
        elif have == want:
            status = "in-sync"
        else:
            status = "drift"
        out.append({"name": c["name"], "status": status, "old_md5": _md5_bytes(have),
                    "new_md5": _md5_bytes(want), "checkout_ok": _read(Path(repo) / c["src"]) == want})
    return out


def manual_changes(repo: str, ref: str, manual: List[Dict[str, Any]], state: Dict[str, Any]) -> List[str]:
    """Manual components whose source on main differs from the acknowledged baseline."""
    seen = state.get("manual_seen") or {}
    names = []
    for m in manual:
        md5 = _md5_bytes(main_blob(repo, ref, m["src"]))
        if md5 is not None and m["name"] in seen and seen[m["name"]] != md5:
            names.append(m["name"])
    return names


def _baseline_manual(repo: str, ref: str, manual: List[Dict[str, Any]], state: Dict[str, Any],
                     force: bool = False) -> None:
    seen = dict(state.get("manual_seen") or {})
    for m in manual:
        md5 = _md5_bytes(main_blob(repo, ref, m["src"]))
        if md5 is not None and (force or m["name"] not in seen):
            seen[m["name"]] = md5
    state["manual_seen"] = seen


# --- state and log ---------------------------------------------------------------------------

def _state_dir(hh: str) -> Path:
    return Path(hh) / "state"


def load_state(hh: str) -> Dict[str, Any]:
    try:
        data = json.loads((_state_dir(hh) / STATE_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(hh: str, state: Dict[str, Any]) -> None:
    d = _state_dir(hh)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / (STATE_NAME + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, d / STATE_NAME)


def _log(hh: str, rec: Dict[str, Any]) -> None:
    d = _state_dir(hh)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / LOG_NAME, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, sort_keys=True) + "\n")


# --- installer and health --------------------------------------------------------------------

def _installer_argv(repo: str, c: Dict[str, Any]) -> List[str]:
    inst = c["installer"]
    args = [a.replace("{src}", c["src"]).replace("{dest}", c["dest"]) for a in inst[1:]]
    return ["bash", str(Path(repo) / inst[0]), *args]


def run_installer(repo: str, hh: str, c: Dict[str, Any]) -> Tuple[int, str]:
    env = dict(os.environ, HERMES_HOME=hh)
    try:
        p = subprocess.run(_installer_argv(repo, c), cwd=repo, env=env, capture_output=True, text=True,
                           timeout=INSTALL_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return 124, "installer timed out"
    except OSError as exc:
        return 126, f"installer could not start: {type(exc).__name__}"
    return p.returncode, (p.stdout or "") + (p.stderr or "")


BACKUP_RE = re.compile(r"^backup (\S+)", re.M)


def _backup_from(output: str, hh: str) -> Optional[Path]:
    m = BACKUP_RE.search(output or "")
    if not m:
        return None
    p = Path(m.group(1))
    try:
        p.resolve().relative_to((Path(hh) / "backups").resolve())
    except ValueError:
        return None  # only trust a backup inside HERMES_HOME/backups
    return p if p.is_file() else None


def health_syntax(path: Path, **_: Any) -> Tuple[bool, str]:
    if path.suffix == ".py":
        try:
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
            return True, "python syntax ok"
        except (OSError, SyntaxError, ValueError) as exc:
            return False, f"python syntax check failed: {type(exc).__name__}"
    if path.suffix == ".sh":
        p = subprocess.run(["bash", "-n", str(path)], capture_output=True, check=False, timeout=HEALTH_TIMEOUT_S)
        return (p.returncode == 0, "bash syntax ok" if p.returncode == 0 else "bash -n failed")
    return path.is_file(), "file present" if path.is_file() else "file missing"


PROBE_CARD = "factory-selfinstall-probe"


def health_request_dry_run(path: Path, repo: str = "", python: Optional[str] = None, **_: Any) -> Tuple[bool, str]:
    """Process one sample ``release`` request with the installed processor in a scratch home.
    Nothing touches the real queue: the processor reads its home from FACTORY_HERMES_HOME and
    reports only through a factory-report.sh that does not exist in the scratch home."""
    with tempfile.TemporaryDirectory(prefix="selfinstall-probe-") as tmp:
        tasks = Path(tmp) / "handoffs" / "tasks"
        reqs = Path(tmp) / "handoffs" / "requests"
        tasks.mkdir(parents=True)
        reqs.mkdir(parents=True)
        (tasks / f"{PROBE_CARD}.md").write_text(f"# {PROBE_CARD}\n\nRound cap: 1\n", encoding="utf-8")
        (reqs / "probe.yaml").write_text(f"id: probe\naction: release\ncard: {PROBE_CARD}\n", encoding="utf-8")
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp, "FACTORY_HERMES_HOME": tmp,
               "FACTORY_REPO": repo or tmp, "FACTORY_AUTO_CAP_RAISE": "0", "PYTHONDONTWRITEBYTECODE": "1"}
        try:
            p = subprocess.run([python or sys.executable, str(path)], cwd=tmp, env=env, capture_output=True,
                               text=True, timeout=HEALTH_TIMEOUT_S, check=False)
        except subprocess.TimeoutExpired:
            return False, "sample request timed out"
        if p.returncode != 0:
            return False, f"sample request run exited {p.returncode}"
        if not (reqs / "processed" / "probe.yaml").is_file():
            return False, "sample request was not processed"
    return True, "sample request processed"


HEALTH: Dict[str, Callable[..., Tuple[bool, str]]] = {
    "syntax": health_syntax,
    "request-dry-run": health_request_dry_run,
}


def _restore(hh: str, c: Dict[str, Any], backup: Optional[Path], ts: str) -> str:
    dest = Path(hh) / c["dest"]
    if backup is not None:
        tmp = dest.with_name(dest.name + f".restore-{ts}")
        shutil.copy2(backup, tmp)
        os.replace(tmp, dest)
        return f"restored {backup.name}"
    # A first install has no backup: move the bad copy aside, never delete it.
    aside = Path(hh) / "backups" / f"{dest.name}.failed-{ts}"
    aside.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        os.replace(dest, aside)
    return f"moved the failed copy to {aside.name}"


# --- run -------------------------------------------------------------------------------------

def _default_alert(msg: str) -> bool:
    from factory.kanban.idle_watchdog import send_idle_checkin
    return send_idle_checkin(msg, status=ALERT_STATUS)


def _busy_reason() -> str:
    """'' when idle; otherwise which factory processes are running (fails closed if ps fails)."""
    try:
        return describe(factory_busy())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"busy check could not run ({type(exc).__name__})"


def run(repo: str, hh: Optional[str] = None, ref: str = "origin/main",
        alert: Callable[[str], Any] = _default_alert,
        installer: Callable[[str, str, Dict[str, Any]], Tuple[int, str]] = run_installer,
        health: Optional[Dict[str, Callable[..., Tuple[bool, str]]]] = None,
        now: Optional[float] = None) -> Dict[str, Any]:
    """Install every drifted auto component when its installer says the factory is idle."""
    hh = hermes_home(hh)
    health = health or HEALTH
    auto, manual = load_map(repo)
    state = load_state(hh)
    _baseline_manual(repo, ref, manual, state)
    commit = main_commit(repo, ref)
    t = time.time() if now is None else now
    ts = time.strftime("%Y%m%d-%H%M%S", time.localtime(t))
    failed = dict(state.get("failed") or {})
    pending: List[str] = []
    results: List[Dict[str, Any]] = []
    by_name = {c["name"]: c for c in auto}
    busy_why: Optional[str] = None
    for d in drift(repo, hh, ref, auto):
        name = d["name"]
        if d["status"] == "in-sync":
            failed.pop(name, None)
        if d["status"] != "drift":
            continue
        c = by_name[name]
        rec = {"ts": ts, "component": name, "dest": c["dest"], "old_md5": d["old_md5"],
               "new_md5": d["new_md5"], "commit": commit}
        if failed.get(name) == d["new_md5"]:
            results.append(dict(rec, outcome="failed-before"))
            continue  # already failed at this content; wait for a new main commit
        if not d["checkout_ok"]:
            results.append(dict(rec, outcome="checkout-differs"))
            continue
        if busy_why is None:
            busy_why = _busy_reason()  # same predicate as the installers, checked once per run
        if busy_why:
            pending.append(name)
            results.append(dict(rec, outcome="pending", busy=busy_why))
            continue
        rc, out = installer(repo, hh, c)
        if rc == BUSY_RC:
            pending.append(name)
            results.append(dict(rec, outcome="pending", busy=(out or "").strip()[-400:]))
            continue
        if rc != 0:
            rec.update(outcome="install-failed", rc=rc, detail=(out or "").strip().splitlines()[-1:])
            failed[name] = d["new_md5"]
            _log(hh, rec)
            results.append(rec)
            alert(f"The factory could not install its updated {name} script after a merge "
                  f"(installer exit {rc}); the previous copy stays in place.")
            continue
        check = health.get(c.get("health") or "syntax", health_syntax)
        ok, why = check(Path(hh) / c["dest"], repo=repo)
        if ok:
            rec.update(outcome="installed", health=why,
                       installed_md5=_md5_bytes(_read(Path(hh) / c["dest"])))
            failed.pop(name, None)
        else:
            restored = _restore(hh, c, _backup_from(out, hh), ts)
            rec.update(outcome="rolled-back", health=why, restore=restored,
                       installed_md5=_md5_bytes(_read(Path(hh) / c["dest"])))
            failed[name] = d["new_md5"]
            alert(f"The factory installed its updated {name} script after a merge, but the health "
                  f"check failed ({why}), so the previous copy was restored.")
        _log(hh, rec)
        results.append(rec)
    state.update(pending=pending, failed=failed, last_run=ts, commit=commit)
    save_state(hh, state)
    return {"commit": commit, "pending": pending, "results": results}


# --- status ----------------------------------------------------------------------------------

def status_line(repo: str, hh: Optional[str] = None, ref: str = "origin/main") -> str:
    """One plain-language factory-status line, plus a manual-install note when needed."""
    hh = hermes_home(hh)
    try:
        auto, manual = load_map(repo)
    except (OSError, ValueError):
        return "Installed vs main: unknown (component map unreadable)."
    state = load_state(hh)
    drifted = [d["name"] for d in drift(repo, hh, ref, auto) if d["status"] == "drift"]
    pend = set(state.get("pending") or [])
    if not drifted:
        line = "Installed vs main: in sync."
    elif all(n in pend for n in drifted):
        line = f"Installed vs main: pending (waiting for idle): {', '.join(drifted)}."
    else:
        line = f"Installed vs main: drift: {', '.join(drifted)}."
    man = manual_changes(repo, ref, manual, state)
    if man:
        line += f" Needs manual install: {', '.join(man)}."
    return line


def ack(repo: str, hh: Optional[str] = None, ref: str = "origin/main") -> List[str]:
    """Mark the manual components' current main sources as installed by hand."""
    hh = hermes_home(hh)
    _, manual = load_map(repo)
    state = load_state(hh)
    before = manual_changes(repo, ref, manual, state)
    _baseline_manual(repo, ref, manual, state, force=True)
    save_state(hh, state)
    return before


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="install the factory's merged script changes when idle")
    ap.add_argument("cmd", choices=("run", "status", "ack"))
    ap.add_argument("--repo", required=True)
    ap.add_argument("--hermes-home")
    ap.add_argument("--ref", default="origin/main")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        print(status_line(a.repo, a.hermes_home, a.ref))
        return 0
    if a.cmd == "ack":
        names = ack(a.repo, a.hermes_home, a.ref)
        print("acknowledged manual install: " + (", ".join(names) or "nothing pending"))
        return 0
    try:
        res = run(a.repo, a.hermes_home, a.ref)
    except (OSError, ValueError) as exc:
        print(f"self-install: could not run: {type(exc).__name__}: {exc}")
        return 1
    bad = [r for r in res["results"] if r["outcome"] in ("install-failed", "rolled-back")]
    for r in res["results"]:
        print(f"self-install {r['outcome']}: {r['component']} at {res['commit']} "
              f"(md5 {r.get('old_md5')} -> {r.get('new_md5')})")
        if r.get("busy"):
            print(f"  busy: {r['busy']}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
