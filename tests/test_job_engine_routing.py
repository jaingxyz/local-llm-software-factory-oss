"""factory-job.sh: a Claude round on a target repo is not silently routed to Hermes, and a no-change fix round
re-reviews commits pushed after the last CHANGES REQUESTED review (docs: a37487d keeps the other no-change case failing)."""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
JOB = (REPO / "ops" / "hermes" / "factory-job.sh").read_text()


def _preflight(data_root, worktree):
    env = dict(os.environ, FACTORY_DATA_ROOT=str(data_root), PYTHONPATH=str(REPO), PYTHONSAFEPATH="1")
    env.pop("FACTORY_KILL_FILE", None)
    return subprocess.run(
        [sys.executable, "-m", "factory.runner.hooks", "preflight", "--card", "factory-demo",
         "--worktree", str(worktree), "--engine", "claude", "--round", "2"],
        cwd=worktree, env=env, capture_output=True, text=True, timeout=60)


def test_target_worktree_without_config_fails_closed_to_local(tmp_path):
    """The failure mode this fixes: a worktree with no config/ reads as kill-switch-on."""
    out = _preflight(tmp_path, tmp_path)
    assert "route=local" in out.stdout


def test_factory_config_root_does_not_route_to_local(tmp_path):
    # a throwaway data root with a copy of the factory config: the preflight writes its state/ rows there, not into the checkout
    root = tmp_path / "root"
    shutil.copytree(REPO / "config", root / "config")
    wt = tmp_path / "wt"
    wt.mkdir()
    out = _preflight(root, wt)
    assert "route=local" not in out.stdout


def test_job_script_reads_factory_config_for_target_cards():
    m = re.search(r'\n  pf_root="\$R"[^\n]*\n\s*pf_out=\$\(FACTORY_DATA_ROOT="\$pf_root" ', JOB)
    assert m, "preflight must run with the factory repo as data root for every card"
    assert JOB.index("pf_root=") < JOB.index("grep -q \"route=local\"")


def _nochange_fn():
    m = re.search(r"^nochange_ok\(\)\{.*?return 0; \}$", JOB, re.S | re.M)
    assert m, "nochange_ok helper missing"
    return m.group(0)


def _git(cwd, *args, date=None):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    if date is not None:
        env["GIT_COMMITTER_DATE"] = env["GIT_AUTHOR_DATE"] = f"{date} +0000"
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


def _run(tmp_path, *, review=None, commit_age_vs_review=0, erc=0, rnd=2, ahead=1):
    """commit_age_vs_review > 0 means the HEAD commit is newer than the review file."""
    wt, jobs = tmp_path / "wt", tmp_path / "jobs"
    wt.mkdir(); jobs.mkdir()
    base_t = 1_800_000_000
    _git(wt, "init", "-q")
    _git(wt, "commit", "-q", "--allow-empty", "-m", "c", date=base_t + commit_age_vs_review)
    if review is not None:
        p = jobs / f"factory-demo.r{rnd - 1}.review.md"
        p.write_text(review)
        os.utime(p, (base_t, base_t))
    script = f'J="{jobs}"; card=factory-demo; round={rnd}; erc={erc}; PY="{sys.executable}"\n{_nochange_fn()}\nnochange_ok {ahead}\n'
    return subprocess.run(["bash", "-c", script], cwd=wt, capture_output=True, text=True).returncode


CR = "## Review\n\nVERDICT: CHANGES REQUESTED\n"


def test_no_prior_review_continues(tmp_path):
    assert _run(tmp_path) == 0


def test_prior_non_cr_review_continues(tmp_path):
    assert _run(tmp_path, review="VERDICT: APPROVE\n") == 0


def test_cr_review_and_nothing_new_is_still_empty(tmp_path):
    assert _run(tmp_path, review=CR, commit_age_vs_review=-10) == 1


def test_cr_review_and_commit_pushed_after_it_continues(tmp_path):
    assert _run(tmp_path, review=CR, commit_age_vs_review=10) == 0


def test_not_ahead_of_base_is_empty(tmp_path):
    assert _run(tmp_path, ahead=0) == 1


def test_engine_failure_is_empty(tmp_path):
    assert _run(tmp_path, erc=1) == 1


def test_round_one_is_empty(tmp_path):
    assert _run(tmp_path, rnd=1) == 1
