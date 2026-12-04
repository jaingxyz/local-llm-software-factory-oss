"""Stage the repo (and optionally a pip wheelhouse) into the isolated VM, offline (factory-102).

The isolated Tart VM has discard-only networking: it cannot clone from GitHub
or ``pip install`` from PyPI. The supported way to get code into it is the one
the guest-suite gate already uses: the host builds a git bundle (and, when
asked, a wheelhouse for the guest's Python) and pipes it in over
``tart exec -i`` stdin. Nothing is shared, mounted or copied by any other
route, and the VM is never booted, stopped or reconfigured.

Before anything touches the VM, the running ``tart run`` for ``<vm>`` must use
exactly the discard-only argument set (``factory.autonomy_guest.isolation_problem``);
any other argument, no running VM, or two running copies is a refusal. The
same check runs in ``--dry-run``, which only reads ``ps`` and ``git rev-parse``
and prints the plan.

Entry point: ``ops/vm/stage-guest.sh --dry-run|run <vm> [options]``.

Exit codes: 0 ok, 2 usage, 3 refused (isolation / no tart / guest agent not
ready), 4 a step failed.
"""
from __future__ import annotations

import argparse
import dataclasses
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import List, Optional, Sequence

from factory.autonomy_guest import (
    GUEST_GIT,
    GUEST_HOME,
    GUEST_PY,
    PING_TIMEOUT_S,
    Runner,
    find_tart,
    guest_exec_argv,
    isolation_problem,
    make_bundle,
)

REPO = Path(__file__).resolve().parents[1]
GUEST_DEST = f"{GUEST_HOME}/code/factory-staged"
DEFAULT_PY_VERSION = "3.14"
DEFAULT_PLATFORM = "macosx_14_0_arm64"
# SETUP §2 installs requirements-dev.txt (runtime pins + pytest); stage the same set (factory-118).
REQUIREMENTS = "requirements-dev.txt"
STEP_TIMEOUT_S = 1800

VM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
DEST_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")

EXIT_OK, EXIT_USAGE, EXIT_REFUSED, EXIT_FAILED = 0, 2, 3, 4


@dataclasses.dataclass
class Step:
    """One plan step. ``where`` is host | guest; ``stdin`` names a host file piped in."""

    where: str
    argv: List[str]
    stdin: Optional[str] = None
    note: str = ""
    kind: str = "exec"  # exec | bundle (make_bundle) | tar (tarfile)

    def render(self) -> str:
        line = " ".join(shlex.quote(a) for a in self.argv)
        if self.stdin:
            line += f" < {shlex.quote(self.stdin)}"
        return f"[{self.where}] {line}" + (f"    # {self.note}" if self.note else "")


def build_plan(*, vm: str, tart: str, repo: str, staging: str, sha: str, dest: str = GUEST_DEST,
               wheels: bool = False, py_version: str = DEFAULT_PY_VERSION,
               platform: str = DEFAULT_PLATFORM, host_py: str = sys.executable) -> List[Step]:
    """The ordered host + guest steps. Guest steps are ``tart exec`` only."""
    bundle = f"{staging}/repo.bundle"
    tar = f"{staging}.tar"
    g_repo = f"{dest}/repo"
    steps = [Step("host", ["git", "-C", repo, "bundle", "create", "-q", bundle, "HEAD"],
                  note=f"bundle of HEAD {sha[:12]}", kind="bundle")]
    if wheels:
        steps.append(Step("host", [host_py, "-m", "pip", "download", "-q", "--dest", f"{staging}/wheels",
                                   "--only-binary=:all:", "--platform", platform,
                                   "--python-version", py_version,
                                   "-r", f"{repo}/{REQUIREMENTS}"],
                          note="wheelhouse for the guest's Python (host needs internet)"))
    steps += [
        Step("host", ["tar", "-C", staging, "-cf", tar, "."], note="one archive to pipe in", kind="tar"),
        Step("guest", guest_exec_argv(tart, "/bin/mkdir", "-p", dest, vm=vm)),
        Step("guest", guest_exec_argv(tart, "/usr/bin/tar", "-xf", "-", "-C", dest, stdin=True, vm=vm),
             stdin=tar, note="piped over tart exec -i stdin; no share or mount"),
        Step("guest", guest_exec_argv(tart, "/bin/rm", "-rf", g_repo, vm=vm),
             note="fresh checkout each time"),
        Step("guest", guest_exec_argv(tart, GUEST_GIT, "clone", "-q", "--no-checkout",
                                      f"{dest}/repo.bundle", g_repo, vm=vm)),
        Step("guest", guest_exec_argv(tart, GUEST_GIT, "-C", g_repo, "checkout", "-q", "--detach",
                                      sha, vm=vm)),
    ]
    if wheels:
        steps.append(Step("guest", guest_exec_argv(
            tart, GUEST_PY, "-m", "pip", "install", "-q", "--no-index", "--find-links", f"{dest}/wheels",
            "-r", f"{g_repo}/{REQUIREMENTS}", vm=vm), note="offline install"))
    return steps


def _ps(runner: Runner) -> str:
    return runner(["ps", "-axww", "-o", "command="], capture_output=True, text=True,
                  check=False).stdout


