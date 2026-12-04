"""Tests for S3 shadow-run harness (factory/engine/shadow.py).

Covers:
- flag off => no file, runner not called
- dryrun => row written with expected keys and no content fields
- class-P => refused, runner not called
- exception swallowed (returns None, never breaks caller)
- primary worktree untouched and primary_result unmutated
- linked worktree isolation (primary HEAD and branch ref untouched on shadow commits)
- shadow copy strips remotes and blocks git push
- timeout honored (timeout cap passed to runner, TimeoutExpired handled)
- missing or nonexistent workdir handled cleanly (returns None)
- card_id sanitization in paths
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from subprocess import TimeoutExpired
import sys

import pytest
import yaml

from factory.engine.base import Card, EngineResult
from factory.engine.shadow import is_class_p, run_shadow


def _init_git_repo(path: Path, branch: str = "main") -> None:
    """Initialize a git repo with one commit on `branch` at `path`."""
    subprocess.run(["git", "init", "-b", branch], cwd=str(path), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@shadow.local"], cwd=str(path), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Shadow Tester"], cwd=str(path), capture_output=True, check=True)
    (path / "README.md").write_text("# Test Repo\n")
    subprocess.run(["git", "add", "README.md"], cwd=str(path), capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init commit"], cwd=str(path), capture_output=True, check=True)


def _write_flags(tmp_path: Path, flag_value: str = "off") -> str:
    """Write factory-flags.yaml with strands_shadow flag."""
    flags_file = tmp_path / "config" / "factory-flags.yaml"
    flags_file.parent.mkdir(parents=True, exist_ok=True)
    content = f"version: 1\nstrands_shadow: {flag_value}\n"
    flags_file.write_text(content)
    return str(flags_file)


def _write_repos(tmp_path: Path, class_p_paths: list[str]) -> str:
    """Write config/repos.yaml with class_p configuration."""
    repos_file = tmp_path / "config" / "repos.yaml"
    repos_file.parent.mkdir(parents=True, exist_ok=True)
    repos_data = {
        "version": 1,
        "default_class": "O",
        "class_p": {
            "repos": [{"path": p} for p in class_p_paths],
            "paths": class_p_paths,
        },
    }
    repos_file.write_text(yaml.dump(repos_data))
    return str(repos_file)


class TestShadowFlagCheck:
    def test_flag_off_no_file_runner_not_called(self, tmp_path):
        """When strands_shadow is 'off', runner is not called and no state file is written."""
        flags_path = _write_flags(tmp_path, "off")
        calls = []

        def fake_runner(cmd, cwd, timeout):
            calls.append((cmd, cwd, timeout))
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b"ok"
            res.stderr = b""
            return res

        card = Card(
            id="card-off",
            title="Card Off",
            spec="Spec",
            repo_path=str(tmp_path),
            base_branch="main",
            workdir=str(tmp_path),
        )
        res = run_shadow(card, primary_result=None, flags_path=flags_path, runner=fake_runner)

        assert res is None
        assert len(calls) == 0

        # Verify no state file written
        shadow_dir = tmp_path / "state" / "shadow"
        assert not (shadow_dir / "card-off.json").exists()

    def test_flag_other_values_do_nothing(self, tmp_path):
        """Values other than 'dryrun' (e.g. 'on', 'trial', missing) return None and do nothing."""
        for val in ("on", "trial", "unknown"):
            flags_path = _write_flags(tmp_path, val)
            calls = []

            def fake_runner(cmd, cwd, timeout):
                calls.append(cmd)
                return type("Result", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

            card = Card("c1", "T", "S", str(tmp_path), "main", workdir=str(tmp_path))
            assert run_shadow(card, None, flags_path=flags_path, runner=fake_runner) is None
            assert len(calls) == 0


class TestShadowDryRun:
    def test_dryrun_row_written_with_expected_keys_and_no_content_fields(self, tmp_path):
        """In dryrun mode: comparison row written with expected keys and no content fields."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary_repo"
        primary_dir.mkdir()
        _init_git_repo(primary_dir)

        runner_called = []

        def fake_runner(cmd, cwd, timeout):
            runner_called.append(cwd)
            # Create a new file in the throwaway worktree
            (Path(cwd) / "generated.py").write_text("print('hello')\n")
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b'{"input_tokens": 120, "output_tokens": 80}'
            res.stderr = b""
            return res

        card = Card(
            id="card-dryrun-1",
            title="Dryrun Card",
            spec="Spec for dryrun",
            repo_path=str(primary_dir),
            base_branch="main",
            workdir=str(primary_dir),
        )
        primary_result = {
            "tests_rc": 0,
            "files_changed": 1,
            "diff_size": 50,
            "wall_s": 12.5,
            "tokens": 150,
        }

        row = run_shadow(
            card,
            primary_result,
            flags_path=flags_path,
            runner=fake_runner,
        )

        assert row is not None
        assert len(runner_called) == 1

        # State file check
        state_file = tmp_path / "state" / "shadow" / "card-dryrun-1.json"
        assert state_file.exists()

        file_data = json.loads(state_file.read_text(encoding="utf-8"))
        assert file_data == row

        # Expected numeric/status keys
        for key in ("card", "status", "tests_rc", "files_changed", "diff_size", "wall_s", "tokens", "primary"):
            assert key in row, f"Missing expected key {key}"

        assert row["tokens"] == 200
        assert row["files_changed"] == 1
        assert row["diff_size"] > 0  # includes new untracked files
        assert row["status"] == "ok"
        assert isinstance(row["tests_rc"], int)
        assert isinstance(row["wall_s"], float)

        # Check primary comparison metrics are captured
        assert row["primary"]["tests_rc"] == 0
        assert row["primary"]["tokens"] == 150

        # CRITICAL: No code/prompt content in row or file
        forbidden_content_keys = {
            "prompt",
            "spec",
            "code",
            "diff",
            "patch",
            "stdout",
            "stderr",
            "prompt_content",
            "file_content",
        }
        for k in row.keys():
            assert k not in forbidden_content_keys, f"Forbidden content key found: {k}"


