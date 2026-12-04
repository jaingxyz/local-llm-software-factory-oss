"""Offline replay tests for Antigravity engine trial fixtures.

Replays recorded-style fixtures from tests/fixtures/antigravity/ through
factory/engine/antigravity.py with the subprocess layer stubbed:
- ok => EngineResult success + tokens parsed
- tests_fail => failure surfaced
- timeout => clean timeout result
- class-P => AntigravityRefusalError before any subprocess call
- antigravity flag off => engine never invoked
- env scrubbing removes secret-looking vars
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from subprocess import TimeoutExpired

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from factory.breaker.breaker import CircuitBreaker
from factory.breaker.store import EngineHealthStore
from factory.engine.antigravity import (
    AntigravityEngine,
    AntigravityRefusalError,
    _scrub_env,
)
from factory.engine.base import Card, EngineResult

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "antigravity"


def _load_fixture(filename: str) -> dict:
    """Load a fixture JSON file from the antigravity fixtures directory."""
    path = FIXTURES_DIR / filename
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _init_git_repo(path: Path, branch: str = "main") -> None:
    """Initialize a git repo with one commit on `branch` at `path`."""
    subprocess.run(["git", "init", "-b", branch], cwd=str(path), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "trial@example.com"], cwd=str(path), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Trial Runner"], cwd=str(path), capture_output=True, check=True)
    (path / "README.md").write_text("# Trial Repo\n")
    subprocess.run(["git", "add", "README.md"], cwd=str(path), capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=str(path), capture_output=True, check=True)


@pytest.fixture
def flags_trial(tmp_path):
    """Create a temporary factory-flags.yaml with antigravity: trial."""
    flags_file = tmp_path / "factory-flags-trial.yaml"
    flags_file.write_text("version: 1\nkill_switch: off\nantigravity: trial\nengine: antigravity\n")
    return str(flags_file)


@pytest.fixture
def flags_off(tmp_path):
    """Create a temporary factory-flags.yaml with antigravity: off."""
    flags_file = tmp_path / "factory-flags-off.yaml"
    flags_file.write_text("version: 1\nkill_switch: off\nantigravity: off\nengine: antigravity\n")
    return str(flags_file)


@pytest.fixture
def test_breaker(tmp_path):
    """Create a fresh CircuitBreaker backed by a clean temporary state directory."""
    store = EngineHealthStore(state_dir=str(tmp_path / "breaker_state"))
    return CircuitBreaker(store=store)


class TestAntigravityTrialReplay:
    """Test replaying recorded trial fixtures through AntigravityEngine."""

    def test_replay_ok_small_card(self, tmp_path, flags_trial, test_breaker):
        """ok => EngineResult success + tokens parsed from stdout."""
        fixture = _load_fixture("ok_small_card.json")
        _init_git_repo(tmp_path, branch="main")

        card = Card(
            id=fixture["card_id"],
            title=fixture["title"],
            spec=fixture["spec"],
            repo_path=str(tmp_path),
            base_branch="main",
            data_class=fixture["data_class"],
        )

        recorded_cmd = []
        invocations = []

        def stub_runner(cmd, cwd, timeout, env=None):
            recorded_cmd.extend(cmd)
            invocations.append({"cwd": cwd, "timeout": timeout, "env": env})
            res = type("CompletedProcess", (), {})()
            res.returncode = fixture["returncode"]
            res.stdout = fixture["stdout"].encode("utf-8")
            res.stderr = fixture["stderr"].encode("utf-8")
            return res

        engine = AntigravityEngine(
            wall_cap_minutes=45,
            runner=stub_runner,
            breaker=test_breaker,
            flags_path=flags_trial,
        )

        result: EngineResult = engine.run(card, str(tmp_path))

        # Verification of EngineResult
        assert result.status == "ok"
        assert result.exit_code == 0
        assert result.card_id == fixture["card_id"]
        assert result.engine == "antigravity"
        assert result.tokens == fixture["tokens"]
        assert result.tokens == 420
        assert result.cost_usd == pytest.approx(fixture["cost_usd"])
        assert result.error == ""
        assert len(invocations) == 1

        # Verify command argv format
        assert recorded_cmd[0] == "agy"
        assert "-p" in recorded_cmd
        assert "--sandbox" in recorded_cmd
        assert "--output-format" in recorded_cmd
        assert "json" in recorded_cmd

        # Verify trace and result files were written
        factory_dir = tmp_path / ".factory"
        assert (factory_dir / "result.json").exists()
        assert (factory_dir / "trace.jsonl").exists()

    def test_replay_tests_fail(self, tmp_path, flags_trial, test_breaker):
        """tests_fail => failure surfaced in EngineResult."""
        fixture = _load_fixture("tests_fail.json")
        _init_git_repo(tmp_path, branch="main")

        card = Card(
            id=fixture["card_id"],
            title=fixture["title"],
            spec=fixture["spec"],
            repo_path=str(tmp_path),
            base_branch="main",
            data_class=fixture["data_class"],
        )

        def stub_runner(cmd, cwd, timeout, env=None):
            res = type("CompletedProcess", (), {})()
            res.returncode = fixture["returncode"]
            res.stdout = fixture["stdout"].encode("utf-8")
            res.stderr = fixture["stderr"].encode("utf-8")
            return res

        engine = AntigravityEngine(
            wall_cap_minutes=45,
            runner=stub_runner,
            breaker=test_breaker,
            flags_path=flags_trial,
        )

        result: EngineResult = engine.run(card, str(tmp_path))

        assert result.status == "failed"
        assert result.exit_code == 1
        assert result.card_id == fixture["card_id"]
        # Failure is surfaced in error
        assert "FAILED tests/test_parser.py" in result.error
        # Tokens parsed even on failure when json output is present
        assert result.tokens == fixture["tokens"]
        assert result.tokens == 510

    def test_replay_timeout(self, tmp_path, flags_trial, test_breaker):
        """timeout => clean timeout result (status='timeout', exit_code=124)."""
        fixture = _load_fixture("timeout.json")
        _init_git_repo(tmp_path, branch="main")

        card = Card(
            id=fixture["card_id"],
            title=fixture["title"],
            spec=fixture["spec"],
            repo_path=str(tmp_path),
            base_branch="main",
            data_class=fixture["data_class"],
        )

        # 1. Exit code 124 path
        def stub_runner_rc124(cmd, cwd, timeout, env=None):
            res = type("CompletedProcess", (), {})()
            res.returncode = fixture["returncode"]
            res.stdout = fixture["stdout"].encode("utf-8")
            res.stderr = fixture["stderr"].encode("utf-8")
            return res

        engine = AntigravityEngine(
            wall_cap_minutes=45,
            runner=stub_runner_rc124,
            breaker=test_breaker,
            flags_path=flags_trial,
        )

        result: EngineResult = engine.run(card, str(tmp_path))

        assert result.status == "timeout"
        assert result.exit_code == 124
        assert result.card_id == fixture["card_id"]
        assert "timed out" in result.error.lower()

        # 2. TimeoutExpired exception path
        def stub_runner_raising(cmd, cwd, timeout, env=None):
            raise TimeoutExpired(cmd=cmd, timeout=timeout, stderr=b"timed out waiting for response")

        engine_raising = AntigravityEngine(
            wall_cap_minutes=45,
            runner=stub_runner_raising,
            breaker=test_breaker,
            flags_path=flags_trial,
        )

        result_raising: EngineResult = engine_raising.run(card, str(tmp_path))
        assert result_raising.status == "timeout"
        assert result_raising.exit_code == 124
        assert "timed out" in result_raising.error.lower()

    def test_replay_class_p_refusal(self, tmp_path, flags_trial, test_breaker):
        """class-P => AntigravityRefusalError before any subprocess call."""
        fixture = _load_fixture("class_p_refusal.json")

        card = Card(
            id=fixture["card_id"],
            title=fixture["title"],
            spec=fixture["spec"],
            repo_path=str(tmp_path),
            base_branch="main",
            data_class=fixture["data_class"],  # "P"
        )

        subprocess_called = False

        def stub_runner(cmd, cwd, timeout, env=None):
            nonlocal subprocess_called
            subprocess_called = True
            return None

        engine = AntigravityEngine(
            wall_cap_minutes=45,
            runner=stub_runner,
            breaker=test_breaker,
            flags_path=flags_trial,
        )

        with pytest.raises(AntigravityRefusalError) as exc_info:
            engine.run(card, str(tmp_path))

        assert not subprocess_called, "Subprocess was invoked despite class-P card!"
        assert "class-P" in str(exc_info.value)
        assert "personal data" in str(exc_info.value)

    def test_antigravity_flag_off_never_invokes_engine(self, tmp_path, flags_off, test_breaker):
        """antigravity flag off => engine never invoked."""
        card = Card(
            id="trial-flag-off",
            title="Safe card",
            spec="Do some work",
            repo_path=str(tmp_path),
            base_branch="main",
            data_class="O",
        )

        subprocess_called = False

        def stub_runner(cmd, cwd, timeout, env=None):
            nonlocal subprocess_called
            subprocess_called = True
            return None

        # Test with explicit flags_off
        engine = AntigravityEngine(
            wall_cap_minutes=45,
            runner=stub_runner,
            breaker=test_breaker,
            flags_path=flags_off,
        )

        with pytest.raises(AntigravityRefusalError) as exc_info:
            engine.run(card, str(tmp_path))

        assert not subprocess_called, "Subprocess was invoked despite flag 'antigravity' being off!"
        assert "flag 'antigravity' is off" in str(exc_info.value)

        # Also test with default config/factory-flags.yaml (which must have antigravity: off)
        engine_default = AntigravityEngine(
            wall_cap_minutes=45,
            runner=stub_runner,
            breaker=test_breaker,
        )

        with pytest.raises(AntigravityRefusalError) as exc_info_default:
            engine_default.run(card, str(tmp_path))

        assert not subprocess_called, "Subprocess was invoked with default config flags!"
        assert "flag 'antigravity' is off" in str(exc_info_default.value)

    def test_env_scrubbing_removes_secret_vars(self, tmp_path, flags_trial, test_breaker, monkeypatch):
        """env scrubbing removes secret-looking vars."""
        _init_git_repo(tmp_path, branch="main")
        card = Card(
            id="trial-scrub",
            title="Env scrub check",
            spec="Check environment scrubbing",
            repo_path=str(tmp_path),
            base_branch="main",
            data_class="O",
        )

        # Inject fake sensitive environment variables into os.environ
        sensitive_vars = {
            "ANTHROPIC_API_KEY": "sk-ant-fake-key",
            "OPENAI_API_KEY": "sk-proj-fake-key",
            "GITHUB_TOKEN": "ghp_fake_token_12345",
            "AWS_SECRET_ACCESS_KEY": "fake_aws_secret",
            "DATABASE_PASSWORD": "supersecretpassword",
            "MY_APP_SECRET": "secret_data",
        }
        for k, v in sensitive_vars.items():
            monkeypatch.setenv(k, v)

        # Inject safe variables
        monkeypatch.setenv("SAFE_FEATURE_NAME", "trial_feature")
        monkeypatch.setenv("BUILD_NUMBER", "42")

        captured_env = None

        def stub_runner(cmd, cwd, timeout, env=None):
            nonlocal captured_env
            captured_env = env
            res = type("CompletedProcess", (), {})()
            res.returncode = 0
            res.stdout = b'{"status": "ok", "tokens": 100, "cost_usd": 0.001}'
            res.stderr = b""
            return res

        engine = AntigravityEngine(
            wall_cap_minutes=45,
            runner=stub_runner,
            breaker=test_breaker,
            flags_path=flags_trial,
        )

        result = engine.run(card, str(tmp_path))
        assert result.status == "ok"
        assert captured_env is not None

        # Verify sensitive variables were removed
        for sensitive_key in sensitive_vars:
            assert sensitive_key not in captured_env, f"Leaked sensitive var: {sensitive_key}"

        # Verify non-sensitive variables were preserved
        assert captured_env.get("SAFE_FEATURE_NAME") == "trial_feature"
        assert captured_env.get("BUILD_NUMBER") == "42"

        # Also unit test _scrub_env directly with custom dictionary
        custom_env = {
            "USER_PASSWORD_HASH": "abc",
            "SERVICE_SECRET": "xyz",
            "OAUTH_TOKEN_BEARER": "bearer123",
            "GEMINI_API_KEY": "ai-key",
            "NORMAL_PATH": "/usr/local/bin",
        }
        scrubbed = _scrub_env(custom_env)
        assert "NORMAL_PATH" in scrubbed
        assert "USER_PASSWORD_HASH" not in scrubbed
        assert "SERVICE_SECRET" not in scrubbed
        assert "OAUTH_TOKEN_BEARER" not in scrubbed
        assert "GEMINI_API_KEY" not in scrubbed
