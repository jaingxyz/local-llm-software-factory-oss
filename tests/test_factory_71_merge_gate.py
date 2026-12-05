"""Tests: factory-71 Claude review hard merge gate.

* factory-review-merge-gate.sh holds unless the status is done + Claude review_route + verdict=APPROVE + tests ok,
  and really invokes factory-merge-pr.sh when it passes.
* factory-merge-pr.sh refuses (locally, before any GitHub call) unless the LATEST round has a Claude APPROVE,
  runs pytest on origin/<base> + PR head BEFORE gh pr merge, and fails closed when it cannot.
* factory-job.sh treats an agy APPROVE as advisory: a separate Claude review runs, else the round holds.

No live network: a fake ``gh`` is installed at $HOME/.local/bin (first on the script's PATH) and logs every call;
tokens are stripped from the environment and git "origin" is a local bare repo.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_ops_reviewer_fallback import _run_review_fallback_bash

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE_SH = REPO_ROOT / "ops" / "hermes" / "factory-review-merge-gate.sh"
MERGE_SH = REPO_ROOT / "ops" / "hermes" / "factory-merge-pr.sh"
JOB_SH = REPO_ROOT / "ops" / "hermes" / "factory-job.sh"
CARD = "test-card"
PR_URL = "https://github.com/jaingxyz/local-llm-software-factory/pull/7"
CLAUDE_NATIVE = "hermes-cron-claude-native"
CLAUDE_TOKENFILE = "hermes-cron-claude-tokenfile-fallback"
AGY = "hermes-cron-agy-review"

FAKE_GH = r"""#!/bin/bash
# Fake gh for factory-71 tests: logs every call, never touches the network.
echo "$*" >> "$HOME/gh-calls.log"
a=" $* "
case "$a" in
  *" api repos/"*) cat "$HOME/gh-visibility" 2>/dev/null || echo private ;;
  *" pr list "*"--state open"*) cat "$HOME/gh-open-pr" 2>/dev/null ;;
  *" pr list "*"--state merged"*"mergeCommit"*) echo 0123456789abcdef0123456789abcdef01234567 ;;
  *" pr list "*"--state merged"*) echo "https://github.com/jaingxyz/local-llm-software-factory/pull/7" ;;
  *" pr view "*"--json title"*) [ -f "$HOME/gh-pr-title-fail" ] && exit 1; cat "$HOME/gh-pr-title" 2>/dev/null || echo "Update the software factory" ;;
  *" pr view "*"--json body"*) [ -f "$HOME/gh-pr-body-fail" ] && exit 1; cat "$HOME/gh-pr-body" 2>/dev/null ;;
  *" pr view "*"mergeable,baseRefName"*) echo "main MERGEABLE" ;;
  *" pr view "*"baseRefName"*) echo main ;;
  *" pr view "*"headRefName"*) echo card/test-card ;;
  *" pr view "*"--json number"*) echo 7 ;;
  *" pr view "*"headRefOid"*) cat "$HOME/gh-head-oid" 2>/dev/null ;;
  *" pr merge "*) exit 0 ;;
esac
exit 0
"""


def _git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True, check=True)


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    for sub in (".hermes/handoffs/jobs", ".hermes/handoffs/tasks", ".hermes/backups", ".hermes/bin",
                ".local/bin", ".config/gh"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    gh = home / ".local" / "bin" / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    rep = home / ".hermes" / "bin" / "factory-report.sh"
    rep.write_text('#!/bin/bash\necho "$*" >> "$HOME/reports.log"\n')
    rep.chmod(0o755)
    # factory-141: the merge script now checks the PR title/body; fixtures need a
    # standalone pair so existing design-impact and merge tests still reach later gates.
    (home / "gh-pr-title").write_text("Update the software factory\n")
    (home / "gh-pr-body").write_text(
        "This fixture PR has a standalone body.\n\n"
        f"<!-- factory-card: {CARD} -->\n"
    )
    return home


def _env(home: Path) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST")}
    env["HOME"] = str(home)
    env["GH_CONFIG_DIR"] = str(home / ".config" / "gh")  # even a real gh would be unauthenticated
    env["PATH"] = f"{home / '.local' / 'bin'}:{env.get('PATH', '')}"
    env["FACTORY_PYTHON"] = sys.executable
    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@t"), ("GIT_COMMITTER_NAME", "t"),
                 ("GIT_COMMITTER_EMAIL", "t@t")):
        env[k] = v
    return env


def _jobs(home: Path) -> Path:
    return home / ".hermes" / "handoffs" / "jobs"


def _gh_calls(home: Path) -> str:
    p = home / "gh-calls.log"
    return p.read_text() if p.exists() else ""


def _merge_log(home: Path) -> str:
    return "".join(p.read_text() for p in sorted(_jobs(home).glob(f"{CARD}.merge-*.log"))
                   if "tests" not in p.name)


def _status(home: Path, rn: int, line: str):
    (_jobs(home) / f"{CARD}.r{rn}.status").write_text(line + "\n")


# factory-97: the merge gate needs a docs/design/ touch or this line; fixture PRs carry it in their commit.
PR_COMMIT_MSG = "pr\n\nDesign impact: none — test fixture PR, no design change\n"

PLAN_DOC_FOR_GATE = """# Software factory design

