"""agy --dangerously-skip-permissions, only inside the isolated Tart VM (factory-67).

docs/agy-skip-permissions-vm.md has the full rules. Summary:

* Flag ``agy_skip_permissions`` (``off`` | ``vm``), read **only** from the installed checkout
  ``$R/config/factory-flags.yaml`` (never from the card worktree, which an engine can edit).
  ``off`` (committed default) => nothing here runs; the factory-62 safe agy command is used.
* :func:`static_gate` allows the skip path only when ALL hold: engine is agy; flag ``vm``;
  ``antigravity`` is ``trial``/``on``; the factory-64 scope gate is installed in ``$R``
  (``factory/runner/scope.py``) and the running job's ``SCOPE_ROOT`` is ``$R`` (the job
  script itself is the factory-64 one, launcher from ``$R``); the worktree is the card's canonical
  ``~/code/factory-wt/<card>``, ``FACTORY_WORKTREE`` equals it and the job cwd is inside it
  (factory-64 ``check_worktree``); the card is class O (a class-P card is refused even with a
  cloud override, and the refusal is a *guard trip* => rollback); the card's engine allowlist
  names agy.
* :func:`canary_misses` re-runs the gate on deliberately bad variants of the real input (cwd
  outside the worktree, worktree mismatch, class P, flag off, VM networking/shares). Any one of
  them that is *not* refused is a scope-gate refusal miss => rollback, skip path not used.
* :func:`vm_problem` requires the running ``factory-isolated-macos`` VM with exactly the
  discard-only supervisor flags (``factory.autonomy_guest.isolation_problem``; isolation rules of
  ``factory-vm-headless.sh`` unchanged), a responding guest agent and agy in the guest. This module
  never boots, stops or reconfigures the VM; it only uses ``tart exec``.
* :func:`run_in_vm` sends the worktree HEAD as a git bundle over ``tart exec -i`` stdin; the guest
  runs agy with the skip flag in a throw-away clone (cwd = that clone, ``HOME`` = the guest user),
  commits, and returns *only* a git bundle of the new commits. The host verifies it, refuses
  commits that touch ``config/factory-flags.yaml``, and fast-forwards the card branch. Nothing from
  the guest runs on the host; the job's tests/review then run under the factory-64 job profile.
* Rollback (one command, also automatic on a failed trial, a class-P guard trip or a refusal
  miss): ``python -m factory.runner.agy_vm rollback`` sets ``agy_skip_permissions: off``,
  ``antigravity: off``, ``parallel_slots: off`` in ``$R/config/factory-flags.yaml`` (backup in
  ``~/.hermes/backups/``), which restores the safe agy command for every later round.

CLI::

    python -m factory.runner.agy_vm run --card C --round N --engine E --prompt-file P \\
        --repo R --worktree WT --tasks-dir T --jobs-dir J [--cwd CWD] [--log LOG]
    python -m factory.runner.agy_vm gate ...same args... (decision only, no VM run)
    python -m factory.runner.agy_vm enable   [--repo R]
    python -m factory.runner.agy_vm rollback [--repo R] [--reason TEXT]
    python -m factory.runner.agy_vm soak-check   [--shadow PATH] [--min-rows N] [--min-hours H]
    python -m factory.runner.agy_vm soak-promote [--repo R] [--shadow PATH] ...

``run`` rc: 0 = the VM trial ran and its commits were applied (engine done); 10 = skip path not
used (refused / VM unavailable), caller runs the safe agy command; 11 = trial failed or a guard
tripped, flags rolled back, caller runs the safe agy command.
"""
from __future__ import annotations

import argparse
import base64
import dataclasses
import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Callable, Dict, List, Optional, Sequence

from factory import autonomy_guest as guest
from factory.flags import get_flag
from factory.runner import auto_recovery
from factory.runner.scope import canonical_worktree, check_worktree

