"""factory-60: stall minutes env override, transient inference retry, Strands compaction.

No live GPU/server: the model is a fake Strands Model, health/restart/sleep are mocks.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from factory.engine import strands_retry as sr
from factory.engine import strands_session as ss
from factory.runner import stall as runner_stall
from factory.s0 import stall as s0_stall

REPO = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1. Stall minutes
# ---------------------------------------------------------------------------

def _flags(tmp_path: Path, mode: str = "on") -> str:
    p = tmp_path / "flags.yaml"
    p.write_text(f"stall_detection: {mode}\n")
    return str(p)


def test_env_stall_minutes_parsing():
    assert s0_stall.env_stall_minutes({}) is None
    assert s0_stall.env_stall_minutes({"FACTORY_STALL_MINUTES": "50"}) == 50
    assert s0_stall.env_stall_minutes({"FACTORY_STALL_MINUTES": " 7.5 "}) == 7.5
    for bad in ("", "abc", "0", "-3"):
        assert s0_stall.env_stall_minutes({"FACTORY_STALL_MINUTES": bad}) is None
    assert s0_stall.configured_stall_minutes({}) == s0_stall.STALL_MINUTES == 15
    assert s0_stall.configured_stall_minutes({"FACTORY_STALL_MINUTES": "50"}) == 50


def test_env_read_at_call_time(monkeypatch):
    monkeypatch.setenv("FACTORY_STALL_MINUTES", "50")
    assert s0_stall.configured_stall_minutes() == 50
    monkeypatch.setenv("FACTORY_STALL_MINUTES", "20")
    assert s0_stall.configured_stall_minutes() == 20


def _run_check(tmp_path, now, card="c60"):
    return runner_stall._stall_check(
        ["--card", card, "--flags-path", _flags(tmp_path), "--state-dir", str(tmp_path / "st")],
        now=now, head="h1", worktree_fp="fp")


def _write_prior(tmp_path, card, last_progress, minutes):
    d = tmp_path / "st"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{card}.json").write_text(json.dumps({
        "card": card, "started": last_progress, "stall_minutes": minutes,
        "last_progress": last_progress, "last_head": "h1", "best_passed": -1,
        "best_failed": None, "initial_head": "h1", "worktree_fp": "fp"}))
    return d / f"{card}.json"


def test_env_overrides_prior_state_minutes(tmp_path, monkeypatch, capsys):
    """Prior JSON pinned 15 min; 20 min without progress; env says 50 -> not stalled."""
    now = time.time()
    state = _write_prior(tmp_path, "c60", now - 20 * 60, 15)
    monkeypatch.setenv("FACTORY_STALL_MINUTES", "50")
    assert _run_check(tmp_path, now) == 0
    assert capsys.readouterr().out.strip() == "ok"
    assert json.loads(state.read_text())["stall_minutes"] == 50


def test_env_override_still_stalls_past_its_threshold(tmp_path, monkeypatch, capsys):
    now = time.time()
    _write_prior(tmp_path, "c60", now - 51 * 60, 15)
    monkeypatch.setenv("FACTORY_STALL_MINUTES", "50")
    assert _run_check(tmp_path, now) == 4
    assert "stalled" in capsys.readouterr().out


def test_env_can_shorten_prior_state_minutes(tmp_path, monkeypatch):
    now = time.time()
    _write_prior(tmp_path, "c60", now - 20 * 60, 50)
    monkeypatch.setenv("FACTORY_STALL_MINUTES", "15")
    assert _run_check(tmp_path, now) == 4


def test_without_env_prior_state_minutes_are_kept(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_STALL_MINUTES", raising=False)
    now = time.time()
    state = _write_prior(tmp_path, "c60", now - 20 * 60, 50)
    assert _run_check(tmp_path, now) == 0
    assert json.loads(state.read_text())["stall_minutes"] == 50


def test_fresh_state_uses_env_minutes(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_STALL_MINUTES", "50")
    now = time.time()
    assert _run_check(tmp_path, now, card="fresh") == 0
    st = json.loads((tmp_path / "st" / "fresh.json").read_text())
    assert st["stall_minutes"] == 50


def test_job_sh_uses_configured_minutes_and_job_limit():
    job = (REPO / "ops" / "hermes" / "factory-job.sh").read_text()
    assert "LIMIT=${JOB_LIMIT:-3480}" in job
    assert "STALLED (${FACTORY_STALL_MINUTES:-15}m without progress)" in job
    assert "STALLED (15m" not in job
    # the watchdog stall-check block is still there
    assert "factory.runner.hooks stall-check" in job and 'echo "aborted stalled"' in job
    # 50-min stall + one 300s check interval fits under the Hermes 3600s cap
    assert 50 * 60 + 300 <= 3480 <= 3600


# ---------------------------------------------------------------------------
# 2. Transient retry hook (unit)
# ---------------------------------------------------------------------------

class _Ev:
    def __init__(self, exc=None):
        self.exception = exc
        self.retry = False


class _Mocks:
    def __init__(self, healthy=(False,)):
        self.sleeps: list[float] = []
        self.restarts = 0
        self.health_calls = 0
        self._healthy = list(healthy)

    def sleep(self, s):
        self.sleeps.append(s)

    def health(self):
        self.health_calls += 1
        return self._healthy.pop(0) if self._healthy else True

    def restart(self):
        self.restarts += 1
        return 0

    def hook(self, **kw):
        return sr.TransientRetryHook(max_retries=3, sleep=self.sleep, health=self.health,
                                     restart=self.restart, allow_restart=True, **kw)


TRANSIENT = RuntimeError("EventLoopException: transient engine error")
METAL = RuntimeError("[METAL] Command buffer execution failed: Caused GPU Timeout Error")


def test_is_transient_classification():
    assert sr.is_transient(TRANSIENT)
    assert sr.is_transient(METAL)
    assert sr.is_transient(ConnectionError("Connection refused"))
    try:
        try:
            raise METAL
        except Exception as inner:
            raise ValueError("wrapped") from inner
    except ValueError as outer:
        assert sr.is_transient(outer)
    assert not sr.is_transient(ValueError("bad tool args"))
    assert not sr.is_transient(KeyError("x"))
    assert not sr.is_transient(None)

    class MaxTokensReachedException(Exception):
        pass
    assert not sr.is_transient(MaxTokensReachedException("timeout"))


def test_backoff_is_2_4_8():
    assert [sr.backoff_seconds(i) for i in (1, 2, 3)] == [2.0, 4.0, 8.0]


def test_hook_retries_twice_then_success_resets():
    m = _Mocks()
    h = m.hook()
    for _ in range(2):
        ev = _Ev(TRANSIENT)
        h.on_after_model_call(ev)
        assert ev.retry
    h.on_after_model_call(_Ev(None))
    assert m.sleeps == [2.0, 4.0] and m.restarts == 0 and m.health_calls == 0
    assert h.attempts == 0
    # the next model call gets a fresh budget
    ev = _Ev(TRANSIENT)
    h.on_after_model_call(ev)
    assert ev.retry and m.sleeps[-1] == 2.0


def test_hook_exhausts_then_health_check_one_restart_then_resume_then_gives_up():
    m = _Mocks(healthy=(False, True))  # down before restart, healthy after
    h = m.hook()
    for _ in range(3):
        ev = _Ev(METAL)
        h.on_after_model_call(ev)
        assert ev.retry
    assert m.sleeps == [2.0, 4.0, 8.0]
    ev = _Ev(METAL)
    h.on_after_model_call(ev)          # 4th failure -> health-check + restart + resume
    assert ev.retry and m.restarts == 1 and m.health_calls == 2
    ev = _Ev(METAL)
    h.on_after_model_call(ev)          # resume also failed -> propagate
    assert not ev.retry
    # a later model call never restarts Rapid-MLX a second time
    for _ in range(4):
        h.on_after_model_call(_Ev(METAL))
    assert m.restarts == 1


def test_hook_no_restart_when_healthy_or_disabled():
    m = _Mocks(healthy=(True,))
    h = m.hook()
    for _ in range(4):
        h.on_after_model_call(_Ev(TRANSIENT))
    assert m.restarts == 0 and m.health_calls == 1

    m2 = _Mocks(healthy=(False,))
    h2 = sr.TransientRetryHook(max_retries=3, sleep=m2.sleep, health=m2.health,
                               restart=m2.restart, allow_restart=False)
    for _ in range(4):
        h2.on_after_model_call(_Ev(TRANSIENT))
    assert m2.restarts == 0


def test_hook_does_not_retry_non_transient():
    m = _Mocks()
    h = m.hook()
    ev = _Ev(ValueError("tool schema mismatch"))
    h.on_after_model_call(ev)
    assert not ev.retry and m.sleeps == [] and m.restarts == 0 and m.health_calls == 0


def test_hook_env_defaults(monkeypatch):
    monkeypatch.setenv("FACTORY_ENGINE_RETRY_MAX", "99")
    monkeypatch.setenv("FACTORY_MLX_ALLOW_RESTART", "0")
    monkeypatch.setenv("FACTORY_MLX_HEALTH_URL", "http://example.com/v1/models")
    h = sr.TransientRetryHook()
    assert h.max_retries == 5 and h.allow_restart is False
    assert sr._loopback_health_url() == sr.DEFAULT_HEALTH_URL  # non-loopback refused


# ---------------------------------------------------------------------------
# 3. Transient retry through a real Strands Agent (fake model, no server)
# ---------------------------------------------------------------------------

from strands.models.model import Model  # noqa: E402


class FakeModel(Model):
    """Strands Model whose stream fails with queued exceptions, then answers."""

    def __init__(self, failures=(), reply="done", context_window_limit=65536):
        self.config = {"model_id": "local-fake", "context_window_limit": context_window_limit}
        self.failures = list(failures)
        self.calls: list[dict] = []

    def update_config(self, **kw):
        self.config.update(kw)

    def get_config(self):
        return self.config

    async def structured_output(self, *a, **kw):  # pragma: no cover - unused
        raise NotImplementedError
        yield

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kw):
        self.calls.append({"n_messages": len(messages), "system_prompt": system_prompt})
        if self.failures:
            raise self.failures.pop(0)
        text = "SUMMARY: task kept; latest failure test_x" if system_prompt == ss.SUMMARIZE_PROMPT else "done"
        yield {"messageStart": {"role": "assistant"}}
        yield {"contentBlockStart": {"start": {}}}
        yield {"contentBlockDelta": {"delta": {"text": text}}}
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "end_turn"}}


def _agent(model, hooks):
    from strands import Agent
    return Agent(model=model, tools=[], callback_handler=None, system_prompt="SP", hooks=hooks)


def test_agent_retry_success_after_two_transient_failures():
    m = _Mocks()
    model = FakeModel(failures=[TRANSIENT, METAL])
    agent = _agent(model, [m.hook()])
    res = agent("do the task")
    assert "done" in str(res)
    assert len(model.calls) == 3 and m.sleeps == [2.0, 4.0] and m.restarts == 0
    # failed attempts are not added to the conversation
    assert [msg["role"] for msg in agent.messages] == ["user", "assistant"]


def test_agent_exhaust_three_then_health_check_restart_and_resume():
    m = _Mocks(healthy=(False, True))
    model = FakeModel(failures=[METAL] * 4)
    agent = _agent(model, [m.hook()])
    res = agent("do the task")
    assert "done" in str(res)
    assert len(model.calls) == 5 and m.sleeps == [2.0, 4.0, 8.0] and m.restarts == 1


def test_agent_non_transient_error_not_retried():
    m = _Mocks()
    model = FakeModel(failures=[ValueError("bad request: invalid tool schema")])
    agent = _agent(model, [m.hook()])
    with pytest.raises(Exception):
        agent("do the task")
    assert len(model.calls) == 1 and m.sleeps == [] and m.restarts == 0


def test_agent_gives_up_after_resume_fails():
    m = _Mocks(healthy=(False, True))
    model = FakeModel(failures=[METAL] * 6)
    agent = _agent(model, [m.hook()])
    with pytest.raises(Exception):
        agent("do the task")
    assert len(model.calls) == 5 and m.restarts == 1


def test_agent_hooks_attach_retry_unless_host_overlay(monkeypatch):
    monkeypatch.setattr(sr, "host_overlay_retry_active", lambda: False)
    assert any(isinstance(h, sr.TransientRetryHook) for h in ss._agent_hooks("SP"))
    monkeypatch.setattr(sr, "host_overlay_retry_active", lambda: True)
    hooks = ss._agent_hooks("SP")
    assert not any(isinstance(h, sr.TransientRetryHook) for h in hooks)
    assert any(isinstance(h, ss.TokenCapHook) for h in hooks)


# ---------------------------------------------------------------------------
# 4. Compaction
# ---------------------------------------------------------------------------

def test_create_agent_attaches_compaction_and_window(monkeypatch):
    import strands
    captured: dict[str, Any] = {}

    class _FakeAgent:
        def __init__(self, **kw):
            captured.update(kw)

    monkeypatch.setattr(strands, "Agent", _FakeAgent)
    ss._create_agent("http://127.0.0.1:1/v1", "m", 0.2, system_prompt="SP")
    from strands.agent.conversation_manager import SummarizingConversationManager
    cm = captured["conversation_manager"]
    assert isinstance(cm, SummarizingConversationManager)
    assert cm.summarization_agent is None            # parent's local :8000 model
    assert cm.preserve_recent_messages == 10 and cm.pin_first == 1
    assert cm._compression_threshold == pytest.approx(0.65)
    assert cm.summarization_system_prompt == ss.SUMMARIZE_PROMPT
    assert "task" in ss.SUMMARIZE_PROMPT and "test failures" in ss.SUMMARIZE_PROMPT
    model = captured["model"]
    assert model.context_window_limit == 65536
    assert model.get_config()["model_id"] == "m"
    assert "127.0.0.1" in str(model.client_args["base_url"])


def test_sliding_window_fallback(monkeypatch):
    import strands.agent.conversation_manager as cmmod
    from strands.agent.conversation_manager import SlidingWindowConversationManager
    monkeypatch.delattr(cmmod, "SummarizingConversationManager")
    cm = ss._build_conversation_manager()
    assert isinstance(cm, SlidingWindowConversationManager)
    assert cm.should_truncate_results is True
    assert cm.pin_first == 1
    assert cm._compression_threshold == pytest.approx(0.65)
    assert isinstance(ss._build_conversation_manager("sliding"), SlidingWindowConversationManager)


def _long_conversation(n_pairs=30):
    msgs = [{"role": "user", "content": [{"text": "TASK SPEC: implement factory-60"}]}]
    for i in range(n_pairs):
        msgs.append({"role": "assistant", "content": [{"text": f"step {i} " + "x" * 2000}]})
        txt = f"FAILED tests/test_x.py::test_{i} AssertionError" if i == n_pairs - 1 else f"ok {i} " + "y" * 2000
        msgs.append({"role": "user", "content": [{"text": txt}]})
    return msgs


class _BeforeEv:
    def __init__(self, agent, tokens):
        self.agent = agent
        self.projected_input_tokens = tokens
        # Strands 1.67 reads this and passes it into reduce_context. Missing it
        # makes the hook swallow an AttributeError and look like a no-op.
        self.invocation_context = None


def test_compaction_below_threshold_is_noop():
    model = FakeModel()
    from strands import Agent
    agent = Agent(model=model, tools=[], callback_handler=None, system_prompt="SP",
                  conversation_manager=ss._build_conversation_manager())
    agent.messages[:] = _long_conversation()
    before = len(agent.messages)
    agent.conversation_manager._on_before_model_call_threshold(
        _BeforeEv(agent, int(65536 * 0.64)))
    assert len(agent.messages) == before and model.calls == []


def test_compaction_at_threshold_pins_task_keeps_recent_uses_local_model():
    model = FakeModel()
    from strands import Agent
    agent = Agent(model=model, tools=[], callback_handler=None, system_prompt="SP",
                  conversation_manager=ss._build_conversation_manager())
    convo = _long_conversation()
    agent.messages[:] = [dict(m) for m in convo]
    recent = convo[-10:]
    before = len(agent.messages)
    agent.conversation_manager._on_before_model_call_threshold(
        _BeforeEv(agent, int(65536 * 0.65) + 1))
    assert len(agent.messages) < before
    # summarizer ran once on the agent's own (local) model with the factory prompt
    assert len(model.calls) == 1 and model.calls[0]["system_prompt"] == ss.SUMMARIZE_PROMPT
    texts = [b.get("text", "") for m in agent.messages for b in m["content"]]
    assert texts[0] == "TASK SPEC: implement factory-60"          # task pinned first
    assert any(t.startswith("SUMMARY:") for t in texts)
    tail_texts = [b.get("text") for m in agent.messages[-10:] for b in m["content"]]
    assert tail_texts == [b.get("text") for m in recent for b in m["content"]]
    assert "FAILED tests/test_x.py::test_29 AssertionError" in texts[-1]  # latest failure kept
