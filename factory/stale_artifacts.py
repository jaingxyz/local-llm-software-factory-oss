"""Stale installed-artifact check (factory-143 addendum).

After every merge, verify the installed ``factory-cell-controller`` binary matches main.
Its stamp (``<binary>.build-stamp``) is the last origin/main commit that touched the paths
that produce it (``controller/``), so merges that do not touch the controller do not
trigger a rebuild. When stale, the binary is rebuilt from a clean temporary worktree of
origin/main (never the main checkout's working tree) and reinstalled, with the old binary
backed up first. If the rebuild fails, the merged card is held with the reason (through
the inbox hold path) and the CLI exits 1 so the caller alerts.

CLI::

    python -m factory.stale_artifacts --repo R --card C [--binary PATH] [--tasks-dir D]
        [--inbox-dir I] [--backup-dir B] [--check-only]

Exit 0 = fresh, rebuilt, or stale with --check-only. Exit 1 = rebuild failed (hold
written). Exit 2 = origin/main could not be resolved (nothing changed, no hold).
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from factory.inbox.processor import apply_decision, default_inbox_dir
from factory.inbox.schema import Decision

Runner = Callable[..., Any]  # runner(cmd, cwd=None) -> object with returncode/stdout

BINARY_NAME = "factory-cell-controller"
STAMP_SUFFIX = ".build-stamp"
SOURCE_PATHS = ("controller/",)
BUILD_TIMEOUT_S = 1800


def _run(cmd: List[str], cwd: Optional[str] = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False,
                          timeout=BUILD_TIMEOUT_S)


def _rc(proc: Any) -> int:
    rc = getattr(proc, "returncode", proc)
    return rc if isinstance(rc, int) else 0


def default_binary() -> str:
    return os.path.join(os.path.expanduser("~"), ".hermes", "bin", BINARY_NAME)


def stamp_path(binary: str) -> str:
    return binary + STAMP_SUFFIX


def read_stamp(binary: str) -> Optional[str]:
    try:
        return Path(stamp_path(binary)).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def write_stamp(binary: str, sha: str) -> None:
    Path(stamp_path(binary)).write_text(sha + "\n", encoding="utf-8")


def source_commit(repo: str, runner: Runner = _run) -> Optional[str]:
    """Last origin/main commit that touched the controller sources."""
    try:
        proc = runner(["git", "-C", repo, "log", "-1", "--format=%H", "origin/main", "--",
                       *SOURCE_PATHS], cwd=None)
    except (OSError, subprocess.SubprocessError):
        return None
    sha = str(getattr(proc, "stdout", "") or "").strip()
    return sha if not _rc(proc) and sha else None


def build_and_install(repo: str, binary: str, backup_dir: str, runner: Runner = _run,
                      now: Optional[float] = None, workdir: Optional[str] = None) -> Dict[str, Any]:
    """Build from a clean detached worktree of origin/main, back up, then install."""
    wt = os.path.join(workdir or tempfile.mkdtemp(prefix="factory-ctl-build-"), "wt")
    try:
        proc = runner(["git", "-C", repo, "worktree", "add", "-q", "--detach", wt, "origin/main"], cwd=None)
        if _rc(proc):
            return {"ok": False, "reason": f"cannot create a build worktree at origin/main (rc={_rc(proc)})"}
        controller = os.path.join(wt, "controller")
        proc = runner(["cargo", "build", "--release"], cwd=controller)
        if _rc(proc):
            return {"ok": False, "reason": f"cargo build failed (rc={_rc(proc)})"}
        built = os.path.join(controller, "target", "release", BINARY_NAME)
        if not os.path.isfile(built):
            return {"ok": False, "reason": "cargo build produced no binary"}
        os.makedirs(os.path.dirname(binary), exist_ok=True)
        backup_path = None
        if os.path.isfile(binary):
            os.makedirs(backup_dir, exist_ok=True)
            ts = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
            backup_path = os.path.join(backup_dir, f"{BINARY_NAME}.bak-before-stale-rebuild-{ts}")
            shutil.copy2(binary, backup_path)
        tmp = binary + ".new"
        shutil.copy2(built, tmp)
        # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions -- intended mode for a private dir or an executable the factory runs
        os.chmod(tmp, 0o700)
        os.replace(tmp, binary)
        return {"ok": True, "backup": backup_path}
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "reason": f"rebuild raised {type(e).__name__}: {e}"}
    finally:
        try:
            runner(["git", "-C", repo, "worktree", "remove", "--force", wt], cwd=None)
        except (OSError, subprocess.SubprocessError):
            pass


def hold_card(card: str, tasks_dir: str, inbox_dir: str, reason: str) -> str:
    os.makedirs(tasks_dir, exist_ok=True)
    apply_decision(Decision(hold=[card]), "stale-artifact-check", tasks_dir, inbox_dir)
    path = Path(tasks_dir) / f"{card}.hold"
    with path.open("a", encoding="utf-8") as f:
        f.write(f"held by stale-artifact check at {time.strftime('%F %T')}\nreason: {reason}\n")
    return str(path)


def check(repo: str, card: str, *, binary: Optional[str] = None,
          tasks_dir: Optional[str] = None, inbox_dir: Optional[str] = None,
          backup_dir: Optional[str] = None, runner: Runner = _run,
          check_only: bool = False, now: Optional[float] = None,
          workdir: Optional[str] = None) -> Dict[str, Any]:
    """Compare the installed binary's stamp with the controller's last origin/main commit."""
    binary = binary or default_binary()
    home = os.path.expanduser("~")
    backup_dir = backup_dir or os.path.join(home, ".hermes", "backups")
    tasks_dir = tasks_dir or os.path.join(home, ".hermes", "handoffs", "tasks")
    inbox_dir = inbox_dir or default_inbox_dir(tasks_dir)
    head = source_commit(repo, runner=runner)
    if not head:
        return {"status": "error", "reason": "could not resolve the controller's commit on origin/main"}
    stamp = read_stamp(binary)
    if stamp == head and os.path.isfile(binary):
        return {"status": "fresh", "reason": f"binary matches origin/main controller ({head[:7]})"}
    why = f"installed {BINARY_NAME} stamp {(stamp or 'missing')[:7]} != origin/main controller {head[:7]}"
    if check_only:
        return {"status": "stale", "reason": why}
    build = build_and_install(repo, binary, backup_dir, runner=runner, now=now, workdir=workdir)
    if not build["ok"]:
        reason = f"{why}; rebuild failed: {build['reason']}"
        return {"status": "rebuild-failed", "reason": reason,
                "hold_path": hold_card(card, tasks_dir, inbox_dir, reason)}
    write_stamp(binary, head)
    return {"status": "rebuilt", "reason": f"{why}; rebuilt and installed from {head[:7]}",
            "backup": build["backup"]}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Stale installed-artifact check")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--card", required=True)
    ap.add_argument("--binary")
    ap.add_argument("--tasks-dir")
    ap.add_argument("--inbox-dir")
    ap.add_argument("--backup-dir")
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args(argv)
    res = check(args.repo, args.card, binary=args.binary, tasks_dir=args.tasks_dir,
                inbox_dir=args.inbox_dir, backup_dir=args.backup_dir, check_only=args.check_only)
    print(f"stale-artifact check: {res['status']}: {res['reason']}")
    return {"fresh": 0, "rebuilt": 0, "stale": 0, "rebuild-failed": 1}.get(res["status"], 2)


if __name__ == "__main__":
    sys.exit(main())