class TestShadowClassPRefusal:
    def test_class_p_card_data_class_refused(self, tmp_path):
        """Card with data_class='P' is refused and runner is not called."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary"
        primary_dir.mkdir()
        _init_git_repo(primary_dir)
        calls = []

        def fake_runner(cmd, cwd, timeout):
            calls.append(cmd)
            return type("Result", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

        card = Card(
            id="card-p",
            title="Class P Card",
            spec="Spec",
            repo_path=str(primary_dir),
            base_branch="main",
            data_class="P",
            workdir=str(primary_dir),
        )
        res = run_shadow(card, None, flags_path=flags_path, runner=fake_runner)

        assert res is None
        assert len(calls) == 0
        assert not (tmp_path / "state" / "shadow" / "card-p.json").exists()

    def test_class_p_repos_yaml_refused(self, tmp_path):
        """Card with worktree matching repos.yaml class_p entry is refused."""
        flags_path = _write_flags(tmp_path, "dryrun")
        protected_dir = tmp_path / "protected_repo"
        protected_dir.mkdir()
        _init_git_repo(protected_dir)
        _write_repos(tmp_path, [str(protected_dir)])

        calls = []

        def fake_runner(cmd, cwd, timeout):
            calls.append(cmd)
            return type("Result", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

        card = Card(
            id="card-p-repo",
            title="Protected Repo Card",
            spec="Spec",
            repo_path=str(protected_dir),
            base_branch="main",
            data_class="O",  # Even if card says 'O', repos.yaml path overrides!
            workdir=str(protected_dir),
        )
        res = run_shadow(card, None, flags_path=flags_path, runner=fake_runner)

        assert res is None
        assert len(calls) == 0
        assert not (tmp_path / "state" / "shadow" / "card-p-repo.json").exists()


class TestShadowExceptionSwallowed:
    def test_exception_in_runner_swallowed(self, tmp_path, monkeypatch):
        """Any exception during shadow execution is swallowed and returns None."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary"
        primary_dir.mkdir()
        _init_git_repo(primary_dir)

        def exploding_run(*args, **kwargs):
            raise RuntimeError("StrandsEngine failed fatally")

        monkeypatch.setattr("factory.engine.strands_engine.StrandsEngine.run", exploding_run)

        card = Card("card-explode", "Title", "Spec", str(primary_dir), "main", workdir=str(primary_dir))
        res = run_shadow(card, None, flags_path=flags_path)
        assert res is None

    def test_exception_during_worktree_copy_swallowed(self, tmp_path, monkeypatch):
        """Exceptions during worktree copying are caught, logged, and return None."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary"
        primary_dir.mkdir()

        def failing_copy(*args, **kwargs):
            raise OSError("Disk I/O error during copy")

        monkeypatch.setattr("factory.engine.shadow._create_isolated_worktree_copy", failing_copy)

        card = Card("card-copy-fail", "Title", "Spec", str(primary_dir), "main", workdir=str(primary_dir))
        res = run_shadow(card, None, flags_path=flags_path)
        assert res is None


class TestShadowPrimaryUntouched:
    def test_primary_worktree_and_primary_result_untouched(self, tmp_path):
        """Primary worktree is never modified and primary_result is never mutated."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary_worktree"
        primary_dir.mkdir()
        _init_git_repo(primary_dir)

        target_file = primary_dir / "target.py"
        target_file.write_text("INITIAL_CONTENT = True\n")
        subprocess.run(["git", "add", "target.py"], cwd=str(primary_dir), check=True)
        subprocess.run(["git", "commit", "-m", "add target"], cwd=str(primary_dir), check=True)
        initial_stat = target_file.stat()

        def mutating_runner(cmd, cwd, timeout):
            # Verify runner is NOT running inside the primary worktree!
            assert os.path.realpath(cwd) != os.path.realpath(str(primary_dir))
            # Mutate files inside the throwaway worktree
            f = Path(cwd) / "target.py"
            if f.exists():
                f.write_text("MUTATED = True\n")
            (Path(cwd) / "extra.py").write_text("EXTRA = True\n")
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b"ok"
            res.stderr = b""
            return res

        card = Card(
            id="card-isolated",
            title="Title",
            spec="Spec",
            repo_path=str(primary_dir),
            base_branch="main",
            workdir=str(primary_dir),
        )

        primary_result = {
            "tests_rc": 0,
            "status": "ok",
            "custom_sentinel": "untouched",
        }
        primary_result_copy = dict(primary_result)

        res = run_shadow(
            card,
            primary_result,
            flags_path=flags_path,
            runner=mutating_runner,
        )

        assert res is not None

        # Verify primary worktree files are untouched
        assert target_file.read_text() == "INITIAL_CONTENT = True\n"
        assert target_file.stat().st_size == initial_stat.st_size
        assert not (primary_dir / "extra.py").exists()
        assert not (primary_dir / ".factory").exists()

        # Verify primary_result object was not mutated
        assert primary_result == primary_result_copy

    def test_linked_worktree_isolation_primary_head_and_branch_untouched(self, tmp_path):
        """When primary is a linked git worktree, shadow run does not move primary HEAD or branch."""
        # 1. Create main git repo
        main_repo = tmp_path / "main_repo"
        main_repo.mkdir()
        _init_git_repo(main_repo, branch="main")

        # 2. Create a linked worktree for a card branch
        wt_dir = tmp_path / "card_worktree"
        subprocess.run(
            ["git", "worktree", "add", "-b", "card/test-1", str(wt_dir)],
            cwd=str(main_repo),
            capture_output=True,
            check=True,
        )

        # Confirm wt_dir is indeed a linked worktree (its .git is a file, not a directory)
        assert (wt_dir / ".git").is_file()

        # Capture initial HEAD and branch ref in primary linked worktree
        wt_head_before = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(wt_dir), capture_output=True, text=True, check=True
        ).stdout.strip()
        wt_branch_before = subprocess.run(
            ["git", "rev-parse", "card/test-1"], cwd=str(wt_dir), capture_output=True, text=True, check=True
        ).stdout.strip()

        flags_path = _write_flags(tmp_path, "dryrun")

        # Runner that commits in the shadow worktree
        def committing_runner(cmd, cwd, timeout):
            # Assert shadow cwd is not the linked worktree and has its own isolated repository
            assert os.path.realpath(cwd) != os.path.realpath(str(wt_dir))
            (Path(cwd) / "agent_work.py").write_text("print('shadow agent')\n")
            subprocess.run(["git", "config", "user.name", "Shadow Agent"], cwd=cwd, check=True)
            subprocess.run(["git", "config", "user.email", "shadow@agent.local"], cwd=cwd, check=True)
            subprocess.run(["git", "add", "agent_work.py"], cwd=cwd, check=True)
            subprocess.run(["git", "commit", "-m", "shadow agent commit"], cwd=cwd, check=True)
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b'{"input_tokens": 10, "output_tokens": 20}'
            res.stderr = b""
            return res

        card = Card(
            id="card-linked-wt",
            title="Linked Worktree Test",
            spec="Spec",
            repo_path=str(wt_dir),
            base_branch="card/test-1",
            workdir=str(wt_dir),
        )

        res = run_shadow(card, None, flags_path=flags_path, runner=committing_runner)
        assert res is not None

        # Assert primary linked worktree HEAD and branch ref have NOT moved
        wt_head_after = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(wt_dir), capture_output=True, text=True, check=True
        ).stdout.strip()
        wt_branch_after = subprocess.run(
            ["git", "rev-parse", "card/test-1"], cwd=str(wt_dir), capture_output=True, text=True, check=True
        ).stdout.strip()

        assert wt_head_after == wt_head_before
        assert wt_branch_after == wt_branch_before
        assert not (wt_dir / "agent_work.py").exists()

    def test_remotes_stripped_and_push_prevented(self, tmp_path):
        """Shadow worktree has remotes stripped and git push fails."""
        primary_dir = tmp_path / "primary_with_remote"
        primary_dir.mkdir()
        _init_git_repo(primary_dir)
        subprocess.run(
            ["git", "remote", "add", "origin", "https://github.com/example/fake.git"],
            cwd=str(primary_dir),
            check=True,
        )

        flags_path = _write_flags(tmp_path, "dryrun")

        def push_attempting_runner(cmd, cwd, timeout):
            # Verify origin remote is removed
            remotes = subprocess.run(["git", "remote"], cwd=cwd, capture_output=True, text=True).stdout.strip()
            assert "origin" not in remotes
            # Attempting to push must fail
            push_res = subprocess.run(
                ["git", "push", "origin", "HEAD"],
                cwd=cwd,
                capture_output=True,
                text=True,
            )
            assert push_res.returncode != 0
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b""
            res.stderr = b""
            return res

        card = Card("card-push-test", "Title", "Spec", str(primary_dir), "main", workdir=str(primary_dir))
        res = run_shadow(card, None, flags_path=flags_path, runner=push_attempting_runner)
        assert res is not None

        # Verify primary repo's remote is still present and untouched!
        primary_remotes = subprocess.run(
            ["git", "remote"], cwd=str(primary_dir), capture_output=True, text=True, check=True
        ).stdout.strip()
        assert "origin" in primary_remotes


