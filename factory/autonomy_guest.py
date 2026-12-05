"""Guest-suite gate for the factory orchestrator (factory-57).

When a card or PR is guest-relevant, ``factory-job.sh`` runs the full test
suite inside the headless ``factory-isolated-macos`` VM after the host suite
and before Claude review; the round only counts as approved (and the kanban
orchestrator only auto-merges) when the guest suite passed too.

Guest-relevant means either
  * the card spec or PR body has a directive line ``Guest suite: required``
    (or ``must pass``), or
  * the PR changes a path with a ``toolchain``, ``tart``, ``guest`` or ``vm``
    path component token (e.g. ``guest-agent/``, ``ops/hermes/factory-vm-x.sh``).

Isolation: this module only ever calls ``tart exec`` (plus a read-only ``ps``
to inspect the running VM). It never boots, stops or
reconfigures the VM. Before running anything it checks that the VM's
``tart run`` process uses exactly the discard-only supervisor flags
(``--net-fd=N --no-clipboard --no-audio --no-usb-accessories --no-graphics``)
and nothing else (no NAT/bridged/softnet networking, ``--dir`` shares, VNC,
extra disks). The checkout is sent as a git bundle over ``tart exec -i`` stdin.

Fail closed: when relevant, a missing tart, unready guest agent, isolation
mismatch, timeout or red suite all block merge.
"""
from __future__ import annotations

import argparse
import base64
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Callable, Iterable, List, Optional, Sequence

VM_NAME = "factory-isolated-macos"
DEFAULT_TART = "~/.hermes/vm-tools/tart/tart.app/Contents/MacOS/tart"
GUEST_HOME = "/Users/factory"
GUEST_PY = f"{GUEST_HOME}/.venvs/factory/bin/python"
GUEST_GIT = f"{GUEST_HOME}/.local/bin/git"
GUEST_WT_ROOT = f"{GUEST_HOME}/code/factory-guest-suite"
SUITE_TIMEOUT_S = 1500
PING_TIMEOUT_S = 15

DIRECTIVE_RE = re.compile(
    r"^[\s>*_#-]*guest[- ]suite[*_ ]*:[*_ ]*(required|must pass)\b", re.I | re.M)
GUEST_PATH_TOKENS = frozenset({"toolchain", "tart", "guest", "vm"})

# Exact flag set of the discard-only headless supervisor (offline_vm_headless.py).
REQUIRED_RUN_FLAGS = ("--no-clipboard", "--no-audio", "--no-usb-accessories", "--no-graphics")

Runner = Callable[..., "subprocess.CompletedProcess"]


@dataclasses.dataclass
class GuestResult:
    """Outcome of the gate. ``state`` is skip | pass | fail | blocked."""

    state: str
    reason: str
    rc: Optional[int] = None
    tail: str = ""

    @property
    def ok(self) -> bool:
        return self.state in ("skip", "pass")

    def to_dict(self) -> dict:
        return dataclasses.asdict(self) | {"ok": self.ok}


# ---------------------------------------------------------------------------
# Relevance
# ---------------------------------------------------------------------------

def _path_tokens(path: str) -> Iterable[str]:
    for part in path.lower().split("/"):
        yield from (t for t in re.split(r"[-_.]", part) if t)


def guest_relevance(card_text: str = "", pr_body: str = "",
                    changed_paths: Sequence[str] = ()) -> Optional[str]:
    """Why the card/PR is guest-relevant, or None when it is not."""
    if DIRECTIVE_RE.search(card_text or ""):
        return "card says guest suite required"
    if DIRECTIVE_RE.search(pr_body or ""):
        return "PR says guest suite required"
    for p in changed_paths:
        hit = GUEST_PATH_TOKENS.intersection(_path_tokens(p))
        if hit:
            return f"changed path {p} ({sorted(hit)[0]})"
    return None


def is_guest_relevant(card_text: str = "", pr_body: str = "",
                      changed_paths: Sequence[str] = ()) -> bool:
    return guest_relevance(card_text, pr_body, changed_paths) is not None


# ---------------------------------------------------------------------------
# Merge decision
# ---------------------------------------------------------------------------

def should_block_merge(guest: Optional[GuestResult]) -> bool:
    """True when the guest gate forbids merge (relevant and not green)."""
    return guest is not None and not guest.ok


def merge_allowed(verdict: str, host_rc: int, guest: Optional[GuestResult]) -> bool:
    """Merge only on Claude APPROVE + green host suite + guest gate ok."""
    return (verdict or "").strip().upper() == "APPROVE" and host_rc == 0 \
        and not should_block_merge(guest)


# ---------------------------------------------------------------------------
# Isolation check + guest run
# ---------------------------------------------------------------------------

