"""factory-81 batched testing: affected-test mapping, full-suite fallbacks, job/merge/review wiring,
round telemetry (docs/batched-testing.md)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from factory.runner import hooks
from factory.runner import test_batching as tb

REPO = Path(__file__).resolve().parent.parent
JOB = REPO / "ops" / "hermes" / "factory-job.sh"
MERGE = REPO / "ops" / "hermes" / "factory-merge-pr.sh"


def _tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def _many_tests(n: int) -> str:
    return "".join(f"def test_{i}():\n    pass\n" for i in range(n))


# A small fake repo: 4 test files with 10 tests each (40 total), so one file = 25 %.
BASE_FILES = {
    "factory/__init__.py": "",
    "factory/a.py": "X = 1\n",
    "factory/b.py": "from factory.a import X\n",                      # b -> a
    "factory/pkg/__init__.py": "",
    "factory/pkg/c.py": "from . import d\n",                         # relative: c -> pkg.d
    "factory/pkg/d.py": "Y = 2\n",
    "factory/lonely.py": "Z = 3\n",                                  # no test reaches it
    "ops/hermes/thing.sh": "echo hi\n",
    "ops/hermes/unknown.sh": "echo nobody tests me\n",
    "docs/guide.md": "# guide\n",
    "tests/conftest.py": "",
    "tests/test_a.py": "import factory.a\n" + _many_tests(10),
    "tests/test_b.py": "from factory import b\n" + _many_tests(10),
    "tests/test_c.py": ("import subprocess\n"
                        "def run():\n    subprocess.run(['python', '-m', 'factory.pkg.c'])\n"
                        + _many_tests(10)),
    "tests/test_docs_drift.py": "SH = 'thing.sh'\n" + _many_tests(10),
}


@pytest.fixture
def idx(tmp_path):
    return tb.RepoIndex.build(str(_tree(tmp_path, BASE_FILES)))


# ── mapping ──────────────────────────────────────────────────────────

class TestMapping:
    def test_module_name(self):
        assert tb.module_name("factory/runner/scope.py") == "factory.runner.scope"
        assert tb.module_name("factory/kb/__init__.py") == "factory.kb"
        assert tb.module_name("ops/hermes/factory-requests.py") is None   # not importable
        assert tb.module_name("setup.py") is None                           # top-level: not a module
        assert tb.module_name("docs/x.md") is None

    def test_changed_module_selects_importing_test_keeping_factory_prefix(self, idx):
        # `import factory.a` must match the changed module factory.a (r2 stripped `factory.`).
        sel = tb.select(["factory/a.py"], idx, max_fraction=1.0)
        assert sel.mode == "affected"
        assert "tests/test_a.py" in sel.tests

    def test_from_package_import_submodule(self, idx):
        # `from factory import b` imports factory.b
        assert tb.select(["factory/b.py"], idx).tests == ["tests/test_b.py"]

    def test_transitive_dependents(self, idx):
        # tests/test_b imports factory.b which imports factory.a
        sel = tb.select(["factory/a.py"], idx, max_fraction=1.0)
        assert sel.tests == ["tests/test_a.py", "tests/test_b.py"]
        assert (sel.n_tests, sel.total_tests) == (20, 40)

    def test_relative_import_and_dash_m_string(self, idx):
        # factory.pkg.c does `from . import d`; test_c runs `-m factory.pkg.c`.
        assert tb.select(["factory/pkg/d.py"], idx).tests == ["tests/test_c.py"]

    def test_changed_test_file_is_selected(self, idx):
        assert tb.select(["tests/test_a.py"], idx).tests == ["tests/test_a.py"]

    def test_test_file_plus_source_file_selects_both(self, idx):
        sel = tb.select(["tests/test_c.py", "factory/b.py"], idx, max_fraction=1.0)
        assert sel.tests == ["tests/test_b.py", "tests/test_c.py"]

    def test_deleted_test_file_not_passed_to_pytest(self, idx):
        sel = tb.select(["tests/test_gone.py", "tests/test_a.py"], idx)
        assert sel.tests == ["tests/test_a.py"]

    def test_shell_file_maps_to_tests_naming_it(self, idx):
        assert tb.select(["ops/hermes/thing.sh"], idx).tests == ["tests/test_docs_drift.py"]

    def test_docs_map_to_drift_tests(self, idx):
        assert tb.select(["docs/guide.md"], idx).tests == ["tests/test_docs_drift.py"]

    def test_markdown_anywhere_maps_to_drift_tests_not_unsure(self, idx):
        assert tb.select(["README.md"], idx).tests == ["tests/test_docs_drift.py"]

    def test_directory_glob_test_picks_up_files_in_that_dir(self, tmp_path):
        files = dict(BASE_FILES)
        files["tests/test_glob.py"] = ('from pathlib import Path\nR = Path(".")\n'
                                       'S = sorted((R / "ops" / "hermes").glob("*.sh"))\n' + _many_tests(1))
        idx = tb.RepoIndex.build(str(_tree(tmp_path, files)))
        assert tb.select(["ops/hermes/unknown.sh"], idx).tests == ["tests/test_glob.py"]

    def test_count_tests(self):
        assert tb.count_tests("class TestX:\n    def test_a(self): pass\n    def helper(self): pass\n"
                              "def test_b(): pass\nasync def test_c(): pass\n") == 3


# ── full-suite fallbacks (every trigger) ─────────────────────────────

class TestFullSuiteFallback:
    @pytest.mark.parametrize("path", [
        "tests/conftest.py", "tests/contract/conftest.py", "factory/conftest.py",
        "tests/fixtures/antigravity/x.json", "tests/fake_hermes_kanban.py", "tests/__init__.py",
        "pyproject.toml", "setup.cfg", "pytest.ini", "tox.ini", "requirements.txt", "requirements-dev.txt",
        "ops/hermes/factory-job.sh", "ops/hermes/factory-merge-pr.sh", "ops/hermes/factory-run-round.sh",
        "ops/hermes/factory-detach.sh", "factory/runner/scope.py", "factory/runner/test_batching.py",
        "ops/lib/toolchain.sh",
    ])
    def test_trigger_files_force_full(self, idx, path):
        assert tb.full_suite_trigger(path)
        sel = tb.select(["factory/b.py", path], idx)
        assert sel.mode == "full" and sel.tests == []

    def test_plain_source_and_test_files_are_not_triggers(self):
        for p in ("factory/a.py", "tests/test_a.py", "tests/contract/test_x.py", "ops/hermes/thing.sh", "docs/x.md"):
            assert tb.full_suite_trigger(p) is None, p

    def test_no_changed_files(self, idx):
        sel = tb.select([], idx)
        assert sel.mode == "full" and "no changed files" in sel.reason

    def test_module_no_test_depends_on(self, idx):
        sel = tb.select(["factory/b.py", "factory/lonely.py"], idx)
        assert sel.mode == "full" and "factory/lonely.py" in sel.reason

    def test_non_python_file_no_test_refers_to(self, idx):
        sel = tb.select(["ops/hermes/unknown.sh"], idx)
        assert sel.mode == "full" and "unknown.sh" in sel.reason

    def test_more_than_40_percent(self, idx):
        # test_a + test_b = 20/40 = 50 % > 40 % (direct test edits and transitive imports alike)
        sel = tb.select(["tests/test_a.py", "tests/test_b.py"], idx)
        assert sel.mode == "full" and "> 40%" in sel.reason
        assert tb.select(["factory/a.py"], idx).mode == "full"
        assert tb.select(["factory/a.py"], idx, max_fraction=0.50).mode == "affected"

    def test_exactly_at_threshold_is_batched(self, idx):
        # 10/40 = 25 %; with a 25 % cap it is not *more than* the cap.
        assert tb.select(["tests/test_a.py"], idx, max_fraction=0.25).mode == "affected"
        assert tb.select(["tests/test_a.py"], idx, max_fraction=0.24).mode == "full"

    def test_git_failure(self, tmp_path):
        sel = tb.select_for_worktree(str(tmp_path), "nonexistent-base")
        assert sel.mode == "full" and "git diff failed" in sel.reason

    def test_cli_mapper_error_prints_full(self, tmp_path, monkeypatch, capsys):
        def boom(*a, **k):
            raise RuntimeError("x")
        monkeypatch.setattr(tb, "select_for_worktree", boom)
        lst = tmp_path / "list"
        lst.write_text("stale\n")
        assert tb.main(["select", "--worktree", str(tmp_path), "--base", "b", "--list-out", str(lst)]) == 0
        assert capsys.readouterr().out.startswith("full unsure: mapper error")
        assert not lst.exists()


# ── factory-108: docs class + junk files ─────────────────────────────

# BASE_FILES plus a junk guard, a docs-flags check, a test that reads docs/guide.md by name, and a
# test naming the docs/ directory (which must NOT be pulled in by a docs change).
F108_FILES = dict(BASE_FILES, **{
    "README.md": "# r\n",
    "docs/design/arch.md": "# arch\n",
    "tests/test_no_junk_files.py": _many_tests(1),
    "tests/test_docs_flags_table_drift.py": _many_tests(2),
    "tests/test_guide_text.py": "P = 'docs/guide.md'\n" + _many_tests(3),
    "tests/test_docs_dir.py": "P = 'docs/'\n" + _many_tests(30),
})


@pytest.fixture
def idx108(tmp_path):
    return tb.RepoIndex.build(str(_tree(tmp_path, F108_FILES)))


def _add(idx: "tb.RepoIndex", rel: str, data: bytes = b"x\n") -> str:
    p = Path(idx.root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return rel


class TestDocsClass:
    def test_is_doc(self):
        for p in ("docs/x.md", "docs/img/a.png", "docs/s1.patch", "README.md", "SETUP.md", "notes/x.rst"):
            assert tb.is_doc(p), p
        for p in ("factory/x.md", "ops/hermes/skills/garvis/SKILL.md", "tests/x.md", "config/x.yaml",
                  "factory/a.py", ".gitignore"):
            assert not tb.is_doc(p), p

    def test_doc_only_runs_small_docs_set_not_full(self, idx108):
        sel = tb.select(["docs/guide.md", "docs/design/arch.md", "README.md"], idx108)
        assert sel.mode == "affected" and sel.reason == "docs only"
        # basename refs yes (test_guide_text), docs/ directory refs no (test_docs_dir)
        assert sel.tests == ["tests/test_docs_drift.py", "tests/test_docs_flags_table_drift.py",
                             "tests/test_guide_text.py"]

    def test_doc_only_is_exempt_from_the_40_percent_cap(self, idx108):
        sel = tb.select(["docs/guide.md"], idx108, max_fraction=0.01)
        assert sel.mode == "affected" and sel.reason == "docs only"

    def test_mixed_code_and_docs_is_affected_for_the_code(self, idx108):
        sel = tb.select(["factory/pkg/d.py", "docs/guide.md"], idx108)
        assert sel.mode == "affected" and sel.reason == "mapped from diff"
        assert sel.tests == ["tests/test_c.py", "tests/test_docs_drift.py",
                             "tests/test_docs_flags_table_drift.py", "tests/test_guide_text.py"]

    def test_mixed_diff_keeps_the_cap(self, idx108):
        assert tb.select(["factory/pkg/d.py", "docs/guide.md"], idx108, max_fraction=0.05).mode == "full"

    def test_unmappable_code_with_docs_still_full(self, idx108):
        sel = tb.select(["docs/guide.md", "factory/lonely.py"], idx108)
        assert sel.mode == "full" and "factory/lonely.py" in sel.reason

    def test_markdown_in_code_dir_is_mapped_not_docs_class(self, idx108):
        # ops/hermes/x.md: drift tests plus directory refs (test_c? no; test_docs_drift names thing.sh only)
        sel = tb.select(["ops/hermes/x.md"], idx108)
        assert sel.mode == "affected" and sel.reason == "mapped from diff"


class TestJunkFiles:
    @pytest.mark.parametrize("rel", ["-cf", "sub/-x", ".f107dbg", ".f9dbg", "x.py.bak", "a.orig", "n.md~",
                                     "y.rej", ".y.swp", ".DS_Store", "#x#", ".repro_1.py",
                                     "tests/test_zz_repro_q.py", "dump.tar", "x.tar.gz", "a.zip"])
    def test_junk_names(self, rel):
        assert tb.junk_reason(rel)

    @pytest.mark.parametrize("rel", ["factory/a.py", "docs/a-b.md", "ops/hermes/factory-job.sh",
                                     "deploy/cell/x.tar", "foo.bakery.py", "README.md", ".gitignore",
                                     ".tmp_cut.py", "tests/test_zz_other.py"])
    def test_normal_names(self, rel):
        assert tb.junk_reason(rel) is None

    @pytest.mark.parametrize("rel", [".commit-msg.tmp", "COMMIT_MSG.tmp", ".merge-msg.txt",
                                     "sub/COMMIT_MSG.tmp"])
    def test_commit_message_scratch_files_are_junk(self, rel):
        assert tb.junk_reason(rel) == "commit-message scratch file"

    def test_root_binary_without_extension_is_junk(self, tmp_path):
        (tmp_path / "blob").write_bytes(b"ustar\0\0\0data")
        (tmp_path / "notes").write_text("plain text\n")
        assert "binary" in tb.junk_reason("blob", str(tmp_path))
        assert tb.junk_reason("notes", str(tmp_path)) is None

    def test_junk_only_diff_runs_guard_not_full(self, idx108):
        files = [_add(idx108, "-cf", b"ustar\0tar"), _add(idx108, ".f107dbg")]
        sel = tb.select(files, idx108)
        assert sel.mode == "affected" and sel.tests == ["tests/test_no_junk_files.py"]
        assert sel.reason.startswith("junk: -cf (name starts with '-'")
        assert ".f107dbg (debug/repro scratch file)" in sel.reason
        assert sel.line().startswith("affected 1 1/")

    def test_junk_plus_mapped_code_adds_guard(self, idx108):
        sel = tb.select([_add(idx108, "-cf"), "factory/pkg/d.py"], idx108)
        assert sel.mode == "affected"
        assert sel.tests == ["tests/test_c.py", "tests/test_no_junk_files.py"]
        assert sel.reason.startswith("junk: -cf") and sel.reason.endswith("; mapped from diff")

    def test_junk_plus_unmappable_code_still_full_with_note(self, idx108):
        sel = tb.select([_add(idx108, ".f107dbg"), "factory/lonely.py"], idx108)
        assert sel.mode == "full"
        assert sel.reason.startswith("junk: .f107dbg") and "factory/lonely.py" in sel.reason

    def test_junk_is_checked_before_tests_dir_trigger(self, idx108):
        # tests/x.py.bak would otherwise be a "test fixture/helper changed" full run
        sel = tb.select([_add(idx108, "tests/test_a.py.bak")], idx108)
        assert sel.mode == "affected" and sel.tests == ["tests/test_no_junk_files.py"]

    def test_deleted_junk_is_not_a_finding(self, idx108):
        sel = tb.select(["-cf", "docs/guide.md"], idx108)        # -cf not on disk: removing junk
        assert "junk" not in sel.reason
        # ...and a deleted unknown file still maps like before (here: no test names it -> full)
        assert sel.mode == "full" and "(deleted)" in sel.reason

    def test_no_guard_test_falls_back_to_full(self, idx):
        sel = tb.select([_add(idx, "-cf")], idx)
        assert sel.mode == "full" and sel.reason.startswith("junk: -cf") and "no junk guard test" in sel.reason

    def test_cli_junk_writes_guard_list(self, tmp_path, capsys):
        r = _tree(tmp_path / "r", F108_FILES)
        _git(r, "init", "-q")
        _git(r, "add", "-A")
        _git(r, "commit", "-qm", "base")
        base = _git(r, "rev-parse", "HEAD")
        (r / "-cf").write_bytes(b"ustar\0" * 2000)            # untracked, as the engine left it
        lst = tmp_path / "list"
        assert tb.main(["select", "--worktree", str(r), "--base", base, "--list-out", str(lst)]) == 0
        assert capsys.readouterr().out.startswith("affected 1 1/")
        assert lst.read_text() == "tests/test_no_junk_files.py\n"


# ── git + CLI on a real repo ─────────────────────────────────────────

def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@x",
                                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@x")).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = _tree(tmp_path / "r", BASE_FILES)
    _git(r, "init", "-q")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    return r


class TestGitAndCli:
    def test_changed_files_committed_uncommitted_untracked_and_renames(self, repo):
        base = _git(repo, "rev-parse", "HEAD")
        (repo / "factory" / "a.py").write_text("X = 5\n")
        _git(repo, "commit", "-qam", "edit a")
        (repo / "factory" / "b.py").write_text("from factory.a import X\nW = 1\n")   # uncommitted
        (repo / "factory" / "new.py").write_text("")                                # untracked
        _git(repo, "mv", "factory/pkg/d.py", "factory/pkg/e.py")                    # rename
        files = tb.changed_files(str(repo), base)
        assert {"factory/a.py", "factory/b.py", "factory/new.py",
                "factory/pkg/d.py", "factory/pkg/e.py"} <= set(files)

    def test_cli_affected_writes_list(self, repo, capsys):
        base = _git(repo, "rev-parse", "HEAD")
        (repo / "tests" / "test_a.py").write_text("import factory.a\n" + _many_tests(11))
        lst = repo.parent / "list"
        assert tb.main(["select", "--worktree", str(repo), "--base", base, "--list-out", str(lst)]) == 0
        out = capsys.readouterr().out.strip()
        assert out == "affected 1 11/41 mapped from diff"
        assert lst.read_text() == "tests/test_a.py\n"

    def test_cli_full_removes_list(self, repo, capsys):
        base = _git(repo, "rev-parse", "HEAD")
        (repo / "tests" / "conftest.py").write_text("# changed\n")
        lst = repo.parent / "list"
        lst.write_text("tests/test_a.py\n")
        tb.main(["select", "--worktree", str(repo), "--base", base, "--list-out", str(lst)])
        assert capsys.readouterr().out.startswith("full conftest changed: tests/conftest.py")
        assert not lst.exists()


def test_real_repo_docs_drift_module_maps_to_its_tests():
    idx = tb.RepoIndex.build(str(REPO))
    sel = tb.select(["factory/docs/drift.py"], idx)
    assert sel.mode == "affected", sel.reason
    assert "tests/test_docs_drift.py" in sel.tests
    assert 0 < sel.n_tests < 0.4 * sel.total_tests
    assert tb.select(["ops/hermes/factory-job.sh"], idx).mode == "full"


def test_real_repo_doc_only_diff_is_small_and_junk_runs_only_the_guard():
    idx = tb.RepoIndex.build(str(REPO))
    sel = tb.select(["docs/batched-testing.md", "docs/design/review-and-merge.md", "README.md",
                     "docs/SETUP.md"], idx)
    assert sel.mode == "affected" and sel.reason == "docs only"
    assert "tests/test_docs_drift.py" in sel.tests and 0 < sel.n_tests < 0.4 * sel.total_tests
    assert tb.JUNK_GUARD_TEST in idx.tests
    assert tb.junk_reason("-cf") and tb.junk_reason(".f107dbg")


# ── pytest summary + round telemetry ─────────────────────────────────

class TestSummaryAndTelemetry:
    def test_parse_summary(self):
        s = tb.parse_summary("....\nFAILED tests/x.py::t\n18 failed, 3716 passed, 11 skipped in 337.12s (0:05:37)\n")
        assert s == {"failed": 18, "passed": 3716, "skipped": 11, "total": 3745, "seconds": 337.12}
        s = tb.parse_summary("== 2 passed, 1 error, 3 deselected, 1 xfailed in 1.5s ==")
        assert s["errors"] == 1 and s["total"] == 4 and s["deselected"] == 3
        assert tb.parse_summary("no summary here") == {}

    def test_round_telemetry_records_test_seconds_count_and_mode(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))
        log = tmp_path / "c1.r2.tests.log"
        log.write_text("=== TESTS mode=affected\n...\n1 failed, 41 passed in 12.30s\n")
        assert hooks.main(["round-telemetry", "--card", "c1", "--engine", "claude", "--round", "2",
                           "--tests-rc", "1", "--tests-s", "13", "--tests-mode", "affected",
                           "--tests-log", str(log), "--tasks-dir", str(tmp_path),
                           "--log", str(tmp_path / "none.log")]) == 0
        row = json.loads((home / ".hermes" / "state" / "round-telemetry.jsonl").read_text().splitlines()[-1])
        assert (row["tests_mode"], row["tests_s"], row["tests_count"], row["tests_rc"]) == ("affected", 13.0, 42, 1)

    def test_round_telemetry_without_test_step_has_null_test_fields(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))
        hooks.main(["round-telemetry", "--card", "c1", "--engine", "claude", "--round", "1",
                    "--tasks-dir", str(tmp_path), "--log", str(tmp_path / "none.log")])
        row = json.loads((home / ".hermes" / "state" / "round-telemetry.jsonl").read_text().splitlines()[-1])
        assert row["tests_mode"] is None and row["tests_s"] is None and row["tests_count"] is None


# ── runner wiring ────────────────────────────────────────────────────

def _job() -> str:
    return JOB.read_text()


class TestJobWiring:
    def _block(self) -> str:
        lines = _job().splitlines()
        i = next(n for n, l in enumerate(lines) if l.startswith('TSEL="$S.tests.affected"'))
        j = next(n for n, l in enumerate(lines) if l.startswith("tsecs=$((SECONDS - tt0))"))
        return "\n".join(lines[i:j + 1])

    def _run_block(self, tmp_path: Path, mapper_out: str, mapper_rc: int = 0, write_list: str = "") -> dict:
        """Run the job's real test-step lines with a fake $PY (mapper) and a fake scoped_step."""
        fake_py = tmp_path / "py"
        fake_py.write_text(
            "#!/bin/bash\n"
            'while [ $# -gt 0 ]; do [ "$1" = --list-out ] && LO=$2; shift; done\n'
            f'[ -n "{write_list}" ] && printf "{write_list}" > "$LO"\n'
            f'echo "{mapper_out}"; exit {mapper_rc}\n')
        fake_py.chmod(0o755)
        args = tmp_path / "args"
        script = (f'S="{tmp_path}/c.r1"; WT="{tmp_path}"; base=b; log="{tmp_path}/log"; PY="{fake_py}"\n'
                  f'scoped_step(){{ printf "%s\\n" "$@" > "{args}"; echo "3 passed in 0.1s"; return 0; }}\n'
                  + self._block() + '\necho "MODE=$tmode TRC=$trc"\n')
        r = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        argv = args.read_text().splitlines()
        return {"out": r.stdout, "pytest_args": argv[argv.index("no:cacheprovider") + 1:],
                "log": (tmp_path / "c.r1.tests.log").read_text(), "argv": argv}

    def test_affected_runs_only_listed_files_under_scope(self, tmp_path):
        r = self._run_block(tmp_path, "affected 2 20/40 mapped from diff",
                            write_list="tests/test_a.py\\ntests/test_b.py\\n")
        assert r["pytest_args"] == ["tests/test_a.py", "tests/test_b.py"]
        assert r["argv"][:2] == ["tests", "env"]     # scoped_step tests env ... (sandboxed job step)
        assert "MODE=affected TRC=0" in r["out"]
        assert "mode=affected" in r["log"]

    def test_full_from_mapper_runs_whole_suite(self, tmp_path):
        r = self._run_block(tmp_path, "full conftest changed: tests/conftest.py")
        assert r["pytest_args"] == ["tests"] and "MODE=full" in r["out"]
        assert "conftest changed" in r["log"]

    def test_mapper_crash_or_missing_runs_whole_suite(self, tmp_path):
        r = self._run_block(tmp_path, "affected 1 1/40 x", mapper_rc=1, write_list="tests/test_a.py\\n")
        assert r["pytest_args"] == ["tests"] and "MODE=full" in r["out"]
        assert not (tmp_path / "c.r1.tests.affected").exists()

    def test_affected_with_empty_list_runs_whole_suite(self, tmp_path):
        r = self._run_block(tmp_path, "affected 0 0/40 x")
        assert r["pytest_args"] == ["tests"]

    def test_mapper_runs_from_installed_code_not_worktree(self):
        b = self._block()
        assert "$PY -m factory.runner.test_batching select" in b   # PYTHONPATH=$R, PYTHONSAFEPATH=1
        assert "$WT/factory" not in b
        assert 'scoped_step tests env PYTHONDONTWRITEBYTECODE=1 "$PY" -m pytest -q -p no:cacheprovider "${TARGETS[@]}"' in b
        assert '> "$S.tests.log" 2>&1; trc=$?' in b

    def test_trc_gates_push_review_and_done(self):
        s = _job()
        assert s.index("trc=$?") < s.index("if [ $trc -eq 0 ]; then\n  vis=")
        assert 'if [ "$v" = APPROVE ] && [ $trc -eq 0 ]' in s

    def test_telemetry_gets_test_seconds_mode_and_log(self):
        line = next(l for l in _job().splitlines() if l.startswith("telemetry_write(){"))
        assert '${tsecs:+--tests-s "$tsecs" --tests-mode "$tmode" --tests-log "$S.tests.log"}' in line