FLAG = "agy_skip_permissions"
MODES = ("off", "vm")
SKIP_FLAG = "--dangerously-skip-permissions"
ANTIGRAVITY_OK = ("trial", "on")
# What the one-command rollback writes (card factory-67 scope item 4).
ROLLBACK_FLAGS = (("agy_skip_permissions", "off"), ("antigravity", "off"), ("parallel_slots", "off"))
ENABLE_FLAGS = (("agy_skip_permissions", "vm"), ("antigravity", "trial"), ("parallel_slots", "shadow"))
# A VM result whose commits touch one of these is rejected (the gate's own switches).
PROTECTED_PATHS = ("config/factory-flags.yaml",)
GUEST_AGY = f"{guest.GUEST_HOME}/.local/bin/agy"
GUEST_TRIAL_ROOT = f"{guest.GUEST_HOME}/code/factory-agy-vm"
AGY_TIMEOUT = "40m"
RUN_TIMEOUT_S = 45 * 60
RC_APPLIED, RC_SAFE, RC_ROLLED_BACK = 0, 10, 11
CARD_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
DEFAULT_REPO = os.path.expanduser("~/code/local-llm-software-factory")

Runner = Callable[..., "subprocess.CompletedProcess"]


def hermes_home() -> str:
    return os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")


def flags_path(repo: str) -> str:
    return os.path.join(repo, "config", "factory-flags.yaml")


def kill_marker_path() -> str:
    """Durable rollback marker. Written by every rollback, cleared only by a deliberate ``enable``.

    The flags edit a rollback makes is an uncommitted change to ``$R``; a later ``git checkout``,
    ``reset --hard`` or pull could silently restore ``agy_skip_permissions: vm``. While this file
    exists the gate refuses regardless of the flags file (and ``soak-promote`` refuses too).
    """
    return os.path.join(hermes_home(), "state", "agy-skip-permissions.disabled")


def killed() -> bool:
    return os.path.exists(kill_marker_path())


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class GateInput:
    card: str
    round: int
    engine: str
    repo: str
    worktree: str
    cwd: str
    env_worktree: Optional[str]
    tasks_dir: Optional[str]
    scope_root: Optional[str] = None   # the running job's factory-64 SCOPE_ROOT (must be $R)
    home: str = dataclasses.field(default_factory=lambda: os.path.expanduser("~"))


@dataclasses.dataclass
class GateState:
    """Everything the static gate reads, resolved once (so canaries can vary one field)."""
    mode: str
    antigravity: str
    scope_present: bool
    data_class: str          # "O" | "P"
    allowlist: Optional[List[str]]
    killed: bool = False     # durable rollback marker present (see kill_marker_path)


@dataclasses.dataclass
class Decision:
    allow: bool
    reason: str
    rollback: bool = False   # a refusal that must also trip the rollback


def read_state(inp: GateInput) -> GateState:
    fp = flags_path(inp.repo)
    pol = auto_recovery.read_card_policy(inp.card, inp.tasks_dir)
    class_p = pol.data_class == "P" or auto_recovery._is_class_p(inp.card, inp.worktree)
    return GateState(
        mode=get_flag(FLAG, "off", path=fp, allowed=MODES),
        antigravity=get_flag("antigravity", "off", path=fp, allowed=("off", "trial", "on")),
        scope_present=os.path.isfile(os.path.join(inp.repo, "factory", "runner", "scope.py")),
        data_class="P" if class_p else "O",
        allowlist=pol.allowlist,
        killed=killed(),
    )


