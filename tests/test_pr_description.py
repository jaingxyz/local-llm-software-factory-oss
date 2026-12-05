"""Regression tests for factory-141 standalone PR titles and bodies."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from factory import pr_description as prd
from factory.pr_description import (
    GENERATOR_END,
    GENERATOR_MARKER,
    HIDDEN_COMMENT_RE,
    build,
    check,
    generate_body,
    generate_title,
    is_legacy_stub,
    prepare,
    regenerate_body,
    validate_body,
    validate_title,
)
from factory.publish import retrier

REPO_ROOT = Path(__file__).resolve().parents[1]
CARD = "factory-141-standalone-pr-descriptions"
SPEC = f"# {CARD} — generate standalone PR titles and bodies\nRepo: x.\n\n## Context\nSee ~/.hermes/x.\n"
REAL_LOG = "=== TESTS mode=full\n....F..\nFAILED tests/test_x.py::test_y\n5 failed, 5523 passed, 64 skipped, 3 warnings in 812.31s (0:13:32)\n"
ENGINE_BODY = "Adds standalone PR bodies.\n\n## Tests run\n12 passed\n\nDesign impact: none — wiring only\n\n" \
              f"<!-- factory-card: {CARD} -->\n"


def _assert_clean(body: str) -> None:
    visible = HIDDEN_COMMENT_RE.sub("", body)
    assert "factory-1" not in visible and "~/.hermes" not in visible and "/Users/" not in visible
    assert validate_body(body) == []


# --- checker -----------------------------------------------------------------------------------
def test_generated_body_has_card_id_only_in_hidden_comment():
    body = generate_body(SPEC, " 2 files changed, 10 insertions(+)\n", "tests: 3 passed", CARD)
    _assert_clean(body)
    assert HIDDEN_COMMENT_RE.findall(body) == [CARD]
    assert body.rstrip().endswith(f"<!-- factory-card: {CARD} -->")  # hub rule 8 format


def test_validate_body_rejects_leaks_and_accepts_standalone():
    assert validate_body(f"Summary\n\nFactory card {CARD} did it\n\n<!-- factory-card: {CARD} -->\n")
    assert validate_body(f"See ~/.hermes/handoffs/tasks/x.md\n<!-- factory-card: {CARD} -->\n")
    assert validate_body(f"/Users" f"/someone/code/x\n<!-- factory-card: {CARD} -->\n")
    assert validate_body(f"<!-- factory-card: {CARD} -->\n") == ["body is empty"]
    assert validate_body(f"Updated the generator.\n\n<!-- factory-card: {CARD} -->\n") == []


def test_title_generation_and_validation():
    assert generate_title(SPEC) == "Generate standalone PR titles and bodies"
    assert validate_title(generate_title(SPEC)) == []
    assert generate_title("no header here\n") == prd.DEFAULT_TITLE
    assert generate_title("# factory-9 — fix factory-12 too\n") == prd.DEFAULT_TITLE  # leaky header text
    assert validate_title(f"{CARD}")
    assert validate_title("short")


def test_check_cli_exit_codes(tmp_path):
    t, b = tmp_path / "PR_TITLE", tmp_path / "PR_BODY.md"
    t.write_text("Add standalone PR bodies\n")
    b.write_text(ENGINE_BODY)

    def run(card):
        return subprocess.run([sys.executable, "-m", "factory.pr_description", "check", "--title-file", str(t),
                               "--body-file", str(b), "--card", card], capture_output=True, text=True,
                              cwd=REPO_ROOT).returncode
    assert run(CARD) == 0
    assert run("factory-999-other") == 2  # wrong hidden id
    b.write_text("Body leaking factory-141.\n" + ENGINE_BODY)
    assert run(CARD) == 2


# --- test summary -------------------------------------------------------------------------------
def test_tests_line_from_real_log_keeps_failures():
    assert prd.tests_line_from_log(REAL_LOG) == "tests: 5 failed, 5523 passed, 64 skipped, 3 warnings"
    assert prd.tests_line_from_log("== 3 passed in 0.40s ==\n") == "tests: 3 passed"
    assert prd.tests_line_from_log("no tests ran in 0.01s\n") == "tests: no tests ran"


def test_tests_line_not_recorded_on_traceback_or_missing_log():
    tb = 'Traceback (most recent call last):\n  File "/Users' '/someone/x.py", line 1\nKeyError: 3 passed\n'
    assert prd.tests_line_from_log(tb) == prd.TESTS_NOT_RECORDED
    assert prd.tests_line_from_log("") == prd.TESTS_NOT_RECORDED
    body = generate_body(SPEC, "", "/Users" "/someone traceback", CARD)
    assert prd.TESTS_NOT_RECORDED in body
    _assert_clean(body)


# --- engine files vs template --------------------------------------------------------------------
def test_build_prefers_valid_engine_files():
    title, body, src = build(CARD, SPEC, "", "tests: 1 passed", "Add standalone PR bodies\n", ENGINE_BODY)
    assert src == "engine" and title == "Add standalone PR bodies"
    assert "Adds standalone PR bodies." in body and GENERATOR_MARKER in body
    assert "Design impact: none — wiring only" in body.split(GENERATOR_END)[1]  # exemption kept outside block
    assert check(title, body, CARD) == []


def test_build_falls_back_to_template_on_invalid_engine_files():
    leaky = f"Spec at ~/.hermes/handoffs/tasks/{CARD}.md\n<!-- factory-card: {CARD} -->\n"
    for title, body in (("Add standalone PR bodies", leaky), ("factory-141 title", ENGINE_BODY),
                        ("Add standalone PR bodies", "No hidden comment here.\n"), ("", "")):
        t, b, src = build(CARD, SPEC, "", "tests: 1 passed", title, body)
        assert src == "template" and t == "Generate standalone PR titles and bodies"
        _assert_clean(b)
        assert "tests: 1 passed" in b


# --- regeneration ----------------------------------------------------------------------------
def test_regenerate_replaces_block_without_stale_lines():
    r1 = generate_body(SPEC, " 1 file changed, 2 insertions(+)\n", "tests: 5 failed, 10 passed", CARD)
    old = r1.replace(f"<!-- factory-card: {CARD} -->",
                     f"Reviewer note: please check the retry path.\n\nDesign impact: none — wiring\n\n"
                     f"<!-- factory-card: {CARD} -->")
    new = generate_body(SPEC, " 3 files changed, 9 insertions(+)\n", "tests: 15 passed", CARD)
    out = regenerate_body(old, new)
    assert "tests: 15 passed" in out and "5 failed" not in out
    assert "3 files changed, 9 insertions(+)" in out and "1 file changed" not in out
    assert "Reviewer note: please check the retry path." in out
    assert "Design impact: none — wiring" in out
    assert HIDDEN_COMMENT_RE.findall(out) == [CARD]
    assert out.count(GENERATOR_MARKER) == 1
    # idempotent: a third round with the same inputs changes nothing and nothing piles up
    assert regenerate_body(out, new) == out


def test_regenerate_keeps_exemption_from_inside_old_block():
    old = prd.wrap_body("Old prose.", CARD).replace("Old prose.", "Old prose.\nPlan update: none — no plan item")
    out = regenerate_body(old, generate_body(SPEC, "", "tests: 1 passed", CARD))
    assert "Plan update: none — no plan item" in out and "Old prose." not in out


def test_regenerate_noop_when_marker_removed():
    human = f"Human-written body\n\n<!-- factory-card: {CARD} -->\n"
    assert regenerate_body(human, generate_body(SPEC, "", "", CARD)) == human


# --- job-script entry point --------------------------------------------------------------------
def test_prepare_new_pr_writes_template_files(tmp_path):
    spec = tmp_path / "spec.md"
    spec.write_text(SPEC)
    log = tmp_path / "t.log"
    log.write_text(REAL_LOG)
    calls = []

    def run(cmd):
        calls.append(cmd)
        return 0, " 2 files changed, 4 insertions(+)\n"
    src = prepare(CARD, spec_file=str(spec), worktree=str(tmp_path / "wt"), base="main", tests_log=str(log),
                  out_prefix=str(tmp_path / "pr"), run=run)
    assert src == "template" and {c[0] for c in calls} == {"git"}  # no gh calls for a new PR
    body = (tmp_path / "pr.body").read_text()
    assert "tests: 5 failed, 5523 passed, 64 skipped, 3 warnings" in body
    _assert_clean(body)
    assert (tmp_path / "pr.title").read_text() == "Generate standalone PR titles and bodies\n"


def test_prepare_later_round_applies_engine_files_when_marker_present(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "PR_TITLE").write_text("Add standalone PR bodies\n")
    (wt / "PR_BODY.md").write_text(ENGINE_BODY)
    old = generate_body(SPEC, "", "tests: 1 failed", CARD)
    calls = []

    def run(cmd):
        calls.append(cmd)
        return (0, old) if cmd[:3] == ["gh", "pr", "view"] else (0, "")
    src = prepare(CARD, spec_file="", worktree=str(wt), base="main", tests_log="", out_prefix=str(tmp_path / "pr"),
                  pr_url="https://github.com/o/r/pull/1", run=run)
    assert src == "edited:engine"
    edit = calls[-1]
    assert edit[:4] == ["gh", "pr", "edit", "https://github.com/o/r/pull/1"]
    assert edit[edit.index("--title") + 1] == "Add standalone PR bodies"
    new = Path(edit[edit.index("--body-file") + 1]).read_text()
    assert "Adds standalone PR bodies." in new and "1 failed" not in new


def test_prepare_later_round_leaves_human_body_alone(tmp_path):
    calls = []

    def run(cmd):
        calls.append(cmd)
        return (0, "Hand-written body\n") if cmd[:3] == ["gh", "pr", "view"] else (0, "")
    assert prepare(CARD, spec_file="", worktree="", base="main", tests_log="", out_prefix=str(tmp_path / "pr"),
                   pr_url="https://github.com/o/r/pull/1", run=run) == "unchanged"
    assert not any(c[:3] == ["gh", "pr", "edit"] for c in calls)


def test_job_script_pr_create_uses_prepared_files(tmp_path):
    """Run factory-job.sh's PR block with fake gh/git: the create call gets a standalone title and body file."""
    job = (REPO_ROOT / "ops" / "hermes" / "factory-job.sh").read_text().splitlines(keepends=True)
    i = next(n for n, line in enumerate(job) if line.startswith('PRURL=""; PRD='))
    j = next(n for n in range(i, len(job)) if job[n].startswith("  else ghu push ||"))
    block = "".join(job[i:j + 2])
    assert "--title \"$card\"" not in block and "Factory card" not in block and "engine=" not in block
    bin_dir, jobs, tasks, wt = (tmp_path / d for d in ("bin", "jobs", "tasks", "wt"))
    for d in (bin_dir, jobs, tasks, wt):
        d.mkdir()
    (tasks / f"{CARD}.md").write_text(SPEC)
    (jobs / f"{CARD}.r2.tests.log").write_text(REAL_LOG)
    argv = tmp_path / "create.argv"
    (bin_dir / "gh").write_text('#!/bin/bash\ncase "$*" in *"api repos"*) echo private;; *"pr create"*) '
                                f'printf "%s\\n" "$@" > "{argv}"; while [ $# -gt 0 ]; do [ "$1" = --body-file ] && '
                                f'cp "$2" "{tmp_path}/create.body"; shift; done; '
                                'echo https://github.com/o/r/pull/9;; *) echo;; esac\n')
    (bin_dir / "git").write_text("#!/bin/bash\nexit 0\n")
    for f in ("gh", "git"):
        (bin_dir / f).chmod(0o755)
    pre = (f'card={CARD} round=2 engine=hermes trc=0 base=main FACTORY_BASE=main J="{jobs}" S="{jobs}/{CARD}.r2" '
           f'T="{tasks}" WT="{wt}" log="{jobs}/{CARD}.r2.log" PY="{sys.executable}"\n'
           f'rep(){{ echo "$*" >> "{tmp_path}/rep.log"; }}\n')
    env = dict(os.environ, PATH=f"{bin_dir}:/usr/bin:/bin", PYTHONPATH=str(REPO_ROOT), HOME=str(tmp_path / "home"))
    r = subprocess.run(["bash", "-c", pre + block + 'echo "PRURL=$PRURL"'], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "PRURL=https://github.com/o/r/pull/9" in r.stdout
    args = argv.read_text().splitlines()
    assert args[args.index("--title") + 1] == "Generate standalone PR titles and bodies"
    body = (tmp_path / "create.body").read_text()
    _assert_clean(body)
    assert "tests: 5 failed, 5523 passed" in body



def test_prepare_replaces_legacy_stub_and_title(tmp_path):
    """An already-open stub PR (no generator markers) is rewritten, not frozen."""
    stub = ("Factory card factory-141-standalone-pr-descriptions "
            "(auto-opened by factory-job.sh r2, engine=claude). "
            "Spec: ~/.hermes/handoffs/tasks/factory-141-standalone-pr-descriptions.md\n")
    assert is_legacy_stub(stub)
    assert not is_legacy_stub("Hand-written standalone body.\n")
    spec = tmp_path / "spec.md"
    spec.write_text(SPEC)
    calls = []

    def run(cmd):
        calls.append(cmd)
        return (0, stub) if cmd[:3] == ["gh", "pr", "view"] else (0, "")

    src = prepare(CARD, spec_file=str(spec), worktree="", base="main", tests_log="",
                  out_prefix=str(tmp_path / "pr"), pr_url="https://github.com/o/r/pull/1", run=run)
    assert src == "edited:stub-template"
    edit = calls[-1]
    assert edit[:4] == ["gh", "pr", "edit", "https://github.com/o/r/pull/1"]
    assert edit[edit.index("--title") + 1] == "Generate standalone PR titles and bodies"
    body = Path(edit[edit.index("--body-file") + 1]).read_text()
    _assert_clean(body)
    assert "auto-opened by factory-job.sh" not in body
    assert GENERATOR_MARKER in body


def test_prepare_replaces_legacy_stub_keeps_exemption_lines(tmp_path):
    """Exemption lines typed under a stub are kept, so the design-impact gate still sees them."""
    stub = (
        "Factory card factory-141-standalone-pr-descriptions "
        "(auto-opened by factory-job.sh r2, engine=claude).\n"
        "Design impact: none — docs already current\n"
        "Plan update: none — no plan change\n"
    )
    spec = tmp_path / "spec.md"
    spec.write_text(SPEC)

    def run(cmd):
        return (0, stub) if cmd[:3] == ["gh", "pr", "view"] else (0, "")

    src = prepare(CARD, spec_file=str(spec), worktree="", base="main", tests_log="",
                  out_prefix=str(tmp_path / "pr"), pr_url="https://github.com/o/r/pull/1", run=run)
    assert src == "edited:stub-template"
    body = (tmp_path / "pr.regen").read_text()
    _assert_clean(body)
    assert "Design impact: none — docs already current" in body
    assert "Plan update: none — no plan change" in body
    after = body.split(GENERATOR_END, 1)[1]
    assert "Design impact: none — docs already current" in after


# --- publish retrier ---------------------------------------------------------------------------
def test_retrier_standalone_pr_template_and_engine(tmp_path):
    jobs, tasks, wt_root = tmp_path / "jobs", tmp_path / "tasks", tmp_path / "wt"
    for d in (jobs, tasks, wt_root / CARD):
        d.mkdir(parents=True)
    (tasks / f"{CARD}.md").write_text(SPEC)
    (jobs / f"{CARD}.r2.tests.log").write_text("== 1 failed, 2 passed in 1.0s ==\n")
    (jobs / f"{CARD}.r10.tests.log").write_text("== 7 passed in 1.0s ==\n")
    calls = []

    def run(cmd, cwd=None):
        calls.append(cmd)
        return 0, " 4 files changed, 8 insertions(+)\n", ""
    kw = dict(repo_dir=str(tmp_path / "repo"), base="main", jobs_dir=str(jobs), tasks_dir=str(tasks), run=run,
              wt_root=str(wt_root))
    title, body = retrier._standalone_pr(CARD, **kw)
    assert title == "Generate standalone PR titles and bodies"
    assert "tests: 7 passed" in body and "4 files changed, 8 insertions(+)" in body
    assert calls == [["git", "-C", str(tmp_path / "repo"), "diff", "--stat", f"main...card/{CARD}"]]
    _assert_clean(body)
    (wt_root / CARD / "PR_TITLE").write_text("Add standalone PR bodies\n")
    (wt_root / CARD / "PR_BODY.md").write_text(ENGINE_BODY)
    title, body = retrier._standalone_pr(CARD, **kw)
    assert title == "Add standalone PR bodies" and "Adds standalone PR bodies." in body


# --- leak check integration (factory-147-d) ------------------------------------------------------
def test_check_refuses_recalled_text_in_body():
    body = f"Summary\n\nRecalled lesson: always verify.\n\n<!-- factory-card: {CARD} -->\n"
    assert check("Add standalone PR bodies", body, CARD, ["Recalled lesson: always verify."])


def test_check_refuses_recalled_text_in_title():
    assert check("Recalled lesson: always verify.", "Body\n\n<!-- factory-card: " + CARD + " -->\n",
                 CARD, ["Recalled lesson: always verify."])


def test_check_passes_with_only_hidden_card_comment():
    body = "Summary\n\n<!-- factory-card: " + CARD + " -->\n"
    assert check("Add standalone PR bodies", body, CARD, ["Recalled lesson text"]) == []


LEAKED = "Always rebase the card branch onto main before the review round."


def _recall_on(monkeypatch, texts=(LEAKED,), timeout=False):
    from factory import leak_check
    monkeypatch.setattr(leak_check, "factory_kb_recall_mode", lambda *a: "on")
    monkeypatch.setattr(leak_check, "recall_kb",
                        lambda *a, **k: {"mode": "on", "timeout": timeout, "entry_texts": list(texts)})


def test_check_with_card_loads_recalled_text_itself(monkeypatch):
    _recall_on(monkeypatch)
    body = f"Adds standalone PR bodies.\n\n{LEAKED}\n\n<!-- factory-card: {CARD} -->\n"
    assert any("recalled KB text" in e for e in check("Add standalone PR bodies", body, CARD))
    assert check("Add standalone PR bodies", ENGINE_BODY, CARD) == []


def test_check_fails_closed_when_recall_times_out(monkeypatch):
    _recall_on(monkeypatch, texts=(), timeout=True)
    assert any("timed out" in e for e in check("Add standalone PR bodies", ENGINE_BODY, CARD))


def test_build_refuses_engine_text_with_recalled_text(monkeypatch):
    _recall_on(monkeypatch)
    leaky = ENGINE_BODY.replace("Adds standalone PR bodies.", f"Adds standalone PR bodies. {LEAKED}")
    title, body, source = build(CARD, SPEC, "", "tests: 1 passed", "Add standalone PR bodies", leaky)
    assert source == "template" and LEAKED not in body
    *_, source = build(CARD, SPEC, "", "tests: 1 passed", "Add standalone PR bodies", ENGINE_BODY)
    assert source == "engine"


def test_prepare_refuses_on_leaking_commit_message(monkeypatch, tmp_path):
    _recall_on(monkeypatch)

    def run(cmd):
        return (0, f"feat: thing\n\n{LEAKED}\n\x00") if "log" in cmd else (0, "")
    (tmp_path / "pr.title").write_text("stale\n")
    src = prepare(CARD, spec_file="", worktree=str(tmp_path), base="main", tests_log="",
                  out_prefix=str(tmp_path / "pr"), run=run)
    assert src == "leak"
    assert not (tmp_path / "pr.title").exists() and not (tmp_path / "pr.body").exists()


def _git(cwd, *args):
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "HOME": str(cwd), "PATH": "/usr/bin:/bin"}
    subprocess.run(["git", *args], cwd=str(cwd), env=env, check=True, capture_output=True, text=True)


