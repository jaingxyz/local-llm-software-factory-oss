"""Tests: class-P cards never go to agy (always strands)."""
import os
import yaml
from pathlib import Path

from factory.flags import REPO_ROOT
from factory.runner.auto_recovery import (
    _is_auto_recovery_enabled,
    decide,
    RecoveryPlan,
)


def _write_flags_on(tmp_path: Path) -> str:
    p = tmp_path / "factory-flags.yaml"
    p.write_text("auto_stall_recovery: on\nengine: strands\n")
    return str(p)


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
