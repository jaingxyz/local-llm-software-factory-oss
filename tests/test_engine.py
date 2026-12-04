"""Tests for factory/engine package.

Covers: success, non-zero exit, timeout (both exit code 124 and TimeoutExpired),
result/trace writing, flag default, invalid flag fallback, class-P guard,
secret filtering, and tmp-git-repo commit and branch computation.
Does NOT invoke real Hermes or Strands processes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from subprocess import TimeoutExpired

import pytest

# Ensure factory is importable
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from factory.engine.base import (
    Card,
    CodingEngine,
    EngineResult,
    _ensure_factory_excluded,
    _get_commits,
    _get_work_branch,
    _load_engine_cmd_from_config,
    _parse_tokens_from_output,
    _run_engine,
    _secret_filter,
    _write_result,
    _write_trace,
)
from factory.engine.hermes import HermesEngine
from factory.engine.engine_select import get_engine
from factory.engine.strands_engine import StrandsEngine


# ---------------------------------------------------------------------------
# Test Helpers
# ---------------------------------------------------------------------------

def _make_fake_runner(
    returncode: int = 0,
    stdout: str | bytes = "",
    stderr: str | bytes = "",
    raises: Exception | None = None,
):
    """Return a fake runner callable mimicking subprocess.run."""
    def runner(cmd, cwd, timeout):
        if raises:
            raise raises
        res = type("Result", (), {})()
        res.returncode = returncode
        res.stdout = stdout.encode("utf-8") if isinstance(stdout, str) else stdout
        res.stderr = stderr.encode("utf-8") if isinstance(stderr, str) else stderr
        return res
    return runner


def _init_git_repo(path: Path, branch: str = "main") -> None:
    """Initialize a git repo with one commit on `branch` at `path`."""
    subprocess.run(["git", "init", "-b", branch], cwd=str(path), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=str(path), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(path), capture_output=True, check=True)
    (path / "README.md").write_text("# Test\n")
    subprocess.run(["git", "add", "README.md"], cwd=str(path), capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(path), capture_output=True, check=True)


# ---------------------------------------------------------------------------
# Base type tests
# ---------------------------------------------------------------------------

class TestCard:
    def test_defaults(self):
        c = Card("c1", "Title", "Spec", "/repo", "main")
        assert c.id == "c1"
        assert c.title == "Title"
        assert c.spec == "Spec"
        assert c.repo_path == "/repo"
        assert c.base_branch == "main"
        assert c.data_class == "O"
        assert c.workdir is None

    def test_class_p(self):
        c = Card("c1", "Title", "Spec", "/repo", "main", data_class="P")
        assert c.data_class == "P"

    def test_workdir_field(self):
        c = Card("c1", "Title", "Spec", "/repo", "main", workdir="/worktree")
        assert c.workdir == "/worktree"


class TestEngineResult:
    def test_to_json(self):
        r = EngineResult("c1", "hermes", "feature", "ok", commits=["abc1234"])
        d = json.loads(r.to_json())
        assert d["card_id"] == "c1"
        assert d["engine"] == "hermes"
        assert d["branch"] == "feature"
        assert d["status"] == "ok"
        assert d["commits"] == ["abc1234"]


# ---------------------------------------------------------------------------
# Secret filter tests
# ---------------------------------------------------------------------------

class TestSecretFilter:
    def test_filters_sensitive_env_keys(self):
        env = {
            "PATH": "/usr/bin:/bin",
            "USER": "alice",
            "OPENAI_API_KEY": "sk-12345",
            "my_password": "supersecretpass",
            "GITHUB_TOKEN": "ghp_abc",
            "SECRET_VALUE": "classified",
        }
        filtered = _secret_filter(env)
        assert "PATH" in filtered
        assert "USER" in filtered
        assert "OPENAI_API_KEY" not in filtered
        assert "my_password" not in filtered
        assert "GITHUB_TOKEN" not in filtered
        assert "SECRET_VALUE" not in filtered


# ---------------------------------------------------------------------------
# Write helper tests
# ---------------------------------------------------------------------------

class TestWriteHelpers:
    def test_result_json(self, tmp_path):
        _write_result(EngineResult("c1", "hermes", "main", "ok"), str(tmp_path))
        rp = tmp_path / ".factory" / "result.json"
        assert rp.exists()
        data = json.loads(rp.read_text())
        assert data["card_id"] == "c1"
        assert data["status"] == "ok"

    def test_trace_jsonl(self, tmp_path):
        _write_trace(str(tmp_path), [{"command": ["hermes"], "exit_code": 0}])
        tp = tmp_path / ".factory" / "trace.jsonl"
        assert tp.exists()
        lines = tp.read_text().strip().splitlines()
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["command"] == ["hermes"]


class TestFactoryDirExclusion:
    def test_ensure_factory_excluded_in_git_repo(self, tmp_path):
        """#17: .factory/ is added to info/exclude in a git repository."""
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        _ensure_factory_excluded(repo_dir)

        exclude_file = repo_dir / ".git" / "info" / "exclude"
        assert exclude_file.exists()
        lines = [line.strip() for line in exclude_file.read_text().splitlines()]
        assert ".factory/" in lines

        # Idempotent: calling again does not duplicate .factory/
        _ensure_factory_excluded(repo_dir)
        lines2 = [line.strip() for line in exclude_file.read_text().splitlines()]
        assert lines2.count(".factory/") == 1

    def test_ensure_factory_excluded_prevents_untracked_status(self, tmp_path):
        """#17: Files in .factory/ are ignored by git so git status stays clean."""
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        _ensure_factory_excluded(repo_dir)

        factory_dir = repo_dir / ".factory"
        factory_dir.mkdir()
        (factory_dir / "trace.jsonl").write_text("dummy trace")
        (factory_dir / "result.json").write_text("{}")

        status = subprocess.check_output(
            ["git", "status", "--porcelain"],
            cwd=repo_dir,
            text=True,
        )
        assert ".factory" not in status

    def test_write_helpers_and_run_engine_exclude_factory(self, tmp_path):
        """#17: _write_result, _write_trace, and _run_engine ensure .factory/ is excluded."""
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        _write_result(EngineResult("c1", "hermes", "main", "ok"), str(repo_dir))
        exclude_file = repo_dir / ".git" / "info" / "exclude"
        assert exclude_file.exists()
        assert ".factory/" in exclude_file.read_text()

        # Check git status remains clean even after writing result
        status = subprocess.check_output(
            ["git", "status", "--porcelain"],
            cwd=repo_dir,
            text=True,
        )
        assert ".factory" not in status

    def test_ensure_factory_excluded_linked_worktree(self, tmp_path):
        """#17: Works in a linked worktree via git rev-parse --git-path info/exclude."""
        repo_dir = tmp_path / "main_repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        wt_dir = tmp_path / "linked_wt"
        subprocess.run(
            ["git", "worktree", "add", "-b", "feature", str(wt_dir), "main"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
        )

        card = Card("c-wt", "WT", "Spec", str(wt_dir), "feature")
        runner = _make_fake_runner(returncode=0)
        result = _run_engine(
            engine_name="hermes",
            card=card,
            workdir=str(wt_dir),
            cmd_template=["hermes"],
            wall_cap_s=10,
            runner=runner,
        )
        assert result.status == "ok"

        # Check git status in the linked worktree ignores .factory/
        status = subprocess.check_output(
            ["git", "status", "--porcelain"],
            cwd=wt_dir,
            text=True,
        )
        assert ".factory" not in status


# ---------------------------------------------------------------------------
# Git helper tests
# ---------------------------------------------------------------------------

class TestGitHelpers:
    def test_get_commits_non_git_dir(self, tmp_path):
        assert _get_commits(str(tmp_path), "main") == []

    def test_get_commits_in_valid_repo(self, tmp_path):
        _init_git_repo(tmp_path, branch="main")
        # Create branch and commit
        subprocess.run(["git", "checkout", "-b", "feature"], cwd=str(tmp_path), capture_output=True, check=True)
        (tmp_path / "new.txt").write_text("content\n")
        subprocess.run(["git", "add", "new.txt"], cwd=str(tmp_path), capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "add new file"], cwd=str(tmp_path), capture_output=True, check=True)

        commits = _get_commits(str(tmp_path), "main")
        assert len(commits) == 1

    def test_get_work_branch(self, tmp_path):
        assert _get_work_branch(str(tmp_path)) == ""
        _init_git_repo(tmp_path, branch="test-branch")
        assert _get_work_branch(str(tmp_path)) == "test-branch"

    def test_get_work_branch_detached_head(self, tmp_path):
        """#21: Detached HEAD returns empty string (falls back to base_branch)."""
        _init_git_repo(tmp_path, branch="main")
        (tmp_path / "f.txt").write_text("hello")
        subprocess.run(["git", "add", "."], cwd=str(tmp_path), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(tmp_path), check=True, capture_output=True)
        subprocess.run(["git", "checkout", "HEAD~0"], cwd=str(tmp_path), check=True, capture_output=True)
        assert _get_work_branch(str(tmp_path)) == ""


