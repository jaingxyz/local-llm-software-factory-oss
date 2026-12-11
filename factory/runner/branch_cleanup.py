"""Delete leftover branches of a finished factory card.

When a card has ``tasks/<card>.done`` (the merge gate also writes
``jobs/<card>.merged``; a hand-written ``.done`` is enough), this module deletes
that card's ``wip/timeout-split/<card>-rN`` snapshot branches and its merged card
branch (``card/<card>``, or ``direct/<name>`` when the card is ``direct-<name>``),
both on the remote and locally.

Safety:
- Never delete a branch for a queued, running, or held card. A leftover
  ``.hold`` on a card that is already ``.done`` does not protect it (timeout-split
  parents keep a hold after the work has landed).
- If queue, waiting, hold, or running state cannot be read, delete nothing.
- Protection is re-read immediately before every delete.
- A WIP snapshot is also kept while any queued, running, or held-unfinished
  card still names it in a ``Base:`` line (timeout-split children start from it).
- ``git fetch --prune`` runs before targets are chosen, so stale remote-tracking
  refs (for example a PR head GitHub already deleted) are not treated as live.
- Never force-push. Remote deletes use ``git push origin --delete``.
- ``card/`` and ``direct/`` branches are removed locally with ``git branch -d``
  (must already be merged into ``origin/main``). WIP snapshots are often not
  ancestors of main; after the SHA is written to the log they are removed
  locally with ``git branch -D``.
- Never delete ``main`` or ``HEAD``, and skip a local branch that is checked
  out in a worktree.
- Every SHA is appended to the log (and fsynced) before the delete.

Invoked after ``factory-review-merge-gate.sh`` writes ``.done``, and on each
``factory-status-reaper.sh`` tick (sweep). Weekly maintenance still only
deletes remote branches that have a merged PR at the exact tip, so it leaves
these snapshots behind.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from factory.maintenance.weekly import ProtectionUnknown, load_protection
from factory.runner.card_base import parse_base
from factory.runner.timeout_split import WIP_PREFIX

Run = Callable[[List[str], Optional[str]], Tuple[int, str, str]]

DEFAULT_LOG = os.path.join("jobs", "branch-cleanup.jsonl")
WIP_BRANCH_RE = re.compile(rf"^{re.escape(WIP_PREFIX)}(.+)-r\d+$")
PROTECTED_NAMES = frozenset({"main", "HEAD", "origin/main"})


def default_run(cmd: List[str], cwd: Optional[str] = None, timeout: int = 120) -> Tuple[int, str, str]:
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0")
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False, timeout=timeout, env=env)
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"{cmd[0]}: timed out"
    except OSError as e:
        return 127, "", f"{cmd[0]}: {e}"


@dataclass
class Report:
    lines: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    deleted_local: List[str] = field(default_factory=list)
    deleted_remote: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    log_path: Optional[str] = None

    def say(self, line: str) -> None:
        self.lines.append(line)

    def skip(self, reason: str, line: str) -> None:
        self.skipped.append(f"{reason}: {line}")
        self.lines.append(f"skip ({reason}): {line}")

    @property
    def exit_code(self) -> int:
        return 1 if self.errors else 0


def finished_cards(jobs_dir: str, tasks_dir: str) -> Set[str]:
    """Cards that have landed: ``tasks/<card>.done``, optionally also ``.merged``."""
    try:
        task_names = os.listdir(tasks_dir)
    except OSError as e:
        raise ProtectionUnknown(f"tasks dir unreadable: {e}") from e
    done = {n[: -len(".done")] for n in task_names if n.endswith(".done") and len(n) > len(".done")}
    return done


def _holds(tasks_dir: str) -> Set[str]:
    try:
        names = os.listdir(tasks_dir)
    except OSError as e:
        raise ProtectionUnknown(f"tasks dir unreadable: {e}") from e
    return {n[: -len(".hold")] for n in names if n.endswith(".hold") and len(n) > len(".hold")}


def live_or_held_unfinished(jobs_dir: str, tasks_dir: str, inbox_dir: str) -> Set[str]:
    """Cards whose branches must not be deleted.

    A leftover ``.hold`` on a card that already has ``.done`` (typical after a
    timeout split) does not protect it. A card that is still queued, waiting,
    or running stays protected even if a ``.done`` marker exists.
    """
    live = load_protection(jobs_dir, tasks_dir, inbox_dir, include_holds=False)
    return live | (_holds(tasks_dir) - finished_cards(jobs_dir, tasks_dir))


def bases_in_use(tasks_dir: str, cards: Set[str]) -> Set[str]:
    """WIP (or other) refs named in a live or held-unfinished card's ``Base:`` line."""
    needed: Set[str] = set()
    for card in cards:
        path = os.path.join(tasks_dir, f"{card}.md")
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        base = parse_base(text)
        if not base or base == "main":
            continue
        if base.startswith("origin/"):
            base = base[len("origin/"):]
        needed.add(base)
    return needed