### Current plan (updated 2026-11-30, America/Los_Angeles)

**Goal.** A factory anyone can install fresh.

**Done (30 Nov 2026, America/Los_Angeles).**
- Local-only review path (PR #181).

**Next (in order).**
- Start the test VM on demand.
"""



def _repo(home: Path, pr_test_body: str = None, pr_msg: str = PR_COMMIT_MSG, pr_files: dict = None) -> str:
    """Local bare 'origin' with main (one passing test) + refs/pull/7/head; returns PR head sha."""
    origin = home / "origin.git"
    _git(home, "init", "-q", "--bare", "-b", "main", str(origin))
    repo = home / "code" / "local-llm-software-factory"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_base.py").write_text("def test_base():\n    assert True\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "main")
    head = None
    if pr_test_body is not None:
        _git(repo, "checkout", "-qb", f"card/{CARD}")
        (repo / "tests" / "test_pr.py").write_text(pr_test_body)
        for rel, content in (pr_files or {}).items():
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(content)
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", pr_msg)
        head = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "push", "-q", "origin", "HEAD:refs/pull/7/head")
        _git(repo, "checkout", "-q", "main")
        _git(repo, "branch", "-qD", f"card/{CARD}")  # not local: the script must fetch pull/7/head
        (home / "gh-head-oid").write_text(head + "\n")
        (home / "gh-open-pr").write_text(PR_URL + "\n")
    return head


def _run_merge(home: Path, arg: str = CARD):
    return subprocess.run(["bash", str(MERGE_SH), arg], env=_env(home), capture_output=True, text=True, timeout=300)


# ---------------------------------------------------------------------------
# factory-review-merge-gate.sh
# ---------------------------------------------------------------------------


def _run_gate(home: Path, rn: int = 1):
    stub = home / ".hermes" / "bin" / "factory-merge-pr.sh"
    stub.write_text('#!/bin/bash\necho "$*" >> "$HOME/merge-pr-calls.log"\nexit 0\n')
    stub.chmod(0o755)
    return subprocess.run(["bash", str(GATE_SH), CARD, str(rn)], env=_env(home), capture_output=True, text=True,
                          timeout=120)


class TestReviewMergeGate:
    @pytest.mark.parametrize("route", [CLAUDE_NATIVE, CLAUDE_TOKENFILE])
    def test_claude_approve_merges(self, tmp_path, route):
        home = _home(tmp_path)
        _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={route} verdict=APPROVE")
        res = _run_gate(home)
        assert res.returncode == 0, res.stdout + res.stderr
        assert (home / "merge-pr-calls.log").read_text().strip() == CARD
        assert (_jobs(home) / f"{CARD}.merged").exists()
        assert (home / ".hermes" / "handoffs" / "tasks" / f"{CARD}.done").exists()

    @pytest.mark.parametrize("line", [
        f"done engine=claude tests=0 review_route={AGY} verdict=APPROVE",
        "done engine=claude tests=0 verdict=APPROVE",
        "done engine=claude tests=0 review_route=grok-interim-review verdict=APPROVE",
        f"running engine=claude tests=1 review_route={CLAUDE_NATIVE} verdict=APPROVE",
        f"done engine=claude tests=0 review_route={CLAUDE_NATIVE} verdict=CHANGES",
        f"done engine=claude tests=1 review_route={CLAUDE_NATIVE} verdict=APPROVE",
        # factory-job.sh hold line: the advisory agy APPROVE token must never count as verdict=APPROVE
        f"done engine=claude tests=0 guest=skip review_route={AGY} verdict=none agy_advisory=APPROVE "
        "hold=claude-review-retry",
    ], ids=["agy", "missing-route", "unknown-route", "not-done", "not-approve", "tests-red", "agy-advisory-hold"])
    def test_holds(self, tmp_path, line):
        home = _home(tmp_path)
        _status(home, 1, line)
        res = _run_gate(home)
        assert res.returncode == 10, res.stdout + res.stderr
        assert "holding" in res.stdout
        assert not (home / "merge-pr-calls.log").exists()


    def test_cleanup_failure_does_not_fail_the_gate(self, tmp_path):
        """The post-done branch cleanup is best-effort; a failure must not change exit 0."""
        home = _home(tmp_path)
        repo = home / "code" / "local-llm-software-factory"
        (repo / "factory" / "runner").mkdir(parents=True)
        (repo / "factory" / "__init__.py").write_text("")
        (repo / "factory" / "runner" / "__init__.py").write_text("")
        (repo / "factory" / "runner" / "branch_cleanup.py").write_text(
            "import sys\n"
            "def main(argv=None):\n"
            "    print(\"cleanup boom\")\n"
            "    return 1\n"
            "if __name__ == \"__main__\":\n"
            "    sys.exit(main())\n"
        )
        _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={CLAUDE_TOKENFILE} verdict=APPROVE")
        res = _run_gate(home)
        assert res.returncode == 0, res.stdout + res.stderr
        assert (home / ".hermes" / "handoffs" / "tasks" / f"{CARD}.done").exists()
        assert "branch-cleanup warning" in res.stdout

# ---------------------------------------------------------------------------
# factory-merge-pr.sh: Claude review gate (refusals happen before any GitHub call)
# ---------------------------------------------------------------------------


class TestMergePrGate:
    def _refused(self, home):
        if not (home / "code" / "local-llm-software-factory").exists():
            _repo(home)
        res = _run_merge(home)
        assert res.returncode == 1
        log = _merge_log(home)
        assert "no Claude APPROVE review recorded" in log or "refusing to merge" in log, log
        calls = _gh_calls(home)
        assert "api repos" not in calls and "pr merge" not in calls, calls  # refused locally, no GitHub call
        return log

    def test_fake_gh_is_the_one_used(self, tmp_path):
        """If the real gh were reached, the visibility check would not see the fake 'public' answer."""
        home = _home(tmp_path)
        _repo(home)
        (home / "gh-visibility").write_text("public\n")
        _status(home, 1, f"done engine=claude tests=0 review_route={CLAUDE_NATIVE} verdict=APPROVE")
        res = _run_merge(home)
        assert res.returncode == 1
        assert "repo not confirmed private" in _merge_log(home)
        assert "api repos/jaingxyz/local-llm-software-factory" in _gh_calls(home)

    @pytest.mark.parametrize("route", [CLAUDE_NATIVE, CLAUDE_TOKENFILE])
    def test_claude_status_approve_passes_gate(self, tmp_path, route):
        home = _home(tmp_path)
        _repo(home)  # no open PR -> stops right after the gate at "no open PR"
        _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={route} verdict=APPROVE")
        res = _run_merge(home)
        log = _merge_log(home)
        assert res.returncode == 1
        assert "claude review gate ok" in log and "no open PR" in log, log
        calls = _gh_calls(home)
        assert "api repos/" in calls and f"pr list --head card/{CARD} --state open" in calls
        assert "pr merge" not in calls

    def test_claude_artifact_for_latest_round_passes_gate(self, tmp_path):
        home = _home(tmp_path)
        _repo(home)
        _status(home, 2, f"done engine=claude tests=0 review_route={AGY} verdict=none agy_advisory=APPROVE "
                         "hold=claude-review-retry")
        (_jobs(home) / f"{CARD}.r2.review.md.claude").write_text("# review\n\nVERDICT: APPROVE\n\nLGTM.\n")
        _run_merge(home)
        log = _merge_log(home)
        assert "claude review gate ok" in log and "r2.review.md.claude" in log, log

    def test_agy_approve_refuses(self, tmp_path):
        home = _home(tmp_path)
        _status(home, 1, f"done engine=claude tests=0 review_route={AGY} verdict=APPROVE")
        self._refused(home)

    def test_missing_review_route_refuses(self, tmp_path):
        home = _home(tmp_path)
        _status(home, 1, "done engine=claude tests=0 verdict=APPROVE")
        self._refused(home)

    def test_no_status_refuses(self, tmp_path):
        self._refused(_home(tmp_path))

    def test_advisory_token_is_not_a_verdict(self, tmp_path):
        home = _home(tmp_path)
        _status(home, 1, f"done engine=claude tests=0 review_route={CLAUDE_NATIVE} verdict=none "
                         "agy_advisory=APPROVE hold=claude-review-retry")
        self._refused(home)

    def test_latest_round_not_approved_ignores_older_claude_approve(self, tmp_path):
        """r2 had no Claude verdict (agy fallback) and wrote no .claude file: r1's Claude APPROVE must not count."""
        home = _home(tmp_path)
        _status(home, 1, f"done engine=claude tests=0 review_route={CLAUDE_NATIVE} verdict=APPROVE")
        (_jobs(home) / f"{CARD}.r1.review.md.claude").write_text("VERDICT: APPROVE\n")
        _status(home, 2, f"done engine=claude tests=0 review_route={AGY} verdict=none")
        self._refused(home)

    def test_latest_round_changes_requested_ignores_older_approve(self, tmp_path):
        home = _home(tmp_path)
        (_jobs(home) / f"{CARD}.r1.review.md.claude").write_text("VERDICT: APPROVE\n")
        _status(home, 2, f"done engine=claude tests=0 review_route={CLAUDE_NATIVE} verdict=CHANGES")
        (_jobs(home) / f"{CARD}.r2.review.md.claude").write_text("VERDICT: CHANGES REQUESTED\n")
        self._refused(home)

    def test_round_10_sorts_after_round_9(self, tmp_path):
        home = _home(tmp_path)
        _status(home, 9, f"done engine=claude tests=0 review_route={CLAUDE_NATIVE} verdict=APPROVE")
        _status(home, 10, f"done engine=claude tests=0 review_route={CLAUDE_NATIVE} verdict=CHANGES")
        self._refused(home)

    def test_quoted_verdict_string_does_not_pass(self, tmp_path):
        home = _home(tmp_path)
        _status(home, 1, f"done engine=claude tests=0 review_route={AGY} verdict=none")
        (_jobs(home) / f"{CARD}.r1.review.md.claude").write_text(
            "The prompt says: final line exactly VERDICT: APPROVE or CHANGES REQUESTED.\n"
            "VERDICT: APPROVE\n"
            "...after re-checking:\n"
            "VERDICT: CHANGES REQUESTED\n\nSee issues.\n")
        self._refused(home)

    def test_unnumbered_claude_review_must_be_newer_than_status(self, tmp_path):
        home = _home(tmp_path)
        _repo(home)
        _status(home, 1, f"done engine=claude tests=0 review_route={AGY} verdict=none")
        art = _jobs(home) / f"{CARD}.claude-review.md"
        art.write_text("VERDICT: APPROVE\n")
        st = _jobs(home) / f"{CARD}.r1.status"
        os.utime(art, (1_000_000, 1_000_000))
        os.utime(st, (2_000_000, 2_000_000))
        self._refused(home)
        os.utime(art, (3_000_000, 3_000_000))
        _run_merge(home)
        assert "claude review gate ok" in _merge_log(home)

    def test_red_tests_in_latest_status_refuse(self, tmp_path):
        home = _home(tmp_path)
        _status(home, 1, f"done engine=claude tests=1 review_route={CLAUDE_NATIVE} verdict=APPROVE")
        (_jobs(home) / f"{CARD}.r1.tests.log").write_text("FAILED tests/test_x.py::test_y\n")
        self._refused(home)

    def test_not_done_refuses(self, tmp_path):
        home = _home(tmp_path)
        _status(home, 1, "running engine=claude")
        self._refused(home)


# ---------------------------------------------------------------------------
# factory-merge-pr.sh: pre-merge pytest on origin/main + PR head, before gh pr merge
# ---------------------------------------------------------------------------


class TestMergePrPreMergeTests:
    def _approve(self, home):
        _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={CLAUDE_NATIVE} verdict=APPROVE")

    def test_green_pr_head_is_tested_then_merged_pinned_to_tested_sha(self, tmp_path):
        home = _home(tmp_path)
        head = _repo(home, "def test_pr():\n    assert True\n")
        self._approve(home)
        res = _run_merge(home)
        log = _merge_log(home)
        assert res.returncode == 0, log
        assert "pre-merge tests passed" in log, log
        pre = next(_jobs(home).glob(f"{CARD}.merge-*.pretests.log")).read_text()
        assert "2 passed" in pre, pre  # base test + the PR's own test both ran
        calls = _gh_calls(home)
        assert f"pr merge {PR_URL} --merge --match-head-commit {head}" in calls, calls

    def test_red_pr_head_never_reaches_gh_pr_merge(self, tmp_path):
        home = _home(tmp_path)
        _repo(home, "def test_pr():\n    assert False\n")
        self._approve(home)
        res = _run_merge(home)
        assert res.returncode == 1
        assert "pre-merge pytest" in _merge_log(home)
        assert "pr merge" not in _gh_calls(home)

    def test_unfetchable_pr_head_fails_closed(self, tmp_path):
        home = _home(tmp_path)
        _repo(home, "def test_pr():\n    assert True\n")
        (home / "gh-head-oid").write_text("f" * 40 + "\n")  # head GitHub reports != fetched pull/7/head
        self._approve(home)
        res = _run_merge(home)
        assert res.returncode == 1
        assert "refusing to merge untested" in _merge_log(home)
        assert "pr merge" not in _gh_calls(home)

    def test_no_origin_fails_closed(self, tmp_path):
        home = _home(tmp_path)
        head = _repo(home, "def test_pr():\n    assert True\n")
        _git(home / "code" / "local-llm-software-factory", "remote", "remove", "origin")
        assert head
        self._approve(home)
        res = _run_merge(home)
        assert res.returncode == 1
        assert "refusing to merge untested" in _merge_log(home)
        assert "pr merge" not in _gh_calls(home)

    # factory-97 design-impact gate (before gh pr merge, fails closed)
    def test_design_doc_touch_merges_without_exemption(self, tmp_path):
        home = _home(tmp_path)
        _repo(home, "def test_pr():\n    assert True\n", pr_msg="pr",
              pr_files={"docs/design/factory-design-consolidated.md": PLAN_DOC_FOR_GATE})
        self._approve(home)
        res = _run_merge(home)
        log = _merge_log(home)
        assert res.returncode == 0, log
        assert "design-impact gate rc=0" in log and "factory-design-consolidated.md" in log, log
        assert "pr merge" in _gh_calls(home)


    def test_other_design_doc_without_plan_update_refuses_before_merge(self, tmp_path):
        home = _home(tmp_path)
        _repo(home, "def test_pr():\n    assert True\n", pr_msg="pr",
              pr_files={"docs/design/x.md": "# design\n"})
        self._approve(home)
        res = _run_merge(home)
        log = _merge_log(home)
        assert res.returncode == 1
        assert "design-impact gate refused" in log and "rc=2" in log, log
        assert "pr merge" not in _gh_calls(home)

    def test_exemption_in_pr_body_merges(self, tmp_path):
        home = _home(tmp_path)
        _repo(home, "def test_pr():\n    assert True\n", pr_msg="pr")
        (home / "gh-pr-body").write_text(
            "Fix a typo.\n\nDesign impact: none — typo fix in a test helper\n\n"
            f"<!-- factory-card: {CARD} -->\n"
        )
        self._approve(home)
        res = _run_merge(home)
        log = _merge_log(home)
        assert res.returncode == 0, log
        assert "exemption: Design impact: none" in log, log

    def test_exemption_in_commit_message_merges(self, tmp_path):
        home = _home(tmp_path)
        _repo(home, "def test_pr():\n    assert True\n")  # PR_COMMIT_MSG carries the line
        self._approve(home)
        assert _run_merge(home).returncode == 0, _merge_log(home)

    @pytest.mark.parametrize("msg,body", [
        ("pr", ""),
        ("pr\n\nDesign impact: none —\n", ""),
        ("pr", "Design impact: none — <reason>\n"),
        ("pr", "Design impact: none\n"),
        ("pr\n\nDesign impact: yes — changes the merge gate\n", ""),
    ], ids=["nothing", "empty-reason", "placeholder", "no-dash-no-reason", "not-none"])
    def test_no_design_touch_no_valid_exemption_refuses_before_merge(self, tmp_path, msg, body):
        home = _home(tmp_path)
        _repo(home, "def test_pr():\n    assert True\n", pr_msg=msg)
        prefix = "This fixture PR has a standalone body.\n\n"
        suffix = f"\n<!-- factory-card: {CARD} -->\n"
        (home / "gh-pr-body").write_text(prefix + body + suffix)
        self._approve(home)
        res = _run_merge(home)
        log = _merge_log(home)
        assert res.returncode == 1
        assert "design-impact gate refused" in log and "rc=2" in log, log
        assert "pr merge" not in _gh_calls(home)
        assert not list(_jobs(home).glob(f"{CARD}.merge-*.pretests.log"))  # refused before pytest

    def test_unreadable_pr_body_fails_closed(self, tmp_path):
        home = _home(tmp_path)
        _repo(home, "def test_pr():\n    assert True\n")
        (home / "gh-pr-body-fail").write_text("1")
        self._approve(home)
        res = _run_merge(home)
        assert res.returncode == 1
        assert "cannot read PR body" in _merge_log(home)
        assert "pr merge" not in _gh_calls(home)

    def test_design_gate_runs_before_gh_pr_merge(self):
        s = MERGE_SH.read_text()
        assert "factory-97 design-impact gate" in s
        assert s.index("factory.docs.cli design-impact") < s.index('gh pr merge "$PR"')
        assert "factory.pr_description check" in s
        assert s.index("factory.pr_description check") < s.index('gh pr merge "$PR"')
        assert "factory.install_drift" in s
        # drift is report-only and runs after the merge
        assert s.index('gh pr merge "$PR"') < s.index("factory.install_drift")

    def test_stub_pr_body_refuses_before_merge(self, tmp_path):
        home = _home(tmp_path)
        _repo(home, "def test_pr():\n    assert True\n")
        (home / "gh-pr-title").write_text(f"{CARD}\n")
        (home / "gh-pr-body").write_text(
            f"Factory card {CARD} (auto-opened by factory-job.sh r1, engine=hermes). "
            f"Spec: ~/.hermes/handoffs/tasks/{CARD}.md\n"
        )
        self._approve(home)
        res = _run_merge(home)
        log = _merge_log(home)
        assert res.returncode == 1, log
        assert "PR description gate" in log and "refusing to merge" in log, log
        assert "pr merge" not in _gh_calls(home)
        assert not list(_jobs(home).glob(f"{CARD}.merge-*.pretests.log"))

    def test_unreadable_pr_title_fails_closed(self, tmp_path):
        home = _home(tmp_path)
        _repo(home, "def test_pr():\n    assert True\n")
        (home / "gh-pr-title-fail").write_text("1")
        self._approve(home)
        res = _run_merge(home)
        assert res.returncode == 1
        assert "cannot read PR title" in _merge_log(home)
        assert "pr merge" not in _gh_calls(home)

    def test_script_has_no_skip_path(self):
        s = MERGE_SH.read_text()
        assert "skipping pre-merge" not in s
        assert s.index("pre-merge pytest") < s.index('gh pr merge "$PR"')
        assert "--match-head-commit" in s

    def test_failed_test_ids_extraction(self, tmp_path):
        """The awk-based extraction must correctly pull test ids from pytest summary lines."""
        log = tmp_path / "log"
        # Real pytest summary line (no parentheses in test id)
        log.write_text("FAILED tests/test_agy_vm_trial.py::test_job_vm_trial_applied_skips_host_agy\n")
        out = subprocess.check_output(
            f"awk '/^(FAILED|ERROR) /{{print $2}}' {log} | paste -sd, -",
            shell=True, text=True).strip()
        assert out == "tests/test_agy_vm_trial.py::test_job_vm_trial_applied_skips_host_agy"

        # Parametrized test id (has parentheses)
        log.write_text("FAILED t.py::test_z[p(1)] - assert (1 == 2)\n")
        out = subprocess.check_output(
            f"awk '/^(FAILED|ERROR) /{{print $2}}' {log} | paste -sd, -",
            shell=True, text=True).strip()
        assert out == "t.py::test_z[p(1)]"

        # Multiple failures
        log.write_text(
            "FAILED tests/a.py::test_one\n"
            "ERROR tests/b.py::test_two\n")
        out = subprocess.check_output(
            f"awk '/^(FAILED|ERROR) /{{print $2}}' {log} | paste -sd, -",
            shell=True, text=True).strip()
        assert out == "tests/a.py::test_one,tests/b.py::test_two"


# ---------------------------------------------------------------------------
# factory-job.sh: agy APPROVE is advisory only
# ---------------------------------------------------------------------------


class TestJobAgyAdvisory:
    def test_agy_approve_triggers_separate_claude_review(self, tmp_path):
        res, _, rev = _run_review_fallback_bash(
            tmp_path, initial_reviewer="agy",
            agy_script="echo 'VERDICT: APPROVE'; exit 0",
            claude_script="echo 'VERDICT: APPROVE'; exit 0")
        assert res.returncode == 0, res.stderr
        assert "REVIEWER FALLBACK: agy -> claude" in res.stdout
        assert "FINAL_REVIEWER=claude" in res.stdout
        assert "FINAL_VERDICT=APPROVE" in res.stdout
        assert f"FINAL_ROUTE={CLAUDE_NATIVE}" in res.stdout

    def test_agy_approve_with_claude_changes_requested_is_not_approve(self, tmp_path):
        res, _, _ = _run_review_fallback_bash(
            tmp_path, initial_reviewer="agy",
            agy_script="echo 'VERDICT: APPROVE'; exit 0",
            claude_script="echo 'VERDICT: CHANGES REQUESTED'; exit 0")
        assert "FINAL_VERDICT=CHANGES REQUESTED" in res.stdout

    def test_agy_approve_without_claude_verdict_holds(self, tmp_path):
        res, _, rev = _run_review_fallback_bash(
            tmp_path, initial_reviewer="agy",
            agy_script="echo 'VERDICT: APPROVE'; exit 0",
            claude_script="echo 'quota exceeded' >&2; exit 1")
        assert "FINAL_VERDICT=none" in res.stdout
        assert "HOLD for Claude review retry" in rev.read_text()

    def test_claude_quota_then_agy_approve_holds_without_rerunning_claude(self, tmp_path):
        """Opt-in path (escalation_engine: agy): a Claude quota hit may use agy, but the
        agy APPROVE is advisory only and does not re-run Claude or merge."""
        res, _, rev = _run_review_fallback_bash(
            tmp_path, initial_reviewer="claude",
            agy_script="echo 'VERDICT: APPROVE'; exit 0",
            claude_script="echo 'quota exceeded' >&2; exit 1",
            opt_in_agy=True)
        assert "FINAL_REVIEWER=agy" in res.stdout
        assert "FINAL_VERDICT=none" in res.stdout
        assert res.stdout.count("REVIEWER FALLBACK") == 1
        assert "HOLD for Claude review retry" in rev.read_text()

    def test_claude_quota_without_agy_opt_in_does_not_drive_agy(self, tmp_path):
        """Default path: Claude is the escalation coder, so a quota hit does not fall back to agy."""
        res, _, _rev = _run_review_fallback_bash(
            tmp_path, initial_reviewer="claude",
            agy_script="echo 'VERDICT: APPROVE'; exit 0",
            claude_script="echo 'quota exceeded' >&2; exit 1")
        assert "FINAL_REVIEWER=claude" in res.stdout
        assert "FINAL_VERDICT=none" in res.stdout
        assert "REVIEWER FALLBACK" not in res.stdout

    def test_status_line_markers_and_hold_branch(self):
        s = JOB_SH.read_text()
        assert "sed -i ''" not in s  # macOS-only; markers go in the status echo itself
        assert "${AGY_ADVISORY:+ agy_advisory=$AGY_ADVISORY}${CLAUDE_HOLD:+ hold=claude-review-retry}" in s
        # the hold branch comes before (so instead of) queueing a fix round
        assert s.index('elif [ -n "$CLAUDE_HOLD" ]') < s.index('elif [ "$mode" = build ] && [ $round -lt 4 ] && {')
