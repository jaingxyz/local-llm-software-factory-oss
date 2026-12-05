"""Finished-card branch cleanup (factory/runner/branch_cleanup.py).

Fixtures only: a tmp_path bare repo is origin, a clone is the factory repo, and
queue/tasks/jobs dirs are fake. Nothing here touches the live checkout, a live
worktree, or ~/.hermes. git push --force is never used.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from factory.runner import branch_cleanup as bc


def git(*args, cwd=None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture(autouse=True)
def _git_env(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")


@pytest.fixture
def fx(tmp_path):
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    git("init", "--bare", "-b", "main", str(origin))
    git("clone", str(origin), str(repo))
    (repo / "f.txt").write_text("base\n")
    git("add", ".", cwd=repo)
    git("commit", "-m", "base", cwd=repo)

    # Finished card 140: card branch merged; WIP snapshot has unique leftover content.
    git("checkout", "-b", "card/factory-140-alerts", cwd=repo)
    (repo / "alerts.txt").write_text("alerts\n")
    git("add", ".", cwd=repo)
    git("commit", "-m", "factory-140 work", cwd=repo)
    git("checkout", "main", cwd=repo)
    git("merge", "--no-ff", "-m", "merge 140", "card/factory-140-alerts", cwd=repo)
    git("checkout", "-b", "wip/timeout-split/factory-140-alerts-r2", "card/factory-140-alerts", cwd=repo)
    (repo / "alerts.txt").write_text("alerts WIP leftover\n")
    git("add", ".", cwd=repo)
    git("commit", "-m", "WIP: uncommitted work from factory-140-alerts r2 (timeout-split)", cwd=repo)
    git("checkout", "main", cwd=repo)

    # Finished 147-c: card branch and WIP are already ancestors of main.
    git("checkout", "-b", "card/factory-147-recall-c", cwd=repo)
    (repo / "recall.txt").write_text("recall\n")
    git("add", ".", cwd=repo)
    git("commit", "-m", "factory-147-c work", cwd=repo)
    git("checkout", "main", cwd=repo)
    git("merge", "--no-ff", "-m", "merge 147-c", "card/factory-147-recall-c", cwd=repo)
    git("branch", "wip/timeout-split/factory-147-recall-c-r2", "card/factory-147-recall-c", cwd=repo)

    # Finished intake: empty follow-up commit on the card branch (not an ancestor, no unique files).
    git("checkout", "-b", "card/factory-intake-plan-served-model", cwd=repo)
    (repo / "intake.txt").write_text("intake\n")
    git("add", ".", cwd=repo)
    git("commit", "-m", "factory intake change", cwd=repo)
    git("checkout", "main", cwd=repo)
    git("merge", "--no-ff", "-m", "merge intake", "card/factory-intake-plan-served-model", cwd=repo)
    git("checkout", "card/factory-intake-plan-served-model", cwd=repo)
    git("commit", "--allow-empty", "-m", "factory intake: record the exemption", cwd=repo)
    git("checkout", "main", cwd=repo)

    # Still-queued 148: keep its WIP and card branch.
    git("checkout", "-b", "card/factory-148-dashboard", cwd=repo)
    (repo / "dash.txt").write_text("dash\n")
    git("add", ".", cwd=repo)
    git("commit", "-m", "148 wip", cwd=repo)
    git("branch", "wip/timeout-split/factory-148-dashboard-r3", cwd=repo)
    git("checkout", "main", cwd=repo)

    # Running 147-d: do not touch.
    git("checkout", "-b", "card/factory-147-recall-d", cwd=repo)
    (repo / "d.txt").write_text("d\n")
    git("add", ".", cwd=repo)
    git("commit", "-m", "147-d work", cwd=repo)
    git("checkout", "main", cwd=repo)

    # direct/ alias for a finished card, already merged.
    git("checkout", "-b", "direct/scope-reminder", cwd=repo)
    (repo / "scope.txt").write_text("scope\n")
    git("add", ".", cwd=repo)
    git("commit", "-m", "scope reminder", cwd=repo)
    git("checkout", "main", cwd=repo)
    git("merge", "--no-ff", "-m", "merge scope", "direct/scope-reminder", cwd=repo)

    # Unmerged unique work on a "done" card must be skipped (safety).
    git("checkout", "-b", "card/factory-unmerged-done", cwd=repo)
    (repo / "unique.txt").write_text("unique\n")
    git("add", ".", cwd=repo)
    git("commit", "-m", "unmerged unique", cwd=repo)
    git("checkout", "main", cwd=repo)

    git(
        "push", "origin", "main",
        "card/factory-140-alerts",
        "wip/timeout-split/factory-140-alerts-r2",
        "card/factory-147-recall-c",
        "wip/timeout-split/factory-147-recall-c-r2",
        "card/factory-intake-plan-served-model",
        "card/factory-148-dashboard",
        "wip/timeout-split/factory-148-dashboard-r3",
        "card/factory-147-recall-d",
        "direct/scope-reminder",
        "card/factory-unmerged-done",
        cwd=repo,
    )

    hand = tmp_path / "handoffs"
    for d in ("jobs", "tasks", "inbox/state"):
        (hand / d).mkdir(parents=True)
    (hand / "inbox" / "state" / "queue.json").write_text(json.dumps({
        "cards": [
            {"card": "factory-148-dashboard"},
            {"card": "factory-147-recall-d"},
        ]
    }))
    (hand / "inbox" / "state" / "waiting.json").write_text("{}")
    # leftover holds on finished split parents, plus a live hold on 148
    (hand / "tasks" / "factory-140-alerts.done").write_text("merged PR #208\n")
    (hand / "tasks" / "factory-147-recall-c.done").write_text("merged PR #245\n")
    (hand / "tasks" / "factory-147-recall-c.hold").write_text("held by timeout-split\n")
    (hand / "tasks" / "factory-intake-plan-served-model.done").write_text("merged PR #209\n")
    (hand / "tasks" / "direct-scope-reminder.done").write_text("merged PR #236\n")
    (hand / "tasks" / "factory-unmerged-done.done").write_text("claimed done but work not on main\n")
    (hand / "tasks" / "factory-148-dashboard.hold").write_text("held\n")
    (hand / "jobs" / "factory-147-recall-d.r2.status").write_text("running engine=hermes\n")
    (hand / "jobs" / "factory-140-alerts.merged").write_text("PR=208\n")
    (hand / "jobs" / "factory-147-recall-c.merged").write_text("PR=245\n")

    shas = {}
    for b in (
        "card/factory-140-alerts",
        "wip/timeout-split/factory-140-alerts-r2",
        "card/factory-147-recall-c",
        "wip/timeout-split/factory-147-recall-c-r2",
        "card/factory-intake-plan-served-model",
        "card/factory-148-dashboard",
        "wip/timeout-split/factory-148-dashboard-r3",
        "card/factory-147-recall-d",
        "direct/scope-reminder",
        "card/factory-unmerged-done",
    ):
        shas[b] = git("rev-parse", b, cwd=repo).strip()

    return {"origin": origin, "repo": repo, "jobs": hand / "jobs", "tasks": hand / "tasks",
            "inbox": hand / "inbox", "sha": shas, "hand": hand}


def origin_branches(origin) -> set:
    return set(git("-C", str(origin), "branch", "--format=%(refname:short)").split())


def local_branches(repo) -> set:
    return set(git("branch", "--format=%(refname:short)", cwd=repo).split())


def do(fx, card=None, sweep=False, apply=True, **kw):
    kwargs = dict(repo=str(fx["repo"]), jobs_dir=str(fx["jobs"]), tasks_dir=str(fx["tasks"]),
                  inbox_dir=str(fx["inbox"]), apply=apply, log_path=str(fx["jobs"] / "branch-cleanup.jsonl"))
    kwargs.update(kw)
    if sweep or card is None:
        return bc.sweep(**kwargs)
    return bc.cleanup_card(card, **kwargs)


def logged_shas(fx):
    path = fx["jobs"] / "branch-cleanup.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_sweep_deletes_finished_wip_and_card_keeps_live(fx):
    rec = []

    def run(cmd, cwd=None):
        rec.append(list(cmd))
        return bc.default_run(cmd, cwd)

    rep = do(fx, sweep=True, run=run)
    assert rep.exit_code == 0, rep.lines
    ob, lb = origin_branches(fx["origin"]), local_branches(fx["repo"])

    # Finished 140: merged card branch + unmerged WIP snapshot both go, SHA logged first.
    assert "card/factory-140-alerts" not in ob and "card/factory-140-alerts" not in lb
    assert "wip/timeout-split/factory-140-alerts-r2" not in ob
    assert "wip/timeout-split/factory-140-alerts-r2" not in lb

    # Finished 147-c (leftover .hold does not protect a .done card)
    assert "card/factory-147-recall-c" not in ob
    assert "wip/timeout-split/factory-147-recall-c-r2" not in ob

    # Empty follow-up on a merged intake branch is cleaned
    assert "card/factory-intake-plan-served-model" not in ob

    # direct/ alias of a finished card
    assert "direct/scope-reminder" not in ob

    # Live queue / running / held-unfinished stay
    assert "card/factory-148-dashboard" in ob and "wip/timeout-split/factory-148-dashboard-r3" in ob
    assert "card/factory-147-recall-d" in ob
    assert "main" in ob and "main" in lb

    # Unique unmerged work on a .done card is skipped
    assert "card/factory-unmerged-done" in ob

    entries = logged_shas(fx)
    shas = {e["branch"]: e["sha"] for e in entries}
    assert shas["wip/timeout-split/factory-140-alerts-r2"] == fx["sha"]["wip/timeout-split/factory-140-alerts-r2"]
    assert shas["card/factory-140-alerts"] == fx["sha"]["card/factory-140-alerts"]
    assert shas["card/factory-intake-plan-served-model"] == fx["sha"]["card/factory-intake-plan-served-model"]
    # Log is written before the delete: every deleted branch has a SHA record
    for b in ("card/factory-147-recall-c", "wip/timeout-split/factory-147-recall-c-r2", "direct/scope-reminder"):
        assert b in shas and shas[b]
    assert "card/factory-148-dashboard" not in shas
    assert "card/factory-147-recall-d" not in shas
    assert "card/factory-unmerged-done" not in shas

    # Never a force-push. fetch --prune happens before any delete.
    fetch_i = next(i for i, c in enumerate(rec) if c[:4] == ["git", "-C", str(fx["repo"]), "fetch"] and "--prune" in c)
    delete_i = next(i for i, c in enumerate(rec) if "push" in c and "--delete" in c)
    assert fetch_i < delete_i
    for cmd in rec:
        if "push" in cmd:
            assert "--delete" in cmd
            assert "--force" not in cmd
            assert "-f" not in cmd


def test_dry_run_deletes_nothing_and_writes_no_log(fx):
    before_o, before_l = origin_branches(fx["origin"]), local_branches(fx["repo"])
    rep = do(fx, sweep=True, apply=False)
    assert rep.exit_code == 0
    assert origin_branches(fx["origin"]) == before_o
    assert local_branches(fx["repo"]) == before_l
    assert not (fx["jobs"] / "branch-cleanup.jsonl").exists()
    assert any("would delete" in line for line in rep.lines)


def test_not_done_is_skipped(fx):
    (fx["tasks"] / "factory-140-alerts.done").unlink()
    rep = do(fx, card="factory-140-alerts")
    assert "card/factory-140-alerts" in origin_branches(fx["origin"])
    assert any("not done" in s for s in rep.skipped)


def test_unread_queue_deletes_nothing(fx):
    (fx["inbox"] / "state" / "queue.json").write_text("{not-json")
    before = origin_branches(fx["origin"])
    rep = do(fx, card="factory-140-alerts")
    assert rep.exit_code == 1
    assert origin_branches(fx["origin"]) == before
    assert "nothing deleted" in "\n".join(rep.lines)


def test_running_card_stays_protected_even_with_a_done_marker(fx):
    # A card that is still queued or running stays protected even if a .done
    # marker exists.
    (fx["tasks"] / "factory-147-recall-d.done").write_text("false done\n")
    rep = do(fx, card="factory-147-recall-d")
    assert "card/factory-147-recall-d" in origin_branches(fx["origin"])
    assert any("protected" in s for s in rep.skipped), rep.lines


def test_checked_out_local_branch_skipped_remote_still_deleted(fx, tmp_path):
    wt = tmp_path / "wt-c"
    git("worktree", "add", str(wt), "card/factory-147-recall-c", cwd=fx["repo"])
    rep = do(fx, card="factory-147-recall-c")
    assert "card/factory-147-recall-c" not in origin_branches(fx["origin"])
    assert "card/factory-147-recall-c" in local_branches(fx["repo"])
    assert any("checked out" in s for s in rep.skipped)
    # SHA still logged for the attempted branch
    shas = {e["branch"]: e["sha"] for e in logged_shas(fx)}
    assert shas["card/factory-147-recall-c"] == fx["sha"]["card/factory-147-recall-c"]


def test_parent_wip_kept_while_child_base_line_names_it(fx):
    # Parent 140 is .done, but a split child still starts from its snapshot.
    (fx["tasks"] / "factory-140-alerts-b.md").write_text(
        "Goal: finish the work.\nEngine: hermes (fallback: agy).\n"
        "Base: wip/timeout-split/factory-140-alerts-r2.\n"
    )
    queue = {"cards": [
        {"card": "factory-148-dashboard"},
        {"card": "factory-147-recall-d"},
        {"card": "factory-140-alerts-b"},
    ]}
    (fx["inbox"] / "state" / "queue.json").write_text(__import__("json").dumps(queue))
    rep = do(fx, card="factory-140-alerts")
    assert "wip/timeout-split/factory-140-alerts-r2" in origin_branches(fx["origin"])
    assert "wip/timeout-split/factory-140-alerts-r2" in local_branches(fx["repo"])
    # The merged card branch is not the Base ref, so it can still go.
    assert "card/factory-140-alerts" not in origin_branches(fx["origin"])
    assert any("base in use" in s for s in rep.skipped), rep.lines


def test_fetch_prune_drops_stale_remote_heads_without_failed_pushes(fx):
    # GitHub already deleted the merged PR head; the clone still has a stale tracking ref.
    git("-C", str(fx["origin"]), "branch", "-D", "card/factory-147-recall-c")
    rec = []

    def run(cmd, cwd=None):
        rec.append(list(cmd))
        return bc.default_run(cmd, cwd)

    rep = do(fx, card="factory-147-recall-c", run=run)
    assert rep.exit_code == 0, rep.lines
    # Local copy of the merged card branch is still deleted.
    assert "card/factory-147-recall-c" not in local_branches(fx["repo"])
    # No push --delete of a ref that fetch --prune already dropped.
    deletes = [c for c in rec if "push" in c and "--delete" in c and "card/factory-147-recall-c" in c]
    assert deletes == [], deletes
    # WIP for 147-c was still on the remote and should be deleted after the prune.
    assert "wip/timeout-split/factory-147-recall-c-r2" not in origin_branches(fx["origin"])
    assert any(c[:4] == ["git", "-C", str(fx["repo"]), "fetch"] and "--prune" in c for c in rec)


def test_hooks_are_best_effort():
    from pathlib import Path as P
    root = P(__file__).resolve().parents[1]
    gate = (root / "ops/hermes/factory-review-merge-gate.sh").read_text()
    reaper = (root / "ops/hermes/factory-status-reaper.sh").read_text()
    assert "factory.runner.branch_cleanup" in gate
    assert "||" in gate and "merge itself succeeded" in gate
    assert "factory.runner.branch_cleanup --sweep" in reaper
    assert "branch-cleanup-run.log" in reaper
    assert "|| true" in reaper


def test_cli_requires_card_or_sweep():
    assert bc.main([]) == 2
