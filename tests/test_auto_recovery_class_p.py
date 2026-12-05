"""Tests: class-P cards never go to agy (always strands)."""
import os
import pytest
import yaml
from pathlib import Path

from factory.flags import REPO_ROOT
from factory.runner.auto_recovery import (
    _is_auto_recovery_enabled,
    _is_class_p,
    agy_allowed,
    decide,
    RecoveryPlan,
)


def _class_p_repos_defined() -> bool:
    cfg = yaml.safe_load((Path(REPO_ROOT) / "config" / "repos.yaml").read_text()) or {}
    return bool((cfg.get("class_p") or {}).get("repos"))


requires_class_p_repos = pytest.mark.skipif(
    not _class_p_repos_defined(),
    reason="the public export strips the maintainer's private class-P repo list from config/repos.yaml",
)


def _write_flags_on(tmp_path: Path) -> str:
    p = tmp_path / "factory-flags.yaml"
    p.write_text("auto_stall_recovery: on\nengine: strands\n")
    return str(p)


@requires_class_p_repos
def test_decide_class_p_card_from_repos_yaml(tmp_path):
    """Class-P cards from config/repos.yaml get strands (never agy)."""
    flags_path = _write_flags_on(tmp_path)
    repos_path = os.path.join(REPO_ROOT, "config", "repos.yaml")
    with open(repos_path) as f:
        cfg = yaml.safe_load(f)

    class_p_repos = [entry["path"] for entry in cfg.get("class_p", {}).get("repos", [])]
    assert len(class_p_repos) > 0, "config/repos.yaml must define class_p repos"

    # Simulate cards matching class-P repos like garvis-memory
    # For class-P cards, even if candidate_engine="agy" is passed, it is forced to strands
    for repo in class_p_repos:
        repo_name = os.path.basename(repo)
        card = f"card-class-p-{repo_name}"
        plan = decide(
            card=card, round=1, engine="hermes",
            status="aborted stalled", jobs_dir=str(tmp_path / "jobs"),
            tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
            candidate_engine="agy",
        )
        assert isinstance(plan, RecoveryPlan)
        assert plan.engine == "strands"
        assert plan.engine != "agy"
        assert plan.engine != "antigravity"

    # Non-class-P card allows candidate_engine (makes test able to fail if check missing)
    non_p_plan = decide(
        card="card-ordinary-repo", round=1, engine="hermes",
        status="aborted stalled", jobs_dir=str(tmp_path / "jobs"),
        tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
        candidate_engine="agy",
    )
    assert isinstance(non_p_plan, RecoveryPlan)
    assert non_p_plan.engine == "agy"


def test_decide_all_non_hermes_no_trigger(tmp_path):
    """Non-hermes engines never trigger recovery."""
    flags_path = _write_flags_on(tmp_path)
    for eng in ("strands", "agy", "antigravity", "grok", "local"):
        plan = decide(
            card="card-050", round=1, engine=eng,
            status="aborted stalled", jobs_dir=str(tmp_path / "jobs"),
            tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
        )
        assert plan is None, f"engine={eng} should not trigger"


@requires_class_p_repos
def test_public_garvis_name_in_card_id_is_not_class_p(tmp_path):
    """The public garvis library is not class P; only garvis-memory (and other private paths) are.

    the maintainer 4 Dec 2026: jaingxyz/garvis is a public memory-only library (PR 14). Cards such
    as factory-147-factory-garvis-recall-d used to be refused for agy because _is_class_p
    treated the basename "garvis" as a substring of the card id.
    """
    flags_path = _write_flags_on(tmp_path)
    for card in (
        "factory-147-factory-garvis-recall-d",
        "factory-147-factory-garvis-recall-e",
        "factory-32-public-repo-review",
    ):
        assert _is_class_p(card) is False
        allowed, reason = agy_allowed(card, str(tmp_path / "tasks"))
        assert allowed is True and reason == "class O"
        plan = decide(
            card=card, round=1, engine="hermes",
            status="aborted stalled", jobs_dir=str(tmp_path / "jobs"),
            tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
            candidate_engine="agy",
        )
        assert isinstance(plan, RecoveryPlan) and plan.engine == "agy"

    # Remaining private marker: a card named for the personal KB repo stays class P.
    assert _is_class_p("factory-77-garvis-memory-x") is True
    assert agy_allowed("factory-77-garvis-memory-x", str(tmp_path / "tasks"))[0] is False


@requires_class_p_repos
def test_explicit_class_p_header_still_refuses_agy(tmp_path):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "factory-147-factory-garvis-recall-d.md").write_text(
        "Repo: local-llm-software-factory. Data class: P. Engine allowlist: hermes, agy, claude.\n"
    )
    allowed, reason = agy_allowed("factory-147-factory-garvis-recall-d", str(tasks))
    assert allowed is False and "class P without Cloud coding override" in reason


@requires_class_p_repos
def test_worktree_under_garvis_memory_still_class_p():
    """A checkout under the personal KB path is still class P, even with a neutral card id."""
    import os
    wt = os.path.expanduser("~/code/garvis-memory/wt-factory-check")
    assert _is_class_p("factory-99-ordinary", worktree=wt) is True
    assert _is_class_p("factory-99-ordinary", worktree="/tmp/unrelated-wt") is False