def _make_tar(staging: str, tar_path: str) -> None:
    with tarfile.open(tar_path, "w") as tf:
        for name in sorted(os.listdir(staging)):
            tf.add(os.path.join(staging, name), arcname=name)


def _run_step(step: Step, runner: Runner, staging: str) -> subprocess.CompletedProcess:
    argv = step.argv
    if step.kind == "bundle":
        _sha, err = make_bundle(argv[2], argv[6], runner=runner)
        return subprocess.CompletedProcess(argv, 1 if err else 0, "", err)
    if step.kind == "tar":
        _make_tar(staging, argv[4])
        return subprocess.CompletedProcess(argv, 0, "", "")
    if step.stdin:
        with open(step.stdin, "rb") as f:
            return runner(argv, stdin=f, capture_output=True, timeout=STEP_TIMEOUT_S, check=False)
    return runner(argv, capture_output=True, timeout=STEP_TIMEOUT_S, check=False)


def stage(mode: str, vm: str, *, repo: str = str(REPO), dest: str = GUEST_DEST, wheels: bool = False,
          py_version: str = DEFAULT_PY_VERSION, platform: str = DEFAULT_PLATFORM,
          runner: Runner = subprocess.run, out=None, tart: Optional[str] = None) -> int:
    out = out or sys.stdout

    def say(msg: str) -> None:
        print(msg, file=out, flush=True)

    if mode not in ("dry-run", "run"):
        say(f"stage-guest: unknown mode {mode!r}")
        return EXIT_USAGE
    if not VM_RE.match(vm):
        say(f"stage-guest: refusing odd VM name {vm!r}")
        return EXIT_USAGE
    if not DEST_RE.match(dest) or ".." in dest.split("/") or not dest.startswith(GUEST_HOME + "/"):
        say(f"stage-guest: guest dest must be an absolute path under {GUEST_HOME}/: {dest!r}")
        return EXIT_USAGE

    problem = isolation_problem(_ps(runner), vm=vm)
    if problem:
        say(f"stage-guest: REFUSED {vm}: isolation check failed: {problem}")
        say("stage-guest: only a VM running with exactly --net-fd=<N> --no-clipboard --no-audio "
            "--no-usb-accessories --no-graphics can be staged (docs/SETUP.md section 7.4, step 1)")
        return EXIT_REFUSED
    tart = tart or find_tart()
    if not tart:
        if mode == "run":
            say("stage-guest: REFUSED: tart not found (set FACTORY_TART)")
            return EXIT_REFUSED
        tart = "tart"

    sha = runner(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True,
                 check=False).stdout.strip()
    if not sha:
        say(f"stage-guest: {repo} has no HEAD")
        return EXIT_FAILED

    if mode == "dry-run":
        steps = build_plan(vm=vm, tart=tart, repo=repo, staging="<staging>", sha=sha, dest=dest,
                           wheels=wheels, py_version=py_version, platform=platform)
        say(f"stage-guest: dry-run for {vm} (isolation ok, nothing executed)")
        for s in steps:
            say(s.render())
        return EXIT_OK

    ping = runner(guest_exec_argv(tart, "/bin/echo", "PING", vm=vm), capture_output=True, text=True,
                  timeout=PING_TIMEOUT_S, check=False)
    if ping.returncode != 0 or (ping.stdout or "").strip() != "PING":
        say(f"stage-guest: REFUSED: guest agent not ready (exit {ping.returncode})")
        return EXIT_REFUSED

    with tempfile.TemporaryDirectory(prefix="stage-guest-") as td:
        staging = os.path.join(td, "stage")
        os.makedirs(staging)
        steps = build_plan(vm=vm, tart=tart, repo=repo, staging=staging, sha=sha, dest=dest,
                           wheels=wheels, py_version=py_version, platform=platform)
        for s in steps:
            say(s.render())
            try:
                r = _run_step(s, runner, staging)
            except subprocess.TimeoutExpired:
                say(f"stage-guest: step timed out after {STEP_TIMEOUT_S}s")
                return EXIT_FAILED
            if r.returncode != 0:
                err = r.stderr if isinstance(r.stderr, str) else (r.stderr or b"").decode(errors="replace")
                say(f"stage-guest: step failed (exit {r.returncode}): {err.strip()[-400:]}")
                return EXIT_FAILED
    say(f"stage-guest: staged {sha[:12]} into {vm}:{dest}/repo")
    return EXIT_OK


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="ops/vm/stage-guest.sh",
                                 description="Stage this repo into the isolated VM over tart exec -i.")
    ap.add_argument("mode", choices=("dry-run", "run"))
    ap.add_argument("vm")
    ap.add_argument("--repo", default=str(REPO), help="checkout to bundle (default: this repo)")
    ap.add_argument("--dest", default=GUEST_DEST, help=f"guest directory (default {GUEST_DEST})")
    ap.add_argument("--wheels", action="store_true", help="also build and install a pip wheelhouse")
    ap.add_argument("--guest-python-version", default=DEFAULT_PY_VERSION)
    ap.add_argument("--guest-platform", default=DEFAULT_PLATFORM)
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return EXIT_USAGE if e.code else EXIT_OK
    return stage(a.mode, a.vm, repo=a.repo, dest=a.dest, wheels=a.wheels,
                 py_version=a.guest_python_version, platform=a.guest_platform)


if __name__ == "__main__":
    sys.exit(main())