class TestReviewerPrompt:
    def test_prompt_no_longer_demands_full_run(self):
        s = _job()
        prompt = next(l for l in s.splitlines() if l.startswith("PROMPT="))
        assert "and report the real count" not in prompt.split("Do NOT run the full test suite")[0]
        assert "Run: $TESTCMD" not in prompt
        assert "Do NOT run the full test suite" in prompt
        assert "$S.tests.log" in prompt and "$TSEL" in prompt and "mode=$tmode" in prompt
        assert "$TESTCMD tests/test_<name>.py" in prompt

    def test_testcmd_has_no_suite_path_and_runs_sandboxed(self):
        s = _job()
        assert 'TESTCMD="PYTHONDONTWRITEBYTECODE=1 $PY -m pytest -q -p no:cacheprovider"\n' in s
        assert "--step review-tests" in s
        allow = next(l for l in s.splitlines() if l.startswith("ALLOW="))
        assert "Bash($TESTCMD:*)" in allow and "Bash($TESTCMD)," not in allow


class TestMergeGate:
    def test_merge_gate_still_runs_full_suite_on_merged_result(self):
        s = MERGE.read_text()
        # FACTORY_TARGETS_CONFIG is the target-repo config override shared with factory-job.sh (factory-156),
        # not a batched test-target selection; the merge gate must still not batch its tests.
        assert "test_batching" not in s and "TARGETS" not in s.replace("FACTORY_TARGETS_CONFIG", "")
        # pre-merge: origin/$B + PR head merged in a temp worktree, full `tests`, failure blocks merge
        pre = '( cd "$TW" && FACTORY_SKIP_LIVE=1 PYTHONDONTWRITEBYTECODE=1 $PY -m pytest -q -p no:cacheprovider tests ) > "$J/$card.merge-$ts.pretests.log"'
        assert pre in s
        assert s.index("merge -q --no-ff --no-edit") < s.index(pre) < s.index('gh pr merge "$PR" --merge')
        assert '[ $ptrc -eq 0 ] || {' in s
        # post-merge full suite on $B
        assert '( cd "$TW" && FACTORY_SKIP_LIVE=1 PYTHONDONTWRITEBYTECODE=1 $PY -m pytest -q -p no:cacheprovider tests ) > "$J/$card.merge-$ts.tests.log"' in s