# ---------------------------------------------------------------------------
# HermesEngine tests
# ---------------------------------------------------------------------------

class TestHermesEngine:
    def test_success(self, tmp_path):
        _init_git_repo(tmp_path, branch="feat-1")
        card = Card("c1", "My Task", "Implement feature X", "/repo", "main")
        runner = _make_fake_runner(returncode=0, stdout="Success output")
        engine = HermesEngine(wall_cap_minutes=5, runner=runner)
        result = engine.run(card, str(tmp_path))

        assert result.status == "ok"
        assert result.exit_code == 0
        assert result.card_id == "c1"
        assert result.engine == "hermes"
        assert result.branch == "feat-1"

        # Check prompt file contains title and spec
        prompt_path = tmp_path / ".factory" / "hermes_prompt.txt"
        assert prompt_path.exists()
        content = prompt_path.read_text()
        assert "My Task" in content
        assert "Implement feature X" in content

        # Check result.json and trace.jsonl
        assert (tmp_path / ".factory" / "result.json").exists()
        assert (tmp_path / ".factory" / "trace.jsonl").exists()
        assert result.trace_path == str(tmp_path / ".factory" / "trace.jsonl")

    def test_non_zero_exit(self, tmp_path):
        card = Card("c2", "Title", "Spec", "/repo", "main")
        runner = _make_fake_runner(returncode=1, stderr="Syntax error on line 42")
        engine = HermesEngine(runner=runner)
        result = engine.run(card, str(tmp_path))

        assert result.status == "failed"
        assert result.exit_code == 1
        assert "Syntax error" in result.error
        assert (tmp_path / ".factory" / "result.json").exists()
        assert (tmp_path / ".factory" / "trace.jsonl").exists()

    def test_timeout_exit_code_124(self, tmp_path):
        card = Card("c3", "Title", "Spec", "/repo", "main")
        runner = _make_fake_runner(returncode=124, stderr="Process took too long")
        engine = HermesEngine(runner=runner)
        result = engine.run(card, str(tmp_path))

        assert result.status == "timeout"
        assert result.exit_code == 124
        assert (tmp_path / ".factory" / "result.json").exists()
        assert (tmp_path / ".factory" / "trace.jsonl").exists()

    def test_timeout_expired_exception(self, tmp_path):
        """When the runner or subprocess raises TimeoutExpired, handle it cleanly."""
        card = Card("c4", "Title", "Spec", "/repo", "main")
        exc = TimeoutExpired(
            cmd=["hermes", "chat"],
            timeout=10,
            output=b"partial output before timeout",
            stderr=b"timed out waiting for response",
        )
        runner = _make_fake_runner(raises=exc)
        engine = HermesEngine(runner=runner)
        result = engine.run(card, str(tmp_path))

        assert result.status == "timeout"
        assert result.exit_code == 124
        assert "timed out waiting for response" in result.error
        assert (tmp_path / ".factory" / "result.json").exists()
        assert (tmp_path / ".factory" / "trace.jsonl").exists()

        trace_text = (tmp_path / ".factory" / "trace.jsonl").read_text()
        assert "partial output" in trace_text

    def test_empty_timeout_error_message(self, tmp_path):
        """#21: Empty stderr on timeout produces meaningful error message."""
        card = Card("c-timeout-no-stderr", "Title", "Spec", "/repo", "main")
        runner = _make_fake_runner(returncode=124, stderr="")
        engine = HermesEngine(runner=runner, wall_cap_minutes=1.0)
        result = engine.run(card, str(tmp_path))
        assert result.status == "timeout"
        assert result.error == "Process timed out after 60s"

    def test_placeholder_replacement_no_over_replacement(self, tmp_path):
        """#21: Placeholder replacement uses word boundaries and avoids over-replacement."""
        repo_dir = tmp_path / "target_repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        card = Card("c-placeholder", "Title", "Spec", str(repo_dir), "main")
        captured_cmd = []

        def fake_runner(cmd, cwd, timeout):
            captured_cmd.extend(cmd)
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b""
            res.stderr = b""
            return res

        engine = HermesEngine(
            cmd=["runner", "PROMPT_FILE", "--dir=WORKDIR", "--var=MY_WORKDIR_VAR"],
            runner=fake_runner,
        )
        engine.run(card, str(repo_dir))

        expected_prompt = str(repo_dir / ".factory" / "hermes_prompt.txt")
        assert captured_cmd[1] == expected_prompt
        assert captured_cmd[2] == f"--dir={repo_dir}"
        assert captured_cmd[3] == "--var=MY_WORKDIR_VAR"

    def test_timeout_expired_str_stdout_to_token_parser(self, tmp_path):
        """#85: TimeoutExpired with str output converts to bytes and parses tokens."""
        card = Card("c-timeout-str", "Title", "Spec", "/repo", "main")
        exc = TimeoutExpired(
            cmd=["strands"],
            timeout=10,
            output="input_tokens: 50\noutput_tokens: 50\n",
            stderr="",
        )
        runner = _make_fake_runner(raises=exc)
        engine = StrandsEngine(cmd=["test"], runner=runner)
        result = engine.run(card, str(tmp_path))
        assert result.status == "timeout"
        assert result.tokens == 100