class TestShadowTimeoutHonored:
    def test_timeout_value_passed_to_runner(self, tmp_path):
        """Hard timeout (default 600 s or explicit timeout_s) is passed to runner."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary"
        primary_dir.mkdir()
        _init_git_repo(primary_dir)

        captured_timeouts = []

        def recording_runner(cmd, cwd, timeout):
            captured_timeouts.append(timeout)
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b""
            res.stderr = b""
            return res

        card = Card("card-to-default", "T", "S", str(primary_dir), "main", workdir=str(primary_dir))

        # factory-118: a frozen clock makes this independent of how long the
        # worktree copy takes (on a 2-CPU VM it took >1 s, so a real clock gave
        # 598 and the old "in (599, 600)" margin failed).
        def frozen():
            return 1000.0

        # Default timeout: exactly 600 s
        run_shadow(card, None, flags_path=flags_path, runner=recording_runner, clock=frozen)
        assert captured_timeouts[0] == 600

        # Custom timeout: exactly 300 s
        run_shadow(card, None, flags_path=flags_path, runner=recording_runner,
                   timeout_s=300, clock=frozen)
        assert captured_timeouts[1] == 300

    def test_time_spent_copying_is_subtracted_from_engine_timeout(self, tmp_path):
        """The engine gets timeout_s minus time already spent (fake clock, no sleeps)."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary"
        primary_dir.mkdir()
        _init_git_repo(primary_dir)

        captured = []

        def recording_runner(cmd, cwd, timeout):
            captured.append(timeout)
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b""
            res.stderr = b""
            return res

        ticks = iter([1000.0, 1007.0])  # start, then after the worktree copy

        def fake_clock():
            return next(ticks, 1007.0)

        card = Card("card-to-elapsed", "T", "S", str(primary_dir), "main", workdir=str(primary_dir))
        run_shadow(card, None, flags_path=flags_path, runner=recording_runner,
                   timeout_s=300, clock=fake_clock)
        assert captured[0] == 293

    def test_timeout_expired_exception_handled(self, tmp_path):
        """When runner raises TimeoutExpired, status is 'timeout' and row is recorded."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary"
        primary_dir.mkdir()
        _init_git_repo(primary_dir)

        def timeout_runner(cmd, cwd, timeout):
            raise TimeoutExpired(cmd=cmd, timeout=timeout, output=b"", stderr=b"Timed out")

        card = Card("card-timed-out", "T", "S", str(primary_dir), "main", workdir=str(primary_dir))
        row = run_shadow(card, None, flags_path=flags_path, runner=timeout_runner, timeout_s=10)

        assert row is not None
        assert row["status"] == "timeout"
        assert row["tests_rc"] == 124
        assert (tmp_path / "state" / "shadow" / "card-timed-out.json").exists()

    def test_test_runner_timeout_handled(self, tmp_path):
        """When test_runner times out, tests_rc is 124 and status is 'timeout'."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary"
        primary_dir.mkdir()
        _init_git_repo(primary_dir)

        def ok_runner(cmd, cwd, timeout):
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b""
            res.stderr = b""
            return res

        def timing_out_tests(cwd):
            raise TimeoutExpired(cmd="pytest", timeout=5)

        card = Card("card-test-timeout", "T", "S", str(primary_dir), "main", workdir=str(primary_dir))
        row = run_shadow(
            card,
            None,
            flags_path=flags_path,
            runner=ok_runner,
            test_runner=timing_out_tests,
        )

        assert row is not None
        assert row["status"] == "timeout"
        assert row["tests_rc"] == 124


