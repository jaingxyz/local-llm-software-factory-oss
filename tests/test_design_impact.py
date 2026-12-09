"""Tests for factory.docs.design_impact — the factory-97 per-PR design-impact gate.

Fixture files only (and one throwaway local git repo); no GitHub, no live factory.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from factory.docs import design_impact as di
from factory.docs.cli import cli

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECK_SH = REPO_ROOT / "ops" / "hermes" / "design-impact-check.sh"
JOB_SH = REPO_ROOT / "ops" / "hermes" / "factory-job.sh"


def _fixtures(tmp_path: Path, files: str, messages: str = "", body: str | None = None,
              plan_mode: str = "enforce") -> list[str]:
    (tmp_path / "files").write_text(files)
    (tmp_path / "msgs").write_text(messages)
    args = ["--files-file", str(tmp_path / "files"), "--messages-file", str(tmp_path / "msgs"),
            "--plan-mode", plan_mode]
    if body is not None:
        (tmp_path / "body").write_text(body)
        args += ["--body-file", str(tmp_path / "body")]
    return args


# --- the four scope-3 cases -------------------------------------------------

def test_design_touch_passes(tmp_path):
    assert di.main(_fixtures(tmp_path, "factory/x.py\ndocs/design/factory-design-consolidated.md\n", "fix\n")) == 0


def test_no_design_touch_no_exemption_fails_2(tmp_path, capsys):
    assert di.main(_fixtures(tmp_path, "factory/x.py\ndocs/other.md\n", "fix the thing\n", "Body.\n")) == 2
    assert "Design impact: none" in capsys.readouterr().err


def test_exemption_in_pr_body_passes(tmp_path):
    body = "Summary\n\nDesign impact: none — test-only refactor, no behavior change\n"
    assert di.main(_fixtures(tmp_path, "tests/test_x.py\n", "refactor\n", body)) == 0


def test_exemption_in_commit_message_passes(tmp_path):
    msgs = "first\n\nsecond commit\n\nDesign impact: none — comment typo only\n"
    assert di.main(_fixtures(tmp_path, "factory/x.py\n", msgs)) == 0


@pytest.mark.parametrize("line", [
    "Design impact: none —",
    "Design impact: none — ",
    "Design impact: none — <reason>",
    "Design impact: none — <why>",
    "Design impact: none — n/a",
    "Design impact: none — tbd",
    "Design impact: none — ..",
    "Design impact: none",
    "Design impact: none, trivial",
    "Design impact:",
    "Design impact: — trivial change",
    "Design impact: yes — changes the merge gate",
    "Design impact none — no colon",
    "",
], ids=lambda s: repr(s))
def test_malformed_or_empty_exemption_fails(tmp_path, line):
    assert di.main(_fixtures(tmp_path, "factory/x.py\n", f"fix\n\n{line}\n", f"{line}\n")) == 2


# --- details ------------------------------------------------------------------

@pytest.mark.parametrize("line", [
    "Design impact: none — docs typo",
    "Design impact: none – en dash reason",
    "Design impact: none -- ascii double dash",
    "Design impact: none - ascii hyphen ok",
    "design impact: NONE — case-insensitive",
    "- Design impact: none — in a list",
    "**Design impact:** none — bold label",
    "  Design impact: none — indented",
])
def test_exemption_variants_accepted(line):
    assert di.find_exemption(line)


def test_exemption_must_be_its_own_line():
    assert di.find_exemption("See: Design impact: none — inline mention") is None


def test_design_prefix_is_exact():
    assert di.touches_design(["docs/designer.md", "docs/design.md", "x/docs/design/a.md"]) == []
    assert di.touches_design(["./docs/design/a.md"]) == ["docs/design/a.md"]


def test_empty_diff_without_exemption_fails():
    assert di.evaluate([], "", "")[0] == 2


def test_missing_input_file_is_usage_error(tmp_path):
    assert di.main(["--files-file", str(tmp_path / "nope"), "--messages-file", str(tmp_path / "nope")]) == 1


def test_bad_git_range_is_usage_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # not a git repo
    assert di.main(["--base", "origin/main", "--head", "HEAD"]) == 1


def test_cli_dispatch(tmp_path):
    assert cli(["design-impact", *_fixtures(tmp_path, "docs/design/factory-design-consolidated.md\n")]) == 0
    assert cli(["design-impact", *_fixtures(tmp_path, "a.py\n")]) == 2


# --- git range mode + shell wrapper (local throwaway repo, no network) ----------

def _git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True, check=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "a.py").write_text("a\n")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "base")
    _git(r, "checkout", "-qb", "pr")
    return r


def _commit(repo, rel, msg):
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text("x\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", msg)


def _sh(repo, *args):
    env = dict(os.environ, FACTORY_PYTHON=sys.executable)
    env["FACTORY_PLAN_UPDATE_GATE"] = env.get("FACTORY_PLAN_UPDATE_GATE", "enforce")
    return subprocess.run(["bash", str(CHECK_SH), "--base", "main", "--head", "HEAD", *args],
                          cwd=str(repo), env=env, capture_output=True, text=True, timeout=60)


def test_wrapper_git_range(repo):
    _commit(repo, "b.py", "code only")
    r = _sh(repo)
    assert r.returncode == 2, r.stdout + r.stderr
    _commit(repo, "c.py", "more\n\nDesign impact: none — helper rename only")
    assert _sh(repo).returncode == 0


def test_wrapper_git_range_design_touch(repo):
    path = repo / "docs/design/factory-design-consolidated.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(PLAN_TEXT)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "doc")
    r = _sh(repo)
    assert r.returncode == 0 and "docs/design/factory-design-consolidated.md" in r.stdout


def test_wrapper_only_counts_commits_in_range(repo):
    """An exemption on the base branch must not exempt the PR."""
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "z.py", "base\n\nDesign impact: none — old commit on main")
    _git(repo, "checkout", "-q", "pr")
    _commit(repo, "b.py", "code only")
    assert _sh(repo).returncode == 2


def test_wrapper_missing_python_is_usage_error(repo):
    env = dict(os.environ, FACTORY_PYTHON="/nonexistent/python")
    r = subprocess.run(["bash", str(CHECK_SH)], cwd=str(repo), env=env, capture_output=True, text=True)
    assert r.returncode == 1


# --- review prompt wiring -------------------------------------------------------

def test_review_prompt_makes_missing_design_impact_blocking():
    line = next(l for l in JOB_SH.read_text().splitlines() if l.startswith('PROMPT="${RMEM}READ-ONLY code review'))
    assert "Design-impact gate (factory-97" in line
    assert "docs/design/" in line and "Design impact: none — <reason>" in line
    assert "BLOCKING" in line.split("Design-impact gate", 1)[1].split("$PREV", 1)[0]


def test_review_prompt_is_two_part_and_finding_bounded():
    """Claude's review prompt asks for two parts and real findings; verdict wording stays parseable."""
    line = next(l for l in JOB_SH.read_text().splitlines() if l.startswith('PROMPT="${RMEM}READ-ONLY code review'))
    assert "Structure the review in two parts" in line
    assert "Spec and correctness" in line
    assert "Code quality and tests" in line
    assert "clearly named seams" in line
    assert "FACTORY_CLAUDE_AUTH" in line
    assert "optional notes at most" in line
    assert "final line exactly VERDICT: APPROVE or VERDICT: CHANGES REQUESTED" in line
    assert "(only BLOCKING/MAJOR => CHANGES REQUESTED)" in line