def find_tart(env: Optional[dict] = None) -> Optional[str]:
    env = os.environ if env is None else env
    for cand in (env.get("FACTORY_TART"), os.path.expanduser(DEFAULT_TART), shutil.which("tart")):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def isolation_problem(ps_output: str, vm: str = VM_NAME) -> Optional[str]:
    """Check the running ``tart run`` for ``vm`` uses only the discard-only flags.

    Returns None when isolation is as required, else a description.
    """
    runs = []
    for line in ps_output.splitlines():
        argv = line.split()
        if "run" not in argv or vm not in argv:
            continue
        i = argv.index("run")
        if i == 0 or not argv[i - 1].endswith("tart"):
            continue
        runs.append(argv[i + 1:])
    if not runs:
        return f"no running tart VM {vm}"
    if len(runs) > 1:
        return f"{len(runs)} tart run processes for {vm}"
    args = runs[0]
    net = [a for a in args if a.startswith("--net-fd=")]
    extra = [a for a in args if a != vm and a not in REQUIRED_RUN_FLAGS and a not in net]
    missing = [f for f in REQUIRED_RUN_FLAGS if f not in args]
    if len(net) != 1:
        return "tart run is not using exactly one --net-fd"
    if missing:
        return f"tart run missing {' '.join(missing)}"
    if extra:
        return f"tart run has unexpected args {' '.join(extra)}"
    return None


def guest_exec_argv(tart: str, *cmd: str, stdin: bool = False, vm: str = VM_NAME) -> List[str]:
    """``tart exec`` argv; the only way this module touches the VM."""
    return [tart, "exec"] + (["-i"] if stdin else []) + [vm, *cmd]


def make_bundle(worktree: str, path: str, *, runner: Runner = subprocess.run):
    """Write a git bundle of ``worktree``'s HEAD to ``path``.

    Returns ``(sha, error)``; ``error`` is "" on success. Shared by the guest
    gate and ``factory.stage_guest`` (offline staging, factory-102).
    """
    sha = runner(["git", "-C", worktree, "rev-parse", "HEAD"], capture_output=True,
                 text=True, check=False).stdout.strip()
    b = runner(["git", "-C", worktree, "bundle", "create", "-q", path, "HEAD"],
               capture_output=True, text=True, check=False)
    if b.returncode != 0 or not sha:
        return sha, (b.stderr or "").strip()[:200] or "no HEAD"
    return sha, ""


# Runs in the guest under its own python with -I. Unpacks the bundle into a
# fresh per-card checkout (discarded first), verifies HEAD, runs pytest.
GUEST_SCRIPT = r'''
import base64, json, os, shutil, subprocess, sys
p = json.loads(sys.stdin.buffer.read().decode())
root = os.path.join(p["root"], p["card"])
shutil.rmtree(root, ignore_errors=True)
os.makedirs(p["root"], exist_ok=True)
bundle = root + ".bundle"
with open(bundle, "wb") as f:
    f.write(base64.b64decode(p["bundle_b64"]))
env = {"HOME": p["home"], "PATH": os.path.dirname(p["git"]) + ":" + os.path.dirname(p["py"]) + ":/usr/bin:/bin:/usr/sbin:/sbin",
       "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
       "FACTORY_PYTHON": p["py"], "FACTORY_GIT": p["git"],
       "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}
subprocess.check_call([p["git"], "clone", "-q", "--no-checkout", bundle, root], env=env)
subprocess.check_call([p["git"], "checkout", "-q", "--detach", p["sha"]], cwd=root, env=env)
head = subprocess.check_output([p["git"], "rev-parse", "HEAD"], cwd=root, env=env, text=True).strip()
if head != p["sha"]:
    print(json.dumps({"returncode": 90, "tail": "head mismatch " + head})); sys.exit(0)
r = subprocess.run([p["py"], "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
                   cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
os.remove(bundle)
print(json.dumps({"returncode": r.returncode, "tail": "\n".join(r.stdout.splitlines()[-40:])}))
'''