class TestShadowEdgeCases:
    def test_missing_or_nonexistent_workdir_returns_none(self, tmp_path):
        """When primary workdir is missing or nonexistent, run_shadow returns None."""
        flags_path = _write_flags(tmp_path, "dryrun")
        calls = []

        def fake_runner(cmd, cwd, timeout):
            calls.append(cmd)
            return type("Result", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

        # Nonexistent path
        card_bad = Card("c-bad", "T", "S", str(tmp_path / "nonexistent"), "main", workdir=str(tmp_path / "nonexistent"))
        assert run_shadow(card_bad, None, flags_path=flags_path, runner=fake_runner) is None
        assert len(calls) == 0

        # Empty / missing workdir
        card_none = Card("c-none", "T", "S", "", "main", workdir="")
        assert run_shadow(card_none, None, flags_path=flags_path, runner=fake_runner) is None
        assert len(calls) == 0

    def test_card_id_sanitization_in_paths(self, tmp_path):
        """Card IDs with slashes or invalid path characters are sanitized safely."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary"
        primary_dir.mkdir()
        _init_git_repo(primary_dir)

        def fake_runner(cmd, cwd, timeout):
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b""
            res.stderr = b""
            return res

        card = Card("card/slash/id..1", "T", "S", str(primary_dir), "main", workdir=str(primary_dir))
        res = run_shadow(card, None, flags_path=flags_path, runner=fake_runner)
        assert res is not None

        # Check state file exists under state/shadow/ with sanitized name
        shadow_dir = tmp_path / "state" / "shadow"
        assert (shadow_dir / "card_slash_id..1.json").exists()


class TestShadowReviewFixes:
    def test_shadow_clones_at_merge_base_with_base_branch(self, tmp_path):
        """#114: Shadow starts at merge-base with base_branch, not primary HEAD."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary"
        primary_dir.mkdir()
        _init_git_repo(primary_dir, branch="main")

        # Create a new commit on a feature branch in primary
        subprocess.run(["git", "checkout", "-b", "feature"], cwd=str(primary_dir), check=True)
        (primary_dir / "primary_feature.py").write_text("# new feature work")
        subprocess.run(["git", "add", "primary_feature.py"], cwd=str(primary_dir), check=True)
        subprocess.run(["git", "commit", "-m", "feature commit"], cwd=str(primary_dir), check=True)

        checked_files = []

        def fake_runner(cmd, cwd, timeout):
            checked_files.extend(os.listdir(cwd))
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b""
            res.stderr = b""
            return res

        card = Card(
            id="card-mb",
            title="MB Card",
            spec="Spec",
            repo_path=str(primary_dir),
            base_branch="main",
            workdir=str(primary_dir),
        )
        row = run_shadow(card, None, flags_path=flags_path, runner=fake_runner)
        assert row is not None
        # README.md from main exists, but primary_feature.py does not
        assert "README.md" in checked_files
        assert "primary_feature.py" not in checked_files

    def test_instead_of_loop_keeps_all_rules_with_add(self, tmp_path):
        """#115: insteadOf git config rules keep all protocols via --add."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary"
        primary_dir.mkdir()
        _init_git_repo(primary_dir)

        captured_rules = []

        def fake_runner(cmd, cwd, timeout):
            proc = subprocess.run(
                ["git", "config", "--get-all", "url.DISABLED.insteadOf"],
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
            )
            captured_rules.extend(proc.stdout.splitlines())
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b""
            res.stderr = b""
            return res

        card = Card("card-insteadof", "T", "S", str(primary_dir), "main", workdir=str(primary_dir))
        res = run_shadow(card, None, flags_path=flags_path, runner=fake_runner)
        assert res is not None
        assert set(captured_rules) == {"https://", "http://", "git@", "ssh://"}

    def test_dict_card_preserves_title_and_base_branch(self, tmp_path):
        """#116: Dict cards correctly retain title and base_branch."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary"
        primary_dir.mkdir()
        _init_git_repo(primary_dir, branch="main")

        card_dict = {
            "id": "dict-card-1",
            "title": "Custom Dict Title",
            "base_branch": "main",
            "workdir": str(primary_dir),
            "spec": "My spec",
        }

        ran = []

        def fake_runner(cmd, cwd, timeout):
            ran.append(cwd)
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b""
            res.stderr = b""
            return res

        row = run_shadow(card_dict, None, flags_path=flags_path, runner=fake_runner)
        assert row is not None
        assert len(ran) == 1
        assert row["card"] == "dict-card-1"
        assert (tmp_path / "state" / "shadow" / "dict-card-1.json").exists()

    def test_is_class_p_does_not_mutate_global_flags_repo_root(self, tmp_path):
        """#117: is_class_p does not mutate flags.REPO_ROOT."""
        from factory import flags
        orig_root = flags.REPO_ROOT

        flags_path = _write_flags(tmp_path, "dryrun")
        protected_dir = tmp_path / "protected_repo"
        protected_dir.mkdir()
        _init_git_repo(protected_dir)
        _write_repos(tmp_path, [str(protected_dir)])

        card = {
            "id": "card-check-root",
            "workdir": str(protected_dir),
        }
        matched = is_class_p(card, workdir=str(protected_dir), flags_path=flags_path)
        assert matched is True
        assert flags.REPO_ROOT == orig_root

    def test_git_checkout_failure_writes_failed_row_and_does_not_run_strands(self, tmp_path, monkeypatch):
        """#118: If git checkout fails, write a failed row and do not execute Strands."""
        flags_path = _write_flags(tmp_path, "dryrun")
        primary_dir = tmp_path / "primary"
        primary_dir.mkdir()
        _init_git_repo(primary_dir)

        runner_called = []

        def fake_runner(cmd, cwd, timeout):
            runner_called.append(cwd)
            return type("Result", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

        # Monkeypatch subprocess.run to simulate checkout failure
        orig_run = subprocess.run

        def mock_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and len(cmd) >= 2 and cmd[0] == "git" and cmd[1] == "checkout":
                proc = type("CompletedProcess", (), {})()
                proc.returncode = 1
                proc.stdout = ""
                proc.stderr = "fatal: reference is not a tree"
                return proc
            return orig_run(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", mock_run)

        card = Card("card-fail-checkout", "T", "S", str(primary_dir), "main", workdir=str(primary_dir))
        primary_result = {"tests_rc": 0, "files_changed": 1, "tokens": 42}
        row = run_shadow(card, primary_result, flags_path=flags_path, runner=fake_runner)

        assert row is not None
        assert row["status"] == "failed"
        assert row["tests_rc"] == 1
        assert row["files_changed"] == 0
        assert row["tokens"] == 0
        assert row["primary"]["tokens"] == 42
        assert len(runner_called) == 0

        # State file was written
        out_file = tmp_path / "state" / "shadow" / "card-fail-checkout.json"
        assert out_file.exists()
        saved = json.loads(out_file.read_text())
        assert saved["status"] == "failed"
