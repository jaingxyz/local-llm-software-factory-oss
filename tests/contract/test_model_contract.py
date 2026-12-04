"""Contract tests for model endpoint (plan v3 step S1).

Skipped unless FACTORY_CONTRACT=1.
LIGHT tests sharing one slot with live work:
- models lists the model
- one short completion (max_tokens<=16, pass chat_template_kwargs enable_thinking false)
- one short stream
- one tool call with a forced tool_choice ("required", then the named
  function); xfail only if the server rejects both with HTTP 4xx
"""
import os
import urllib.error

import pytest

from factory.model.registry import resolve, ModelClient

pytestmark = pytest.mark.skipif(
    os.environ.get("FACTORY_CONTRACT") != "1",
    reason="Contract tests skipped unless FACTORY_CONTRACT=1",
)


def test_contract_models_lists_model():
    endpoint = resolve()
    client = ModelClient(endpoint)
    models_resp = client.models()
    assert endpoint.model in models_resp


def test_contract_short_completion():
    endpoint = resolve()
    client = ModelClient(endpoint)
    resp = client.chat(
        messages=[{"role": "user", "content": "Reply with 'pong'"}],
        max_tokens=16,
        chat_template_kwargs={"enable_thinking": False},
    )
    assert "choices" in resp and len(resp["choices"]) > 0
    choice = resp["choices"][0]
    content = choice.get("message", {}).get("content") or ""
    assert len(content.strip()) > 0


def test_contract_short_stream():
    endpoint = resolve()
    client = ModelClient(endpoint)
    chunks = list(
        client.chat_stream(
            messages=[{"role": "user", "content": "Reply with 'hi'"}],
            max_tokens=16,
            chat_template_kwargs={"enable_thinking": False},
        )
    )
    assert len(chunks) > 0
    deltas = [
        c["choices"][0]["delta"].get("content") or ""
        for c in chunks
        if "choices" in c and len(c["choices"]) > 0 and "delta" in c["choices"][0]
    ]
    assert any(len(d) > 0 for d in deltas)


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_stock",
            "description": "Look up the current price of a stock ticker.",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string"}},
                "required": ["ticker"],
            },
        },
    }
]
# Forced choices first; "auto" may legitimately answer in prose (the
# 2026-10-25 run failed that way), so it is not part of the contract.
FORCED_TOOL_CHOICES = [
    "required",
    {"type": "function", "function": {"name": "lookup_stock"}},
]


def test_contract_tool_call():
    """A forced tool_choice must yield a lookup_stock tool call.

    xfail only when the server rejects every forced tool_choice (HTTP
    4xx: Rapid-MLX lacks support).  If a forced choice is accepted but no
    tool call comes back, the test fails: that is a real regression.
    """
    client = ModelClient(resolve())
    rejected = []
    for choice in FORCED_TOOL_CHOICES:
        try:
            resp = client.chat(
                messages=[{"role": "user", "content": "What is the price of AAPL? Use lookup_stock."}],
                tools=TOOLS,
                tool_choice=choice,
                max_tokens=64,
                chat_template_kwargs={"enable_thinking": False},
            )
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:
                rejected.append(f"{choice!r}: HTTP {e.code}")
                continue
            raise
        tool_calls = resp["choices"][0].get("message", {}).get("tool_calls") or []
        assert tool_calls, f"tool_choice={choice!r} accepted but no tool_calls: {resp}"
        assert tool_calls[0].get("function", {}).get("name") == "lookup_stock"
        return
    pytest.xfail(
        "Server rejects forced tool_choice ('required' and named function): "
        + "; ".join(rejected)
        + ". Re-enable once Rapid-MLX supports forced tool_choice."
    )