# ---------------------------------------------------------------------------
# StrandsEngine tests
# ---------------------------------------------------------------------------

class TestStrandsEngine:
    def test_explicit_cmd_success(self, tmp_path):
        _init_git_repo(tmp_path, branch="strands-branch")
        card = Card("c5", "Strands Card", "Spec for strands", "/repo", "main")
        executed_cmd = []

        def fake_runner(cmd, cwd, timeout):
            executed_cmd.extend(cmd)
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b"ok"
            res.stderr = b""
            return res

        engine = StrandsEngine(
            cmd=["pilot-runner", "--prompt", "PROMPT_FILE", "--in", "WORKDIR"],
            wall_cap_minutes=10,
            runner=fake_runner,
        )
        result = engine.run(card, str(tmp_path))

        assert result.status == "ok"
        assert result.engine == "strands"
        assert result.branch == "strands-branch"

        # Check placeholders substitution
        prompt_file = str(tmp_path / ".factory" / "strands_prompt.txt")
        assert executed_cmd == ["pilot-runner", "--prompt", prompt_file, "--in", str(tmp_path)]
        assert (tmp_path / ".factory" / "result.json").exists()
        assert (tmp_path / ".factory" / "trace.jsonl").exists()

    def test_strands_config_null_returns_failed(self, tmp_path, monkeypatch):
        """When config/engines.yaml has strands.cmd: null (blocked), engine
        reports 'not configured' with a clear error message."""
        import factory.engine.strands_engine as strands_mod
        # Create a temporary engines.yaml with strands.cmd: null
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "engines.yaml").write_text("version: 1\nengines:\n  strands:\n    description: \"Strands\"\n    type: local\n    cmd: null\n    note: \"BLOCKED\"\n")
        monkeypatch.setattr(strands_mod, "REPO_ROOT", str(tmp_path))
        card = Card("c7", "Title", "Spec", "/repo", "main")
        engine = StrandsEngine(
            # No explicit cmd; will read from config
            runner=_make_fake_runner(),
        )
        result = engine.run(card, str(tmp_path))

        assert result.status == "failed"
        assert "not configured" in result.error
        assert "null" in result.error
        assert "strands_session.py" in result.error
        assert (tmp_path / ".factory" / "result.json").exists()

    def test_strands_token_parsing_from_output(self, tmp_path):
        """StrandsEngine parses token counts from runner output."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c-token", "Title", "Spec", "/repo", "main")

        def runner_with_tokens(cmd, cwd, timeout):
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b'{"input_tokens": 1234, "output_tokens": 5678}'
            res.stderr = b""
            return res

        engine = StrandsEngine(cmd=["pilot-runner"], runner=runner_with_tokens)
        result = engine.run(card, str(tmp_path))

        assert result.status == "ok"
        assert result.tokens == 6912  # 1234 + 5678

    def test_strands_token_parsing_plain_text(self, tmp_path):
        """StrandsEngine parses token counts from plain-text output."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c-token2", "Title", "Spec", "/repo", "main")

        def runner_text_output(cmd, cwd, timeout):
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b"input_tokens: 1000\noutput_tokens: 2000\n"
            res.stderr = b""
            return res

        engine = StrandsEngine(cmd=["pilot-runner"], runner=runner_text_output)
        result = engine.run(card, str(tmp_path))

        assert result.status == "ok"
        assert result.tokens == 3000

    def test_strands_token_parsing_token_shorthand(self, tmp_path):
        """StrandsEngine parses token shorthand (K/M suffixes) from text/snippet output (non-JSON)."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c-token3", "Title", "Spec", "/repo", "main")

        def runner_shorthand(cmd, cwd, timeout):
            res = type("Result", (), {})()
            res.returncode = 0
            # Tests the fallback regex on plain text/snippet output
            res.stdout = b"input_tokens: 1.23M\noutput_tokens: 0.45M"
            res.stderr = b""
            return res

        engine = StrandsEngine(cmd=["pilot-runner"], runner=runner_shorthand)
        result = engine.run(card, str(tmp_path))

        assert result.status == "ok"
        # 1.23M + 0.45M = 1230000 + 450000 = 1680000
        assert result.tokens == 1_680_000

    def test_strands_no_tokens_returns_none(self, tmp_path):
        """When runner produces no token info, tokens stays None."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c-notokens", "Title", "Spec", "/repo", "main")

        def runner_no_tokens(cmd, cwd, timeout):
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b"no token info here"
            res.stderr = b""
            return res

        engine = StrandsEngine(cmd=["pilot-runner"], runner=runner_no_tokens)
        result = engine.run(card, str(tmp_path))

        assert result.status == "ok"
        assert result.tokens is None

    def test_unconfigured_missing_config_returns_failed(self, tmp_path, monkeypatch):
        """When engines.yaml does not exist, return failed cleanly."""
        import factory.engine.strands_engine as strands_mod
        monkeypatch.setattr(strands_mod, "REPO_ROOT", str(tmp_path))
        card = Card("c7", "Title", "Spec", "/repo", "main")
        engine = StrandsEngine(runner=_make_fake_runner())
        result = engine.run(card, str(tmp_path))

        assert result.status == "failed"
        assert "not configured" in result.error
        assert (tmp_path / ".factory" / "result.json").exists()

    def test_timeout_expired_exception(self, tmp_path):
        card = Card("c8", "Title", "Spec", "/repo", "main")
        exc = TimeoutExpired(
            cmd=["strands"],
            timeout=10,
            output=b"strands output",
            stderr=b"strands timed out",
        )
        runner = _make_fake_runner(raises=exc)
        engine = StrandsEngine(cmd=["test-runner"], runner=runner)
        result = engine.run(card, str(tmp_path))

        assert result.status == "timeout"
        assert result.exit_code == 124
        assert "strands timed out" in result.error