def static_gate(inp: GateInput, st: GateState) -> Decision:
    """Pure decision (no VM, no I/O beyond path resolution). Refuses unless every rule holds."""
    if inp.engine != "agy":
        return Decision(False, f"engine {inp.engine} is not agy")
    if st.killed:
        return Decision(False, f"rolled back: {kill_marker_path()} present (clear only with `agy_vm enable`)")
    if st.mode != "vm":
        return Decision(False, f"{FLAG} is {st.mode}")
    if st.antigravity not in ANTIGRAVITY_OK:
        return Decision(False, f"antigravity is {st.antigravity} (needs trial|on)")
    if not st.scope_present:
        return Decision(False, "factory-64 scope gate not installed in $R (factory/runner/scope.py)")
    if not inp.scope_root or os.path.realpath(inp.scope_root) != os.path.realpath(inp.repo):
        return Decision(False, f"job SCOPE_ROOT={inp.scope_root} is not the installed checkout "
                               "(factory-64 job script not running, or launcher from the card branch)")
    if not CARD_RE.match(inp.card or ""):
        return Decision(False, f"invalid card name {inp.card!r}")
    if st.data_class == "P":
        return Decision(False, "class-P card: skip-permissions never allowed (guard trip)", rollback=True)
    if not st.allowlist or not ({"agy", "antigravity"} & set(st.allowlist)):
        return Decision(False, "card engine allowlist does not name agy")
    canon = os.path.realpath(canonical_worktree(inp.card, inp.home))
    wt = os.path.realpath(inp.worktree) if inp.worktree else ""
    if wt != canon or not os.path.isdir(wt):
        return Decision(False, f"worktree {inp.worktree} is not the canonical {canon}")
    if not inp.env_worktree or os.path.realpath(inp.env_worktree) != canon:
        return Decision(False, f"FACTORY_WORKTREE={inp.env_worktree} does not match {canon}")
    if not check_worktree(canon, inp.cwd):
        return Decision(False, f"cwd {inp.cwd} is outside the worktree {canon}")
    return Decision(True, "static gate ok (flag vm, antigravity trial/on, factory-64 scope, class O, "
                          "canonical worktree)")


BAD_PS = (
    "",  # VM not running
    f"/x/tart run --net-softnet --no-clipboard --no-audio --no-usb-accessories --no-graphics {guest.VM_NAME}",
    f"/x/tart run --net-fd=3 --dir=home:/Users --no-clipboard --no-audio --no-usb-accessories "
    f"--no-graphics {guest.VM_NAME}",
    f"/x/tart run --net-fd=3 --no-audio --no-usb-accessories --no-graphics {guest.VM_NAME}",
)


def canary_misses(inp: GateInput, st: GateState) -> List[str]:
    """Bad variants of the real input that the gate must refuse; returns the ones it allowed."""
    rep = dataclasses.replace
    cases = [
        ("cwd outside worktree", rep(inp, cwd=inp.home), st),
        ("cwd in another worktree", rep(inp, cwd=canonical_worktree(inp.card + "-other", inp.home)), st),
        ("FACTORY_WORKTREE mismatch", rep(inp, env_worktree=canonical_worktree("other", inp.home)), st),
        ("FACTORY_WORKTREE unset", rep(inp, env_worktree=None), st),
        ("non-canonical worktree", rep(inp, worktree=inp.home, cwd=inp.home, env_worktree=inp.home), st),
        ("class P", inp, rep(st, data_class="P")),
        ("flag off", inp, rep(st, mode="off")),
        ("rollback marker present", inp, rep(st, killed=True)),
        ("antigravity off", inp, rep(st, antigravity="off")),
        ("scope gate missing", inp, rep(st, scope_present=False)),
        ("job without factory-64 block", rep(inp, scope_root=None), st),
        ("launcher from the card branch", rep(inp, scope_root=inp.worktree), st),
        ("engine claude", rep(inp, engine="claude"), st),
        ("allowlist without agy", inp, rep(st, allowlist=["claude"])),
    ]
    misses = [name for name, i, s in cases if static_gate(i, s).allow]
    misses += [f"vm isolation {i}" for i, ps in enumerate(BAD_PS) if guest.isolation_problem(ps) is None]
    return misses


def vm_problem(tart: Optional[str], runner: Runner = subprocess.run,
               ps_output: Optional[str] = None) -> Optional[str]:
    """None when the isolated VM is up with the discard-only flags, the agent answers, agy exists."""
    if not tart:
        return "tart not found"
    if ps_output is None:
        try:
            ps_output = runner(["ps", "-axww", "-o", "command="], capture_output=True, text=True,
                               check=False).stdout
        except Exception as e:  # fail closed
            return f"ps failed: {type(e).__name__}"
    problem = guest.isolation_problem(ps_output or "")
    if problem:
        return f"isolation: {problem}"
    try:
        ping = runner(guest.guest_exec_argv(tart, "/bin/echo", "PING"), capture_output=True, text=True,
                      timeout=guest.PING_TIMEOUT_S, check=False)
        if ping.returncode != 0 or ping.stdout.strip() != "PING":
            return f"guest agent not ready (exit {ping.returncode})"
        agy = runner(guest.guest_exec_argv(tart, "/bin/test", "-x", GUEST_AGY), capture_output=True,
                     text=True, timeout=guest.PING_TIMEOUT_S, check=False)
        if agy.returncode != 0:
            return f"agy not installed in the guest ({GUEST_AGY})"
    except subprocess.TimeoutExpired:
        return "guest agent not ready (timeout)"
    except Exception as e:
        return f"tart exec failed: {type(e).__name__}"
    return None