def test_builder_prompt_states_design_impact_rule():
    text = JOB_SH.read_text()
    assert "Design-impact rule (factory-97)" in text

# --- plan-update check (same factory-97 gate) --------------------------------

PLAN_DOC = "docs/design/factory-design-consolidated.md"

PLAN_TEXT = """# Software factory design

## 5. Stage-by-stage milestone plan

### Current plan (updated 2026-11-30, America/Los_Angeles)

**Goal.** A factory anyone can install fresh.

**Done (30 Nov 2026, America/Los_Angeles).**
- Local-only review path (PR #181).
- Setup builder profile (PR #182).
- Default local-factory skill (PR #184).

**Next (in order).**
- Start the test VM on demand.

### Status at a glance

| Stage | Status |
| ----- | ------ |
| S1 | done |
"""


def _plan_diff(new_bullet: str = "- Stuck-tests fix (PR #185).") -> tuple[str, str]:
    """Return (new_text, unified diff) that adds a Done bullet in Current plan."""
    old = PLAN_TEXT
    needle = "- Default local-factory skill (PR #184)."
    new = old.replace(needle, needle + "\n" + new_bullet)
    new_lines = new.splitlines()
    ln = next(i + 1 for i, line in enumerate(new_lines) if line.strip() == new_bullet)
    ctx_start = ln - 1  # 1-based line of the previous bullet
    diff = (
        f"diff --git a/{PLAN_DOC} b/{PLAN_DOC}\n"
        f"--- a/{PLAN_DOC}\n"
        f"+++ b/{PLAN_DOC}\n"
        f"@@ -{ctx_start},1 +{ctx_start},2 @@\n"
        f" {needle}\n"
        f"+{new_bullet}\n"
    )
    return new, diff


