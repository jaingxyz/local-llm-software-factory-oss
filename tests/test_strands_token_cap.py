"""Tests for the Strands conversation token cap (factory-43d).

trim_tool_outputs() shortens old toolResult content in a Strands message list once the
estimate exceeds the cap; TokenCapHook runs it before every model call and _create_agent
installs the hook. No network, no real LLM.
"""
from __future__ import annotations

import importlib
import sys

from factory.engine import strands_session as ss


def _tool_turn(i: int, out_chars: int) -> list[dict]:
    """One assistant toolUse + user toolResult pair, as Strands stores them."""
    tid = f"t{i}"
    return [
        {"role": "assistant", "content": [
            {"toolUse": {"toolUseId": tid, "name": "read_file", "input": {"path": f"f{i}.py"}}}]},
        {"role": "user", "content": [
            {"toolResult": {"toolUseId": tid, "status": "success",
                            "content": [{"text": f"out{i} " + "x" * out_chars}]}}]},
    ]


def _conversation(n_turns: int, out_chars: int = 40000) -> list[dict]:
    msgs = [{"role": "user", "content": [{"text": "TASK: refactor the module"}]}]
    for i in range(n_turns):
        msgs += _tool_turn(i, out_chars)
    return msgs


def _result_text(msg: dict) -> str:
    return msg["content"][0]["toolResult"]["content"][0]["text"]


def _tokens(system: str, msgs: list[dict]) -> int:
    return ss._estimate_tokens(len(system) + ss._messages_chars(msgs))


def test_no_trim_under_cap():
    msgs = _conversation(2, out_chars=100)
    before = repr(msgs)
    assert ss.trim_tool_outputs(msgs, "sys", max_tokens=65536) == 0
    assert repr(msgs) == before


def test_trims_above_cap_oldest_first_and_fits():
    system = "SYSTEM PROMPT"
    msgs = _conversation(12)  # ~120k tokens of tool output
    assert _tokens(system, msgs) > 65536
    n = ss.trim_tool_outputs(msgs, system, max_tokens=65536)
    assert n > 0
    assert _tokens(system, msgs) <= 65536
    assert _result_text(msgs[2]).startswith("[factory token cap: old tool output trimmed")
    # Newest outputs untouched.
    assert _result_text(msgs[-1]).startswith("out11 ")


def test_preserves_task_newest_messages_and_pairs():
    msgs = _conversation(12)
    task = repr(msgs[0])
    newest = repr(msgs[-ss._TRIM_KEEP_RECENT:])
    ss.trim_tool_outputs(msgs, "sys", max_tokens=10)  # impossible cap: trim everything allowed
    assert repr(msgs[0]) == task
    assert repr(msgs[-ss._TRIM_KEEP_RECENT:]) == newest
    # No message removed; every toolUse still has its toolResult with the same id.
    assert len(msgs) == 1 + 2 * 12
    for use, res in zip(msgs[1::2], msgs[2::2]):
        assert use["content"][0]["toolUse"]["toolUseId"] == res["content"][0]["toolResult"]["toolUseId"]
    # Everything older than the protected tail was trimmed.
    for res in msgs[2:len(msgs) - ss._TRIM_KEEP_RECENT:2]:
        assert _result_text(res).startswith("[factory token cap")


def test_system_prompt_counts_toward_cap_and_is_not_modified():
    msgs = _conversation(6, out_chars=1000)  # ~1.5k tokens of messages: under cap alone
    big_system = "s" * 400000  # ~100k tokens on its own
    assert ss.trim_tool_outputs(msgs, "", max_tokens=65536) == 0
    assert ss.trim_tool_outputs(msgs, big_system, max_tokens=65536) > 0
    assert len(big_system) == 400000


def test_cap_is_configurable_and_disable_paths(monkeypatch):
    msgs = _conversation(12)
    assert ss.trim_tool_outputs(msgs, "", max_tokens=0) == 0
    assert ss.trim_tool_outputs(msgs, "", max_tokens=-5) == 0
    assert ss.trim_tool_outputs(msgs, "", max_tokens=10**9) == 0
    try:
        monkeypatch.setenv("STRANDS_TOKEN_CAP", "40000")  # protected tail alone is ~30k
        assert importlib.reload(ss)._STRANDS_TOKEN_CAP == 40000
        msgs = _conversation(12)
        assert ss.trim_tool_outputs(msgs) > 0  # default comes from env
        assert _tokens("", msgs) <= 40000
        monkeypatch.setenv("STRANDS_TOKEN_CAP", "64k")
        assert importlib.reload(ss)._STRANDS_TOKEN_CAP == 65536
        monkeypatch.setenv("STRANDS_TOKEN_CAP", "0")
        reloaded = importlib.reload(ss)
        assert reloaded._STRANDS_TOKEN_CAP == 0
        assert reloaded.trim_tool_outputs(_conversation(12)) == 0
    finally:
        monkeypatch.delenv("STRANDS_TOKEN_CAP")
        importlib.reload(ss)
    assert ss._STRANDS_TOKEN_CAP == 65536


def test_hook_registers_and_trims_agent_messages():
    from strands.hooks import BeforeModelCallEvent, HookRegistry

    class _Agent:
        messages = _conversation(12)

    hook = ss.TokenCapHook(max_tokens=65536, system_prompt="sys")
    reg = HookRegistry()
    reg.add_hook(hook)
    assert reg.has_callbacks()
    hook.on_before_model_call(type("E", (), {"agent": _Agent})())
    assert _tokens("sys", _Agent.messages) <= 65536
    assert BeforeModelCallEvent  # import path used by register_hooks exists


def test_create_agent_installs_token_cap_hook(monkeypatch):
    import strands

    captured = {}

    class _FakeAgent:
        def __init__(self, **kw):
            captured.update(kw)

    monkeypatch.setattr(strands, "Agent", _FakeAgent)
    ss._create_agent("http://127.0.0.1:1/v1", "m", 0.2, system_prompt="SP")
    hooks = captured["hooks"]
    assert any(isinstance(h, ss.TokenCapHook) and h.system_prompt == "SP"
               and h.max_tokens == ss._STRANDS_TOKEN_CAP for h in hooks)
    assert "strands" in sys.modules