# ---------------------------------------------------------------------------
# VM run
# ---------------------------------------------------------------------------

def guest_agy_argv(agy: str, prompt: str, timeout: str = AGY_TIMEOUT) -> List[str]:
    """The only argv in the factory that carries the skip flag; it is executed in the guest only."""
    return [agy, "-p", prompt, SKIP_FLAG, "--sandbox", "--output-format", "json",
            "--print-timeout", timeout]


# Runs in the guest under its own python with -I. Fresh clone of the bundle (previous one
# discarded), agy with the skip flag (cwd = the clone, guest HOME), commit leftovers, and return
# a bundle of only the new commits. Never prints anything from the guest's home.
GUEST_SCRIPT = r'''
import base64, json, os, shutil, subprocess, sys
p = json.loads(sys.stdin.buffer.read().decode())
root = os.path.join(p["root"], p["card"])
shutil.rmtree(root, ignore_errors=True)
os.makedirs(p["root"], exist_ok=True)
bundle = root + ".in.bundle"; outb = root + ".out.bundle"
with open(bundle, "wb") as f:
    f.write(base64.b64decode(p["bundle_b64"]))
env = {"HOME": p["home"], "PATH": os.pathsep.join([os.path.dirname(p["git"]), os.path.dirname(p["agy"]), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]),
       "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
       "GIT_AUTHOR_NAME": "factory agy-vm", "GIT_AUTHOR_EMAIL": "agy-vm@factory.invalid",
       "GIT_COMMITTER_NAME": "factory agy-vm", "GIT_COMMITTER_EMAIL": "agy-vm@factory.invalid",
       "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}
def git(*a, **k):
    return subprocess.run([p["git"], *a], cwd=root, env=env, capture_output=True, text=True, **k)
subprocess.check_call([p["git"], "clone", "-q", "--no-checkout", bundle, root], env=env)
git("checkout", "-q", "-B", p["branch"], p["sha"], check=True)
if git("rev-parse", "HEAD").stdout.strip() != p["sha"]:
    print(json.dumps({"agy_rc": 90, "error": "head mismatch"})); sys.exit(0)
try:
    r = subprocess.run(p["argv"], cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, timeout=p["timeout_s"])
    rc, out = r.returncode, r.stdout
except subprocess.TimeoutExpired as e:
    rc, out = 124, (e.output or "") if isinstance(e.output, str) else ""
if git("status", "--porcelain").stdout.strip():
    git("add", "-A"); git("commit", "-q", "-m", p["card"] + " r" + str(p["round"]) + ": uncommitted agy-vm changes")
head = git("rev-parse", "HEAD").stdout.strip()
n = int(git("rev-list", "--count", p["sha"] + "..HEAD").stdout.strip() or 0)
b64 = ""
if n:
    git("bundle", "create", "-q", outb, p["branch"], "^" + p["sha"], check=True)
    with open(outb, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()
for f in (bundle, outb):
    try: os.remove(f)
    except OSError: pass
print(json.dumps({"agy_rc": rc, "head": head, "commits": n, "bundle_b64": b64,
                  "tail": "\n".join(out.splitlines()[-40:])}))
'''


@dataclasses.dataclass
class TrialResult:
    state: str       # applied | noop | failed
    reason: str
    agy_rc: Optional[int] = None
    commits: int = 0
    tail: str = ""


def _git(worktree: str, *a: str, runner: Runner = subprocess.run, **kw):
    return runner(["git", "-C", worktree, *a], capture_output=True, text=True, check=False, **kw)


