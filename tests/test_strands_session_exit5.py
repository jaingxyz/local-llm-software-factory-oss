"""Tests for strands_session.py exit 5 on empty session, temp, and logging.

Verifies:
- Session exits 5 when tool_calls == 0.
- Session exits 5 when tool_calls > 0 but no worktree file was modified.
- Temperature defaults to 0.2 and respects STRANDS_TEMPERATURE (capped at 0.2).
- Secret scrubbing redacts env secrets.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from factory.engine import strands_session


class FakeAgentResult:
    def __init__(self, text: str = "done"):
        self.message = {"role": "assistant", "content": [{"text": text}]}
        self.metrics = MagicMock(accumulated_usage={"inputTokens": 10, "outputTokens": 5})

    def __str__(self):
        return self.message["content"][0]["text"]


def test_exit_5_when_tool_calls_zero(tmp_path):
    """Session exits 5 when 0 tool calls occur."""
    pf = tmp_path / "prompt.txt"
    pf.write_text("do work")

    rc = strands_session._strands_session(
        workdir=str(tmp_path),
        prompt_file=str(pf),
        agent_factory=lambda: lambda prompt: FakeAgentResult("no tools used"),
    )
    assert rc == 5


def test_exit_5_when_tool_calls_made_but_no_file_changed(tmp_path):
    """Session exits 5 when tool calls occurred (e.g. read_file) but no file changed."""
    target = tmp_path / "existing.txt"
    target.write_text("content")
    pf = tmp_path / "prompt.txt"
    pf.write_text("just read")

    def agent_read(prompt):
        strands_session.read_file("existing.txt")
        return FakeAgentResult("read only")

    rc = strands_session._strands_session(
        workdir=str(tmp_path),
        prompt_file=str(pf),
        agent_factory=lambda: agent_read,
    )
    assert rc == 5


def test_exit_0_when_tool_calls_and_file_changed(tmp_path):
    """Session exits 0 when tool calls occurred and file was modified."""
    target = tmp_path / "file.txt"
    target.write_text("before")
    pf = tmp_path / "prompt.txt"
    pf.write_text("modify")

    def agent_edit(prompt):
        strands_session.edit_file("file.txt", "before", "after")
        return FakeAgentResult("edited")

    rc = strands_session._strands_session(
        workdir=str(tmp_path),
        prompt_file=str(pf),
        agent_factory=lambda: agent_edit,
    )
    assert rc == 0
    assert target.read_text() == "after"


def test_exit_0_when_already_modified_file_is_edited_again(tmp_path):
    """Session exits 0 when an already-modified file ( M status) is edited again."""
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=tmp_path, check=True)
    target = tmp_path / "file.txt"
    target.write_text("initial")
    subprocess.run(["git", "add", "file.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True)

    # Pre-modify file before session starts
    target.write_text("pre-modified")
    pf = tmp_path / "prompt.txt"
    pf.write_text("modify again")

    def agent_edit(prompt):
        strands_session.edit_file("file.txt", "pre-modified", "post-modified")
        return FakeAgentResult("edited again")

    rc = strands_session._strands_session(
        workdir=str(tmp_path),
        prompt_file=str(pf),
        agent_factory=lambda: agent_edit,
    )
    assert rc == 0
    assert target.read_text() == "post-modified"


def test_temperature_default_and_env(monkeypatch):
    """Temperature defaults to 0.2 and is capped at 0.2."""
    monkeypatch.delenv("STRANDS_TEMPERATURE", raising=False)
    assert strands_session._get_temperature() == 0.2

    monkeypatch.setenv("STRANDS_TEMPERATURE", "0.1")
    assert strands_session._get_temperature() == 0.1

    monkeypatch.setenv("STRANDS_TEMPERATURE", "0.8")
    assert strands_session._get_temperature() == 0.2


def test_secret_scrubbing(monkeypatch):
    """Sensitive tokens in logs are redacted."""
    monkeypatch.setenv("MY_API_KEY", "super-secret-token-12345")
    raw = "Here is my token: super-secret-token-12345 and sk-abcdef1234567890abcdef123456"
    sanitized = strands_session._sanitize_secrets(raw)
    assert "super-secret-token-12345" not in sanitized
    assert "sk-abcdef1234567890abcdef123456" not in sanitized
    assert "[REDACTED]" in sanitized