# ---------------------------------------------------------------------------
# get_engine (engine_select.py) tests
# ---------------------------------------------------------------------------

class TestGetEngine:
    def test_flag_default_returns_strands(self, tmp_path):
        """When factory-flags.yaml specifies engine: strands."""
        flags = tmp_path / "factory-flags.yaml"
        flags.write_text("version: 1\nengine: strands\n")
        card = Card("x", "x", "x", "/x", "main")
        cls = get_engine(card, flags_path=str(flags))
        assert cls.engine_name == "strands"

    def test_flags_path_parameter_override(self, tmp_path):
        """A custom flags YAML can specify engine: hermes."""
        custom_flags = tmp_path / "factory-flags.yaml"
        custom_flags.write_text("version: 1\nengine: hermes\n")
        cls = get_engine(flags_path=str(custom_flags))
        assert cls.engine_name == "hermes"

    def test_invalid_flag_fallback_to_hermes(self, tmp_path):
        """When the flag file has an unknown value, fall back to hermes."""
        custom_flags = tmp_path / "factory-flags.yaml"
        custom_flags.write_text("version: 1\nengine: bad_unknown_engine\n")
        cls = get_engine(flags_path=str(custom_flags))
        assert cls.engine_name == "hermes"

    def test_explicit_name_override(self):
        """Explicit name bypasses the flag."""
        card = Card("x", "x", "x", "/x", "main")
        cls = get_engine(card, name="hermes")
        assert cls.engine_name == "hermes"

    def test_class_p_allows_local_engines(self):
        """Class-P cards can use local engines (hermes and strands)."""
        card_p = Card("x", "x", "x", "/x", "main", data_class="P")
        assert get_engine(card_p, name="hermes").engine_name == "hermes"
        assert get_engine(card_p, name="strands").engine_name == "strands"

    def test_class_p_with_bool_flag(self):
        """class_p=True keyword argument works for backward compatibility."""
        assert get_engine(name="hermes", class_p=True).engine_name == "hermes"
        assert get_engine(name="strands", class_p=True).engine_name == "strands"

    def test_class_p_rejects_non_local(self):
        """Class-P cards cannot use non-local or unknown engines."""
        card_p = Card("x", "x", "x", "/x", "main", data_class="P")
        with pytest.raises(ValueError, match="class-P|Unknown"):
            get_engine(card_p, name="antigravity")

    def test_unknown_name_raises(self):
        """An explicit unknown name should raise, not fall back."""
        card = Card("x", "x", "x", "/x", "main")
        with pytest.raises(ValueError, match="Unknown engine name"):
            get_engine(card, name="unknown_engine_xyz")

    def test_no_local_engines_fails_closed(self, tmp_path):
        """#18 04 r2#3: engines.yaml with no local engines => fail-closed (refuse class-P)."""
        engines = tmp_path / "config" / "engines.yaml"
        engines.parent.mkdir(parents=True, exist_ok=True)
        # Only non-local engines defined
        engines.write_text(
            "version: 1\n"
            "engines:\n"
            "  hermes:\n"
            "    type: remote\n"
            "    cmd: [hermes]\n"
            "  strands:\n"
            "    type: remote\n"
            "    cmd: [strands]\n"
        )
        card_p = Card("x", "x", "x", "/x", "main", data_class="P")
        with pytest.raises(ValueError, match="class-P"):
            get_engine(card_p, name="hermes", engines_path=str(engines))

    def test_lowercase_p_is_class_p(self, tmp_path):
        """#22 04 r2#6c: data_class 'p' (lowercase) is treated as class-P."""
        card = Card("x", "x", "x", "/x", "main", data_class="p")
        # Should raise because 'p' is not in the O-set
        with pytest.raises(ValueError, match="class-P"):
            get_engine(card, name="antigravity")
        # But local engines should still work
        assert get_engine(card, name="hermes").engine_name == "hermes"

    def test_empty_data_class_is_class_p(self, tmp_path):
        """Empty data_class is treated as class-P (fail-closed)."""
        card = Card("x", "x", "x", "/x", "main", data_class="")
        with pytest.raises(ValueError, match="class-P"):
            get_engine(card, name="antigravity")
        # Local engines should still work
        assert get_engine(card, name="strands").engine_name == "strands"

    def test_unknown_data_class_is_class_p(self, tmp_path):
        """Unknown data_class values are treated as class-P (fail-closed)."""
        card = Card("x", "x", "x", "/x", "main", data_class="confidential")
        with pytest.raises(ValueError, match="class-P"):
            get_engine(card, name="antigravity")
        # Local engines should still work
        assert get_engine(card, name="hermes").engine_name == "hermes"


