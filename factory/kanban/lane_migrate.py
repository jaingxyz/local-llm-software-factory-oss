"""factory-61: guarded, phased cut-over to the Hermes Kanban control plane, and its rollback.

    python -m factory.kanban.lane_migrate check      # read-only: preconditions + what apply would do
    python -m factory.kanban.lane_migrate apply      # backups, then phases 1-3 (idempotent)
    python -m factory.kanban.lane_migrate rollback [--backup-dir DIR] [--restore-config]

``apply`` refuses unless no factory job is in flight: no factory-job.sh / engine
process, no live ``fj-`` one-shot or wait-for-idle cron (drain them first; this
tool never starts, pauses or rewrites a waiter), and no round status that is
still running.  It also refuses when ``~/.hermes/config.yaml`` has
``kanban.dispatch_profiles`` or lacks ``kanban.auto_decompose: false``, or when
a real Hermes profile named ``factory-worker`` exists.  It never writes
``config.yaml`` (backed up only).

Phase 0  timestamped backups -> ~/factory-backups/kanban-lane-<ts>/ (kanban.db via the
         sqlite backup API, board.json, config.yaml, queue.json, waiting.json, the live
         factory-report.sh hook, the live factory-kanban-sync.sh, factory-flags.yaml).
Phase 1  retire the mirror: comment the factory-kanban-sync.sh line out of the live
         ~/.hermes/bin/factory-report.sh and move the live sync script to ~/.hermes/bin/retired/.
Phase 2  board settings: board.json description; legacy ``factory-mirror`` assignees ->
         ``factory-worker``; stale mirror claims (``running`` with no job in flight) reclaimed.
Phase 3  ``kanban_claim_lane: on`` in the repo's config/factory-flags.yaml.

Cron 5f534c38c0b8 (factory-kanban-orchestrator) is left in place: it becomes the thin
pre-claim tick through the flag.  See docs/kanban-control-plane.md.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

from factory.flags import REPO_ROOT
from factory.kanban import claim_lane
from factory.kanban.board import KanbanBoard
from factory.kanban.orchestrator import get_active_cron_names, is_local_agent_running

ORCHESTRATOR_CRON_ID = "5f534c38c0b8"
# Live crons that would launch a round next to the claim runner: fj- one-shots and the
# wait-for-idle / merge-poll wrappers (fpw-/fpm-/fm-/fw-/wait-).
DRAIN_PREFIXES = ("fj-", "fpw-", "fpm-", "fm-", "fw-", "wait-")
SYNC_MARK = "# factory-61 retired: "
RECORD = "kanban-lane-migration.json"

Runner = Callable[[List[str]], Any]


class Paths:
    def __init__(self, hermes_home: Optional[str] = None, repo: Optional[str] = None,
                 backup_root: Optional[str] = None) -> None:
        h = hermes_home or os.path.expanduser("~/.hermes")
        self.hermes = h
        self.repo = repo or REPO_ROOT
        self.backup_root = backup_root or os.path.expanduser("~/factory-backups")
        self.board_dir = os.path.join(h, "kanban", "boards", claim_lane.BOARD)
        self.db = os.path.join(self.board_dir, "kanban.db")
        self.board_json = os.path.join(self.board_dir, "board.json")
        self.config = os.path.join(h, "config.yaml")
        self.inbox_state = os.path.join(h, "handoffs", "inbox", "state")
        self.queue = os.path.join(self.inbox_state, "queue.json")
        self.waiting = os.path.join(self.inbox_state, "waiting.json")
        self.jobs = os.path.join(h, "handoffs", "jobs")
        self.report_hook = os.path.join(h, "bin", "factory-report.sh")
        self.sync_live = os.path.join(h, "bin", "factory-kanban-sync.sh")
        self.sync_retired = os.path.join(h, "bin", "retired", "factory-kanban-sync.sh")
        self.profile = os.path.join(h, "profiles", claim_lane.ASSIGNEE)
        self.flags = os.path.join(self.repo, "config", "factory-flags.yaml")
        self.job_script = os.path.join(h, "scripts", "factory-job.sh")
        self.lane_module = os.path.join(self.repo, "factory", "kanban", "claim_lane.py")

    def other_board_dbs(self) -> List[Tuple[str, str]]:
        """factory-230: (backup name, live path) of every other board the lane writes to
        (target-repo boards; not lineage boards, not ``default``)."""
        out = []
        for db in sorted(glob.glob(os.path.join(self.hermes, "kanban", "boards", "*", "kanban.db"))):
            slug = os.path.basename(os.path.dirname(db))
            if (slug in (claim_lane.BOARD, "default") or slug.startswith("lineage-")
                    or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", slug)):
                continue
            out.append((f"kanban-{slug}.db", db))
        return out

    def backup_items(self) -> List[Tuple[str, str]]:
        """(name in backup dir, live path)."""
        return [("kanban.db", self.db), ("board.json", self.board_json), ("config.yaml", self.config),
                ("queue.json", self.queue), ("waiting.json", self.waiting),
                ("factory-report.sh", self.report_hook), ("factory-kanban-sync.sh", self.sync_live),
                ("factory-flags.yaml", self.flags)] + self.other_board_dbs()


# --- preconditions -----------------------------------------------------------------------

def in_flight_reasons(
    p: Paths, cron_runner: Optional[Runner] = None, agent_check_runner: Optional[Runner] = None,
) -> List[str]:
    """Why a factory job counts as in flight (empty = safe to migrate)."""
    reasons = []
    if is_local_agent_running(runner=agent_check_runner):
        reasons.append("a factory-job.sh / engine process is running")
    crons = get_active_cron_names(runner=cron_runner)
    if crons is None:
        reasons.append("hermes cron list failed (fail closed)")
    else:
        live = sorted(c for c in crons if c.startswith(DRAIN_PREFIXES))
        if live:
            reasons.append(f"live one-shot/waiter crons must drain first: {', '.join(live)}")
    for f in sorted(glob.glob(os.path.join(p.jobs, "*.r*.status"))):
        try:
            with open(f, encoding="utf-8", errors="ignore") as fh:
                st = fh.read().strip()
        except OSError:
            continue
        if st.startswith(("running", "failed engine=")):
            reasons.append(f"round still running: {os.path.basename(f)[:-7]} ({st})")
    return reasons


def config_problems(p: Paths) -> List[str]:
    """Hermes home config/profile checks; config.yaml is only read."""
    probs = []
    try:
        with open(p.config, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except FileNotFoundError:
        cfg = {}
    except Exception as e:
        return [f"cannot parse {p.config}: {type(e).__name__}"]
    kb = cfg.get("kanban") if isinstance(cfg, dict) else None
    kb = kb if isinstance(kb, dict) else {}
    if kb.get("auto_decompose") is not False:
        probs.append("config.yaml must keep kanban.auto_decompose: false (set it by hand; this tool never writes config.yaml)")
    if "dispatch_profiles" in kb:
        probs.append("config.yaml has kanban.dispatch_profiles: it is per Hermes home and fail-closed for every "
                     "board; remove it by hand (the factory lane needs no allowlist)")
    if os.path.exists(p.profile):
        probs.append(f"{p.profile} exists: a real profile makes {claim_lane.ASSIGNEE} spawnable as a Hermes "
                     f"chat worker; remove it")
    if not os.path.exists(p.lane_module):
        probs.append(f"{p.lane_module} missing: merge factory-61 into the factory checkout first")
    try:
        with open(p.job_script, encoding="utf-8", errors="ignore") as f:
            hooked = "factory.kanban.claim_lane" in f.read()
    except OSError:
        hooked = False
    if not hooked:
        probs.append(f"{p.job_script} has no claim-lane hooks: run ops/install.sh first")
    if not os.path.exists(p.db):
        probs.append(f"board DB missing: {p.db}")
    if not os.path.exists(p.board_json):
        probs.append(f"board.json missing: {p.board_json}")
    return probs


# --- phase 0: backups --------------------------------------------------------------------

def _sqlite_copy(src: str, dst: str) -> None:
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    d = sqlite3.connect(dst, timeout=30)
    try:
        with d:
            s.backup(d)
    finally:
        s.close()
        d.close()


def make_backups(p: Paths, stamp: str) -> str:
    """Copy every live file to a new ~/factory-backups/kanban-lane-<stamp>/; returns the dir."""
    dst_dir = os.path.join(p.backup_root, f"kanban-lane-{stamp}")
    os.makedirs(dst_dir, exist_ok=False)
    manifest: Dict[str, str] = {}
    for name, src in p.backup_items():
        if not os.path.exists(src):
            continue
        dst = os.path.join(dst_dir, name + ".bak-before-factory-61")
        if name.endswith(".db"):
            _sqlite_copy(src, dst)
        else:
            shutil.copy2(src, dst)
        manifest[name] = src
    with open(os.path.join(dst_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"created": stamp, "files": manifest}, f, indent=1)
    return dst_dir


# --- phase 1: retire the mirror ----------------------------------------------------------

def retire_sync(p: Paths) -> List[str]:
    done = []
    if os.path.exists(p.report_hook):
        with open(p.report_hook, encoding="utf-8") as f:
            lines = f.read().splitlines(keepends=True)
        out, changed = [], False
        for ln in lines:
            # Only the legacy unconditional top-level `( perl ... factory-kanban-sync.sh ... ) &` line; the
            # factory-61 hook keeps an indented, flag-gated call (inside an `if`) that is inert once the flag is on.
            if "factory-kanban-sync.sh" in ln and ln.startswith("( perl"):
                out.append(SYNC_MARK + ln)
                changed = True
            else:
                out.append(ln)
        if changed:
            _atomic_write(p.report_hook, "".join(out), mode=os.stat(p.report_hook).st_mode)
            done.append("disabled the factory-kanban-sync.sh call in the live factory-report.sh")
    if os.path.exists(p.sync_live):
        os.makedirs(os.path.dirname(p.sync_retired), exist_ok=True)
        os.replace(p.sync_live, p.sync_retired)
        done.append(f"moved live factory-kanban-sync.sh to {p.sync_retired}")
    return done


def restore_sync(p: Paths) -> List[str]:
    done = []
    if os.path.exists(p.report_hook):
        with open(p.report_hook, encoding="utf-8") as f:
            s = f.read()
        if SYNC_MARK in s:
            _atomic_write(p.report_hook, s.replace(SYNC_MARK, ""), mode=os.stat(p.report_hook).st_mode)
            done.append("re-enabled the factory-kanban-sync.sh call in the live factory-report.sh")
    if os.path.exists(p.sync_retired) and not os.path.exists(p.sync_live):
        os.replace(p.sync_retired, p.sync_live)
        done.append("moved factory-kanban-sync.sh back to ~/.hermes/bin")
    return done


def sync_status(p: Paths) -> str:
    """Whether the live factory-report.sh will actually run the legacy mirror (flag off assumed)."""
    try:
        with open(p.report_hook, encoding="utf-8") as f:
            hook = f.read()
    except OSError:
        return f"mirror NOT back on: {p.report_hook} missing (re-run ops/install.sh)"
    calls = [ln for ln in hook.splitlines()
             if "factory-kanban-sync.sh" in ln and ln.lstrip().startswith(("( perl", "if "))]
    if not calls:
        return ("mirror NOT back on: the live factory-report.sh has no factory-kanban-sync.sh call; "
                "git revert the factory-61 merge and re-run ops/install.sh (rollback step 6)")
    if not os.path.exists(p.sync_live):
        return f"mirror NOT back on: {p.sync_live} missing (restore it from the backup dir)"
    return "factory-kanban-sync.sh mirror back on (kanban_claim_lane off, live hook calls it)"


# --- phase 2: board settings -------------------------------------------------------------

def set_board_description(p: Paths) -> List[str]:
    with open(p.board_json, encoding="utf-8") as f:
        meta = json.load(f)
    if meta.get("description") == claim_lane.BOARD_DESCRIPTION:
        return []
    meta["description"] = claim_lane.BOARD_DESCRIPTION
    _atomic_write(p.board_json, json.dumps(meta, indent=2) + "\n")
    return ["board.json description set"]


def board_cleanup(board: KanbanBoard) -> List[str]:
    """Legacy assignees -> factory-worker; reclaim stale mirror claims (no job is in flight)."""
    done = []
    tasks = board.get_tasks_by_title()
    factory = {t: d for t, d in tasks.items() if t.startswith("factory-")}
    for title, t in sorted(factory.items()):
        if t.get("status") == "running" and t.get("id"):
            if board.reclaim(str(t["id"]), "factory-61 cutover: stale factory-mirror claim, no job in flight"):
                t["status"] = "ready"
                done.append(f"reclaimed stale claim {t['id']} ({title})")
    for c in claim_lane.adopt_legacy_assignees(board, factory, sorted(factory)):
        done.append(f"reassigned {c} to {claim_lane.ASSIGNEE}")
    return done


# --- phase 3: flag -----------------------------------------------------------------------

_FLAG_RE = re.compile(r"^(kanban_claim_lane:[ \t]*)(\w+)", re.M)


def flags_tree_problems(p: Paths, runner: Optional[Runner] = None) -> List[str]:
    """Phase 3 edits the tracked config/factory-flags.yaml in the factory checkout: that checkout
    must be clean first, so the only uncommitted change is the flag (committed right after)."""
    if not os.path.isdir(os.path.join(p.repo, ".git")) and not os.path.isfile(os.path.join(p.repo, ".git")):
        return []
    cmd = ["git", "-C", p.repo, "status", "--porcelain", "--untracked-files=no"]
    try:
        res = runner(cmd) if runner else subprocess.run(cmd, capture_output=True, text=True, check=False)
    except Exception as e:
        return [f"git status failed in {p.repo}: {type(e).__name__}"]
    if getattr(res, "returncode", 1) != 0:
        return [f"git status failed in {p.repo} (fail closed)"]
    dirty = [ln for ln in (getattr(res, "stdout", "") or "").splitlines() if ln.strip()]
    if dirty:
        return [f"{p.repo} has uncommitted changes ({'; '.join(dirty[:5])}); commit or stash them first "
                f"(Phase 3 edits config/factory-flags.yaml there)"]
    return []


def flag_commit_hint(p: Paths, value: str) -> str:
    return (f"NEXT: commit the flag so pulls/merges in {p.repo} stay clean: "
            f"git -C {p.repo} commit -m 'flags: kanban_claim_lane {value} (factory-61 lane_migrate)' "
            f"config/factory-flags.yaml")


def set_flag(p: Paths, value: str) -> List[str]:
    with open(p.flags, encoding="utf-8") as f:
        s = f.read()
    m = _FLAG_RE.search(s)
    if m and m.group(2) == value:
        return []
    if m:
        s = s[:m.start(2)] + value + s[m.end(2):]
    else:
        s = s.rstrip("\n") + f"\nkanban_claim_lane: {value}      # factory-61 (lane_migrate)\n"
    _atomic_write(p.flags, s)
    return [f"kanban_claim_lane: {value} in {p.flags}"]


def _atomic_write(path: str, text: str, mode: Optional[int] = None) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    if mode is not None:
        os.chmod(tmp, mode & 0o7777)
    os.replace(tmp, path)


# --- commands ----------------------------------------------------------------------------

def check(p: Paths, cron_runner: Optional[Runner] = None,
          agent_check_runner: Optional[Runner] = None, git_runner: Optional[Runner] = None) -> List[str]:
    return (in_flight_reasons(p, cron_runner, agent_check_runner) + config_problems(p)
            + flags_tree_problems(p, git_runner))


def apply(
    p: Paths,
    board: Optional[KanbanBoard] = None,
    cron_runner: Optional[Runner] = None,
    agent_check_runner: Optional[Runner] = None,
    stamp: Optional[str] = None,
    git_runner: Optional[Runner] = None,
) -> Tuple[int, List[str]]:
    """Run the guarded migration.  rc 0 = applied (or already applied), 2 = refused."""
    problems = check(p, cron_runner, agent_check_runner, git_runner)
    if problems:
        return 2, ["REFUSED (nothing written):"] + [f"  - {x}" for x in problems]
    stamp = stamp or time.strftime("%Y%m%d-%H%M%S")
    bdir = make_backups(p, stamp)
    log = [f"backups: {bdir}"]
    board = board or KanbanBoard(board=claim_lane.BOARD)
    log += retire_sync(p)
    log += set_board_description(p)
    log += board_cleanup(board)
    flag_log = set_flag(p, "on")
    log += flag_log
    if flag_log:
        log.append(flag_commit_hint(p, "on"))
    os.makedirs(p.jobs, exist_ok=True)
    with open(os.path.join(p.jobs, RECORD), "w", encoding="utf-8") as f:
        json.dump({"applied": stamp, "backup_dir": bdir}, f, indent=1)
    log.append(f"cron {ORCHESTRATOR_CRON_ID} kept: it is now the thin pre-claim tick (retire only once proven)")
    return 0, log


def latest_backup(p: Paths) -> Optional[str]:
    try:
        with open(os.path.join(p.jobs, RECORD), encoding="utf-8") as f:
            d = json.load(f).get("backup_dir")
        if d and os.path.isdir(d):
            return d
    except Exception:
        pass
    dirs = sorted(glob.glob(os.path.join(p.backup_root, "kanban-lane-*")))
    return dirs[-1] if dirs else None


def rollback(
    p: Paths,
    backup_dir: Optional[str] = None,
    restore_config: bool = False,
    board: Optional[KanbanBoard] = None,
    runner: Optional[Runner] = None,
) -> Tuple[int, List[str]]:
    """Research-report rollback: pause the tick cron, restore board files, re-enable the mirror,
    flag off, reclaim active claims.  The code revert (git) is printed, not run."""
    run = runner or KanbanBoard._default_runner
    bdir = backup_dir or latest_backup(p)
    log: List[str] = []
    res = run(["hermes", "cron", "pause", ORCHESTRATOR_CRON_ID])
    log.append(f"hermes cron pause {ORCHESTRATOR_CRON_ID}: rc={getattr(res, 'returncode', '?')}")
    flag_log = set_flag(p, "off")
    log += flag_log
    if flag_log:
        log.append(flag_commit_hint(p, "off"))
    if bdir:
        bak = lambda n: os.path.join(bdir, n + ".bak-before-factory-61")
        if os.path.exists(bak("kanban.db")) and os.path.exists(p.db):
            _sqlite_copy(bak("kanban.db"), p.db)
            log.append(f"restored {p.db}")
        for name, live in p.other_board_dbs():
            if os.path.exists(bak(name)):
                _sqlite_copy(bak(name), live)
                log.append(f"restored {live}")
        if os.path.exists(bak("board.json")):
            shutil.copy2(bak("board.json"), p.board_json)
            log.append(f"restored {p.board_json}")
        if os.path.exists(bak("config.yaml")):
            same = os.path.exists(p.config) and open(bak("config.yaml"), "rb").read() == open(p.config, "rb").read()
            if same:
                log.append("config.yaml unchanged since the backup (the migration never writes it)")
            elif restore_config:
                shutil.copy2(bak("config.yaml"), p.config)
                log.append(f"restored {p.config}")
            else:
                log.append(f"config.yaml differs from {bak('config.yaml')}; not restored "
                           f"(pass --restore-config to restore it)")
        if os.path.exists(bak("factory-report.sh")):
            shutil.copy2(bak("factory-report.sh"), p.report_hook)
            log.append("restored the live factory-report.sh from the Phase 0 backup")
    else:
        log.append("no backup dir found: board files not restored")
    log += restore_sync(p)
    log.append(sync_status(p))
    board = board or KanbanBoard(board=claim_lane.BOARD, runner=runner)
    for title, t in sorted(board.get_tasks_by_title().items()):
        if title.startswith("factory-") and t.get("status") == "running" and t.get("id"):
            ok = board.reclaim(str(t["id"]), "rollback")
            log.append(f"hermes kanban reclaim {t['id']} --reason rollback ({title}): {'ok' if ok else 'FAILED'}")
    log.append("code: git revert the factory-61 merge (factory-job.sh, orchestrator.py) and re-run ops/install.sh; "
               "with kanban_claim_lane: off the lane code is already inert")
    return 0, log


def _main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="factory.kanban.lane_migrate")
    ap.add_argument("action", choices=("check", "apply", "rollback"))
    ap.add_argument("--hermes-home", default=None)
    ap.add_argument("--repo", default=None)
    ap.add_argument("--backup-root", default=None)
    ap.add_argument("--backup-dir", default=None)
    ap.add_argument("--restore-config", action="store_true")
    a = ap.parse_args(argv)
    p = Paths(a.hermes_home, a.repo, a.backup_root)
    if a.action == "check":
        probs = check(p)
        print("OK: no job in flight, config/profile checks pass" if not probs
              else "NOT READY:\n" + "\n".join(f"  - {x}" for x in probs))
        return 0 if not probs else 2
    if a.action == "apply":
        rc, log = apply(p)
    else:
        rc, log = rollback(p, a.backup_dir, a.restore_config)
    print("\n".join(log))
    return rc


if __name__ == "__main__":
    sys.exit(_main())
