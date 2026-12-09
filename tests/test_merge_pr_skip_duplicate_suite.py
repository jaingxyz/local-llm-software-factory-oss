"""Test once: the merge helper skips the post-merge suite when the merged tree is the pre-merge tested tree.

Unit tests drive factory.merge_tested_tree on real temp git repos. End-to-end tests run
ops/hermes/factory-merge-pr.sh with the recording fake ``gh`` (its ``pr merge`` plays GitHub's side
through $HOME/on-merge.sh) for the default target (factory pytest) and a second target (its own
test_command from a temp targets config). Nothing touches the network or the real home.
"""
import json
import subprocess
import sys
from pathlib import Path

from factory import health_watch
from factory import merge_tested_tree as mt
from tests.test_factory_71_merge_gate import CARD, _jobs, _merge_log
from tests.test_merge_pr_target_precheck import GITHUB_MERGE, TARGET_CARD, _install_merge_hook
from tests.test_merge_pr_target_slug import _git, _run

REPO = Path(__file__).resolve().parent.parent
MERGE_SH = REPO / "ops" / "hermes" / "factory-merge-pr.sh"
DEFAULT_CARD = "Repo: local-llm-software-factory. Data class: O.\n"
SKIP = "post-merge suite skipped: identical to pre-merge tested tree"
assert mt.SKIP_LINE == SKIP

# GitHub's side of `gh pr merge` for the factory repo fixture (origin.git), like GITHUB_MERGE for the target.
FACTORY_MERGE = GITHUB_MERGE.replace("plumerize-origin.git", "origin.git")


def _advance(origin: str, name: str, body: str) -> str:
    """Hook snippet: someone else lands <name> on origin main before GitHub merges the PR."""
    return (f's2="$HOME/adv-{name.replace("/", "-")}"\n'
            f'git clone -q "$HOME/{origin}" "$s2"\n'
            f'mkdir -p "$(dirname "$s2/{name}")"\n'
            f"printf '%s\\n' '{body}' > \"$s2/{name}\"\n"
            f'git -C "$s2" add -A && git -C "$s2" commit -qm "other change" && git -C "$s2" push -q origin main\n')


# --- unit: factory.merge_tested_tree ---------------------------------------------------------------------------

def _repo_with_merge(tmp_path: Path):
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "a.txt").write_text("a\n")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "base")
    _git(r, "checkout", "-qb", "pr")
    (r / "b.txt").write_text("b\n")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "pr")
    _git(r, "checkout", "-q", "main")
    _git(r, "merge", "-q", "--no-ff", "--no-edit", "pr")
    return r


def test_record_then_check_identical_merge_skips(tmp_path):
    r = _repo_with_merge(tmp_path)
    rec = tmp_path / "rec.json"
    assert mt.main(["record", "--repo", str(r), "--ref", "HEAD", "--out", str(rec)]) == 0
    data = json.loads(rec.read_text())
    assert data["base"] == _git(r, "rev-parse", "HEAD^1").stdout.strip()
    assert data["head"] == _git(r, "rev-parse", "pr").stdout.strip()
    assert data["tree"] == _git(r, "rev-parse", "HEAD^{tree}").stdout.strip()
    # GitHub's merge commit: same parents and tree, different commit (time, message)
    _git(r, "reset", "-q", "--hard", "HEAD^1")
    _git(r, "merge", "-q", "--no-ff", "-m", "Merge pull request #7", "pr")
    assert mt.check(str(r), "main", rec) == (True, SKIP)


def test_check_runs_when_base_moved(tmp_path):
    r = _repo_with_merge(tmp_path)
    rec = tmp_path / "rec.json"
    mt.main(["record", "--repo", str(r), "--ref", "HEAD", "--out", str(rec)])
    _git(r, "reset", "-q", "--hard", "HEAD^1")
    (r / "c.txt").write_text("c\n")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "other")
    _git(r, "merge", "-q", "--no-ff", "--no-edit", "pr")
    ok, why = mt.check(str(r), "main", rec)
    assert not ok and why.startswith("base moved")


def test_check_runs_when_tree_differs(tmp_path):
    r = _repo_with_merge(tmp_path)
    rec = tmp_path / "rec.json"
    mt.main(["record", "--repo", str(r), "--ref", "HEAD", "--out", str(rec)])
    (r / "a.txt").write_text("changed in the merge\n")
    _git(r, "commit", "-q", "--amend", "-a", "--no-edit")   # same parents, different tree
    ok, why = mt.check(str(r), "main", rec)
    assert not ok and why.startswith("tree differs")


def test_check_runs_without_record_or_merge_commit(tmp_path):
    r = _repo_with_merge(tmp_path)
    ok, why = mt.check(str(r), "main", tmp_path / "missing.json")
    assert not ok and "no readable pre-merge record" in why
    rec = tmp_path / "rec.json"
    mt.main(["record", "--repo", str(r), "--ref", "HEAD", "--out", str(rec)])
    ok, why = mt.check(str(r), "main~1", rec)   # a plain commit has no second parent
    assert not ok and "not a readable merge commit" in why
    rec.write_text("{not json")
    assert mt.check(str(r), "main", rec)[0] is False


