"""Publish retrier (factory-94): push, open missing PRs and merge pending-publish cards.

Run by the ``factory-publish-retry`` Hermes cron (ops/hermes/factory-publish-retry.sh, every 10m; a
Hermes cron so gh gets the desktop keychain credentials, like factory-merge-pr.sh).  One pass:

1. Probe GitHub (``gh api repos/<slug> --jq .visibility``).  Unavailable => record the outage (one
   ping per outage, factory/publish/github.py) and stop.  Reachable but not ``private`` => refuse to
   publish anything (same guard as factory-job.sh) and stop.  Reachable => record recovery.
2. For each ``<card>.pending-publish`` marker in queue order (inbox queue.json, then oldest marker):
   already merged -> clear; push ``card/<card>`` unless the remote already has that commit; reuse the
   open PR or open one (a merged PR for the same head commit counts as merged: local main is
   fast-forwarded and ``<card>.merged`` written); if the card's latest round is approved, run
   factory-merge-pr.sh (all factory-71 gates still apply) -- only while ``kanban_orchestrator`` is on
   (the orchestrator is the only automatic merger; flag off => push + PR, then ``merge-deferred`` with the
   marker kept, so a paused factory never merges by cron).  Exit 75 there = GitHub went away again:
   keep the marker, stop.  Any other merge refusal: ``tasks/<card>.failed`` ("merge failed"), marker
   cleared (factory-merge-pr.sh already sent the needs-action).  Not approved: published, marker
   cleared; its next round runs as usual.
3. A GitHub-unavailable failure on any card stops the pass (later cards keep their markers).

Idempotent: every step checks remote/PR state first, so re-running after a partial pass or after
success does nothing new.  A directory lock keeps passes from overlapping.
"""
from __future__ import annotations

import os
import shutil
import re
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from factory.publish import github, markers

REPO_SLUG = "jaingxyz/local-llm-software-factory"
LOCK_DIRNAME = "publish-retry.lock.d"
LOCK_STALE_S = 2 * 3600
DEFAULT_MAX_MERGES = 3

Run = Callable[[List[str], Optional[str]], Tuple[int, str, str]]


def default_run(cmd: List[str], cwd: Optional[str] = None, timeout: int = 3000) -> Tuple[int, str, str]:
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0")
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False, timeout=timeout, env=env)
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"{cmd[0]}: operation timed out"
    except OSError as e:
        return 127, "", f"{cmd[0]}: {e}"


def _latest_tests_log(jobs_dir: str, card: str) -> str:
    pat = re.compile(rf"{re.escape(card)}\.r(\d+)\.tests\.log")
    found = [(int(m.group(1)), n) for n in (os.listdir(jobs_dir) if os.path.isdir(jobs_dir) else [])
             if (m := pat.fullmatch(n))]
    return os.path.join(jobs_dir, max(found)[1]) if found else ""


def _standalone_pr(card: str, *, repo_dir: str, base: str, jobs_dir: str, tasks_dir: str, run: Run,
                   wt_root: Optional[str] = None) -> Tuple[str, str]:
    """Standalone PR title/body (factory-141): the engine's PR_TITLE/PR_BODY.md from the card worktree
    when they pass the checker, else the template from the spec, diff stat and latest round's test log."""
    from factory import pr_description as prd

    wt = os.path.join(wt_root or os.path.join(os.path.dirname(os.path.abspath(repo_dir)), "factory-wt"), card)
    rc, stat, _ = run(["git", "-C", repo_dir, "diff", "--stat", f"{base}...card/{card}"], None)
    title, body, _src = prd.build(card, prd.read_text(os.path.join(tasks_dir, f"{card}.md")), stat if rc == 0 else "",
                                  prd.tests_line_from_log(prd.read_text(_latest_tests_log(jobs_dir, card))),
                                  prd.read_text(os.path.join(wt, "PR_TITLE")), prd.read_text(os.path.join(wt, "PR_BODY.md")))
    return title, body


def _merge_bin() -> str:
    b = os.path.expanduser("~/.hermes/bin/factory-merge-pr.sh")
    return b if os.path.exists(b) else "factory-merge-pr.sh"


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


def _queue_cards(inbox_dir: Optional[str]) -> List[str]:
    if not inbox_dir:
        return []
    try:
        from factory.inbox import processor

        return [e["card"] for e in processor.load_queue(inbox_dir)]
    except Exception:  # noqa: BLE001 - order is best effort
        return []


class _Unavailable(Exception):
    def __init__(self, kind: str, text: str, stage: str):
        super().__init__(text)
        self.kind, self.text, self.stage = kind, text, stage


class _CardError(Exception):
    pass


