"""FACTORY_CLAUDE_AUTH=tokenfile prefers the saved token file on intake Claude calls."""
import os

import pytest

from factory.s0 import card_intake_plan


class _Proc:
    def __init__(self, rc=0, stdout="", stderr=""):
        self.returncode = rc
        self.stdout = stdout
        self.stderr = stderr


def _patch_cli(monkeypatch, tmp_path, token, runner):
    monkeypatch.setattr(card_intake_plan, "_claude_token_file", lambda: str(tmp_path / "claude-token"))
    if token is not None:
        (tmp_path / "claude-token").write_text(token)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(card_intake_plan, "_run_claude", runner)


def test_intake_tokenfile_first_skips_native(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_CLAUDE_AUTH", "tokenfile")
    calls = []

    def run(prompt, env=None):
        calls.append("token" if env and env.get("CLAUDE_CODE_OAUTH_TOKEN") else "native")
        assert env is not None
        assert env.get("CLAUDE_CODE_OAUTH_TOKEN") == "secret-oauth-tok"
        return _Proc(0, stdout="VERDICT: OK\n")

    _patch_cli(monkeypatch, tmp_path, "secret-oauth-tok\n", run)
    out = card_intake_plan._claude_invocation("plan this")
    assert out == "VERDICT: OK\n"
    assert calls == ["token"]


def test_intake_tokenfile_first_retries_native_on_auth_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_CLAUDE_AUTH", "tokenfile")
    calls = []

    def run(prompt, env=None):
        calls.append("token" if env and env.get("CLAUDE_CODE_OAUTH_TOKEN") else "native")
        if env and env.get("CLAUDE_CODE_OAUTH_TOKEN"):
            return _Proc(1, stderr="not logged in")
        return _Proc(0, stdout="VERDICT: OK\n")

    _patch_cli(monkeypatch, tmp_path, "secret-oauth-tok\n", run)
    out = card_intake_plan._claude_invocation("plan this")
    assert out == "VERDICT: OK\n"
    assert calls == ["token", "native"]


def test_intake_default_still_tries_native_first(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_CLAUDE_AUTH", raising=False)
    calls = []

    def run(prompt, env=None):
        calls.append("token" if env and env.get("CLAUDE_CODE_OAUTH_TOKEN") else "native")
        if env is None:
            return _Proc(0, stdout="VERDICT: OK\n")
        pytest.fail("token file should not be used when native succeeds")

    _patch_cli(monkeypatch, tmp_path, "secret-oauth-tok\n", run)
    out = card_intake_plan._claude_invocation("plan this")
    assert out == "VERDICT: OK\n"
    assert calls == ["native"]
