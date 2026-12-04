"""Tests for Antigravity coding engine adapter (factory/engine/antigravity.py).

Covers plan v3 S4 (§5.5):
- argv format: agy -p <task> --mode accept-edits --sandbox --settings <file> --output-format json --print-timeout <cap>
- NEVER --dangerously-skip-permissions, not even inside --sandbox (factory-62)
- scrubbed env
- Refuse class-P cards (raise)
- Refuse when flag 'antigravity' is off
- Refuse when kill switch is on
- Refuse when circuit breaker is open
- Parse JSON output (tokens, cost_usd, status)
- EMPTY stdout => status failed with "empty-output (agy non-TTY issue #76)" and breaker infra-failure
- Quota / "resource exhausted" / 429 error => breaker quota trip
- Registration in engine_select.py as non-local engine
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from subprocess import TimeoutExpired

import pytest

# Ensure factory is importable
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from factory.breaker.breaker import BreakerState, CircuitBreaker
from factory.breaker.store import EngineHealthStore
from factory.breaker.matchers import matches_quota_error
from factory.engine.antigravity import AntigravityEngine, AntigravityRefusalError, _scrub_env
from factory.engine.base import Card
from factory.engine.engine_select import get_engine


def _make_fake_runner(
    returncode: int = 0,
    stdout: str | bytes = "",
    stderr: str | bytes = "",
    raises: Exception | None = None,
    record_cmd: list | None = None,
    record_env: dict | None = None,
):
    """Return a fake runner callable mimicking subprocess.run."""
    def runner(cmd, cwd, timeout, env=None):
        if record_cmd is not None:
            record_cmd.clear()
            record_cmd.extend(cmd)
        if record_env is not None and env is not None:
            record_env.clear()
            record_env.update(env)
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


@pytest.fixture
def flags_on(tmp_path):
    """Create a temporary factory-flags.yaml with antigravity: on."""
    flags_file = tmp_path / "factory-flags.yaml"
    flags_file.write_text("version: 1\nkill_switch: off\nantigravity: on\nengine: antigravity\n")
    return str(flags_file)


@pytest.fixture
def flags_trial(tmp_path):
    """Create a temporary factory-flags.yaml with antigravity: trial."""
    flags_file = tmp_path / "factory-flags.yaml"
    flags_file.write_text("version: 1\nkill_switch: off\nantigravity: trial\nengine: antigravity\n")
    return str(flags_file)


@pytest.fixture
def flags_off(tmp_path):
    """Create a temporary factory-flags.yaml with antigravity: off."""
    flags_file = tmp_path / "factory-flags.yaml"
    flags_file.write_text("version: 1\nkill_switch: off\nantigravity: off\nengine: antigravity\n")
    return str(flags_file)


@pytest.fixture
def test_breaker(tmp_path):
    """Create a CircuitBreaker backed by a clean temporary state directory."""
    store = EngineHealthStore(state_dir=str(tmp_path / "breaker_state"))
    return CircuitBreaker(store=store)


class TestAntigravitySuccess:
    def test_success_json_parsing(self, tmp_path, flags_on, test_breaker):
        _init_git_repo(tmp_path, branch="feat-agy")
        card = Card("c101", "Task Title", "Implement feature X", "/repo", "main")
        recorded_cmd = []
        payload = json.dumps({
            "status": "ok",
            "tokens": 450,
            "cost_usd": 0.015,
            "result": "Feature X implemented successfully",
        })
        runner = _make_fake_runner(returncode=0, stdout=payload, record_cmd=recorded_cmd)
        engine = AntigravityEngine(
            wall_cap_minutes=5,
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_on,
        )
        res = engine.run(card, str(tmp_path))

        # Check result
        assert res.status == "ok"
        assert res.exit_code == 0
        assert res.card_id == "c101"
        assert res.engine == "antigravity"
        assert res.branch == "feat-agy"
        assert res.tokens == 450
        assert res.cost_usd == 0.015
        assert res.error == ""

        # Check command argv: agy -p <task> --mode accept-edits --sandbox --settings <file> --output-format json --print-timeout <cap>
        expected_task = "Task Title\nImplement feature X"
        settings_file = Path(recorded_cmd[recorded_cmd.index("--settings") + 1])
        # factory-62 r2: the allowlist file lives outside the worktree (agy may write the worktree)
        assert settings_file.name == "agy-settings.json"
        assert not os.path.realpath(settings_file).startswith(os.path.realpath(tmp_path) + os.sep)
        expected_cmd = [
            "agy",
            "-p",
            expected_task,
            "--mode",
            "accept-edits",
            "--sandbox",
            "--settings",
            str(settings_file),
            "--output-format",
            "json",
            "--print-timeout",
            "300s",
        ]
        assert recorded_cmd == expected_cmd
        # factory-62: session allowlist confines file access to the worktree
        settings = json.loads(settings_file.read_text())
        assert f"write_file({os.path.realpath(tmp_path)})" in settings["permissions"]["allow"]
        assert "command(git push:*)" in settings["permissions"]["deny"]

        # Check artifacts
        prompt_path = tmp_path / ".factory" / "antigravity_prompt.txt"
        assert prompt_path.exists()
        assert prompt_path.read_text() == expected_task
        assert (tmp_path / ".factory" / "result.json").exists()
        assert (tmp_path / ".factory" / "trace.jsonl").exists()

        # Check breaker state remains closed
        assert test_breaker.get_state("antigravity") == BreakerState.CLOSED

    def test_task_text_not_corrupted_by_placeholders(self, tmp_path, flags_on, test_breaker):
        """Card containing CAPTCHA, WORKDIR, or TASK must not be corrupted by substitutions."""
        _init_git_repo(tmp_path, branch="main")
        card = Card(
            "c101_placeholders",
            "Fix CAPTCHA",
            "Spec mentions TASK and WORKDIR and CAPTCHA",
            "/repo",
            "main",
        )
        recorded_cmd = []
        runner = _make_fake_runner(returncode=0, stdout='{"status": "ok"}', record_cmd=recorded_cmd)
        engine = AntigravityEngine(runner=runner, breaker=test_breaker, flags_path=flags_on)
        res = engine.run(card, str(tmp_path))
        assert res.status == "ok"

        p_idx = recorded_cmd.index("-p")
        task_arg = recorded_cmd[p_idx + 1]
        assert task_arg == "Fix CAPTCHA\nSpec mentions TASK and WORKDIR and CAPTCHA"
        assert "2700sTCHA" not in task_arg
        assert str(tmp_path) not in task_arg

    def test_success_with_quota_word_in_card_result_is_ok(self, tmp_path, flags_on, test_breaker):
        """Card output mentioning 'quota' must NOT trip the circuit breaker on exit 0."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c101_quota_word", "Task", "Spec", "/repo", "main")
        payload = json.dumps({
            "status": "ok",
            "result": "Added quota check to API and handled 429 requests processed",
        })
        runner = _make_fake_runner(returncode=0, stdout=payload)
        engine = AntigravityEngine(runner=runner, breaker=test_breaker, flags_path=flags_on)
        res = engine.run(card, str(tmp_path))

        assert res.status == "ok"
        assert res.exit_code == 0
        assert test_breaker.get_state("antigravity") == BreakerState.CLOSED

    @pytest.mark.parametrize("stdout_val", ['[]', '"ok"', '123', 'true'])
    def test_success_with_non_dict_json_stdout(self, stdout_val, tmp_path, flags_on, test_breaker):
        """Valid JSON that is not an object counts as success on exit code 0."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c101_non_dict_json", "Task", "Spec", "/repo", "main")
        runner = _make_fake_runner(returncode=0, stdout=stdout_val)
        engine = AntigravityEngine(runner=runner, breaker=test_breaker, flags_path=flags_on)
        res = engine.run(card, str(tmp_path))

        assert res.status == "ok"
        assert res.exit_code == 0
        assert test_breaker.get_state("antigravity") == BreakerState.CLOSED


class TestAntigravityEmptyOutput:
    def test_empty_stdout_triggers_failed_and_infra_failure(self, tmp_path, flags_on, test_breaker):
        _init_git_repo(tmp_path, branch="main")
        card = Card("c102", "Empty Test", "Spec", "/repo", "main")
        runner = _make_fake_runner(returncode=0, stdout="")
        engine = AntigravityEngine(
            wall_cap_minutes=5,
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_on,
        )
        res = engine.run(card, str(tmp_path))

        assert res.status == "failed"
        assert res.error == "empty-output (agy non-TTY issue #76)"

        # Check result.json and trace.jsonl
        assert (tmp_path / ".factory" / "result.json").exists()
        assert (tmp_path / ".factory" / "trace.jsonl").exists()

        # Breaker recorded infra failure
        rec = test_breaker.get_record("antigravity")
        assert rec is not None
        assert rec.get("consecutive_failures") == 1
        assert "c102" in rec.get("failure_cards", [])

    def test_whitespace_only_stdout_triggers_empty_output(self, tmp_path, flags_on, test_breaker):
        _init_git_repo(tmp_path, branch="main")
        card = Card("c103", "Whitespace Test", "Spec", "/repo", "main")
        runner = _make_fake_runner(returncode=0, stdout="   \n\t  ")
        engine = AntigravityEngine(
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_on,
        )
        res = engine.run(card, str(tmp_path))

        assert res.status == "failed"
        assert res.error == "empty-output (agy non-TTY issue #76)"


class TestAntigravityQuotaErrors:
    @pytest.mark.parametrize("error_msg", [
        "RESOURCE_EXHAUSTED: Quota exceeded for aiplatform",
        "error: resource exhausted; please try again later",
        "HTTP 429: Too Many Requests (quota exceeded)",
        "rate limit exceeded: quota limit reached",
        "RESOURCE_EXHAUSTED",
        "out of quota for current period",
        "error 429: rate limit exceeded",
    ])
    def test_quota_strings_trip_circuit_breaker(self, error_msg, tmp_path, flags_on, test_breaker):
        _init_git_repo(tmp_path, branch="main")
        card = Card("c104", "Quota Test", "Spec", "/repo", "main")
        runner = _make_fake_runner(returncode=1, stderr=error_msg, stdout='{"error": "failed"}')
        engine = AntigravityEngine(
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_on,
        )
        res = engine.run(card, str(tmp_path))

        assert res.status == "failed"
        # Breaker must be tripped to open immediately on quota error
        assert test_breaker.get_state("antigravity") == BreakerState.OPEN
        rec = test_breaker.get_record("antigravity")
        assert rec["reason"] == "quota"

    @pytest.mark.parametrize("err", [
        "RESOURCE_EXHAUSTED: Quota exceeded for aiplatform",
        "429 Too Many Requests",
        "Resource has been exhausted (e.g. check quota)",
        "insufficient quota for model calls",
        "429 Client Error",
    ])
    def test_quota_error_with_empty_stdout_trips_breaker(self, err, tmp_path, flags_on, test_breaker):
        """When stdout is empty but stderr contains a quota error, trip breaker immediately."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c104_empty_stdout", "Quota Empty", "Spec", "/repo", "main")
        runner = _make_fake_runner(returncode=1, stderr=err, stdout="")
        engine = AntigravityEngine(
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_on,
        )
        res = engine.run(card, str(tmp_path))

        assert res.status == "failed"
        assert test_breaker.get_state("antigravity") == BreakerState.OPEN
        rec = test_breaker.get_record("antigravity")
        assert rec["reason"] == "quota"

    def test_quota_json_with_noisy_stderr_trips_breaker(self, tmp_path, flags_on, test_breaker):
        """When stdout contains JSON quota error and stderr has non-quota noise, trip breaker immediately."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c104_quota_json_noise", "Quota JSON", "Spec", "/repo", "main")
        runner = _make_fake_runner(
            returncode=1,
            stdout='{"error": "RESOURCE_EXHAUSTED: Quota exceeded for aiplatform"}',
            stderr="UserWarning: Some deprecated module was imported\n",
        )
        engine = AntigravityEngine(
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_on,
        )
        res = engine.run(card, str(tmp_path))

        assert res.status == "failed"
        assert "RESOURCE_EXHAUSTED" in res.error
        assert test_breaker.get_state("antigravity") == BreakerState.OPEN
        rec = test_breaker.get_record("antigravity")
        assert rec["reason"] == "quota"


class TestAntigravityRefusals:
    def test_refuse_class_p_card(self, tmp_path, flags_on, test_breaker):
        """Class-P cards must raise immediately without executing runner."""
        card_p = Card("p-01", "Personal Task", "Secret code", "/repo", "main", data_class="P")
        executed = []
        runner = _make_fake_runner(record_cmd=executed)
        engine = AntigravityEngine(
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_on,
        )

        with pytest.raises(AntigravityRefusalError, match="class-P|personal data"):
            engine.run(card_p, str(tmp_path))

        assert len(executed) == 0

    def test_refuse_when_flag_off(self, tmp_path, flags_off, test_breaker):
        """When flag 'antigravity' is off, refuse and raise."""
        card = Card("c105", "Task", "Spec", "/repo", "main")
        executed = []
        runner = _make_fake_runner(record_cmd=executed)
        engine = AntigravityEngine(
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_off,
        )

        with pytest.raises(AntigravityRefusalError, match="antigravity.*off"):
            engine.run(card, str(tmp_path))

        assert len(executed) == 0

    def test_allows_when_flag_trial(self, tmp_path, flags_trial, test_breaker):
        """Flag 'trial' is non-off and permits execution."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c106", "Task", "Spec", "/repo", "main")
        runner = _make_fake_runner(returncode=0, stdout='{"status": "ok"}')
        engine = AntigravityEngine(
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_trial,
        )
        res = engine.run(card, str(tmp_path))
        assert res.status == "ok"

    def test_refuse_when_kill_switch_active_via_file(self, tmp_path, flags_on, test_breaker):
        """When KILL file exists, refuse and raise."""
        kill_file = tmp_path / "KILL"
        kill_file.write_text("killed")
        card = Card("c107", "Task", "Spec", "/repo", "main")
        executed = []
        runner = _make_fake_runner(record_cmd=executed)
        engine = AntigravityEngine(
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_on,
            kill_file=str(kill_file),
        )

        with pytest.raises(AntigravityRefusalError, match="kill switch"):
            engine.run(card, str(tmp_path))

        assert len(executed) == 0

    def test_refuse_when_kill_switch_active_via_flags(self, tmp_path, test_breaker):
        """When kill_switch: on in flags, refuse and raise."""
        flags_killed = tmp_path / "factory-flags.yaml"
        flags_killed.write_text("version: 1\nkill_switch: on\nantigravity: on\n")
        card = Card("c108", "Task", "Spec", "/repo", "main")
        executed = []
        runner = _make_fake_runner(record_cmd=executed)
        engine = AntigravityEngine(
            runner=runner,
            breaker=test_breaker,
            flags_path=str(flags_killed),
        )

        with pytest.raises(AntigravityRefusalError, match="kill switch"):
            engine.run(card, str(tmp_path))

        assert len(executed) == 0

    def test_refuse_when_circuit_breaker_open(self, tmp_path, flags_on, test_breaker):
        """When antigravity circuit breaker is open, refuse and raise."""
        test_breaker.open_breaker(engine="antigravity", reason="quota", card="prior-card")
        assert test_breaker.get_state("antigravity") == BreakerState.OPEN

        card = Card("c109", "Task", "Spec", "/repo", "main")
        executed = []
        runner = _make_fake_runner(record_cmd=executed)
        engine = AntigravityEngine(
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_on,
        )

        with pytest.raises(AntigravityRefusalError, match="circuit breaker.*open"):
            engine.run(card, str(tmp_path))

        assert len(executed) == 0