# ---------------------------------------------------------------------------
# Integration test: commits and branch from workdir (not repo_path)
# ---------------------------------------------------------------------------

class TestIntegrationWorkdirCommits:
    def test_commits_and_branch_counted_from_workdir(self, tmp_path):
        """Verify that run() reports commits and branch from workdir, not repo_path."""
        repo_dir = tmp_path / "target_repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        workdir = tmp_path / "card_worktree"
        workdir.mkdir()
        _init_git_repo(workdir, branch="main")

        # Create feature branch in workdir and add two commits
        subprocess.run(["git", "checkout", "-b", "feature-xyz"], cwd=str(workdir), capture_output=True, check=True)
        (workdir / "f1.txt").write_text("file 1\n")
        subprocess.run(["git", "add", "f1.txt"], cwd=str(workdir), capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "workdir commit 1"], cwd=str(workdir), capture_output=True, check=True)

        (workdir / "f2.txt").write_text("file 2\n")
        subprocess.run(["git", "add", "f2.txt"], cwd=str(workdir), capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "workdir commit 2"], cwd=str(workdir), capture_output=True, check=True)

        card = Card("c1", "Task Title", "Spec text", str(repo_dir), "main", workdir=str(workdir))
        engine = HermesEngine(
            wall_cap_minutes=1,
            runner=_make_fake_runner(returncode=0, stdout="done"),
        )
        res = engine.run(card, str(workdir))

        assert res.status == "ok"
        assert res.engine == "hermes"
        assert res.branch == "feature-xyz"
        assert isinstance(res.commits, list)
        assert len(res.commits) == 2
        assert res.trace_path == str(workdir / ".factory" / "trace.jsonl")