def test_design_touch_without_plan_update_fails(tmp_path, capsys):
    assert di.main(_fixtures(tmp_path, "factory/x.py\ndocs/design/review-and-merge.md\n", "fix\n")) == 2
    assert "Current plan section" in capsys.readouterr().err


def test_plan_exemption_with_other_design_doc_passes(tmp_path):
    msgs = "docs typo\n\nPlan update: none — typo in review-and-merge only\n"
    assert di.main(_fixtures(tmp_path, "docs/design/review-and-merge.md\n", msgs)) == 0


def test_malformed_plan_exemption_fails(tmp_path):
    msgs = "docs typo\n\nPlan update: none — n/a\n"
    assert di.main(_fixtures(tmp_path, "docs/design/review-and-merge.md\n", msgs)) == 2


def test_plan_section_changed_detects_done_bullet():
    new, diff = _plan_diff()
    assert di.plan_section_changed(diff, new)
    # A change only in Status at a glance does not count.
    stale = PLAN_TEXT.replace("| S1 | done |", "| S1 | held |")
    stale_lines = stale.splitlines()
    ln = next(i + 1 for i, line in enumerate(stale_lines) if "| S1 | held |" in line)
    stale_diff = (
        f"diff --git a/{PLAN_DOC} b/{PLAN_DOC}\n"
        f"--- a/{PLAN_DOC}\n"
        f"+++ b/{PLAN_DOC}\n"
        f"@@ -{ln},1 +{ln},1 @@\n"
        "-| S1 | done |\n"
        "+| S1 | held |\n"
    )
    assert not di.plan_section_changed(stale_diff, stale)


def test_evaluate_with_diff_requires_current_plan_hunk():
    new, diff = _plan_diff()
    paths = ["factory/x.py", PLAN_DOC]
    assert di.evaluate(paths, "", "fix\n", diff=diff, plan_text=new)[0] == 0
    stale = PLAN_TEXT.replace("| S1 | done |", "| S1 | held |")
    stale_lines = stale.splitlines()
    ln = next(i + 1 for i, line in enumerate(stale_lines) if "| S1 | held |" in line)
    stale_diff = (
        f"diff --git a/{PLAN_DOC} b/{PLAN_DOC}\n"
        f"--- a/{PLAN_DOC}\n"
        f"+++ b/{PLAN_DOC}\n"
        f"@@ -{ln},1 +{ln},1 @@\n"
        "-| S1 | done |\n"
        "+| S1 | held |\n"
    )
    rc, msg = di.evaluate(paths, "", "fix\n", diff=stale_diff, plan_text=stale)
    assert rc == 2 and "Current plan section" in msg