def _fetch_prune(run: Run, repo: str, remote: str) -> None:
    rc, _, err = run(["git", "-C", repo, "fetch", "--prune", remote], None)
    if rc != 0:
        raise RuntimeError(f"git fetch --prune {remote} failed: {err.strip()[:200]}")


def _remote_ref_missing(err: str) -> bool:
    low = (err or "").lower()
    return any(
        s in low
        for s in (
            "remote ref does not exist",
            "remote ref does not exist",
            "did not match any",
            "doesn't exist",
            "does not exist",
        )
    )


def card_branches(card: str) -> List[str]:
    """Branch names that belong to this card (card branch + possible direct/ alias)."""
    names = [f"card/{card}"]
    if card.startswith("direct-"):
        names.append("direct/" + card[len("direct-"):])
    return names


def wip_branches_for(card: str, ref_names: Sequence[str]) -> List[str]:
    prefix = f"{WIP_PREFIX}{card}-r"
    found = []
    for name in ref_names:
        if name.startswith(prefix) and re.fullmatch(rf"{re.escape(prefix)}\d+", name):
            found.append(name)
    return found


def branches_for_card(card: str, ref_names: Sequence[str]) -> List[str]:
    names = [b for b in card_branches(card) if b in ref_names]
    names.extend(wip_branches_for(card, ref_names))
    # stable unique order
    seen: Set[str] = set()
    out: List[str] = []
    for b in names:
        if b not in seen and b not in PROTECTED_NAMES:
            seen.add(b)
            out.append(b)
    return out


def _refs(run: Run, repo: str, remote: str) -> Dict[str, str]:
    rc, out, err = run(
        ["git", "-C", repo, "for-each-ref", "--format=%(refname) %(objectname)",
         "refs/heads", f"refs/remotes/{remote}"],
        None,
    )
    if rc != 0:
        raise RuntimeError(f"git for-each-ref failed: {err.strip()[:200]}")
    refs: Dict[str, str] = {}
    for line in out.splitlines():
        if " " in line:
            ref, sha = line.split(" ", 1)
            refs[ref] = sha.strip()
    return refs


def _worktree_branches(run: Run, repo: str) -> Set[str]:
    rc, out, err = run(["git", "-C", repo, "worktree", "list", "--porcelain"], None)
    if rc != 0:
        raise RuntimeError(f"git worktree list failed: {err.strip()[:200]}")
    checked: Set[str] = set()
    for line in out.splitlines():
        if line.startswith("branch "):
            b = line[len("branch "):]
            if b.startswith("refs/heads/"):
                b = b[len("refs/heads/"):]
            if b:
                checked.add(b)
    return checked


def _is_ancestor(run: Run, repo: str, sha: str, base: str) -> bool:
    rc, _, _ = run(["git", "-C", repo, "merge-base", "--is-ancestor", sha, base], None)
    return rc == 0


def _unique_content(run: Run, repo: str, sha: str, base: str) -> Optional[bool]:
    """True when *sha* has changes that are not in *base*. None if git could not tell."""
    rc, _, _ = run(["git", "-C", repo, "diff", "--quiet", f"{base}...{sha}"], None)
    if rc == 0:
        return False
    if rc == 1:
        return True
    return None