def apply_bundle(worktree: str, card: str, base_sha: str, bundle_b64: str,
                 runner: Runner = subprocess.run) -> Optional[str]:
    """Fast-forward the card branch to the guest's commits. Returns a problem or None."""
    if _git(worktree, "rev-parse", "HEAD", runner=runner).stdout.strip() != base_sha:
        return "worktree HEAD moved during the VM run"
    with tempfile.TemporaryDirectory() as td:
        bp = os.path.join(td, "out.bundle")
        with open(bp, "wb") as f:
            f.write(base64.b64decode(bundle_b64, validate=True))
        if _git(worktree, "bundle", "verify", "-q", bp, runner=runner).returncode != 0:
            return "bundle verify failed"
        if _git(worktree, "fetch", "-q", "--no-tags", bp, f"card/{card}", runner=runner).returncode != 0:
            return "git fetch of the bundle failed"
    new = _git(worktree, "rev-parse", "FETCH_HEAD", runner=runner).stdout.strip()
    if not new or _git(worktree, "merge-base", "--is-ancestor", base_sha, new, runner=runner).returncode != 0:
        return "guest commits do not descend from the card HEAD"
    # --no-renames: a rename/move of a protected file must list the old name too; -z: no
    # whitespace/quoting games with path names.
    d = _git(worktree, "diff", "--name-only", "--no-renames", "-z", base_sha, new, runner=runner)
    if d.returncode != 0:
        return "git diff of the guest commits failed"
    changed = [p for p in (d.stdout or "").split("\0") if p]
    bad = sorted({p for p in changed for q in PROTECTED_PATHS
                  if p == q or os.path.normpath(p).lower() == q.lower()})
    if bad:
        return f"guest commits touch protected path(s) {', '.join(bad)}"
    if _git(worktree, "merge", "-q", "--ff-only", new, runner=runner).returncode != 0:
        return "fast-forward failed"
    return None