# ---------------------------------------------------------------------------
# Real subprocess tests (MAJOR #4)
# ---------------------------------------------------------------------------

class TestRealSubprocess:
    """Tests using actual subprocess (no injected runner)."""

    def test_real_subprocess_success(self, tmp_path):
        """Verify real subprocess path works with a real command."""
        repo_dir = tmp_path / "target_repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        card = Card("c-real-1", "Test", "Spec", str(repo_dir), "main")

        # Use sh -c to echo token output and exit 0
        cmd = ["sh", "-c", "echo 'input_tokens: 10; output_tokens: 20'"]
        result = _run_engine(
            engine_name="test",
            card=card,
            workdir=str(repo_dir),
            cmd_template=["sh", "-c", "echo 'input_tokens: 10; output_tokens: 20'"],
            wall_cap_s=30,
            runner=None,  # real subprocess
            token_parser=_parse_tokens_from_output,
        )

        assert result.status == "ok"
        assert result.exit_code == 0
        assert result.tokens == 30  # 10 + 20
        assert result.error == ""
        assert (repo_dir / ".factory" / "result.json").exists()
        assert (repo_dir / ".factory" / "trace.jsonl").exists()

    def test_real_subprocess_large_output(self, tmp_path):
        """Test real subprocess with output exceeding pipe buffer (>64KB)."""
        repo_dir = tmp_path / "target_repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        card = Card("c-big", "Big output", "Spec", str(repo_dir), "main")

        # Generate >64KB of output; use python to print large block
        big_script = "python3 -c \"print('x' * 100000); print('input_tokens: 42')\""
        result = _run_engine(
            engine_name="test",
            card=card,
            workdir=str(repo_dir),
            cmd_template=["sh", "-c", big_script],
            wall_cap_s=30,
            runner=None,  # real subprocess
            token_parser=_parse_tokens_from_output,
        )

        assert result.status == "ok"
        assert result.exit_code == 0
        assert result.tokens == 42
        # Verify stdout was captured (large output didn't block the pipe)
        trace_text = (repo_dir / ".factory" / "trace.jsonl").read_text()
        assert "x" * 100 in trace_text

    def test_real_subprocess_timeout(self, tmp_path):
        """Test real subprocess timeout with communicate() + process-group kill."""
        repo_dir = tmp_path / "target_repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        card = Card("c-timeout", "Timeout", "Spec", str(repo_dir), "main")

        # A command that sleeps 30 seconds — we cap at 1 second
        result = _run_engine(
            engine_name="test",
            card=card,
            workdir=str(repo_dir),
            cmd_template=["sh", "-c", "sleep 30"],
            wall_cap_s=1,  # 1 second cap
            runner=None,  # real subprocess
        )

        assert result.status == "timeout"
        assert result.exit_code == 124

    def test_real_subprocess_timeout_sleep_killed(self, tmp_path):
        """#20: Real subprocess python sleep timeout kills process with wall_cap_minutes=0.01."""
        import sys
        repo_dir = tmp_path / "target_repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        card = Card("c-sleep", "Sleep", "Spec", str(repo_dir), "main")
        engine = HermesEngine(
            cmd=[sys.executable, "-c", "import time; time.sleep(5)"],
            wall_cap_minutes=0.01,
        )
        start_time = time.time()
        result = engine.run(card, str(repo_dir))
        elapsed = time.time() - start_time

        assert result.status == "timeout"
        assert result.exit_code == 124
        assert result.error == "Process timed out after 0.6s"
        # Sleep was 5s; elapsed well under 5s confirms the process was killed on timeout
        assert elapsed < 3.0

    def test_real_subprocess_fails_with_error(self, tmp_path):
        """Test real subprocess failure returns error string (not file object)."""
        repo_dir = tmp_path / "target_repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        card = Card("c-fail", "Fail", "Spec", str(repo_dir), "main")

        result = _run_engine(
            engine_name="test",
            card=card,
            workdir=str(repo_dir),
            cmd_template=["sh", "-c", "echo 'file descriptor' >&2; exit 1"],
            wall_cap_s=30,
            runner=None,
        )

        assert result.status == "failed"
        assert result.exit_code == 1
        # error should be a real string, not "<_io.BufferedReader ...>"
        assert "file descriptor" in result.error
        assert "BufferedReader" not in result.error
        assert "_io." not in result.error

    def test_real_subprocess_stderr_and_stdout_both_captured(self, tmp_path):
        """Verify both stdout and stderr are captured (not file objects)."""
        repo_dir = tmp_path / "target_repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        card = Card("c-both", "Both", "Spec", str(repo_dir), "main")

        result = _run_engine(
            engine_name="test",
            card=card,
            workdir=str(repo_dir),
            cmd_template=[
                "sh",
                "-c",
                "echo 'stdout_line'; echo 'stderr_line' >&2; exit 1",
            ],
            wall_cap_s=30,
            runner=None,
        )

        assert result.status == "failed"  # exit 1
        # error should contain "stderr_line", not a file object repr
        assert "stderr_line" in result.error
        # stdout_tail should contain "stdout_line", not a file object repr
        trace_text = (repo_dir / ".factory" / "trace.jsonl").read_text()
        assert "stdout_line" in trace_text
        assert "BufferedReader" not in trace_text

    def test_real_subprocess_token_parse_from_output(self, tmp_path):
        """Test token parsing works with real subprocess output."""
        repo_dir = tmp_path / "target_repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        card = Card("c-parse", "Parse", "Spec", str(repo_dir), "main")

        result = _run_engine(
            engine_name="test",
            card=card,
            workdir=str(repo_dir),
            cmd_template=["sh", "-c", "echo 'input_tokens: 10; output_tokens: 20'"],
            wall_cap_s=30,
            runner=None,
            token_parser=_parse_tokens_from_output,
        )

        assert result.status == "ok"
        assert result.tokens == 30  # 10 + 20

    def test_real_subprocess_token_parse_json(self, tmp_path):
        """Test token parsing works with real subprocess JSON output."""
        repo_dir = tmp_path / "target_repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir, branch="main")

        card = Card("c-json", "JSON", "Spec", str(repo_dir), "main")

        result = _run_engine(
            engine_name="test",
            card=card,
            workdir=str(repo_dir),
            cmd_template=["sh", "-c", "echo '{\"input_tokens\": 100, \"output_tokens\": 200}'"],
            wall_cap_s=30,
            runner=None,
            token_parser=_parse_tokens_from_output,
        )

        assert result.status == "ok"
        assert result.tokens == 300  # 100 + 200


