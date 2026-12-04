"""Offline tests for the Strands edit tool, model params and cut-off recovery (Card 27)."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from factory.engine import strands_session as ss


class MaxTokensReachedException(Exception):
    """Same class name as strands.types.exceptions.MaxTokensReachedException."""


class FakeResult:
    def __init__(self, text: str = "done"):
        self.message = {"role": "assistant", "content": [{"text": text}]}
        self.metrics = MagicMock(accumulated_usage={"inputTokens": 1, "outputTokens": 1})


BIG = "".join(f"line {i}\n" for i in range(1, 201))


# --- _apply_edit / edit_file -------------------------------------------------
def test_line_range_replaces_inclusive_lines():
    out, msg = ss._apply_edit(BIG, "", "NEW\n", start_line=3, end_line=150)
    assert out.splitlines()[:4] == ["line 1", "line 2", "NEW", "line 151"]
    assert "3-150" in msg


def test_line_range_single_line_and_missing_newline():
    out, _ = ss._apply_edit("a\nb\nc\n", "", "B", start_line=2)
    assert out == "a\nB\nc\n"


def test_line_range_keeps_final_newline_and_inserts():
    assert ss._apply_edit("a\nb\n", "", "B", start_line=2)[0] == "a\nB\n"
    assert ss._apply_edit("a\nb", "", "B", start_line=2)[0] == "a\nB"
    assert ss._apply_edit("a\nb\n", "", "x", start_line=2, end_line=1)[0] == "a\nx\nb\n"


def test_line_range_out_of_bounds_errors():
    out, msg = ss._apply_edit("a\nb\n", "", "x", start_line=2, end_line=9)
    assert out is None and msg.startswith("ERROR")


def test_long_old_string_is_accepted():
    old = "".join(f"line {i}\n" for i in range(10, 190))
    out, _ = ss._apply_edit(BIG, old, "MID\n")
    assert out == "".join(f"line {i}\n" for i in range(1, 10)) + "MID\n" + "".join(
        f"line {i}\n" for i in range(190, 201))


def test_old_pasted_with_read_file_gutter():
    gutter = "    2|b\n    3|c"
    out, _ = ss._apply_edit("a\nb\nc\nd\n", gutter, "X")
    assert out == "a\nX\nd\n"


def test_trailing_whitespace_tolerant_match():
    out, _ = ss._apply_edit("def f():   \n    return 1\nz\n", "def f():\n    return 1", "def f(): return 2")
    assert out == "def f(): return 2\nz\n"


def test_ambiguous_and_missing_old_suggest_line_range():
    out, msg = ss._apply_edit("x\nx\n", "x", "y")
    assert out is None and "start_line" in msg
    out, msg = ss._apply_edit("abc\n", "zzz", "y")
    assert out is None and "start_line" in msg


def test_edit_file_tool_line_range(tmp_path):
    ss._WORKDIR = str(tmp_path)
    ss._STATE.update(calls=0, deadline=float("inf"))
    (tmp_path / "f.py").write_text(BIG)
    assert "edited" in ss.edit_file("f.py", start_line=1, end_line=200, new="short\n")
    assert (tmp_path / "f.py").read_text() == "short\n"


# --- model params --------------------------------------------------------------
def test_model_params_disable_thinking_and_budget():
    p = ss._model_params(0.2)
    assert p["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert p["max_tokens"] >= 16384 and p["temperature"] == 0.2


def test_tool_spec_exposes_line_range():
    tool = pytest.importorskip("strands").tool
    props = tool(ss.edit_file).tool_spec["inputSchema"]["json"]["properties"]
    assert {"start_line", "end_line"} <= set(props)
    assert "Parameter" not in props["start_line"]["description"]


# --- recovery loop -----------------------------------------------------------
def _run(tmp_path, agent):
    pf = tmp_path / "prompt.txt"
    pf.write_text("task")
    return ss._strands_session(str(tmp_path), str(pf), agent_factory=lambda: agent)


def test_cut_off_turn_is_continued_not_fatal(tmp_path):
    prompts = []

    def agent(p):
        prompts.append(p)
        if len(prompts) == 1:
            raise MaxTokensReachedException("max tokens")
        ss.write_file("out.txt", "ok")
        return FakeResult("done")

    assert _run(tmp_path, agent) == 0
    assert prompts == ["task", ss.RECOVER_PROMPT]


def test_dropped_tool_call_after_reads_is_recovered(tmp_path):
    """r1 shape: tool calls happened, then prose 'Let me write the file:' and stop."""
    prompts = []

    def agent(p):
        prompts.append(p)
        if len(prompts) == 1:
            ss.read_file("prompt.txt")
            return FakeResult("The old string is too long. Let me write the entire file instead:")
        ss.write_file("out.txt", "ok")
        return FakeResult("done")

    assert _run(tmp_path, agent) == 0
    assert prompts == ["task", ss.RECOVER_PROMPT]


def test_recovery_is_capped(tmp_path):
    prompts = []

    def agent(p):
        prompts.append(p)
        raise MaxTokensReachedException("max tokens")

    assert _run(tmp_path, agent) == 5
    assert prompts.count(ss.RECOVER_PROMPT) == ss._MAX_RECOVERIES


def test_other_exceptions_still_fail(tmp_path):
    def agent(p):
        raise RuntimeError("boom")

    assert _run(tmp_path, agent) == 1