def test_check_cli_range_rejects_class_p_commit_message(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a").write_text("a")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-qb", "card")
    (repo / "b").write_text("b")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "feat: reach me at someone@private-mail.net")
    tf, bf = tmp_path / "t", tmp_path / "b"
    tf.write_text("Add standalone PR bodies\n")
    bf.write_text(ENGINE_BODY)
    base = [sys.executable, "-m", "factory.pr_description", "check", "--title-file", str(tf),
            "--body-file", str(bf), "--card", CARD]
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT), HOME=str(tmp_path))
    r = subprocess.run(base + ["--repo", str(repo), "--range", "main..card"], env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 2 and "commit 0: class-P" in r.stderr
    r = subprocess.run(base, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    r = subprocess.run(base + ["--repo", str(repo), "--range", "main..nope"], env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 2 and "cannot read commit messages" in r.stderr


def test_job_script_does_not_create_pr_when_commit_leaks(tmp_path):
    """factory-job.sh's PR block with a class-P commit message: gh pr create gets no clean files."""
    job = (REPO_ROOT / "ops" / "hermes" / "factory-job.sh").read_text().splitlines(keepends=True)
    i = next(n for n, line in enumerate(job) if line.startswith('PRURL=""; PRD='))
    j = next(n for n in range(i, len(job)) if job[n].startswith("  else ghu push ||"))
    block = "".join(job[i:j + 2])
    bin_dir, jobs, tasks, wt = (tmp_path / d for d in ("bin", "jobs", "tasks", "wt"))
    for d in (bin_dir, jobs, tasks, wt):
        d.mkdir()
    (tasks / f"{CARD}.md").write_text(SPEC)
    created = tmp_path / "created.body"
    # Like real gh: a missing --body-file is an error and no PR is created.
    (bin_dir / "gh").write_text('#!/bin/bash\ncase "$*" in *"api repos"*) echo private;; *"pr create"*) '
                                'while [ $# -gt 0 ]; do if [ "$1" = --body-file ]; then '
                                f'cp "$2" "{created}" 2>/dev/null || exit 1; fi; shift; done; '
                                'echo https://github.com/o/r/pull/9;; *) echo;; esac\n')
    (bin_dir / "git").write_text('#!/bin/bash\ncase "$*" in *" log "*) '
                                 'printf "feat: mail someone@private-mail.net\\n\\0";; esac\nexit 0\n')
    for f in ("gh", "git"):
        (bin_dir / f).chmod(0o755)
    pre = (f'card={CARD} round=2 engine=hermes trc=0 base=main FACTORY_BASE=main J="{jobs}" S="{jobs}/{CARD}.r2" '
           f'T="{tasks}" WT="{wt}" log="{jobs}/{CARD}.r2.log" PY="{sys.executable}"\n'
           f'rep(){{ echo "$*" >> "{tmp_path}/rep.log"; }}\n')
    env = dict(os.environ, PATH=f"{bin_dir}:/usr/bin:/bin", PYTHONPATH=str(REPO_ROOT), HOME=str(tmp_path / "home"))
    r = subprocess.run(["bash", "-c", pre + block + 'echo "PRURL=$PRURL"'], env=env, capture_output=True, text=True)
    assert "PRURL=https://github.com/o/r/pull/9" not in r.stdout and not created.exists(), r.stdout + r.stderr
    assert "LEAK: commit 0: class-P" in (jobs / f"{CARD}.r2.log").read_text()