def test_cli_check_prints_the_exact_skip_line(tmp_path):
    r = _repo_with_merge(tmp_path)
    rec = tmp_path / "rec.json"
    mt.main(["record", "--repo", str(r), "--ref", "HEAD", "--out", str(rec)])
    out = subprocess.run([sys.executable, "-m", "factory.merge_tested_tree", "check", "--repo", str(r),
                          "--ref", "main", "--record", str(rec)], capture_output=True, text=True, cwd=str(REPO))
    assert out.returncode == 0 and out.stdout.strip() == SKIP


# --- end to end: default target (factory pytest) -----------------------------------------------------------------

def _post_logs(home: Path, suffix: str):
    return list(_jobs(home).glob(f"{CARD}.merge-*.{suffix}"))


def test_default_target_skips_post_merge_suite_on_identical_tree(tmp_path):
    res, home, calls, _ = _run(tmp_path, DEFAULT_CARD, before=lambda h, t: _install_merge_hook(h, FACTORY_MERGE))
    log = _merge_log(home)
    assert res.returncode == 0, log
    assert SKIP in log
    assert _post_logs(home, "pretests.log") and not _post_logs(home, "tests.log")   # the suite ran once
    assert list(_jobs(home).glob(f"{CARD}.merge-*.tested-tree.json"))
    assert not health_watch.merged_failures(str(_jobs(home)))
    reports = (home / "reports.log").read_text()
    assert "MERGED" in reports and "post-merge run skipped (identical tree" in reports


def test_default_target_runs_post_merge_suite_when_base_moved(tmp_path):
    hook = _advance("origin.git", "docs/other.md", "other") + FACTORY_MERGE
    res, home, _, _ = _run(tmp_path, DEFAULT_CARD, before=lambda h, t: _install_merge_hook(h, hook))
    log = _merge_log(home)
    assert res.returncode == 0, log
    assert SKIP not in log and "post-merge suite runs: base moved" in log
    assert _post_logs(home, "tests.log")


def test_default_target_post_merge_failure_records_health_watch_failure(tmp_path):
    hook = _advance("origin.git", "tests/test_landed.py", "def test_landed():\n    assert False") + FACTORY_MERGE
    res, home, _, _ = _run(tmp_path, DEFAULT_CARD, before=lambda h, t: _install_merge_hook(h, hook))
    log = _merge_log(home)
    assert res.returncode == 1
    assert SKIP not in log and "FAIL: merged" in log and "pytest on main failed" in log
    jobs = str(_jobs(home))
    fails = health_watch.merged_failures(jobs)
    assert len(fails) == 1 and fails[0]["card"] == CARD
    assert fails[0]["signature"].startswith("post-merge-pytest:")
    # the health watch still reverts on a repeated signature
    health_watch.record_merged_failure(jobs, "later-card", fails[0]["signature"])
    assert health_watch.repeated_failure(jobs, 2)[0] == CARD


# --- end to end: a second target (its own test_command) ---------------------------------------------------------

COUNT_CMD = 'echo run >> "$HOME/target-runs"; echo "1 passed"'


def _runs(home: Path) -> int:
    p = home / "target-runs"
    return len(p.read_text().splitlines()) if p.exists() else 0


def test_second_target_skips_post_merge_run_of_its_test_command(tmp_path):
    res, home, _, _ = _run(tmp_path, TARGET_CARD, target=True, test_command=COUNT_CMD,
                           before=lambda h, t: _install_merge_hook(h, GITHUB_MERGE))
    log = _merge_log(home)
    assert res.returncode == 0, log
    assert SKIP in log and _runs(home) == 1
    assert not _post_logs(home, "target-posttests.log") and not _post_logs(home, "tests.log")
    assert not health_watch.merged_failures(str(_jobs(home)))


def test_second_target_runs_its_test_command_again_when_base_moved(tmp_path):
    hook = _advance("plumerize-origin.git", "other.txt", "other") + GITHUB_MERGE
    res, home, _, _ = _run(tmp_path, TARGET_CARD, target=True, test_command=COUNT_CMD,
                           before=lambda h, t: _install_merge_hook(h, hook))
    log = _merge_log(home)
    assert res.returncode == 0, log
    assert "post-merge suite runs: base moved" in log and _runs(home) == 2
    assert _post_logs(home, "target-posttests.log")
    assert not _post_logs(home, "tests.log")   # the factory pytest never runs for a target card


def test_second_target_post_merge_failure_fails_without_factory_revert_record(tmp_path):
    hook = _advance("plumerize-origin.git", "landed.txt", "x") + GITHUB_MERGE
    res, home, _, _ = _run(tmp_path, TARGET_CARD, target=True, test_command="test ! -f landed.txt",
                           before=lambda h, t: _install_merge_hook(h, hook))
    log = _merge_log(home)
    assert res.returncode == 1
    assert "FAIL: merged" in log and "target test command on jaingxyz/plumerize main failed rc=1" in log
    assert not health_watch.merged_failures(str(_jobs(home)))   # the watch reverts the factory repo only


def test_script_uses_the_same_rule_for_both_targets():
    s = MERGE_SH.read_text()
    assert s.count('_pmrec "$TW') == 2                         # both pre-merge gates record
    assert '_pmchk "$TR_PATH" "$TR_BASE"' in s and '_pmchk "$R" "$B"' in s
    assert s.count('eval "$TR_TEST"') == 2                    # the target's own command, before and after