# ---------------------------------------------------------------------------
# TODO/unverified refusal test (MINOR #8)
# ---------------------------------------------------------------------------

class TestLoadEngineCmdRefusal:
    """Test that _load_engine_cmd_from_config refuses TODO/unverified."""

    def test_load_returns_none_for_todo(self, tmp_path):
        """Config with TODO in cmd should return None."""
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "engines.yaml").write_text(
            "version: 1\n"
            "engines:\n"
            "  test-eng:\n"
            "    cmd:\n"
            "      - \"pilot-runner\"\n"
            "      - \"TODO\"\n"
        )
        result = _load_engine_cmd_from_config(
            "test-eng", repo_root=str(tmp_path)
        )
        assert result is None

    def test_load_returns_none_for_unverified(self, tmp_path):
        """Config with 'unverified' in cmd should return None."""
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "engines.yaml").write_text(
            "version: 1\n"
            "engines:\n"
            "  test-eng:\n"
            "    cmd:\n"
            "      - \"pilot-runner\"\n"
            "      - \"unverified_token\"\n"
        )
        result = _load_engine_cmd_from_config(
            "test-eng", repo_root=str(tmp_path)
        )
        assert result is None

    def test_load_returns_cmd_when_clean(self, tmp_path):
        """Config with clean cmd should return the list."""
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "engines.yaml").write_text(
            "version: 1\n"
            "engines:\n"
            "  test-eng:\n"
            "    cmd:\n"
            "      - \"pilot-runner\"\n"
            "      - \"--flag\"\n"
        )
        result = _load_engine_cmd_from_config(
            "test-eng", repo_root=str(tmp_path)
        )
        assert result == ["pilot-runner", "--flag"]
