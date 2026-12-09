"""Readable-card standard: titles, summaries, status lines, and board lookup."""
from factory.kanban.card_text import (
    card_body,
    card_id_from_task,
    display_title,
    heading_and_summary,
    index_by_card_id,
    is_lineage_board,
    plain_status,
    pr_url,
    repo_url_from_task,
)


AA = "factory-156-merge-gate-target-repo-a-a"
AB = "factory-156-merge-gate-target-repo-a-b"
AA_MD = (
    f"# {AA} — Resolve the card's target slug in factory-merge-pr.sh "
    "and use it for the gh PR lookup and merge\n"
    "Repo: local-llm-software-factory. Data class: O.\n"
)
AB_MD = (
    f"# {AB} — Run the merge visibility guard on the resolved target slug "
    "and refuse public or push-forbidden targets\n"
    "Repo: local-llm-software-factory.\n"
)
GOAL_MD = (
    "# factory-160-plum-baseline-tests\n"
    "Repo: jaingxyz/plumerize\n\n"
    "## Goal\n"
    "Make the existing Plumerize test suite pass on the private fork. "
    "Do not expand scope to new features.\n\n"
    "## Scope\n"
    "tests/\n"
)


def test_heading_emdash_and_goal_sections():
    title, summary = heading_and_summary(AA_MD)
    assert title.startswith("Resolve the card's target slug")
    assert "factory-merge-pr.sh" in summary
    title, summary = heading_and_summary(GOAL_MD)
    assert "Plumerize test suite" in summary
    assert title.startswith("Make the existing Plumerize test suite pass")


def test_stub_heading_is_not_a_title():
    assert heading_and_summary("# card\n") == ("", "")
    assert display_title("factory-03-foo", "# card\n") == "factory-03-foo"


def test_display_title_puts_id_in_parentheses():
    title = display_title(AA, AA_MD)
    assert title.startswith("Resolve the card's target slug")
    assert title.endswith(f"({AA})")
    assert title.count(AA) == 1


def test_plain_status_wording():
    assert plain_status("building", "building (engine=hermes, round r1)") == "Building on Hermes round 1."
    assert plain_status("in-review", "in review (r1, engine=hermes)") == "In review after Hermes round 1."
    assert plain_status("approved", "approved r4 (engine=claude); awaiting merge") == (
        "Approved after Claude round 4; waiting to merge."
    )
    assert plain_status("merged", "merged PR #273 https://github.com/jaingxyz/local-llm-software-factory/pull/273") == "Merged."
    assert plain_status("held", "held (.hold marker); last round r1") == "Held. Last finished round was 1."
    assert plain_status("queued", "queued (no rounds yet)") == "Queued."
    assert plain_status("queued", "queued, waiting on factory-156-merge-gate-target-repo-d") == (
        "Queued, waiting on factory-156-merge-gate-target-repo-d."
    )
    assert plain_status("blocked", "blocked/stuck r1 (aborted foreign-repo)") == "Failed: r1 (aborted foreign-repo)."
    assert plain_status("superseded") == "Superseded by a later card."


def test_card_body_leads_with_status_and_pr():
    body = card_body(
        AA,
        status_line="Merged.",
        summary="Resolve the card's target slug in factory-merge-pr.sh.",
        pr="https://github.com/jaingxyz/local-llm-software-factory/pull/273",
    )
    lines = body.splitlines()
    assert lines[0] == "Status: Merged."
    assert lines[1] == "PR: https://github.com/jaingxyz/local-llm-software-factory/pull/273"
    assert "Resolve the card's target slug" in body
    assert lines[-1] == f"Card: {AA}"


def test_repo_and_pr_url():
    assert repo_url_from_task(AA_MD).endswith("local-llm-software-factory")
    assert repo_url_from_task(GOAL_MD) == "https://github.com/jaingxyz/plumerize"
    assert pr_url("https://github.com/jaingxyz/local-llm-software-factory", 273).endswith("/pull/273")
    assert pr_url(
        "https://github.com/jaingxyz/local-llm-software-factory",
        desc="merged PR #15 https://github.com/jaingxyz/local-llm-software-factory/pull/15",
    ).endswith("/pull/15")


def test_lookup_finds_renamed_and_body_only_cards():
    tasks = [
        {"id": "t1", "title": "Merge-gate target repo-a (factory-156) — awaiting merge",
         "body": f"STATUS: merged\nCard spec: ~/.hermes/handoffs/tasks/{AA}.md\n", "status": "done"},
        {"id": "t2", "title": display_title(AB, AB_MD),
         "body": card_body(AB, status_line="Building on Hermes round 1."), "status": "running"},
        {"id": "t3", "title": "unrelated", "body": "no factory card", "status": "todo"},
        {"id": "t4", "title": "old", "body": "Factory card: factory-160-plum-baseline-tests\n",
         "status": "todo"},
        {"id": "t5", "title": "archived one", "body": f"Card: {AA}", "status": "archived"},
    ]
    idx = index_by_card_id(tasks)
    assert idx[AA]["id"] == "t1"
    assert idx[AB]["id"] == "t2"
    assert idx["factory-160-plum-baseline-tests"]["id"] == "t4"
    assert AA in idx and idx[AA]["status"] != "archived"


def test_lineage_boards_are_skipped():
    assert is_lineage_board("lineage-pnangn")
    assert is_lineage_board("lineage-foo")
    assert not is_lineage_board("software-factory")
    assert not is_lineage_board("plumerize")
    assert not is_lineage_board("sample-app-app")