def _append_log(path: str, record: Dict[str, object]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    line = json.dumps(record, sort_keys=True) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def _short(sha: str) -> str:
    return sha[:12] if sha else ""


def cleanup_card(
    card: str,
    *,
    repo: str,
    jobs_dir: str,
    tasks_dir: str,
    inbox_dir: str,
    run: Optional[Run] = None,
    apply: bool = True,
    remote: str = "origin",
    base: str = "main",
    log_path: Optional[str] = None,
    now: Optional[str] = None,
    report: Optional[Report] = None,
    fetch: bool = True,
) -> Report:
    """Delete this finished card's snapshot and merged card branches."""
    rep = report or Report()
    run = run or default_run
    log_path = log_path or os.path.join(jobs_dir, "branch-cleanup.jsonl")
    rep.log_path = log_path
    when = now or time.strftime("%Y-%m-%d %H:%M:%S %Z")

    if not os.path.isdir(repo):
        rep.skip("no repo", repo)
        return rep
    if card in PROTECTED_NAMES or not card or "/" in card:
        rep.skip("invalid card", card)
        return rep

    done_path = os.path.join(tasks_dir, f"{card}.done")
    if not os.path.exists(done_path):
        rep.skip("not done", card)
        return rep

    try:
        protected = live_or_held_unfinished(jobs_dir, tasks_dir, inbox_dir)
    except ProtectionUnknown as e:
        rep.errors.append(str(e))
        rep.say(f"error: {e}; nothing deleted")
        return rep
    if card in protected:
        rep.skip("protected", f"{card} (queued, running, or held and not done)")
        return rep

    try:
        if fetch:
            _fetch_prune(run, repo, remote)
        refs = _refs(run, repo, remote)
        checked_out = _worktree_branches(run, repo)
        needed_bases = bases_in_use(tasks_dir, protected)
    except RuntimeError as e:
        rep.errors.append(str(e))
        rep.say(f"error: {e}; nothing deleted")
        return rep

    local = {ref[len("refs/heads/"):]: sha for ref, sha in refs.items() if ref.startswith("refs/heads/")}
    remote_refs = {
        ref[len(f"refs/remotes/{remote}/"):]: sha
        for ref, sha in refs.items()
        if ref.startswith(f"refs/remotes/{remote}/")
    }
    names = sorted(set(local) | set(remote_refs))
    targets = branches_for_card(card, names)
    if not targets:
        rep.say(f"{card}: no leftover branches")
        return rep

    origin_base = f"{remote}/{base}"
    if origin_base not in remote_refs and base not in local:
        rep.errors.append(f"missing base {origin_base}")
        rep.say(f"error: missing base {origin_base}; nothing deleted")
        return rep
    base_ref = origin_base if origin_base in remote_refs else base

    for branch in targets:
        # Re-read protection immediately before each delete.
        try:
            protected = live_or_held_unfinished(jobs_dir, tasks_dir, inbox_dir)
        except ProtectionUnknown as e:
            rep.errors.append(str(e))
            rep.say(f"error: {e}; no further deletes")
            return rep
        if card in protected:
            rep.skip("protected", f"{branch} (card {card} became live)")
            continue
        try:
            needed_bases = bases_in_use(tasks_dir, protected)
        except ProtectionUnknown as e:
            rep.errors.append(str(e))
            rep.say(f"error: {e}; no further deletes")
            return rep
        if branch in needed_bases:
            rep.skip("base in use", f"{branch} (named in a live or held-unfinished card Base: line)")
            continue
        if branch in PROTECTED_NAMES:
            rep.skip("reserved", branch)
            continue

        sha = remote_refs.get(branch) or local.get(branch) or ""
        is_wip = bool(WIP_BRANCH_RE.fullmatch(branch))
        is_card_branch = branch in card_branches(card)

        if is_card_branch and sha:
            inherited = _is_ancestor(run, repo, sha, base_ref)
            unique = _unique_content(run, repo, sha, base_ref)
            if unique is None:
                rep.skip("diff failed", f"{branch} ({_short(sha)})")
                continue
            if not inherited and unique:
                rep.skip("not merged", f"{branch} ({_short(sha)})")
                continue

        record = {
            "when": when,
            "card": card,
            "branch": branch,
            "sha": sha,
            "kind": "wip" if is_wip else "card",
            "apply": apply,
            "phase": "pre-delete",
        }

        def log_result(remote_result: str, local_result: str) -> None:
            if not apply:
                return
            follow = dict(record)
            follow["phase"] = "result"
            follow["remote"] = remote_result
            follow["local"] = local_result
            try:
                _append_log(log_path, follow)
            except OSError as e:
                rep.errors.append(f"could not write log: {e}")
                rep.say(f"error: could not write result log ({e})")

        if apply:
            try:
                _append_log(log_path, record)
            except OSError as e:
                rep.errors.append(f"could not write log: {e}")
                rep.say(f"error: could not write log ({e}); no further deletes")
                return rep
        else:
            rep.say(f"would log {branch} sha={sha}")

        remote_result = "absent"
        local_result = "absent"

        if branch in remote_refs:
            if apply:
                rc, _, err = run(["git", "-C", repo, "push", remote, "--delete", branch], None)
                if rc == 0:
                    rep.deleted_remote.append(branch)
                    rep.say(f"deleted remote {remote}/{branch} ({_short(sha)})")
                    remote_result = "deleted"
                elif _remote_ref_missing(err):
                    run(["git", "-C", repo, "update-ref", "-d", f"refs/remotes/{remote}/{branch}"], None)
                    rep.say(f"remote already gone: {remote}/{branch}")
                    remote_result = "already-gone"
                else:
                    rep.skip("git refused", f"remote {branch}: {err.strip()[:160]}")
                    remote_result = "refused"
            else:
                rep.say(f"would delete remote {remote}/{branch} ({_short(sha)})")
                remote_result = "would-delete"

        if branch in local:
            if branch in checked_out:
                rep.skip("checked out", f"local {branch}")
                local_result = "checked-out"
            elif apply:
                flag = "-D" if is_wip else "-d"
                rc, _, err = run(["git", "-C", repo, "branch", flag, branch], None)
                if rc == 0:
                    rep.deleted_local.append(branch)
                    rep.say(f"deleted local {branch} ({_short(sha)})")
                    local_result = "deleted"
                else:
                    rep.skip("git refused", f"local {branch}: {err.strip()[:160]}")
                    local_result = "refused"
            else:
                rep.say(f"would delete local {branch} ({_short(sha)})")
                local_result = "would-delete"

        log_result(remote_result, local_result)

    return rep


def sweep(
    *,
    repo: str,
    jobs_dir: str,
    tasks_dir: str,
    inbox_dir: str,
    run: Optional[Run] = None,
    apply: bool = True,
    remote: str = "origin",
    base: str = "main",
    log_path: Optional[str] = None,
) -> Report:
    """Clean leftover branches for every finished card."""
    rep = Report()
    try:
        cards = sorted(finished_cards(jobs_dir, tasks_dir))
        protected = live_or_held_unfinished(jobs_dir, tasks_dir, inbox_dir)
    except ProtectionUnknown as e:
        rep.errors.append(str(e))
        rep.say(f"error: {e}; nothing deleted")
        return rep
    run = run or default_run
    try:
        # Even a dry-run needs a pruned view so "would delete" is not stale.
        _fetch_prune(run, repo, remote)
    except RuntimeError as e:
        rep.errors.append(str(e))
        rep.say(f"error: {e}; nothing deleted")
        return rep
    for card in cards:
        if card in protected:
            rep.skip("protected", card)
            continue
        cleanup_card(
            card, repo=repo, jobs_dir=jobs_dir, tasks_dir=tasks_dir, inbox_dir=inbox_dir,
            run=run, apply=apply, remote=remote, base=base, log_path=log_path, report=rep,
            fetch=False,
        )
    if not cards:
        rep.say("no finished cards")
    return rep


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Delete leftover branches of a finished factory card.")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--jobs-dir", default=os.path.expanduser("~/.hermes/handoffs/jobs"))
    ap.add_argument("--tasks-dir", default=os.path.expanduser("~/.hermes/handoffs/tasks"))
    ap.add_argument("--inbox-dir", default=os.path.expanduser("~/.hermes/handoffs/inbox"))
    ap.add_argument("--card", default="", help="clean this finished card only")
    ap.add_argument("--sweep", action="store_true", help="clean every finished card")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--base", default="main")
    ap.add_argument("--log", default="", help="SHA log path (default: <jobs-dir>/branch-cleanup.jsonl)")
    args = ap.parse_args(argv)
    if not args.card and not args.sweep:
        print("usage: --card CARD or --sweep", file=sys.stderr)
        return 2
    log_path = args.log or os.path.join(args.jobs_dir, "branch-cleanup.jsonl")
    kwargs = dict(
        repo=args.repo, jobs_dir=args.jobs_dir, tasks_dir=args.tasks_dir,
        inbox_dir=args.inbox_dir, apply=not args.dry_run, remote=args.remote,
        base=args.base, log_path=log_path,
    )
    if args.sweep:
        rep = sweep(**kwargs)
    else:
        rep = cleanup_card(args.card, **kwargs)
    for line in rep.lines:
        print(line)
    return rep.exit_code


if __name__ == "__main__":
    sys.exit(main())
