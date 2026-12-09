"""factory-156b: the merge script's pre-merge check and post-merge fast-forward for a target repo.

Runs ops/hermes/factory-merge-pr.sh end to end with the recording fake ``gh`` from the
factory-71 tests and a temp git checkout (with its own bare origin) standing in for the target.
"""
from pathlib import Path

from tests.test_factory_71_merge_gate import CARD, FAKE_GH, _jobs, _merge_log
from tests.test_merge_pr_target_slug import _git, _run

TARGET_CARD = "Repo: plumerize. Data class: O.\n"
# Fake gh whose `pr merge` runs $HOME/on-merge.sh, so a test can play GitHub's side of the merge.
MERGE_HOOK = '*" pr merge "*) [ -x "$HOME/on-merge.sh" ] && "$HOME/on-merge.sh"; exit 0 ;;'
assert '*" pr merge "*) exit 0 ;;' in FAKE_GH


def _merge_calls(calls):
    return [c for c in calls if c.startswith("pr merge ")]


def _commit(repo: Path, name: str, msg: str) -> str:
    (repo / name).write_text(msg + "\n")
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _advance_origin(home: Path, name: str) -> str:
    """Add one commit to the target origin's main from a scratch clone; returns its sha."""
    scratch = home / f"scratch-{name}"
    _git(home, "clone", "-q", str(home / "plumerize-origin.git"), str(scratch))
    sha = _commit(scratch, name, f"origin {name}")
    _git(scratch, "push", "-q", "origin", "main")
    return sha


def _install_merge_hook(home: Path, script: str):
    gh = home / ".local" / "bin" / "gh"
    gh.write_text(FAKE_GH.replace('*" pr merge "*) exit 0 ;;', MERGE_HOOK))
    hook = home / "on-merge.sh"
    hook.write_text("#!/bin/bash\nset -euo pipefail\n" + script)
    hook.chmod(0o755)


# GitHub's side of `gh pr merge`: merge refs/pull/7/head into the target origin's main.
GITHUB_MERGE = """s="$HOME/gh-merge-scratch"
git clone -q "$HOME/plumerize-origin.git" "$s"
git -C "$s" fetch -q origin pull/7/head
git -C "$s" merge -q --no-ff --no-edit FETCH_HEAD
git -C "$s" push -q origin main
"""


def test_default_card_runs_the_factory_test_command(tmp_path):
    res, home, calls, head = _run(tmp_path, "Repo: local-llm-software-factory. Data class: O.\n")
    assert res.returncode == 0, _merge_log(home)
    log = _merge_log(home)
    assert f"pre-merge tests passed on origin/main + " in log
    assert list(_jobs(home).glob(f"{CARD}.merge-*.pretests.log"))
    assert not list(_jobs(home).glob(f"{CARD}.merge-*.target-tests.log"))
    assert "target tests passed" not in log and "target base" not in log
    assert len(_merge_calls(calls)) == 1


def test_target_card_runs_target_test_command_in_the_target_checkout(tmp_path):
    cmd = 'git rev-parse --path-format=absolute --git-common-dir > "$HOME/target-git-dir"; echo target-tests'
    res, home, calls, head = _run(tmp_path, TARGET_CARD, target=True, test_command=cmd)
    assert res.returncode == 0, _merge_log(home)
    ran_in = Path((home / "target-git-dir").read_text().strip())
    assert ran_in.resolve() == (home / "code" / "plumerize" / ".git").resolve()
    # the factory test command did not run for the target card
    assert not list(_jobs(home).glob(f"{CARD}.merge-*.pretests.log"))
    assert "target tests passed on origin/main + jaingxyz/plumerize head" in _merge_log(home)
    assert len(_merge_calls(calls)) == 1


def test_failing_target_test_command_blocks_the_merge(tmp_path):
    res, home, calls, _ = _run(tmp_path, TARGET_CARD, target=True, test_command="echo boom; exit 3")
    assert res.returncode == 1
    assert "target test command failed rc=3" in _merge_log(home)
    assert _merge_calls(calls) == []


def test_post_merge_fast_forwards_the_target_base_with_ff_only(tmp_path):
    res, home, calls, _ = _run(tmp_path, TARGET_CARD, target=True,
                               before=lambda h, t: _install_merge_hook(h, GITHUB_MERGE))
    assert res.returncode == 0, _merge_log(home)
    assert len(_merge_calls(calls)) == 1
    repo = home / "code" / "plumerize"
    origin_main = _git(home, "--git-dir", str(home / "plumerize-origin.git"), "rev-parse", "main").stdout.strip()
    assert _git(repo, "rev-parse", "main").stdout.strip() == origin_main
    # the local main moved by a fast-forward (no merge commit made locally, no reset)
    reflog = _git(repo, "reflog", "-1", "main").stdout
    assert "fast-forward" in reflog.lower() and "reset" not in reflog.lower(), reflog
    assert f"target base main fast-forwarded to {origin_main[:7]}" in _merge_log(home)


def test_diverged_target_base_aborts_before_merge_without_reset(tmp_path):
    state = {}

    def diverge(home, repo):
        state["local"] = _commit(repo, "local.txt", "local only")
        _advance_origin(home, "remote.txt")

    res, home, calls, _ = _run(tmp_path, TARGET_CARD, target=True, before=diverge)
    assert res.returncode == 1
    assert "FAIL: target base main cannot fast-forward to origin/main; refusing to merge" in _merge_log(home)
    assert _merge_calls(calls) == []
    repo = home / "code" / "plumerize"
    assert _git(repo, "rev-parse", "main").stdout.strip() == state["local"]


def test_diverged_target_base_after_merge_aborts_without_reset(tmp_path):
    # GitHub merges, and meanwhile someone committed on the target's local main: the ff step must refuse.
    local_commit = (
        GITHUB_MERGE
        + 'r="$HOME/code/plumerize"\n'
        + 'echo local > "$r/local.txt"; git -C "$r" add local.txt; git -C "$r" commit -qm local\n'
        + 'git -C "$r" rev-parse HEAD > "$HOME/local-sha"\n'
    )
    res, home, calls, _ = _run(tmp_path, TARGET_CARD, target=True,
                               before=lambda h, t: _install_merge_hook(h, local_commit))
    assert res.returncode == 1
    assert len(_merge_calls(calls)) == 1
    log = _merge_log(home)
    assert "FAIL: target base main cannot fast-forward to origin/main after merge (merged on GitHub)" in log
    repo = home / "code" / "plumerize"
    assert _git(repo, "rev-parse", "main").stdout.strip() == (home / "local-sha").read_text().strip()
    assert "reset" not in _git(repo, "reflog", "-1", "main").stdout.lower()


def test_script_never_resets_or_forces_the_target_base():
    s = (Path(__file__).resolve().parent.parent / "ops" / "hermes" / "factory-merge-pr.sh").read_text()
    assert 'git -C "$TR_PATH" reset' not in s
    assert 'merge -q --ff-only "origin/$TR_BASE"' in s
    assert "push --force" not in s and "reset --hard" not in s