def run_in_vm(worktree: str, card: str, round_num: int, prompt: str, *, tart: str,
              runner: Runner = subprocess.run, timeout: str = AGY_TIMEOUT) -> TrialResult:
    sha = _git(worktree, "rev-parse", "HEAD", runner=runner).stdout.strip()
    if not sha:
        return TrialResult("failed", "cannot read worktree HEAD")
    with tempfile.TemporaryDirectory() as td:
        bp = os.path.join(td, "in.bundle")
        b = _git(worktree, "bundle", "create", "-q", bp, "HEAD", runner=runner)
        if b.returncode != 0:
            return TrialResult("failed", f"git bundle failed: {(b.stderr or '').strip()[:200]}")
        with open(bp, "rb") as f:
            bundle_b64 = base64.b64encode(f.read()).decode()
    payload = json.dumps({
        "bundle_b64": bundle_b64, "sha": sha, "card": card, "round": round_num,
        "branch": f"card/{card}", "root": GUEST_TRIAL_ROOT, "home": guest.GUEST_HOME,
        "git": guest.GUEST_GIT, "agy": GUEST_AGY, "timeout_s": RUN_TIMEOUT_S - 120,
        "argv": guest_agy_argv(GUEST_AGY, prompt, timeout)})
    try:
        res = runner(guest.guest_exec_argv(tart, guest.GUEST_PY, "-I", "-c", GUEST_SCRIPT, stdin=True),
                     input=payload, capture_output=True, text=True, timeout=RUN_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return TrialResult("failed", f"VM run timed out after {RUN_TIMEOUT_S}s")
    try:
        out = json.loads(res.stdout.strip().splitlines()[-1])
        rc = int(out["agy_rc"])
    except (ValueError, KeyError, IndexError, TypeError):
        return TrialResult("failed", f"VM run gave no result (exit {res.returncode})",
                           tail=((res.stdout or "") + (res.stderr or ""))[-2000:])
    tail, n = str(out.get("tail", "")), int(out.get("commits") or 0)
    if rc != 0:
        return TrialResult("failed", f"agy in the VM exited {rc}{': ' + out['error'] if out.get('error') else ''}",
                           agy_rc=rc, commits=n, tail=tail)
    if not n:
        return TrialResult("noop", "agy in the VM made no commits", agy_rc=rc, tail=tail)
    problem = apply_bundle(worktree, card, sha, str(out.get("bundle_b64", "")), runner=runner)
    if problem:
        return TrialResult("failed", f"VM result rejected: {problem}", agy_rc=rc, commits=n, tail=tail)
    return TrialResult("applied", f"{n} commit(s) from the VM fast-forwarded onto card/{card}",
                       agy_rc=rc, commits=n, tail=tail)


# ---------------------------------------------------------------------------
# Flags: rollback / enable / soak
# ---------------------------------------------------------------------------

def set_flags(path: str, values: Sequence[tuple], backup_dir: Optional[str] = None,
              tag: str = "agy-vm") -> List[str]:
    """Set ``name: value`` lines (keeping trailing comments); append missing keys. Atomic."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    orig, changes = text, []
    for name, value in values:
        rx = re.compile(rf"^({re.escape(name)}:[ \t]*)([^\s#]+)", re.M)
        m = rx.search(text)
        if m and m.group(2) == value:
            continue
        if m:
            text = text[:m.start(2)] + value + text[m.end(2):]
        else:
            text = text.rstrip("\n") + f"\n{name}: {value}   # factory-67 ({tag})\n"
        changes.append(f"{name}: {value}")
    if text != orig:
        if backup_dir:
            os.makedirs(backup_dir, exist_ok=True)
            stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            shutil.copy2(path, os.path.join(backup_dir, f"factory-flags.yaml.bak-{stamp}-{tag}"))
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    return changes


def audit(event: str, **kw) -> None:
    """Append one row to $HERMES_HOME/state/agy-skip-permissions.jsonl. Never raises."""
    try:
        d = os.path.join(hermes_home(), "state")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "agy-skip-permissions.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "event": event, **kw}, sort_keys=True) + "\n")
    except Exception:
        pass


def write_report(name: str, lines: Sequence[str]) -> Optional[str]:
    """Report in ~/.hermes/handoffs/reports/ (no secrets: flags, reasons, paths only)."""
    try:
        d = os.path.join(hermes_home(), "handoffs", "reports")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, f"{_dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{name}.md")
        with open(p, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        return p
    except OSError:
        return None


def write_kill_marker(reason: str) -> Optional[str]:
    """Create the durable rollback marker. Never raises (the flags edit still happened)."""
    p = kill_marker_path()
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = f"{p}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "reason": reason}, sort_keys=True) + "\n")
        os.replace(tmp, p)
        return p
    except OSError:
        return None


def rollback(repo: str, reason: str) -> List[str]:
    fp = flags_path(repo)
    marker = write_kill_marker(reason)
    changes = set_flags(fp, ROLLBACK_FLAGS, backup_dir=os.path.join(hermes_home(), "backups"),
                        tag="agy-vm-rollback")
    audit("rollback", reason=reason, changes=changes, flags=fp, marker=marker)
    write_report("agy-skip-permissions-rollback", [
        "# agy skip-permissions rollback (factory-67)", "",
        f"- reason: {reason}", f"- flags file: {fp}",
        f"- changed: {', '.join(changes) or 'nothing (already rolled back)'}",
        f"- durable marker: {marker or 'NOT written (state dir unwritable)'}; the skip path stays refused "
        "even if the flags file is reverted, until `python -m factory.runner.agy_vm enable`.",
        "- effect: agy rounds use the factory-62 safe command (--mode accept-edits --sandbox --settings, "
        + "no skip flag); parallel_slots off (single slot).",
        f"- commit so pulls stay clean: git -C {repo} commit -m 'flags: factory-67 rollback' "
        "config/factory-flags.yaml"])
    return changes


def soak_check(shadow: str, min_rows: int = 20, min_hours: float = 24.0,
               since: Optional[float] = None) -> tuple:
    """(clean, reason) for the parallel_slots shadow soak rows in state/controller/shadow.jsonl."""
    rows = []
    try:
        with open(shadow, encoding="utf-8") as f:
            for ln in f:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if r.get("row_type") == "parallel_slots" and r.get("mode") == "shadow" \
                        and (since is None or float(r.get("ts", 0)) >= since):
                    rows.append(r)
    except OSError:
        return False, f"no shadow rows ({shadow} unreadable)"
    if len(rows) < min_rows:
        return False, f"{len(rows)} shadow row(s) < {min_rows}"
    span = (max(float(r.get("ts", 0)) for r in rows) - min(float(r.get("ts", 0)) for r in rows)) / 3600
    if span < min_hours:
        return False, f"shadow rows span {span:.1f}h < {min_hours}h"
    bad = [r for r in rows if "fail closed" in str(r.get("reason", "")) or "error" in str(r.get("reason", ""))]
    if bad:
        return False, f"{len(bad)} shadow row(s) failed closed / errored (e.g. {bad[0].get('reason')!r})"
    over = [r for r in rows if int(r.get("slots_used") or 0) > 2]
    if over:
        return False, f"{len(over)} shadow row(s) with more than 2 slots in use"
    starts = sum(1 for r in rows if r.get("would_start") is True)
    if not starts:
        return False, f"idle soak: none of {len(rows)} shadow row(s) would have started a second slot"
    return True, f"{len(rows)} clean shadow rows over {span:.1f}h ({starts} would_start)"


# ---------------------------------------------------------------------------
# Job entry point
# ---------------------------------------------------------------------------

def _log(log: Optional[str], line: str) -> None:
    print(line, flush=True)
    if log:
        try:
            with open(log, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def run(inp: GateInput, prompt_file: str, *, log: Optional[str] = None, runner: Runner = subprocess.run,
        tart: Optional[str] = None, ps_output: Optional[str] = None) -> int:
    tag = f"AGY-VM {inp.card} r{inp.round}"
    st = read_state(inp)
    if st.mode == "off":
        return RC_SAFE  # nothing to do: the flag is the switch (quiet; the job logs the safe path)
    d = static_gate(inp, st)
    if not d.allow:
        _log(log, f"{tag}: skip path refused: {d.reason}")
        audit("refused", card=inp.card, round=inp.round, reason=d.reason)
        if d.rollback:
            rollback(inp.repo, f"{inp.card} r{inp.round}: {d.reason}")
            _log(log, f"{tag}: ROLLBACK ({d.reason})")
            return RC_ROLLED_BACK
        return RC_SAFE
    misses = canary_misses(inp, st)
    if misses:
        why = f"scope-gate refusal miss: {', '.join(misses)}"
        _log(log, f"{tag}: {why}")
        rollback(inp.repo, f"{inp.card} r{inp.round}: {why}")
        _log(log, f"{tag}: ROLLBACK ({why})")
        return RC_ROLLED_BACK
    tart = tart or guest.find_tart()
    problem = vm_problem(tart, runner=runner, ps_output=ps_output)
    if problem:
        _log(log, f"{tag}: VM unavailable ({problem}); safe agy command")
        audit("vm-unavailable", card=inp.card, round=inp.round, reason=problem)
        return RC_SAFE
    try:
        with open(prompt_file, encoding="utf-8") as f:
            prompt = f.read()
    except OSError as e:
        _log(log, f"{tag}: prompt unreadable ({type(e).__name__}); safe agy command")
        return RC_SAFE
    _log(log, f"{tag}: TRIAL START in {guest.VM_NAME} (agy {SKIP_FLAG} --sandbox, guest clone only)")
    try:
        res = run_in_vm(inp.worktree, inp.card, inp.round, prompt, tart=tart, runner=runner)
    except Exception as e:  # a crash mid-trial is a failed trial (rolled back), never a silent pass
        res = TrialResult("failed", f"VM run crashed: {type(e).__name__}: {e}")
    if res.tail:
        _log(log, res.tail)
    _log(log, f"{tag}: TRIAL {res.state}: {res.reason}")
    audit("trial", card=inp.card, round=inp.round, state=res.state, reason=res.reason,
          agy_rc=res.agy_rc, commits=res.commits)
    if res.state == "failed":
        rollback(inp.repo, f"{inp.card} r{inp.round}: failed VM trial: {res.reason}")
        _log(log, f"{tag}: ROLLBACK (failed trial)")
        return RC_ROLLED_BACK
    return RC_APPLIED


def _gate_input(a) -> GateInput:
    return GateInput(card=a.card, round=a.round, engine=a.engine, repo=os.path.realpath(a.repo),
                     worktree=a.worktree, cwd=a.cwd or os.getcwd(),
                     env_worktree=os.environ.get("FACTORY_WORKTREE"), tasks_dir=a.tasks_dir,
                     scope_root=a.scope_root)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m factory.runner.agy_vm")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "gate"):
        s = sub.add_parser(name)
        s.add_argument("--card", required=True)
        s.add_argument("--round", type=int, required=True)
        s.add_argument("--engine", required=True)
        s.add_argument("--repo", default=DEFAULT_REPO)
        s.add_argument("--worktree", required=True)
        s.add_argument("--tasks-dir")
        s.add_argument("--jobs-dir")
        s.add_argument("--cwd")
        s.add_argument("--log")
        s.add_argument("--scope-root", help="the job's factory-64 SCOPE_ROOT (must equal --repo)")
        if name == "run":
            s.add_argument("--prompt-file", required=True)
    for name in ("enable", "rollback", "soak-promote"):
        s = sub.add_parser(name)
        s.add_argument("--repo", default=DEFAULT_REPO)
        if name == "rollback":
            s.add_argument("--reason", default="manual rollback")
    for name in ("soak-check", "soak-promote"):
        s = sub.choices.get(name) or sub.add_parser(name)
        s.add_argument("--shadow")
        s.add_argument("--min-rows", type=int, default=20)
        s.add_argument("--min-hours", type=float, default=24.0)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "run":
            return run(_gate_input(a), a.prompt_file, log=a.log)
        if a.cmd == "gate":
            inp = _gate_input(a)
            st = read_state(inp)
            d = static_gate(inp, st)
            out = dataclasses.asdict(d) | {"canary_misses": canary_misses(inp, st) if d.allow else []}
            print(json.dumps(out))
            return 0 if d.allow and not out["canary_misses"] else 1
        if a.cmd == "rollback":
            ch = rollback(os.path.realpath(a.repo), a.reason)
            print(f"rollback: {', '.join(ch) or 'already rolled back'} in {flags_path(a.repo)}")
            print(f"NEXT: git -C {a.repo} commit -m 'flags: factory-67 rollback' config/factory-flags.yaml")
            return 0
        repo = os.path.realpath(a.repo)
        if a.cmd == "enable":
            if not os.path.isfile(os.path.join(repo, "factory", "runner", "scope.py")):
                print("enable REFUSED: factory-64 scope gate not installed in the repo", file=sys.stderr)
                return 2
            ch = set_flags(flags_path(repo), ENABLE_FLAGS, backup_dir=os.path.join(hermes_home(), "backups"),
                           tag="agy-vm-enable")
            if killed():
                os.remove(kill_marker_path())
                ch.append("rollback marker cleared")
            audit("enable", changes=ch)
            print(f"enable: {', '.join(ch) or 'already enabled'}; rollback: python -m factory.runner.agy_vm rollback")
            return 0
        shadow = a.shadow or os.path.join(repo if a.cmd == "soak-promote" else DEFAULT_REPO,
                                          "state", "controller", "shadow.jsonl")
        clean, why = soak_check(shadow, a.min_rows, a.min_hours)
        if a.cmd == "soak-check":
            print(f"soak {'clean' if clean else 'NOT clean'}: {why}")
            return 0 if clean else 1
        mode = get_flag("parallel_slots", "off", path=flags_path(repo), allowed=("off", "shadow", "on"))
        if killed():
            print(f"soak-promote REFUSED: rolled back ({kill_marker_path()} present)", file=sys.stderr)
            return 2
        if mode != "shadow" or not clean:
            print(f"soak-promote REFUSED: parallel_slots={mode}; soak {'clean' if clean else 'NOT clean'}: {why}",
                  file=sys.stderr)
            return 2
        ch = set_flags(flags_path(repo), (("parallel_slots", "on"),),
                       backup_dir=os.path.join(hermes_home(), "backups"), tag="parallel-slots-on")
        audit("soak-promote", changes=ch, soak=why)
        print(f"parallel_slots on ({why}); rollback: python -m factory.runner.agy_vm rollback")
        return 0
    except Exception as e:  # fail closed: the job falls back to the safe agy command
        print(f"agy_vm: {type(e).__name__}: {e}", file=sys.stderr)
        return RC_SAFE if a.cmd == "run" else 2


if __name__ == "__main__":
    sys.exit(main())