def _check(res: Tuple[int, str, str], stage: str) -> str:
    rc, out, err = res
    if rc == 0:
        return out
    kind = github.classify(f"{err}\n{out}")
    if kind:
        raise _Unavailable(kind, err or out, stage)
    raise _CardError(f"{stage} failed rc={rc}: {github.redact(err or out)}")


def _sync_main(repo_dir: str, base: str, run: Run) -> None:
    """Fast-forward local ``base`` to origin (same rules as factory-merge-pr.sh); best effort."""
    _check(run(["git", "-C", repo_dir, "fetch", "-q", "origin", base], None), "fetch")
    rc, cur, _ = run(["git", "-C", repo_dir, "rev-parse", "--abbrev-ref", "HEAD"], None)
    if rc == 0 and cur.strip() == base:
        run(["git", "-C", repo_dir, "merge", "-q", "--ff-only", f"origin/{base}"], None)
    else:
        run(["git", "-C", repo_dir, "fetch", "-q", "origin", f"{base}:{base}"], None)


def _merged_now(repo_dir: str, base: str, card: str) -> bool:
    from factory.kanban.cards import get_merged_cards_from_git, is_dep_merged

    return is_dep_merged(card, get_merged_cards_from_git(repo_dir, ref=base))


def _orchestrator_on(flags_path: Optional[str] = None) -> bool:
    """Auto-merge follows the ``kanban_orchestrator`` flag; unreadable flag => off (fail closed)."""
    try:
        from factory.kanban.orchestrator import is_kanban_orchestrator_enabled

        return is_kanban_orchestrator_enabled(flags_path)
    except Exception:  # noqa: BLE001
        return False


def _write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def publish_card(card: str, *, jobs_dir: str, tasks_dir: str, repo_dir: str, base: str, run: Run,
                 merge_bin: str, merged_cards: set, allow_merge: bool) -> str:
    """Publish one card.  Returns an outcome string; raises _Unavailable / _CardError."""
    from factory.kanban.cards import derive_card_state, is_dep_merged

    if is_dep_merged(card, merged_cards) or os.path.exists(os.path.join(jobs_dir, f"{card}.merged")):
        markers.remove(jobs_dir, card, "already merged")
        return "already-merged"
    branch = f"card/{card}"
    rc, local, _ = run(["git", "-C", repo_dir, "rev-parse", "--verify", "-q", f"refs/heads/{branch}"], None)
    local = local.strip()
    if rc != 0 or not local:
        raise _CardError(f"no local branch {branch}")

    # 1. push (skip when origin already has this exact commit)
    remote_out = _check(run(["git", "-C", repo_dir, "ls-remote", "origin", f"refs/heads/{branch}"], None), "push")
    remote = remote_out.split()[0] if remote_out.split() else ""
    if remote != local:
        _check(run(["git", "-C", repo_dir, "push", "-q", "origin", f"{branch}:refs/heads/{branch}"], None), "push")
        markers.log(jobs_dir, f"{card} pushed {branch} {local[:7]}")

    # 2. PR: reuse the open one; a merged PR for this head means the card is already merged
    pr = _check(run(["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "url",
                     "--jq", ".[0].url"], repo_dir), "pr").strip()
    if not pr:
        mhead = _check(run(["gh", "pr", "list", "--head", branch, "--state", "merged", "--json", "headRefOid",
                            "--jq", ".[0].headRefOid"], repo_dir), "pr").strip()
        if mhead and mhead == local:
            _sync_main(repo_dir, base, run)
            _write_text(os.path.join(jobs_dir, f"{card}.merged"),
                        f"merged {time.strftime('%F %T')} (found merged PR; publish retrier)\n")
            markers.remove(jobs_dir, card, "PR already merged")
            return "already-merged"
        # factory-141: standalone title/body; fall back to a deterministic template if the builder wrote no artifacts
        title, body = _standalone_pr(card, repo_dir=repo_dir, base=base, jobs_dir=jobs_dir, tasks_dir=tasks_dir,
                                     run=run)
        out = _check(run(["gh", "pr", "create", "--base", base, "--head", branch, "--title", title,
                          "--body", body], repo_dir), "pr")
        pr = next((w for w in out.split() if "/pull/" in w), "")
        markers.log(jobs_dir, f"{card} opened PR {pr or '?'}")
    markers.set_field(jobs_dir, card, "pr", pr)

    # 3. merge (approved cards only; factory-merge-pr.sh applies every factory-71 gate)
    state = derive_card_state(card, tasks_dir, jobs_dir, merged_cards)[0]
    if state != "approved":
        markers.remove(jobs_dir, card, f"published (state={state}; no merge)")
        return "published"
    if os.path.exists(os.path.join(jobs_dir, f"{card}.merge-pending")):
        markers.remove(jobs_dir, card, "merge already pending")
        return "merge-pending"
    if not allow_merge:
        markers.set_field(jobs_dir, card, "stage", "merge")
        return "merge-deferred"
    markers.set_field(jobs_dir, card, "stage", "merge")
    rc, out, err = run([merge_bin, card], None)
    if rc == github.EXIT_GITHUB_UNAVAILABLE:
        d = markers.read(jobs_dir, card) or {}
        raise _Unavailable(d.get("kind") or "unknown", d.get("reason") or "factory-merge-pr.sh exit 75", "merge")
    if rc == 0:
        if _merged_now(repo_dir, base, card):
            _write_text(os.path.join(jobs_dir, f"{card}.merged"), f"merged {time.strftime('%F %T')}\n")
        else:
            _write_text(os.path.join(jobs_dir, f"{card}.merge-pending"),
                        f"merge script ok {time.strftime('%F %T')}; awaiting git log\n")
        markers.remove(jobs_dir, card, "merged")
        return "merged"
    # Refused by the merge gate (factory-merge-pr.sh fail() already sent needs-action): block like
    # the orchestrator does, so it is not retried every pass.
    _write_text(os.path.join(tasks_dir, f"{card}.failed"), f"merge failed for {card}\n")
    markers.remove(jobs_dir, card, f"merge refused rc={rc}")
    return "merge-refused"