def test_wrapper_git_range_plan_section(repo):
    """A git-range PR that adds a Current plan Done line passes the gate."""
    new, _ = _plan_diff()
    path = repo / PLAN_DOC
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "update current plan")
    r = _sh(repo)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Current plan section" in r.stdout


def test_wrapper_other_design_doc_without_plan_fails(repo):
    _commit(repo, "docs/design/review-and-merge.md", "typo in another design doc")
    r = _sh(repo)
    assert r.returncode == 2, r.stdout + r.stderr

def test_plan_mode_advisory_does_not_fail(tmp_path, capsys):
    args = _fixtures(tmp_path, "factory/x.py\ndocs/design/review-and-merge.md\n", "fix\n",
                     plan_mode="advisory")
    assert di.main(args) == 0
    err = capsys.readouterr().err
    assert "WARN:" in err and "Current plan section" in err


def test_cli_default_plan_mode_is_advisory(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("FACTORY_PLAN_UPDATE_GATE", raising=False)
    args = _fixtures(tmp_path, "factory/x.py\ndocs/design/review-and-merge.md\n", "fix\n")
    # _fixtures adds --plan-mode enforce; drop it to hit the CLI default.
    trimmed = []
    skip = False
    for a in args:
        if skip:
            skip = False
            continue
        if a == "--plan-mode":
            skip = True
            continue
        trimmed.append(a)
    assert di.main(trimmed) == 0
    assert "WARN:" in capsys.readouterr().err


def test_deleted_plan_doc_fails_in_enforce_mode():
    paths = ["docs/design/review-and-merge.md", PLAN_DOC]
    diff = (
        f"diff --git a/{PLAN_DOC} b/{PLAN_DOC}\n"
        f"--- a/{PLAN_DOC}\n"
        f"+++ /dev/null\n"
        "@@ -1,3 +0,0 @@\n"
        "-# gone\n"
        "-### Current plan\n"
        "-**Goal.** x\n"
    )
    rc, msg = di.evaluate(paths, "", "fix\n", diff=diff, plan_text=None, plan_mode="enforce")
    assert rc == 2 and "missing at HEAD" in msg
    rc, msg = di.evaluate(paths, "", "fix\n", diff=diff, plan_text=None, plan_mode="advisory")
    assert rc == 0 and msg.startswith("WARN:")


def test_markdown_rule_deletion_is_not_a_new_file_header():
    """A deleted markdown rule (---) must still count as a Current plan change."""
    # Build a plan doc that includes a markdown rule inside Current plan, then
    # a diff that deletes only that rule (shown as "----" in the unified diff).
    lines = PLAN_TEXT.splitlines()
    # Insert '---' after the Goal line.
    out = []
    for line in lines:
        out.append(line)
        if line.startswith("**Goal.**"):
            out.append("---")
    with_rule = "\n".join(out) + "\n"
    without_rule = "\n".join(line for line in out if line != "---") + "\n"
    goal_ln = next(i + 1 for i, line in enumerate(without_rule.splitlines()) if line.startswith("**Goal.**"))
    diff = (
        f"diff --git a/{PLAN_DOC} b/{PLAN_DOC}\n"
        f"--- a/{PLAN_DOC}\n"
        f"+++ b/{PLAN_DOC}\n"
        f"@@ -{goal_ln},3 +{goal_ln},2 @@\n"
        f" **Goal.** A factory anyone can install fresh.\n"
        "----\n"
        " **Done (30 Nov 2026, America/Los_Angeles).**\n"
    )
    assert di.plan_section_changed(diff, without_rule)
