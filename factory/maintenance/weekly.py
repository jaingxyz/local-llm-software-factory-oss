"""Weekly branch/worktree maintenance for the factory repo (factory-139-weekly-maintenance-a).

Run by the ``factory-weekly-maintenance`` Hermes cron (``0 4 * * 0``, Sunday 04:00, no agent; installed
by ``setup_weekly_maintenance_cron`` in ops/install.sh) through scripts/factory-weekly-maintenance.sh.
The cron passes no flags, so it only REPORTS (dry-run). Pruning needs a manual
``python -m factory.maintenance.weekly --apply``.
TODO(factory-139-weekly-maintenance-b or a follow-up): decide whether the cron itself may apply.

One pass, in this order:

1. Take the ``jobs/weekly-maintenance.lock.d`` lock (dry-run and apply). Held => "skipped: lock held",
   nothing deleted, exit 0.
2. Snapshot local branches, ``origin`` remote-tracking refs and worktrees BEFORE any fetch, and write it
   to a new backup file (``jobs/weekly-maintenance/backup-<ts>-<pid>-<rand>.txt``, exclusive-create,
   fsynced; never overwrites an earlier one). No backup => nothing deleted, exit 1.
3. ``git fetch --prune`` (dry-run: ``git fetch --prune --dry-run``, which changes no ref).
4. Card protection: cards in the inbox queue / ``waiting.json``, held cards (``tasks/<card>.hold``) and
   running cards (``jobs/<card>.rN.status`` saying running, or a ``.started`` / ``.state`` marker without
   ``.merged`` / ``.done``). If any of that cannot be read the pass fails closed: no worktree or branch
   (local or remote) is deleted. Protection is re-read right before every delete.
5. Worktrees whose HEAD is merged into ``origin/main`` and whose tree is clean (ignored files count as
   dirty) are removed with ``git worktree remove`` (never ``--force``), then ``git worktree prune``.
6. Local branches merged into ``origin/main`` are deleted with ``git branch -d`` (never ``-D``); never
   ``main``, ``HEAD``, the checked-out branch or a branch still checked out in a worktree, and only when
   the backup lists the branch at the same commit.
7. Remote branches: one ``gh pr list --state all`` call. A remote branch is deleted (``git push origin
   --delete``, never forced) only when a non-cross-repo PR for it MERGED at exactly the commit the
   pre-fetch backup recorded and no PR for it is open. A branch that appeared during the fetch is not in
   the backup and is skipped. ``gh`` failure => "remote section unavailable", local sections still run.

Fail-closed skips exit 0; only real errors (snapshot or backup failure) exit 1.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

HANDOFFS = os.path.expanduser("~/.hermes/handoffs")
LOCK_DIRNAME = "weekly-maintenance.lock.d"
BACKUP_DIRNAME = "weekly-maintenance"
LOCK_STALE_S = 6 * 3600
PR_FIELDS = "headRefName,headRefOid,state,isCrossRepository"

Run = Callable[[List[str], Optional[str]], Tuple[int, str, str]]


def default_run(cmd: List[str], cwd: Optional[str] = None, timeout: int = 600) -> Tuple[int, str, str]:
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0")
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False, timeout=timeout, env=env)
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"{cmd[0]}: timed out"
    except OSError as e:
        return 127, "", f"{cmd[0]}: {e}"


def _real_gh(args: List[str], cwd: Optional[str]) -> Tuple[int, str, str]:
    """The real GitHub CLI. Only the CLI entry point uses it; callers and tests inject their own."""
    return default_run(["gh", *args], cwd)


class ProtectionUnknown(Exception):
    """Queue, waiting, held or running state could not be read: delete nothing."""


@dataclass
class Report:
    apply: bool
    lines: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    backup: Optional[str] = None
    removed_worktrees: List[str] = field(default_factory=list)
    deleted_branches: List[str] = field(default_factory=list)
    deleted_remote: List[str] = field(default_factory=list)
    skips: Dict[str, int] = field(default_factory=dict)

    def say(self, line: str) -> None:
        self.lines.append(line)

    def skip(self, kind: str, line: str) -> None:
        self.skips[kind] = self.skips.get(kind, 0) + 1
        self.lines.append(f"skip ({kind}): {line}")

    @property
    def exit_code(self) -> int:
        return 1 if self.errors else 0


class _Lock:
    def __init__(self, jobs_dir: str):
        self.path = os.path.join(jobs_dir, LOCK_DIRNAME)
        self.held = False

    def __enter__(self) -> "_Lock":
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        try:
            os.mkdir(self.path)
            self.held = True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(self.path) > LOCK_STALE_S:
                    shutil.rmtree(self.path, ignore_errors=True)
                    os.mkdir(self.path)
                    self.held = True
            except OSError:
                pass
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.held:
            shutil.rmtree(self.path, ignore_errors=True)


# ---------------------------------------------------------------- protection state

def load_protection(jobs_dir: str, tasks_dir: str, inbox_dir: str, include_holds: bool = True) -> Set[str]:
    """Cards whose worktrees/branches must not be touched. Raises ProtectionUnknown when unsure.

    ``include_holds=False`` returns only queued, waiting, or running cards so a
    leftover timeout-split ``.hold`` on a finished card can be ignored by
    finished-card branch cleanup.
    """
    cards: Set[str] = set()
    state_dir = os.path.join(inbox_dir, "state")
    if not os.path.isdir(state_dir):
        raise ProtectionUnknown(f"inbox state dir missing: {state_dir}")
    for name in ("queue.json", "waiting.json"):
        path = os.path.join(state_dir, name)
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            raise ProtectionUnknown(f"{name} unreadable: {e}") from e
        if not isinstance(data, dict):
            raise ProtectionUnknown(f"{name} is not an object")
        if name == "queue.json":
            entries = data.get("cards", [])
            if not isinstance(entries, list):
                raise ProtectionUnknown("queue.json cards is not a list")
            for e in entries:
                if not isinstance(e, dict) or not isinstance(e.get("card"), str):
                    raise ProtectionUnknown("queue.json has a malformed entry")
                cards.add(e["card"])
        else:
            cards.update(str(k) for k in data)
    try:
        task_names = os.listdir(tasks_dir)
    except OSError as e:
        raise ProtectionUnknown(f"tasks dir unreadable: {e}") from e
    if include_holds:
        cards.update(n[: -len(".hold")] for n in task_names if n.endswith(".hold") and len(n) > len(".hold"))
    done = {n[: -len(".done")] for n in task_names if n.endswith(".done")}
    try:
        job_names = os.listdir(jobs_dir)
    except OSError as e:
        raise ProtectionUnknown(f"jobs dir unreadable: {e}") from e
    finished = done | {n[: -len(".merged")] for n in job_names if n.endswith(".merged")}
    for n in job_names:
        m = re.fullmatch(r"(.+)\.r\d+\.status", n)
        if m:
            try:
                with open(os.path.join(jobs_dir, n), encoding="utf-8", errors="replace") as f:
                    first = f.readline()
            except OSError as e:
                raise ProtectionUnknown(f"{n} unreadable: {e}") from e
            if first.startswith(("running", "failed engine=")):
                cards.add(m.group(1))
            continue
        m = re.fullmatch(r"(.+)\.(started|state)", n)
        if m and m.group(1) not in finished:
            cards.add(m.group(1))
    return cards


def card_of_branch(branch: str) -> str:
    return branch[len("card/"):] if branch.startswith("card/") else branch


# ---------------------------------------------------------------- git state

def _refs(run: Run, repo: str, remote: str) -> Dict[str, str]:
    rc, out, err = run(["git", "-C", repo, "for-each-ref", "--format=%(refname) %(objectname)",
                        "refs/heads", f"refs/remotes/{remote}"], None)
    if rc != 0:
        raise RuntimeError(f"git for-each-ref failed: {err.strip()[:200]}")
    refs: Dict[str, str] = {}
    for line in out.splitlines():
        if " " in line:
            ref, sha = line.split(" ", 1)
            refs[ref] = sha.strip()
    return refs


def _worktrees(run: Run, repo: str) -> List[Dict[str, Any]]:
    rc, out, err = run(["git", "-C", repo, "worktree", "list", "--porcelain"], None)
    if rc != 0:
        raise RuntimeError(f"git worktree list failed: {err.strip()[:200]}")
    wts: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            cur = {"path": line[len("worktree "):], "head": "", "branch": "", "flags": set()}
            wts.append(cur)
        elif cur is None:
            continue
        elif line.startswith("HEAD "):
            cur["head"] = line[5:].strip()
        elif line.startswith("branch "):
            b = line[7:].strip()
            cur["branch"] = b[len("refs/heads/"):] if b.startswith("refs/heads/") else b
        elif line.strip():
            cur["flags"].add(line.split(" ", 1)[0])
    return wts


def write_backup(jobs_dir: str, repo: str, refs: Dict[str, str], wts: List[Dict[str, Any]], apply: bool) -> str:
    """Write the pre-fetch snapshot to a new, uniquely named file and fsync it. Raises OSError."""
    d = os.path.join(jobs_dir, BACKUP_DIRNAME)
    os.makedirs(d, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(d, f"backup-{stamp}-{os.getpid()}-{secrets.token_hex(4)}.txt")
    lines = [f"# factory weekly maintenance backup {stamp} mode={'apply' if apply else 'dry-run'} repo={repo}",
             "# restore: branch -> git branch <name> <sha>; remote -> git push origin <sha>:refs/heads/<name>;",
             "#          worktree -> git worktree add <path> <branch>"]
    for ref, sha in sorted(refs.items()):
        if ref.startswith("refs/heads/"):
            lines.append(f"branch {ref[len('refs/heads/'):]} {sha}")
        else:
            lines.append(f"remote-tracking {ref} {sha}")
    for wt in wts:
        lines.append(f"worktree {wt['path']} {wt['branch'] or '-'} {wt['head'] or '-'}")
    data = ("\n".join(lines) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    dfd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    return path


def _merged(run: Run, repo: str, sha: str, base_ref: str) -> bool:
    return bool(sha) and run(["git", "-C", repo, "merge-base", "--is-ancestor", sha, base_ref], None)[0] == 0


# ---------------------------------------------------------------- the pass

class _Guard:
    """Re-reads protection right before each delete; once it is unknown, nothing more is deleted."""

    def __init__(self, rep: Report, jobs_dir: str, tasks_dir: str, inbox_dir: str):
        self.rep, self.args, self.stopped = rep, (jobs_dir, tasks_dir, inbox_dir), False

    def ok(self, cards: List[str], what: str) -> bool:
        if self.stopped:
            return False
        try:
            prot = load_protection(*self.args)
        except ProtectionUnknown as e:
            self.stopped = True
            self.rep.skip("running state unknown", f"{e}; no further deletes")
            return False
        hit = [c for c in cards if c in prot]
        if hit:
            self.rep.skip("protected", f"{what} (card {hit[0]} became queued/held/running)")
            return False
        return True


def run_pass(repo: str, jobs_dir: str, tasks_dir: str, inbox_dir: str, *, apply: bool = False,
             run: Optional[Run] = None, gh: Optional[Run] = None, base: str = "main",
             remote: str = "origin", after: Optional[Callable[[Report], Any]] = None) -> Report:
    """``after`` (the -b housekeeping: rotation, audit, status) runs under the same lock after the prune."""
    run = run or default_run
    if gh is None:
        raise ValueError("gh runner is required (the CLI passes the real one)")
    rep = Report(apply=apply)
    rep.say(f"factory weekly maintenance: mode={'apply' if apply else 'dry-run'}")
    if not apply:
        rep.say("dry-run: reports only; nothing is deleted. Pruning needs a manual --apply.")
    with _Lock(jobs_dir) as lock:
        if not lock.held:
            rep.say("skipped: lock held")
            return rep
        _prune(rep, repo, jobs_dir, tasks_dir, inbox_dir, apply, run, gh, base, remote)
        if after is not None:
            try:
                after(rep)
            except Exception as e:  # keep the prune report; record the housekeeping failure
                rep.errors.append(f"housekeeping failed: {e}")
                rep.say(f"housekeeping failed: {e}")
        try:
            from factory.targets_repo_settings import ensure_target_repo_settings
            for rec in ensure_target_repo_settings(jobs_dir, tasks_dir, run=gh):
                rep.say(f"target-repo-settings: {rec['slug']} {rec['decision']} ({rec['reason']})")
        except Exception as e:  # never abort the pass
            rep.errors.append(f"target-repo-settings failed: {e}")
            rep.say(f"target-repo-settings failed: {e}")
    return rep


def _prune(rep: Report, repo: str, jobs_dir: str, tasks_dir: str, inbox_dir: str, apply: bool, run: Run,
           gh: Run, base: str, remote: str) -> None:
    try:
        pre = _refs(run, repo, remote)
        wts = _worktrees(run, repo)
    except RuntimeError as e:
        rep.errors.append(str(e))
        rep.say(f"error: {e}; nothing deleted")
        return
    try:
        rep.backup = write_backup(jobs_dir, repo, pre, wts, apply)
    except OSError as e:
        rep.errors.append(f"backup failed: {e}")
        rep.say(f"error: backup could not be written ({e}); nothing deleted")
        return
    rep.say(f"backup: {rep.backup}")
    _fetch(rep, run, repo, remote, apply)
    fetch_ok = not any(line.startswith("fetch failed") for line in rep.lines)
    try:
        post = _refs(run, repo, remote)
    except RuntimeError as e:
        rep.errors.append(str(e))
        rep.say(f"error: {e}; nothing deleted")
        return
    try:
        prot = load_protection(jobs_dir, tasks_dir, inbox_dir)
    except ProtectionUnknown as e:
        rep.skip("running state unknown", f"{e}; no worktree or branch deleted")
        _summary(rep)
        return
    guard = _Guard(rep, jobs_dir, tasks_dir, inbox_dir)
    _local(rep, run, repo, wts, pre, post, prot, guard, apply, base, remote)
    if fetch_ok:
        _remote(rep, run, gh, repo, pre, post if apply else pre, prot, guard, apply, base, remote)
    else:
        rep.say("remote section unavailable (fetch failed)")
    _summary(rep)


def _fetch(rep: Report, run: Run, repo: str, remote: str, apply: bool) -> None:
    # followRemoteHEAD=never: git >= 2.48 would otherwise create refs/remotes/<remote>/HEAD even on --dry-run.
    git_c = ["git", "-C", repo, "-c", f"remote.{remote}.followRemoteHEAD=never"]
    cmd = git_c + (["fetch", "--prune", remote] if apply else ["fetch", "--prune", "--dry-run", remote])
    rc, out, err = run(cmd, None)
    if rc != 0:
        rep.say(f"fetch failed: {err.strip()[:200]}")
        return
    pruned = [ln.split("->", 1)[-1].strip() for ln in (out + err).splitlines() if "[deleted]" in ln]
    for ref in pruned:
        rep.say(f"{'pruned' if apply else 'would prune'} remote-tracking {ref}")


def _local(rep: Report, run: Run, repo: str, wts: List[Dict[str, Any]], pre: Dict[str, str],
           post: Dict[str, str], prot: Set[str], guard: _Guard, apply: bool, base: str, remote: str) -> None:
    base_ref = f"refs/remotes/{remote}/{base}"
    if base_ref not in post:
        rep.say(f"local section skipped: {base_ref} not found")
        return
    main_wt, others = (wts[0], wts[1:]) if wts else ({"branch": "", "path": repo}, [])
    kept = list(others)
    for wt in others:
        path, branch = wt["path"], wt["branch"]
        cards = [os.path.basename(path.rstrip("/"))] + ([card_of_branch(branch)] if branch else [])
        if "prunable" in wt["flags"]:
            rep.say(f"worktree {path}: missing on disk (left to git worktree prune)")
            continue
        if "locked" in wt["flags"]:
            rep.skip("locked", f"worktree {path}")
            continue
        if any(c in prot for c in cards):
            rep.skip("protected", f"worktree {path} (queued/waiting/held/running card)")
            continue
        if not branch:
            rep.skip("detached", f"worktree {path}")
            continue
        if not _merged(run, repo, wt["head"], base_ref):
            rep.skip("not merged", f"worktree {path} ({branch})")
            continue
        rc, out, _ = run(["git", "-C", path, "status", "--porcelain", "--ignored", "--untracked-files=all"], None)
        if rc != 0:
            rep.skip("status failed", f"worktree {path}")
            continue
        entries = [ln for ln in out.splitlines() if ln.strip()]
        if entries and all(ln.startswith("!!") for ln in entries):
            rep.skip("dirty (ignored only)", f"worktree {path}")
            continue
        if entries:
            rep.skip("dirty", f"worktree {path}")
            continue
        if not apply:
            rep.say(f"would remove worktree {path} ({branch})")
            kept.remove(wt)
            continue
        if not guard.ok(cards, f"worktree {path}"):
            continue
        rc, _, err = run(["git", "-C", repo, "worktree", "remove", path], None)
        if rc == 0:
            rep.removed_worktrees.append(path)
            rep.say(f"removed worktree {path} ({branch})")
            kept.remove(wt)
        else:
            rep.skip("git refused", f"worktree {path}: {err.strip()[:160]}")
    if apply:
        run(["git", "-C", repo, "worktree", "prune"], None)
        rep.say("ran git worktree prune")
    else:
        rc, out, err = run(["git", "-C", repo, "worktree", "prune", "--dry-run", "--verbose"], None)
        for ln in (out + err).splitlines():
            if ln.strip():
                rep.say(f"would prune worktree record: {ln.strip()}")
    checked_out = {wt["branch"] for wt in kept if wt["branch"]}
    wt_cards = {wt["branch"]: os.path.basename(wt["path"].rstrip("/")) for wt in others if wt["branch"]}
    for ref, sha in sorted(post.items()):
        if not ref.startswith("refs/heads/"):
            continue
        b = ref[len("refs/heads/"):]
        if b in (base, "HEAD") or b == main_wt["branch"]:
            continue
        if b in checked_out:
            rep.skip("checked out", f"branch {b}")
            continue
        cards = [card_of_branch(b)] + ([wt_cards[b]] if b in wt_cards else [])
        if any(c in prot for c in cards):
            rep.skip("protected", f"branch {b} (queued/waiting/held/running card)")
            continue
        if pre.get(ref) != sha:
            rep.skip("not in backup", f"branch {b}")
            continue
        if not _merged(run, repo, sha, base_ref):
            rep.skip("not merged", f"branch {b}")
            continue
        if not apply:
            rep.say(f"would delete branch {b} ({sha[:12]})")
            continue
        if not guard.ok(cards, f"branch {b}"):
            continue
        rc, _, err = run(["git", "-C", repo, "branch", "-d", b], None)
        if rc == 0:
            rep.deleted_branches.append(b)
            rep.say(f"deleted branch {b} ({sha[:12]})")
        else:
            rep.skip("git refused", f"branch {b}: {err.strip()[:160]}")


def _remote(rep: Report, run: Run, gh: Run, repo: str, pre: Dict[str, str], post: Dict[str, str],
            prot: Set[str], guard: _Guard, apply: bool, base: str, remote: str) -> None:
    rc, out, err = gh(["pr", "list", "--state", "all", "--json", PR_FIELDS, "--limit", "1000"], repo)
    try:
        prs = json.loads(out) if rc == 0 else None
    except ValueError:
        prs = None
    if not isinstance(prs, list):
        rep.say(f"remote section unavailable (gh pr list rc={rc}: {(err or out).strip()[:160]})")
        return
    by_head: Dict[str, List[Dict[str, Any]]] = {}
    for p in prs:
        if isinstance(p, dict) and not p.get("isCrossRepository") and isinstance(p.get("headRefName"), str):
            by_head.setdefault(p["headRefName"], []).append(p)
    prefix = f"refs/remotes/{remote}/"
    for ref, sha in sorted(post.items()):
        if not ref.startswith(prefix):
            continue
        b = ref[len(prefix):]
        if b in (base, "HEAD"):
            continue
        if pre.get(ref) != sha:
            rep.skip("not in backup", f"remote branch {b} (appeared or moved during fetch)")
            continue
        cards = [card_of_branch(b)]
        if any(c in prot for c in cards):
            rep.skip("protected", f"remote branch {b}")
            continue
        ps = by_head.get(b, [])
        if not ps:
            rep.skip("not a PR branch", f"remote branch {b}")
            continue
        if any(p.get("state") == "OPEN" for p in ps):
            rep.skip("PR open", f"remote branch {b}")
            continue
        if not any(p.get("state") == "MERGED" and p.get("headRefOid") == sha for p in ps):
            rep.skip("PR not merged", f"remote branch {b} (no merged PR at {sha[:12]})")
            continue
        if not apply:
            rep.say(f"would delete remote branch {remote}/{b} ({sha[:12]})")
            continue
        if not guard.ok(cards, f"remote branch {b}"):
            continue
        rc, _, err = run(["git", "-C", repo, "push", remote, "--delete", b], None)
        if rc == 0:
            rep.deleted_remote.append(b)
            rep.say(f"deleted remote branch {remote}/{b} ({sha[:12]})")
        else:
            rep.skip("git refused", f"remote branch {b}: {err.strip()[:160]}")


def _summary(rep: Report) -> None:
    rep.say(f"dirty (ignored only): {rep.skips.get('dirty (ignored only)', 0)}")
    counts = ", ".join(f"{k}={v}" for k, v in sorted(rep.skips.items())) or "none"
    rep.say(f"summary: removed worktrees={len(rep.removed_worktrees)} deleted branches={len(rep.deleted_branches)} "
            f"deleted remote branches={len(rep.deleted_remote)}; skips: {counts}")


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m factory.maintenance.weekly",
                                description="Weekly branch/worktree prune (dry-run unless --apply).")
    p.add_argument("--apply", action="store_true", help="delete (after writing the backup); default is dry-run")
    p.add_argument("--repo", default=os.path.expanduser("~/code/local-llm-software-factory"))
    p.add_argument("--jobs-dir", default=os.path.join(HANDOFFS, "jobs"))
    p.add_argument("--tasks-dir", default=os.path.join(HANDOFFS, "tasks"))
    p.add_argument("--inbox-dir", default=os.path.join(HANDOFFS, "inbox"))
    p.add_argument("--base", default="main")
    p.add_argument("--remote", default="origin")
    p.add_argument("--backups-dir", default=os.path.expanduser("~/factory-backups"))
    p.add_argument("--no-housekeeping", action="store_true",
                   help="only the branch/worktree prune (skip rotation, audit and status)")
    a = p.parse_args(argv)
    # CARDS_DIR overrides where a dependency-audit follow-up card is written (and the release validated).
    tasks_dir = os.environ.get("CARDS_DIR") or a.tasks_dir
    after = None
    if not a.no_housekeeping:
        from factory.maintenance import housekeeping

        # Lessons (state/learn/lessons.json, factory/learn/lessons.py) and skills: a log named there is kept.
        keep_refs = [os.path.join(a.repo, "state", "learn"), os.path.expanduser("~/.hermes/skills"),
                     os.path.join(a.repo, "skills")]

        def after(rep: Report) -> None:
            housekeeping.run_housekeeping(rep, repo=a.repo, jobs_dir=a.jobs_dir, tasks_dir=tasks_dir,
                                          inbox_dir=a.inbox_dir, backups_dir=a.backups_dir,
                                          keep_ref_dirs=keep_refs, apply=a.apply)
    rep = run_pass(a.repo, a.jobs_dir, tasks_dir, a.inbox_dir, apply=a.apply, gh=_real_gh,
                   base=a.base, remote=a.remote, after=after)
    stamp = time.strftime("%F %T")
    for line in rep.lines:
        print(f"[{stamp}] {line}")
    return rep.exit_code


if __name__ == "__main__":
    sys.exit(main())
