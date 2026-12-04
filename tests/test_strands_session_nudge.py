"""Tests for strands_session.py nudge/retry on zero tool calls.

Verifies:
- If a turn ends with 0 tool calls and no edits, re-prompts up to 2 times with NUDGE_PROMPT.
- If agent uses tools on turn 1, no nudges sent.
- If agent uses tools on a nudge turn, session proceeds and exits 0.
"""
from __future__ import annotations

import os
import sys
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


def test_nudge_up_to_2_times_when_zero_tool_calls(tmp_path):
    """When agent returns no tool calls, it is re-prompted up to 2 times (3 calls total)."""
    prompts_received = []

    def fake_agent(prompt):
        prompts_received.append(prompt)
        return FakeAgentResult("I cannot do that without tools.")

    pf = tmp_path / "prompt.txt"
    pf.write_text("initial prompt")

    rc = strands_session._strands_session(
        workdir=str(tmp_path),
        prompt_file=str(pf),
        agent_factory=lambda: fake_agent,
    )

    assert len(prompts_received) == 3
    assert prompts_received[0] == "initial prompt"
    assert prompts_received[1] == strands_session.NUDGE_PROMPT
    assert prompts_received[2] == strands_session.NUDGE_PROMPT
    assert rc == 5  # exits 5 on empty session


def test_no_nudge_when_agent_makes_tool_calls(tmp_path):
    """When agent calls a tool on first turn, no nudge is sent."""
    prompts_received = []

    def fake_agent(prompt):
        prompts_received.append(prompt)
        # Simulate tool use: write a file
        strands_session.write_file("out.txt", "hello")
        return FakeAgentResult("wrote file")

    pf = tmp_path / "prompt.txt"
    pf.write_text("initial prompt")

    rc = strands_session._strands_session(
        workdir=str(tmp_path),
        prompt_file=str(pf),
        agent_factory=lambda: fake_agent,
    )

    assert len(prompts_received) == 1
    assert prompts_received[0] == "initial prompt"
    assert rc == 0
    assert (tmp_path / "out.txt").read_text() == "hello"


def test_nudge_succeeds_on_second_turn(tmp_path):
    """When agent does nothing on turn 1, but calls tool on turn 2 after nudge."""
    prompts_received = []

    def fake_agent(prompt):
        prompts_received.append(prompt)
        if len(prompts_received) == 2:
            strands_session.write_file("result.txt", "fixed")
        return FakeAgentResult("reply")

    pf = tmp_path / "prompt.txt"
    pf.write_text("do work")

    rc = strands_session._strands_session(
        workdir=str(tmp_path),
        prompt_file=str(pf),
        agent_factory=lambda: fake_agent,
    )

    assert len(prompts_received) == 2
    assert prompts_received[1] == strands_session.NUDGE_PROMPT
    assert rc == 0
    assert (tmp_path / "result.txt").read_text() == "fixed"
