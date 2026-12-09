"""Clear ``jobs/<card>.merge-pending`` for cards that merge in a target repo.

The orchestrator writes ``jobs/<card>.merge-pending`` when ``factory-merge-pr.sh`` exits 0 but
the merge is not yet in the factory repo's ``git log --merges``.  A card whose ``Repo:`` line
names another target (``config/targets.yaml``, e.g. Plumerize) merges in *that* repo, so the
factory log never shows it.  :func:`clear_target_merge_pending` runs early in each tick and, for
those cards only, checks the target checkout's ``origin/<base>`` (or GitHub's PR state), then
writes ``jobs/<card>.merged`` / ``tasks/<card>.done`` in the merge-gate format and renames the
pending marker to ``merge-pending.cleared-<ts>`` (never deletes it).  Factory-repo cards are left
to the existing git-log path.  Any resolve, git or gh error means "not visible" (fail closed).
See docs/design/review-and-merge.md "Merge-pending handling".
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from factory import targets as _targets
from factory.kanban.cards import merge_commit_cards
from factory.learn.lesson_levels import _REPO_LINE_RE, resolve_target_id

Runner = Callable[[List[str]], Any]
PENDING_SUFFIX = ".merge-pending"
HELPER = "orchestrator target-repo merge-pending check (factory/kanban/target_merge.py)"
_PR_NUM_RE = re.compile(r"Merge pull request #(\d+)\b")


def _run(cmd: List[str], runner: Optional[Runner]) -> Tuple[int, str]:
    try:
        if runner is not None:
            res = runner(cmd)
            return int(getattr(res, "returncode", 1)), getattr(res, "stdout", "") or ""
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
        return proc.returncode, proc.stdout or ""
    except Exception:
        return 1, ""


def _config_path() -> Path:
    env = os.environ.get("FACTORY_TARGETS_CONFIG")
    return Path(env) if env else _targets.CONFIG_PATH


def config_default() -> Optional[str]:
    """The default target name, or None when ``targets.yaml`` cannot be read."""
    try:
        return str(_targets._load(_config_path()).get("default") or "")
    except Exception:
        return None


def card_target(card: str, tasks_dir: str,
                default: Optional[str] = None) -> Tuple[Optional[_targets.Target], bool, str]:
    """``(target, is_default, error)`` for *card*'s first ``Repo:`` line.

    Uses :func:`factory.learn.lesson_levels.resolve_target_id` (the one ``Repo:`` parser).
    ``is_default`` is True for the factory repo (no ``Repo:`` line or the default target).
    """
    try:
        with open(os.path.join(tasks_dir, f"{card}.md"), encoding="utf-8", errors="ignore") as fh:
            if not _REPO_LINE_RE.search(fh.read()):
                return None, True, ""  # no Repo: line: the factory repo (no config read needed)
    except OSError:
        return None, True, ""
    cfg = _config_path()
    name = resolve_target_id(card, tasks_dir, str(cfg))
    if name is None:
        return None, False, "Repo: line does not resolve to a configured target"
    try:
        if default is None:
            default = _targets._load(cfg).get("default")
        if name == default:
            return None, True, ""
        target = _targets.resolve(name, card=card, config_path=cfg)
    except (_targets.UnknownTargetError, KeyError, OSError, ValueError) as exc:
        return None, False, f"target resolve failed: {exc}"
    return target, False, ""


def find_target_merge(card: str, target: _targets.Target,
                      runner: Optional[Runner] = None) -> Tuple[Optional[Dict[str, str]], str]:
    """``(merge, error)``: the card's merge on the target's ``origin/<base>``, or None.

    ``merge`` has ``pr_url``, ``merge_commit`` and ``source`` (``git-log`` or ``gh``).
    """
    path = str(target.path)
    if not os.path.isdir(path):
        return None, f"target checkout missing: {path}"
    base = f"origin/{target.base}"
    fetch_rc, _ = _run(["git", "-C", path, "fetch", "--quiet", "origin", target.base], runner)
    errors: List[str] = []
    rc, out = _run(["git", "-C", path, "log", "--merges", "--format=%x1e%H%n%s%n%b", base], runner)
    if rc == 0:
        for rec in out.split("\x1e"):
            sha, _, rest = rec.strip("\n").partition("\n")
            subject, _, body = rest.partition("\n")
            if sha and card in merge_commit_cards(subject, body):
                m = _PR_NUM_RE.search(subject)
                url = f"https://github.com/{target.gh}/pull/{m.group(1)}" if m else ""
                return {"pr_url": url, "merge_commit": sha.strip(), "source": "git-log"}, ""
    else:
        errors.append(f"git log {base} rc={rc}")
    rc, out = _run(["gh", "pr", "list", "--repo", target.gh, "--head", f"card/{card}", "--base", target.base,
                    "--state", "merged", "--json", "number,url,state,mergeCommit", "--limit", "5"], runner)
    if rc != 0:
        errors.append(f"gh pr list rc={rc}")
        return None, "; ".join(errors)
    try:
        prs = json.loads(out or "[]")
    except ValueError:
        errors.append("gh pr list: bad JSON")
        return None, "; ".join(errors)
    for pr in prs if isinstance(prs, list) else []:
        oid = ((pr or {}).get("mergeCommit") or {}).get("oid") or ""
        if (pr or {}).get("state") != "MERGED" or not oid:
            continue
        anc_rc, _ = _run(["git", "-C", path, "merge-base", "--is-ancestor", oid, base], runner)
        # On origin/<base> (rc 0).  When the fetch failed the local base may be stale, so
        # GitHub's MERGED-into-<base> state is accepted.  After a good fetch, a commit that is
        # not an ancestor (rc 1) or not present (rc 128) is not on base: not merged.
        if anc_rc == 0 or fetch_rc != 0:
            return {"pr_url": str(pr.get("url") or ""), "merge_commit": oid, "source": "gh"}, ""
    return None, "; ".join(errors)


def write_merged_markers(card: str, merge: Dict[str, str], jobs_dir: str, tasks_dir: str,
                         base: str = "main") -> None:
    """``jobs/<card>.merged`` + ``tasks/<card>.done`` in the format factory-review-merge-gate.sh writes."""
    mc = merge.get("merge_commit", "")
    when = time.strftime("%Y-%m-%d %H:%M:%S %Z")
    with open(os.path.join(jobs_dir, f"{card}.merged"), "w", encoding="utf-8") as f:
        f.write(f"PR={merge.get('pr_url', '')}\nmerge_commit={mc}\nshort={mc[:7]}\nwhen={when}\n"
                f"helper={HELPER} via {merge.get('source', '')}\n")
    with open(os.path.join(tasks_dir, f"{card}.done"), "w", encoding="utf-8") as f:
        f.write(f"merged {merge.get('pr_url', '')} into {base} at {mc[:7]}\nwhen: {when}\nsee {HELPER}\n")


def rename_pending(pending: str) -> str:
    """Rename the pending marker aside (never delete); returns the new path."""
    dest = f"{pending}.cleared-{time.strftime('%Y%m%d-%H%M%S')}"
    n = 1
    while os.path.exists(dest):
        dest = f"{pending}.cleared-{time.strftime('%Y%m%d-%H%M%S')}-{n}"
        n += 1
    os.rename(pending, dest)
    return dest


def clear_target_merge_pending(
    jobs_dir: str,
    tasks_dir: str,
    runner: Optional[Runner] = None,
    log: Optional[Callable[[str, str, str], None]] = None,
) -> Set[str]:
    """Check every ``jobs/<card>.merge-pending`` of a non-default target card.

    Returns the cards that are merged now (add them to the tick's merged set).  ``log`` gets
    ``(card, action, reason)`` for each decision; errors are logged once per card per call.
    """
    merged: Set[str] = set()
    pendings = sorted(glob.glob(os.path.join(jobs_dir, f"*{PENDING_SUFFIX}")))
    if not pendings:
        return merged
    default = config_default()
    if default is None:
        # No readable targets.yaml: no card can be told apart, so leave every marker as it is
        # (factory cards keep the git-log path; target cards stay pending).  One line per tick.
        print("target merge-pending: targets config unreadable; skipped", file=sys.stderr)
        return merged
    for pending in pendings:
        card = os.path.basename(pending)[: -len(PENDING_SUFFIX)]
        if not card or card.startswith(".") or not os.path.isfile(os.path.join(tasks_dir, f"{card}.md")):
            continue
        target, is_default, err = card_target(card, tasks_dir, default)
        if is_default:
            continue  # factory repo: the existing git-log path handles it, unchanged
        if target is None:
            if log:
                log(card, "merge-pending-error", f"merge still pending: {err} (not marked merged)")
            continue
        try:
            if (os.path.exists(os.path.join(jobs_dir, f"{card}.merged"))
                    or os.path.exists(os.path.join(tasks_dir, f"{card}.done"))):
                dest = rename_pending(pending)
                merged.add(card)
                if log:
                    log(card, "merge-pending-cleared",
                        f"stale merge-pending (already merged); renamed to {os.path.basename(dest)}")
                continue
            merge, err = find_target_merge(card, target, runner)
            if merge is None:
                if err and log:
                    log(card, "merge-pending-error", f"merge still pending in {target.gh}: {err}")
                continue
            # A .merged written without its .done (OSError between the two) still converges: the
            # next tick takes the stale-marker path and renames the marker aside.
            write_merged_markers(card, merge, jobs_dir, tasks_dir, base=target.base)
            dest = rename_pending(pending)
            merged.add(card)
            if log:
                log(card, "merge-pending-cleared",
                    f"merged in {target.gh} at {merge['merge_commit'][:7]} ({merge['source']}); "
                    f"renamed marker to {os.path.basename(dest)}")
        except OSError as exc:
            if log:
                log(card, "merge-pending-error", f"merge still pending: {exc}")
    return merged