class TestAntigravitySecurityAndEnv:
    def test_dangerously_skip_permissions_outside_sandbox_raises(self, tmp_path, flags_on, test_breaker):
        """NEVER allow --dangerously-skip-permissions without --sandbox."""
        card = Card("c110", "Task", "Spec", "/repo", "main")
        engine = AntigravityEngine(
            cmd=["agy", "-p", "<task>", "--dangerously-skip-permissions"],
            runner=_make_fake_runner(),
            breaker=test_breaker,
            flags_path=flags_on,
        )

        with pytest.raises(ValueError, match="NEVER --dangerously-skip-permissions"):
            engine.run(card, str(tmp_path))

    def test_dangerously_skip_permissions_with_sandbox_refused(self, tmp_path, flags_on, test_breaker):
        """factory-62: --dangerously-skip-permissions is refused even inside --sandbox."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c111", "Task", "Spec", "/repo", "main")
        runner = _make_fake_runner(returncode=0, stdout='{"status": "ok"}')
        engine = AntigravityEngine(
            cmd=["agy", "-p", "<task>", "--mode", "accept-edits", "--sandbox", "--dangerously-skip-permissions"],
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_on,
        )
        with pytest.raises(ValueError, match="NEVER --dangerously-skip-permissions"):
            engine.run(card, str(tmp_path))

    def test_scrub_env(self):
        """Verify sensitive credentials are scrubbed."""
        raw_env = {
            "PATH": "/bin:/usr/bin",
            "HOME": "$HOME",
            "MY_API_KEY": "supersecret",
            "USER_TOKEN": "tok123",
            "PASSWORD_HASH": "pwd456",
            "CLIENT_SECRET": "shh",
        }
        scrubbed = _scrub_env(raw_env)
        assert "PATH" in scrubbed
        assert "HOME" in scrubbed
        assert "MY_API_KEY" not in scrubbed
        assert "USER_TOKEN" not in scrubbed
        assert "PASSWORD_HASH" not in scrubbed
        assert "CLIENT_SECRET" not in scrubbed

    def test_dangerously_skip_permissions_equals_flag_raises(self, tmp_path, flags_on, test_breaker):
        """--dangerously-skip-permissions=true without --sandbox raises ValueError."""
        card = Card("c110b", "Task", "Spec", "/repo", "main")
        engine = AntigravityEngine(
            cmd=["agy", "-p", "<task>", "--dangerously-skip-permissions=true"],
            runner=_make_fake_runner(),
            breaker=test_breaker,
            flags_path=flags_on,
        )
        with pytest.raises(ValueError, match="NEVER --dangerously-skip-permissions"):
            engine.run(card, str(tmp_path))

    def test_sandbox_in_task_text_does_not_bypass_guard(self, tmp_path, flags_on, test_breaker):
        """Card spec equal to '--sandbox' does not satisfy sandbox check."""
        card = Card("c110c", "", "--sandbox", "/repo", "main")
        engine = AntigravityEngine(
            cmd=["agy", "-p", "<task>", "--dangerously-skip-permissions"],
            runner=_make_fake_runner(),
            breaker=test_breaker,
            flags_path=flags_on,
        )
        with pytest.raises(ValueError, match="NEVER --dangerously-skip-permissions"):
            engine.run(card, str(tmp_path))

    def test_cmd_template_missing_sandbox_raises(self, tmp_path, flags_on, test_breaker):
        """Command template missing --sandbox is rejected."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c110d", "Task", "Spec", "/repo", "main")
        engine = AntigravityEngine(
            cmd=["agy", "-p", "<task>", "--mode", "accept-edits"],
            breaker=test_breaker,
            flags_path=flags_on,
        )
        with pytest.raises(ValueError, match="missing required flag '--sandbox'"):
            engine.run(card, str(tmp_path))

    def test_cmd_template_missing_mode_accept_edits_raises(self, tmp_path, flags_on, test_breaker):
        """Command template missing --mode accept-edits is rejected."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c110e", "Task", "Spec", "/repo", "main")
        engine = AntigravityEngine(
            cmd=["agy", "-p", "<task>", "--sandbox"],
            breaker=test_breaker,
            flags_path=flags_on,
        )
        with pytest.raises(ValueError, match="missing required flag '--mode accept-edits'"):
            engine.run(card, str(tmp_path))

    def test_runner_internal_type_error_not_retried(self, tmp_path, flags_on, test_breaker):
        """If runner signature accepts env but raises TypeError internally, it is called only once."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c110f", "Task", "Spec", "/repo", "main")
        call_count = 0

        def buggy_runner(cmd, workdir, timeout, env=None):
            nonlocal call_count
            call_count += 1
            raise TypeError("internal bug inside runner")

        engine = AntigravityEngine(
            runner=buggy_runner,
            breaker=test_breaker,
            flags_path=flags_on,
        )
        res = engine.run(card, str(tmp_path))
        assert call_count == 1
        assert res.status == "failed"
        assert res.exit_code == 1

    def test_scrubbed_env_passed_to_runner(self, tmp_path, flags_on, test_breaker, monkeypatch):
        """Scrubbed env is delivered to runner."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c111b", "Task", "Spec", "/repo", "main")
        monkeypatch.setenv("SECRET_KEY", "topsecret")
        monkeypatch.setenv("CLEAN_KEY", "public")
        recorded_env = {}
        runner = _make_fake_runner(
            returncode=0,
            stdout='{"status": "ok"}',
            record_env=recorded_env,
        )
        engine = AntigravityEngine(
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_on,
        )
        res = engine.run(card, str(tmp_path))
        assert res.status == "ok"
        assert "CLEAN_KEY" in recorded_env
        assert "SECRET_KEY" not in recorded_env

    def test_scrubbed_env_passed_to_subprocess_run(self, tmp_path, flags_on, test_breaker, monkeypatch):
        """When runner=None, subprocess.run receives scrubbed environment."""
        _init_git_repo(tmp_path, branch="main")
        card = Card("c111c", "Task", "Spec", "/repo", "main")
        monkeypatch.setenv("TOKEN_SUPER", "secrettoken")
        monkeypatch.setenv("PUBLIC_VAR", "visible")

        captured_calls = []
        def fake_subprocess_run(cmd, cwd=None, capture_output=False, timeout=None, env=None):
            captured_calls.append({"cmd": cmd, "env": env})
            res = type("Result", (), {})()
            res.returncode = 0
            res.stdout = b'{"status": "ok"}'
            res.stderr = b""
            return res

        monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
        engine = AntigravityEngine(
            runner=None,
            breaker=test_breaker,
            flags_path=flags_on,
        )
        res = engine.run(card, str(tmp_path))
        assert res.status == "ok"
        assert len(captured_calls) == 1
        call_env = captured_calls[0]["env"]
        assert call_env is not None
        assert "PUBLIC_VAR" in call_env
        assert "TOKEN_SUPER" not in call_env


class TestAntigravityTimeouts:
    def test_timeout_exit_code_124(self, tmp_path, flags_on, test_breaker):
        _init_git_repo(tmp_path, branch="main")
        card = Card("c112", "Timeout Task", "Spec", "/repo", "main")
        runner = _make_fake_runner(returncode=124, stderr="Process timed out")
        engine = AntigravityEngine(
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_on,
        )
        res = engine.run(card, str(tmp_path))
        assert res.status == "timeout"
        assert res.exit_code == 124

    def test_timeout_expired_exception(self, tmp_path, flags_on, test_breaker):
        _init_git_repo(tmp_path, branch="main")
        card = Card("c113", "Timeout Task", "Spec", "/repo", "main")
        exc = TimeoutExpired(cmd=["agy"], timeout=30, stderr=b"command timed out")
        runner = _make_fake_runner(raises=exc)
        engine = AntigravityEngine(
            runner=runner,
            breaker=test_breaker,
            flags_path=flags_on,
        )
        res = engine.run(card, str(tmp_path))
        assert res.status == "timeout"
        assert res.exit_code == 124


class TestSelectRegistration:
    def test_get_engine_antigravity_open_card(self):
        """Class-O cards can select AntigravityEngine."""
        card_o = Card("c114", "Task", "Spec", "/repo", "main", data_class="O")
        cls = get_engine(card_o, name="antigravity")
        assert cls == AntigravityEngine

    def test_get_engine_antigravity_class_p_raises(self):
        """Class-P cards strictly reject AntigravityEngine as non-local."""
        card_p = Card("c115", "Task", "Spec", "/repo", "main", data_class="P")
        with pytest.raises(ValueError, match="class-P"):
            get_engine(card_p, name="antigravity")


class TestQuotaMatchers:
    @pytest.mark.parametrize("msg", [
        "RESOURCE_EXHAUSTED",
        "Resource has been exhausted",
        "RESOURCE_EXHAUSTED: Quota exceeded for aiplatform",
        "429 Too Many Requests",
        "429 Client Error",
        "Client error: 429",
        "HTTP 429",
        "status: 429",
        "error 429",
        "insufficient quota",
        "out of quota",
        "quota exceeded",
        "quota error",
        "quota limit reached",
    ])
    def test_matches_quota_positive(self, msg):
        assert matches_quota_error(msg) is True

    @pytest.mark.parametrize("msg", [
        "merged pull request #429",
        "see PR #429",
        "429 requests processed",
        "line 429: assert x",
        "line 429 error",
        "error on line 429",
        "src/app.py:429: error: Incompatible types",
        "line 429: SyntaxError",
        "429 passed in 3.1s",
        "Added quota check to API",
        "SyntaxError: invalid syntax",
        "404 not found",
        "500 internal server error",
    ])
    def test_matches_quota_negative(self, msg):
        assert matches_quota_error(msg) is False