def run_guest_suite(worktree: str, card: str, *, tart: Optional[str] = None,
                    runner: Runner = subprocess.run,
                    ps_output: Optional[str] = None) -> GuestResult:
    """Run the full suite for ``worktree``'s HEAD in the guest. Never fails open."""
    tart = tart or find_tart()
    if not tart:
        return GuestResult("blocked", "tart not found (set FACTORY_TART)")
    if ps_output is None:
        ps_output = runner(["ps", "-axww", "-o", "command="], capture_output=True,
                           text=True, check=False).stdout
    problem = isolation_problem(ps_output)
    if problem:
        return GuestResult("blocked", f"isolation check failed: {problem}")
    try:
        ping = runner(guest_exec_argv(tart, "/bin/echo", "PING"), capture_output=True,
                      text=True, timeout=PING_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return GuestResult("blocked", "guest agent not ready (ping timeout)")
    if ping.returncode != 0 or ping.stdout.strip() != "PING":
        return GuestResult("blocked", f"guest agent not ready (exit {ping.returncode})")

    with tempfile.TemporaryDirectory() as td:
        bpath = os.path.join(td, "card.bundle")
        sha, err = make_bundle(worktree, bpath, runner=runner)
        if err:
            return GuestResult("blocked", f"git bundle failed: {err}")
        with open(bpath, "rb") as f:
            bundle_b64 = base64.b64encode(f.read()).decode()
    payload = json.dumps({"bundle_b64": bundle_b64, "sha": sha, "card": card,
                          "root": GUEST_WT_ROOT, "home": GUEST_HOME,
                          "py": GUEST_PY, "git": GUEST_GIT})
    try:
        res = runner(guest_exec_argv(tart, GUEST_PY, "-I", "-c", GUEST_SCRIPT, stdin=True),
                     input=payload, capture_output=True, text=True,
                     timeout=SUITE_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return GuestResult("blocked", f"guest suite timed out after {SUITE_TIMEOUT_S}s")
    try:
        out = json.loads(res.stdout.strip().splitlines()[-1])
        rc, tail = int(out["returncode"]), str(out.get("tail", ""))
    except (ValueError, KeyError, IndexError, TypeError):
        return GuestResult("blocked", f"guest run gave no result (exit {res.returncode})",
                           rc=res.returncode, tail=(res.stdout + res.stderr)[-2000:])
    last = tail.strip().splitlines()[-1] if tail.strip() else ""
    if rc == 0:
        return GuestResult("pass", f"guest suite passed: {last}", rc=0, tail=tail)
    return GuestResult("fail", f"guest suite failed rc={rc}: {last}", rc=rc, tail=tail)


# ---------------------------------------------------------------------------
# Gate entry point (called by ops/hermes/factory-job.sh)
# ---------------------------------------------------------------------------

def changed_paths(worktree: str, base: str, runner: Runner = subprocess.run) -> List[str]:
    r = runner(["git", "-C", worktree, "diff", "--name-only", f"{base}...HEAD"],
               capture_output=True, text=True, check=False)
    return [p for p in r.stdout.splitlines() if p.strip()]


def gate(*, card: str, worktree: str, base: str, card_text: str = "", pr_body: str = "",
         host_rc: int = 0, runner: Runner = subprocess.run,
         suite: Callable[..., GuestResult] = run_guest_suite,
         ensure: Optional[Callable[..., GuestResult]] = None,
         release: Optional[Callable[[], None]] = None) -> GuestResult:
    """Skip when not relevant; otherwise run the guest suite (only after a green host suite).

    For guest-relevant cards with a green host suite, ``ensure`` starts the VM
    on demand first (factory-127; default with the real suite:
    ``factory.vm_ondemand.ensure_up``, which also takes the card's lease); if it
    is not ``pass`` the gate is ``blocked`` and the suite never runs.
    ``release`` (default: release the card's lease) runs after the suite,
    whatever its outcome. Guest-irrelevant cards and red host suites return
    before anything can start the VM.
    """
    why = guest_relevance(card_text, pr_body, changed_paths(worktree, base, runner))
    if why is None:
        return GuestResult("skip", "not guest-relevant")
    if host_rc != 0:
        return GuestResult("blocked", f"guest-relevant ({why}); host suite red, guest suite not run")
    if ensure is None and suite is run_guest_suite:
        from factory import vm_ondemand
        ensure = lambda: vm_ondemand.ensure_up(card, runner=runner)  # noqa: E731
        if release is None:
            release = lambda: vm_ondemand.release_lease(card)  # noqa: E731
    if ensure is not None:
        try:
            up = ensure()
        except Exception as e:  # noqa: BLE001 — fail closed
            up = GuestResult("blocked", f"on-demand VM start error: {e}")
        if not up.ok:
            return GuestResult("blocked", f"guest-relevant ({why}); on-demand VM not ready: {up.reason}")
    try:
        res = suite(worktree, card, runner=runner)
    finally:
        if release is not None:
            try:
                release()
            except Exception:  # noqa: BLE001 — a stale lease only delays idle-stop
                pass
    res.reason = f"{res.reason} [{why}]"
    return res


def _read(path: Optional[str]) -> str:
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m factory.autonomy_guest")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gate", help="run the guest-suite gate; exit 1 when merge must be blocked")
    g.add_argument("--card", required=True)
    g.add_argument("--worktree", required=True)
    g.add_argument("--base", required=True)
    g.add_argument("--card-file")
    g.add_argument("--pr-body-file")
    g.add_argument("--host-rc", type=int, default=0)
    g.add_argument("--log", help="write the guest suite tail here")
    a = ap.parse_args(argv)
    res = gate(card=a.card, worktree=a.worktree, base=a.base, card_text=_read(a.card_file),
               pr_body=_read(a.pr_body_file), host_rc=a.host_rc)
    if a.log and res.tail:
        with open(a.log, "w", encoding="utf-8") as f:
            f.write(res.tail + "\n")
    print(json.dumps({k: v for k, v in res.to_dict().items() if k != "tail"}))
    return 0 if res.ok else 1


if __name__ == "__main__":
    sys.exit(main())
