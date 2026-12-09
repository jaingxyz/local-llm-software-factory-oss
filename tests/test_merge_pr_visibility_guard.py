"""factory-156: the merge visibility guard runs on the resolved target slug and refuses a public target.

``ops/hermes/factory-merge-pr.sh`` checks ``gh api repos/<slug> --jq .visibility`` on the slug the card's
``Repo:`` line resolved (the factory slug when there is no Repo: line), and refuses the merge (non-zero exit,
no ``gh pr merge``) unless the answer is ``private``.

Runs the real script end to end with the fake ``gh`` from the factory-71 tests, which records every argv and
answers the visibility call from ``$HOME/gh-visibility``, and a temp targets config (harness copied from
tests/test_merge_pr_target_slug.py).
"""
import re
import subprocess
from pathlib import Path

from tests.test_factory_71_merge_gate import CARD, CLAUDE_NATIVE, _env, _gh_calls, _home, _merge_log, _repo, _status
from tests.test_merge_pr_target_slug import _target_repo, _targets_yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
MERGE_SH = REPO_ROOT / "ops" / "hermes" / "factory-merge-pr.sh"
FACTORY_SLUG = "jaingxyz/local-llm-software-factory"
DEMO_SLUG = "jaingxyz/plumerize"


def _run(tmp_path: Path, card_text: str, visibility: str, targets_extra: str = ""):
    """Set up a green, Claude-approved PR, make the mocked gh report *visibility*, run the merge script."""
    home = _home(tmp_path)
    _repo(home, "def test_pr():\n    assert True\n")
    if "Repo:" in card_text:
        _target_repo(home)  # factory-156b: the merge gate needs a real target checkout (with its own origin)
    _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={CLAUDE_NATIVE} verdict=APPROVE")
    (home / ".hermes" / "handoffs" / "tasks" / f"{CARD}.md").write_text(card_text)
    (home / "gh-visibility").write_text(visibility + "\n")
    cfg = tmp_path / "targets.yaml"
    cfg.write_text(_targets_yaml(home) + targets_extra)
    env = _env(home)
    env["FACTORY_TARGETS_CONFIG"] = str(cfg)
    res = subprocess.run(["bash", str(MERGE_SH), CARD], env=env, capture_output=True, text=True, timeout=300)
    return res, home, _gh_calls(home).splitlines()


def _no_unsafe_calls(calls):
    for c in calls:
        assert "--delete-branch" not in c and "--force" not in c and "push" not in c, c


def test_default_card_checks_factory_slug_and_merges_when_private(tmp_path):
    res, home, calls = _run(tmp_path, "Data class: O.\n", "private")
    assert res.returncode == 0, _merge_log(home)
    vis = [c for c in calls if c.endswith("--jq .visibility")]
    assert vis == [f"api repos/{FACTORY_SLUG} --jq .visibility"]
    assert any(c.startswith("pr merge ") for c in calls)
    assert "target repo:" not in _merge_log(home)
    _no_unsafe_calls(calls)


def test_default_card_public_keeps_the_old_refusal_text(tmp_path):
    res, home, calls = _run(tmp_path, "Data class: O.\n", "public")
    assert res.returncode != 0
    assert "FAIL: repo not confirmed private\n" in _merge_log(home)
    assert not any(c.startswith("pr ") for c in calls)


def test_public_target_card_refuses_before_any_gh_pr_merge(tmp_path):
    res, home, calls = _run(tmp_path, "Repo: plumerize. Data class: O.\n", "public")
    assert res.returncode != 0
    log = _merge_log(home)
    assert f"api repos/{DEMO_SLUG} --jq .visibility" in calls
    assert f"api repos/{FACTORY_SLUG} --jq .visibility" not in calls
    assert f"repo not confirmed private (target {DEMO_SLUG} visibility: public)" in log
    assert not any(c.startswith("pr merge") for c in calls)
    assert not any(c.startswith("pr ") for c in calls)
    _no_unsafe_calls(calls)


def test_private_target_card_merges_with_its_slug(tmp_path):
    res, home, calls = _run(tmp_path, "Repo: plumerize. Data class: O.\n", "private")
    assert res.returncode == 0, _merge_log(home)
    assert f"api repos/{DEMO_SLUG} --jq .visibility" in calls
    assert any(c.startswith(f"pr merge --repo {DEMO_SLUG} ") for c in calls)
    _no_unsafe_calls(calls)


def test_push_forbidden_target_refuses_even_when_private(tmp_path):
    res, home, calls = _run(
        tmp_path, "Repo: plumerize. Data class: O.\n", "private",
        targets_extra="    push_forbidden: true\n",  # plumerize is the last target in _targets_yaml
    )
    assert res.returncode != 0
    assert f"target {DEMO_SLUG} is marked push_forbidden in config/targets.yaml" in _merge_log(home)
    assert not any(c.startswith("pr merge") for c in calls)
    _no_unsafe_calls(calls)


def test_script_has_no_delete_branch_force_or_push_to_main():
    s = MERGE_SH.read_text()
    assert "--delete-branch" not in s and "push --force" not in s
    assert not re.search(r"git push\b.*\bmain\b", s)
