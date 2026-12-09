"""factory-156/156b: ops/hermes/factory-merge-pr.sh resolves the card's target slug for its
gh pr calls and gates the merge on the target's own base branch and test_command.

Runs the real script end to end (Claude gate, target fast-forward + target test command on the
merged base+PR head, gh pr merge) with the fake ``gh`` from the factory-71 tests, which records
every argv, a temp copy of the targets config, and a temp target checkout with its own bare origin.
"""
import re
import subprocess
from pathlib import Path

from tests.test_factory_71_merge_gate import (
    CARD, CLAUDE_NATIVE, PR_URL, _env, _gh_calls, _home, _jobs, _merge_log, _repo, _status,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MERGE_SH = REPO_ROOT / "ops" / "hermes" / "factory-merge-pr.sh"
FACTORY_SLUG = "jaingxyz/local-llm-software-factory"
DEMO_SLUG = "jaingxyz/plumerize"


def _targets_yaml(home: Path, demo_slug: str = DEMO_SLUG, test_command: str = "echo target-tests") -> str:
    return f"""default: local-llm-software-factory
worktree_root: ~/code/factory-wt
targets:
  local-llm-software-factory:
    path: {home}/code/local-llm-software-factory
    gh: {FACTORY_SLUG}
    base: main
    test_command: echo factory-tests
  plumerize:
    path: {home}/code/plumerize
    gh: {demo_slug}
    base: main
    test_command: {test_command}
"""


def _git(cwd, *args):
    env = dict(**__import__("os").environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True, check=True)


def _target_repo(home: Path) -> Path:
    """A target checkout plus its own bare origin; returns the checkout path.

    The origin mirrors the fixture origin (main + refs/pull/7/head), so the PR head the mocked
    gh reports as headRefOid really is the target's pull/7/head commit.
    """
    origin = home / "plumerize-origin.git"
    _git(home, "clone", "-q", "--mirror", str(home / "origin.git"), str(origin))
    repo = home / "code" / "plumerize"
    _git(home, "clone", "-q", str(origin), str(repo))
    return repo


def _run(tmp_path: Path, card_text, arg: str = CARD, target: bool = False,
         test_command: str = "echo target-tests", before=None):
    """Set up a green, Claude-approved PR and run the merge script; returns (result, home, gh argv lines, head).

    ``target`` also creates the target checkout; ``before(home, target_repo)`` runs just before the script.
    """
    home = _home(tmp_path)
    head = _repo(home, "def test_pr():\n    assert True\n")
    trepo = _target_repo(home) if target else None
    if before is not None:
        before(home, trepo)
    _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={CLAUDE_NATIVE} verdict=APPROVE")
    if card_text is not None:
        (home / ".hermes" / "handoffs" / "tasks" / f"{CARD}.md").write_text(card_text)
    cfg = tmp_path / "targets.yaml"
    cfg.write_text(_targets_yaml(home, test_command=test_command))
    env = _env(home)
    env["FACTORY_TARGETS_CONFIG"] = str(cfg)
    res = subprocess.run(["bash", str(MERGE_SH), arg], env=env, capture_output=True, text=True, timeout=300)
    return res, home, _gh_calls(home).splitlines(), head


def _pr_calls(calls):
    return [c for c in calls if c.startswith("pr ")]


def _expected_default(head):
    """The gh pr argv the script made before this change, for a card given by id."""
    return [
        f"pr list --head card/{CARD} --state open --json url --jq .[0].url",
        f"pr view {PR_URL} --json baseRefName --jq .baseRefName",
        f"pr view {PR_URL} --json mergeable,baseRefName --jq .baseRefName+\" \"+.mergeable",
        f"pr view {PR_URL} --json number --jq .number",
        f"pr view {PR_URL} --json headRefOid --jq .headRefOid",
        f"pr view {PR_URL} --json body --jq .body",
        f"pr view {PR_URL} --json title --jq .title",
        f"pr merge {PR_URL} --merge --match-head-commit {head}",
    ]


def test_default_card_gh_argv_is_unchanged(tmp_path):
    res, home, calls, head = _run(tmp_path, "Repo: local-llm-software-factory. Data class: O.\n")
    assert res.returncode == 0, _merge_log(home)
    assert _pr_calls(calls) == _expected_default(head)
    assert f"api repos/{FACTORY_SLUG} --jq .visibility" in calls
    assert "target repo:" not in _merge_log(home)


def test_card_without_repo_line_gh_argv_is_unchanged(tmp_path):
    res, home, calls, head = _run(tmp_path, "Data class: O.\n")
    assert res.returncode == 0, _merge_log(home)
    assert _pr_calls(calls) == _expected_default(head)


def test_factory_slug_repo_line_gh_argv_is_unchanged(tmp_path):
    res, home, calls, head = _run(tmp_path, f"Repo: {FACTORY_SLUG}\n")
    assert res.returncode == 0, _merge_log(home)
    assert _pr_calls(calls) == _expected_default(head)


def test_demo_target_card_passes_its_slug_on_every_gh_pr_call(tmp_path):
    res, home, calls, head = _run(tmp_path, "Repo: plumerize. Data class: O.\n", target=True)
    assert res.returncode == 0, _merge_log(home)
    expected = [re.sub(r"^pr (\w+) ", rf"pr \1 --repo {DEMO_SLUG} ", c) for c in _expected_default(head)]
    assert _pr_calls(calls) == expected
    subs = {c.split()[1] for c in _pr_calls(calls)}
    assert {"list", "view", "merge"} <= subs
    # The visibility guard checks the resolved target slug (plain gh api, no --repo).
    assert f"api repos/{DEMO_SLUG} --jq .visibility" in calls
    assert f"target repo: {DEMO_SLUG} (Repo: plumerize)" in _merge_log(home)


def test_demo_target_card_given_by_pr_url_still_gets_its_slug(tmp_path):
    res, home, calls, head = _run(tmp_path, "Repo: plumerize. Data class: O.\n", arg=PR_URL, target=True)
    assert res.returncode == 0, _merge_log(home)
    # The first call derives the card id from the URL (a URL needs no --repo); every later gh pr call has the slug.
    assert _pr_calls(calls)[0] == f"pr view {PR_URL} --json headRefName --jq .headRefName"
    rest = _pr_calls(calls)[1:]
    assert rest and all(c.split()[2:4] == ["--repo", DEMO_SLUG] for c in rest), rest
    assert f"pr merge --repo {DEMO_SLUG} {PR_URL} --merge --match-head-commit {head}" in rest


def test_unlisted_target_refuses_before_any_gh_pr_call(tmp_path):
    res, home, calls, _ = _run(tmp_path, "Repo: someone/unlisted-repo\n")
    assert res.returncode == 1
    assert "target repo 'someone/unlisted-repo' not resolved" in _merge_log(home)
    assert _pr_calls(calls) == []


def test_demo_target_fast_forwards_its_base_and_runs_its_test_command(tmp_path):
    res, home, calls, head = _run(tmp_path, "Repo: plumerize. Data class: O.\n", target=True)
    assert res.returncode == 0, _merge_log(home)
    log = _merge_log(home)
    assert "target repo: jaingxyz/plumerize (Repo: plumerize)" in log
    assert "target tests passed on origin/main + jaingxyz/plumerize head" in log
    # the configured test_command (`echo target-tests`) wrote its own log
    tlogs = list(_jobs(home).glob(f"{CARD}.merge-*.target-tests.log"))
    assert tlogs and "target-tests" in tlogs[0].read_text()
    assert "target base main fast-forwarded to" in log
    assert any(c.startswith("pr merge ") for c in calls)


def test_demo_target_no_delete_branch_no_force_no_push_to_main(tmp_path):
    res, home, calls, _ = _run(tmp_path, "Repo: plumerize. Data class: O.\n", target=True)
    assert res.returncode == 0, _merge_log(home)
    assert any(c.startswith("pr merge ") for c in calls)  # the merge call was really recorded
    for c in calls:
        assert "--delete-branch" not in c and "--force" not in c and "push" not in c, c
    s = MERGE_SH.read_text()
    assert "--delete-branch" not in s and "push --force" not in s and not re.search(r"git push\b.*\bmain\b", s)