# ── skill update script ──────────────────────────────────────────────

SKILL_SCRIPT = REPO / "ops" / "hermes" / "apply-skill-batched-testing.py"


def test_skill_update_backs_up_first_and_is_idempotent(tmp_path):
    base = tmp_path / "skills" / "software-factory" / "software-factory-ops"
    (base / "references").mkdir(parents=True)
    (base / "SKILL.md").write_text("# ops\nrules\n")
    (base / "references" / "lessons-learned.md").write_text("- old lesson\n")
    env = dict(os.environ, HERMES_HOME=str(tmp_path))
    r = subprocess.run([sys.executable, str(SKILL_SCRIPT), "--dry-run"], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "dry-run" in r.stdout
    assert (base / "SKILL.md").read_text() == "# ops\nrules\n"
    r = subprocess.run([sys.executable, str(SKILL_SCRIPT)], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    backups = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert len(backups) == 2 and all("bak-before-factory81-batched-testing" in b for b in backups)
    skill = (base / "SKILL.md").read_text()
    assert skill.startswith("# ops\nrules\n") and "## Batched testing (factory-81)" in skill
    assert "does NOT rerun the full suite" in skill
    assert (base / "references" / "lessons-learned.md").read_text().startswith("- old lesson\n- [2026-11-21]")
    r = subprocess.run([sys.executable, str(SKILL_SCRIPT)], env=env, capture_output=True, text=True)
    assert "already has" in r.stdout and (base / "SKILL.md").read_text() == skill
