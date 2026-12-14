"""factory-216: the metrics board filter attributes cards by target repo, not only kanban membership.

Offline fixture world: a tmp targets.yaml (factory repo as default plus one project target), task
files with and without ``Repo:`` lines, ``jobs/<card>.merged`` records with ``PR=`` URLs for two
repos, a fixture inbox ``queue.json`` and two tmp kanban boards.  Cards created after the kanban
mirror stopped adding them (not on any board) must still land on their repo's board.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.metrics import collector as col
from factory.metrics import window as win
from tests.test_factory_58_metrics import DONE, T0, FakeGit, _round, _touch
from tests.test_factory_157_metrics_board_filter import _board

DAY = 86400
NOW = T0 + 8 * DAY
FACTORY_GH = "jaingxyz/local-llm-software-factory"
PROJ_GH = "jaingxyz/plumerize"

# Project cards
P_REPO_MERGED = "factory-301-proj-repo-line"      # Repo: line, merged in window, on no kanban board
P_PR_ONLY = "factory-302-proj-pr-only"            # no Repo: line, PR= URL of the project; on the factory board
P_REPO_MERGED_B = "factory-308-proj-second-merge"  # Repo: line, merged in window, on no board
P_QUEUED = "factory-303-proj-queued"              # Repo: line, queued, on no board
P_RUNNING = "factory-304-proj-running"            # Repo: line, running now
P_OLD = "factory-305-proj-old-merge"              # merged three days ago (outside 24h)
P_FOREIGN = "factory-306-foreign-owner"           # Repo: line with another owner: not the project target
LEGACY = "factory-307-legacy-kanban-only"         # no Repo:, no merge record: kanban fallback (project board)
# Factory cards
F_MERGED = "factory-311-factory-merged"           # Repo: factory, merged via factory git history in window
F_QUEUED = "factory-312-factory-queued"           # no Repo: line, queued, on the factory board


@pytest.fixture
def world(tmp_path: Path, monkeypatch):
    jobs, tasks, state, boards = (tmp_path / d for d in ("jobs", "tasks", "state", "boards"))
    for d in (jobs, tasks, state):
        d.mkdir()
    cfg = tmp_path / "targets.yaml"
    cfg.write_text(
        "default: local-llm-software-factory\n"
        f"worktree_root: {tmp_path / 'wt'}\n"
        "targets:\n"
        f"  local-llm-software-factory:\n    path: {tmp_path / 'factory'}\n    gh: {FACTORY_GH}\n"
        "    base: main\n    test_command: pytest -q tests\n"
        f"  plumerize:\n    path: {tmp_path / 'proj'}\n    gh: {PROJ_GH}\n"
        "    base: main\n    test_command: npm test\n")
    monkeypatch.setenv("FACTORY_TARGETS_CONFIG", str(cfg))

    def spec(card: str, repo: str | None) -> None:
        (tasks / f"{card}.md").write_text(f"# {card}\n" + (f"Repo: {repo}\n" if repo else "") + "Base: main\n")

    spec(P_REPO_MERGED, PROJ_GH)
    spec(P_PR_ONLY, None)
    spec(P_REPO_MERGED_B, PROJ_GH)
    spec(P_QUEUED, "plumerize")
    spec(P_RUNNING, PROJ_GH)
    spec(P_OLD, PROJ_GH)
    spec(P_FOREIGN, "evil/plumerize")
    spec(LEGACY, None)
    spec(F_MERGED, FACTORY_GH)
    spec(F_QUEUED, None)

    # rounds: two in the last 24h for the Repo:-line card (one approval), one old round for the old merge
    _round(jobs, P_REPO_MERGED, 1, DONE.format(e="strands", v="CHANGES REQUESTED"), NOW - 20000, NOW - 19000)
    _round(jobs, P_REPO_MERGED, 2, DONE.format(e="claude", v="APPROVE"), NOW - 15000, NOW - 14000)
    _round(jobs, P_PR_ONLY, 1, DONE.format(e="claude", v="APPROVE"), NOW - 12000, NOW - 11000)
    _round(jobs, P_OLD, 1, DONE.format(e="claude", v="APPROVE"), NOW - 3 * DAY - 2000, NOW - 3 * DAY - 1000)
    _round(jobs, F_MERGED, 1, DONE.format(e="claude", v="APPROVE"), NOW - 9000, NOW - 8000)

    # merge records (merge-gate format); project merges are dated by the marker mtime here
    def merged(card: str, url: str, ts: float) -> None:
        _touch(jobs / f"{card}.merged", f"PR={url}\nwhen=2026-12-12 10:00:00 PST\n", ts)
        (tasks / f"{card}.done").write_text("merged")

    merged(P_REPO_MERGED, f"https://github.com/{PROJ_GH}/pull/7", NOW - 10000)
    # no Repo: line: the merge collector treats it as a factory-repo card (unchanged), so only its
    # rounds and state are attributed here, through the PR= URL
    merged(P_PR_ONLY, f"https://github.com/{PROJ_GH}/pull/8", NOW - 9000)
    merged(P_REPO_MERGED_B, f"https://github.com/{PROJ_GH}/pull/9", NOW - 5000)
    merged(P_OLD, f"https://github.com/{PROJ_GH}/pull/3", NOW - 3 * DAY)
    merged(F_MERGED, f"https://github.com/{FACTORY_GH}/pull/40", NOW - 3600)

    # kanban: the factory board mirrors the PR-only project card (stale membership) and the queued
    # factory card; the project board only carries the legacy card.  The other new cards are on no board.
    _board(boards, "software-factory", {"slug": "software-factory", "name": "Software Factory"}, [
        (P_PR_ONLY, "done", "", ""), (F_QUEUED, "todo", "", "")])
    _board(boards, "plumerize", {"slug": "plumerize", "name": "Plumerize"}, [
        (LEGACY, "todo", "", ""), ("Landing page", "todo", "", "")])

    queue = tmp_path / "queue.json"
    queue.write_text(json.dumps({"cards": [{"card": P_QUEUED}, {"card": F_QUEUED}], "updated": "test"}))
    git = FakeGit(merges=[("fff", NOW - 3600, f"Merge pull request #40 from jaingxyz/card/{F_MERGED}")],
                  shortstats={"fff": " 1 file changed, 5 insertions(+)\n"})
    src = col.Sources(jobs_dir=str(jobs), tasks_dir=str(tasks),
                      kanban_db=str(boards / "software-factory" / "kanban.db"), repo_dir=str(tmp_path),
                      serve_log=str(tmp_path / "serve.log"), bench_glob=str(tmp_path / "none-*.jsonl"),
                      health_log=None, state_dir=str(state))
    src.queue_path, src.boards_dir = str(queue), str(boards)
    src.running_cards = {P_RUNNING}
    src.claude_projects_dir = str(state / "no-claude-projects")
    snap = col.refresh(src, runner=git, now=NOW)
    ev = win.load_events(src.events_path())
    assert ev is not None
    return SimpleNamespace(tmp=tmp_path, tasks=tasks, jobs=jobs, src=src, snap=snap, ev=ev, queue=queue)


def _view(ev, slug, w):
    return win.window_view(ev, w, now=NOW, board=win.parse_board(slug, ev))


def _last24h():
    return win.Window("24h", NOW - DAY, None)


def test_board_rows_attribute_cards_by_repo_with_kanban_fallback(world):
    rows = {b["slug"]: set(b["cards"]) for b in world.ev["boards"]}
    proj = {P_REPO_MERGED, P_REPO_MERGED_B, P_PR_ONLY, P_QUEUED, P_RUNNING, P_OLD}
    assert proj <= rows["plumerize"]  # cards missing from kanban still land on their repo's board
    assert LEGACY in rows["plumerize"]  # no Repo:, no merge record: kanban membership is the fallback
    assert {F_MERGED, F_QUEUED} <= rows["software-factory"]
    assert not proj & rows["software-factory"]  # stale mirror membership loses to the PR= repo
    assert P_FOREIGN not in rows["plumerize"] | rows["software-factory"]  # other owner: not the target
    # kanban status counts still come from each board's own DB
    assert {b["slug"]: b["counts"] for b in world.ev["boards"]} == {
        "plumerize": {"todo": 2}, "software-factory": {"done": 1, "todo": 1}}


def test_project_board_24h_counts_merges_rounds_and_live_cards(world):
    v = _view(world.ev, "plumerize", _last24h())
    hl = v["headline"]
    assert hl["cards_merged"] == 2 and hl["merged_prs"] == 2  # the old merge is outside the window
    assert hl["rounds_total"] == 3 and hl["approvals"] == 2
    assert hl["cards_queued"] == 1 and hl["cards_in_progress"] == 1
    assert {r["card"] for r in v["cards"]["table"]} == {P_REPO_MERGED, P_REPO_MERGED_B, P_PR_ONLY}


def test_factory_board_24h_counts(world):
    v = _view(world.ev, "software-factory", _last24h())
    hl = v["headline"]
    assert hl["cards_merged"] == 1 and hl["merged_prs"] == 1 and hl["rounds_total"] == 1
    assert hl["cards_queued"] == 1 and hl["cards_in_progress"] == 0
    assert {r["card"] for r in v["cards"]["table"]} == {F_MERGED}


def test_queued_per_board_agrees_with_queue_json(world):
    queued = [c["card"] for c in json.loads(world.queue.read_text())["cards"]]
    rows = {b["slug"]: set(b["cards"]) for b in world.ev["boards"]}
    for slug in ("plumerize", "software-factory"):
        v = _view(world.ev, slug, _last24h())
        assert v["headline"]["cards_queued"] == sum(1 for c in queued if c in rows[slug])


def test_all_boards_totals_unchanged_by_attribution(world):
    all_view = win.window_view(world.ev, _last24h(), now=NOW)
    hl = all_view["headline"]
    assert hl["cards_merged"] == 3 and hl["merged_prs"] == 3 and hl["rounds_total"] == 4
    assert hl["cards_queued"] == 2 and hl["cards_in_progress"] == 1
    assert world.snap["board"]["selected"] == "all"
    assert win.window_view(world.ev, None, now=NOW)["headline"] == world.snap["headline"]


def test_card_repo_rejects_unsafe_ids_and_reads_pr_url(world):
    assert col.card_repo("../etc/passwd", str(world.tasks), str(world.jobs)) is None
    assert col.card_repo(P_PR_ONLY, str(world.tasks), str(world.jobs)) == PROJ_GH
    assert col.card_repo(P_QUEUED, str(world.tasks), str(world.jobs)) == "plumerize"
    assert col.card_repo(LEGACY, str(world.tasks), str(world.jobs)) is None