def retry(jobs_dir: str, tasks_dir: str, repo_dir: str, *, inbox_dir: Optional[str] = None,
          run: Optional[Run] = None, report: Optional[github.Reporter] = None, merge_bin: Optional[str] = None,
          base: str = "main", slug: str = REPO_SLUG, max_merges: int = DEFAULT_MAX_MERGES,
          merged_cards: Optional[set] = None, merge_enabled: Optional[bool] = None,
          flags_path: Optional[str] = None) -> Dict[str, Any]:
    run = run or default_run
    if merge_enabled is None:
        merge_enabled = _orchestrator_on(flags_path)
    report = report or github.default_reporter
    merge_bin = merge_bin or _merge_bin()
    with _Lock(jobs_dir) as lock:
        if not lock.held:
            return {"status": "locked", "results": {}}
        rc, out, err = run(["gh", "api", f"repos/{slug}", "--jq", ".visibility"], repo_dir)
        if rc != 0 or out.strip() != "private":
            kind = github.classify(f"{err}\n{out}") if rc != 0 else None
            if kind:
                github.note_outage(jobs_dir, kind, err or out, "publish-retrier", report=report)
                markers.log(jobs_dir, f"retrier: github unavailable ({kind}); {len(markers.list_all(jobs_dir))} pending")
                return {"status": "github-unavailable", "kind": kind, "results": {}}
            why = f"visibility={out.strip() or '?'} rc={rc} {github.redact(err, 120)}"
            markers.log(jobs_dir, f"retrier: not publishing ({why})")
            return {"status": "refused", "reason": why, "results": {}}
        github.note_up(jobs_dir, report=report)
        pending = markers.queue_order(markers.list_all(jobs_dir), _queue_cards(inbox_dir))
        if not pending:
            return {"status": "idle", "results": {}}
        if merged_cards is None:
            from factory.kanban.cards import get_merged_cards_from_git

            merged_cards = get_merged_cards_from_git(repo_dir, ref=base)
        results: Dict[str, str] = {}
        merges = 0
        for m in pending:
            card = m["card"]
            try:
                res = publish_card(card, jobs_dir=jobs_dir, tasks_dir=tasks_dir, repo_dir=repo_dir, base=base,
                                   run=run, merge_bin=merge_bin, merged_cards=merged_cards,
                                   allow_merge=merge_enabled and merges < max_merges)
            except _Unavailable as e:
                markers.note_attempt(jobs_dir, card, e.text)
                github.note_outage(jobs_dir, e.kind, e.text, f"publish-retrier:{e.stage}", report=report)
                results[card] = "github-unavailable"
                markers.log(jobs_dir, f"retrier: {card} github unavailable at {e.stage}; stopping pass")
                return {"status": "github-unavailable", "kind": e.kind, "results": results}
            except _CardError as e:
                markers.note_attempt(jobs_dir, card, str(e))
                d = markers.read(jobs_dir, card) or {}
                if not d.get("error_notified"):
                    markers.set_field(jobs_dir, card, "error_notified", True)
                    report(card, "needs-action", f"publish retrier: {e} (card stays pending-publish; "
                                                 f"see {markers.PUBLISH_LOG})")
                results[card] = "error"
                markers.log(jobs_dir, f"retrier: {card} error: {e}")
                continue
            if res == "merged":
                merges += 1
                merged_cards = set(merged_cards) | {card}
            elif markers.exists(jobs_dir, card):
                markers.note_attempt(jobs_dir, card)
            results[card] = res
            markers.log(jobs_dir, f"retrier: {card} -> {res}")
        return {"status": "ok", "results": results}
