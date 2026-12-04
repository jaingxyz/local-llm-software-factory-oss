"""factory-119: factory.model.served — one served model id/window for Strands and the builder."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from factory.model import served


def _fetch(payload):
    return lambda _url: served.parse_models(payload)


def test_env_setting_wins_and_defaults_small_window():
    sm = served.resolve_served_model(env={"FACTORY_MODEL_ID": "qwen3.5-4b-4bit"},
                                     fetch=lambda _u: pytest.fail("no fetch with env set"))
    assert (sm.model_id, sm.context_length, sm.source) == ("qwen3.5-4b-4bit", 65536, "env")


def test_env_qwen_keeps_its_131072_window():
    sm = served.resolve_served_model(env={"FACTORY_MODEL_ID": "qwen3.6-35b-4bit"})
    assert sm.model_id == "qwen3.6-35b-4bit" and sm.context_length == 131072


@pytest.mark.parametrize("env", [
    {"FACTORY_MODEL_ID": "m", "FACTORY_MODEL_CONTEXT": "4096"},
    {"FACTORY_MODEL_ID": "m", "FACTORY_MODEL_CONTEXT": "lots"},
    {"FACTORY_MODEL_CONTEXT": "65536"},
    {"FACTORY_MODEL_ID": "bad id\nmodel: x"},
])
def test_env_bad_values_raise(env):
    with pytest.raises(ValueError):
        served.resolve_served_model(env=env, fetch=lambda _u: [])


def test_server_small_model_with_window():
    sm = served.resolve_served_model(env={}, fetch=_fetch(
        {"data": [{"id": "mlx-community/Qwen3.5-4B-MLX-4bit", "max_model_len": 65536}]}))
    assert (sm.model_id, sm.context_length, sm.source) == \
        ("mlx-community/Qwen3.5-4B-MLX-4bit", 65536, "server")


def test_server_window_below_floor_is_raised_to_floor():
    sm = served.resolve_served_model(env={}, fetch=_fetch({"data": [{"id": "s", "context_length": 8192}]}))
    assert sm.context_length == 65536


def test_server_default_listed_anywhere_wins():
    mid, ctx = served.configured_served_default()
    sm = served.resolve_served_model(env={}, fetch=_fetch(
        {"data": [{"id": "other"}, {"id": mid, "context_length": 262144}]}))
    assert sm.is_default and sm.model_id == mid and sm.context_length == ctx


def test_unreachable_or_garbage_is_default():
    for listed in ([], served.parse_models("nope"), served.parse_models({"data": [{"x": 1}]})):
        sm = served.resolve_served_model(env={}, fetch=lambda _u, l=listed: l)
        mid, ctx = served.configured_served_default()
        assert (sm.model_id, sm.context_length, sm.source) == (mid, ctx, "default")


def test_fetch_models_is_loopback_only():
    opener = MagicMock()
    assert served.fetch_models("http://192.168.1.5:8000/v1", opener=opener) == []
    opener.assert_not_called()


def test_fetch_models_reads_fake_endpoint():
    resp = MagicMock()
    resp.read.return_value = json.dumps({"data": [{"id": "a", "context_length": 70000}]}).encode()
    resp.__enter__.return_value = resp
    opener = MagicMock(return_value=resp)
    listed = served.fetch_models("http://127.0.0.1:8000/v1", opener=opener)
    assert [(e.model_id, e.context_length) for e in listed] == [("a", 70000)]
    assert opener.call_args[0][0].full_url == "http://127.0.0.1:8000/v1/models"


def test_is_default_model_follows_the_configured_endpoint():
    mid = served.default_model()
    assert served.is_default_model(mid)
    assert served.is_default_model(mid.rsplit("/", 1)[-1])
    assert served.is_default_model("$HOME/fused-models/adapter-20261101-1")
    assert not served.is_default_model("qwen3.5-4b-4bit")
    assert not served.is_default_model("mlx-community/Qwen3.5-4B-MLX-4bit")


def test_fused_adapter_keeps_reference_window():
    sm = served.resolve_served_model(env={}, fetch=_fetch(
        {"data": [{"id": "$HOME/fused-models/adapter-20261101-1"}]}))
    assert sm.is_default and sm.context_length == served.default_context()


def test_setup_documents_small_model_and_single_setting():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "docs" / "SETUP.md").read_text()
    sec = text[text.index("### 3.1 Small machine / test VM"):text.index("## 4. Hermes")]
    for needle in ("qwen3.5-4b-4bit", "--context-length 65536", "FACTORY_MODEL_ID",
                   "FACTORY_MODEL_CONTEXT", "hermes_builder install", "launchctl submit",
                   "can't detach from console", "install and\nend-to-end checks only"):
        assert needle in sec, needle
    nat = text[text.index("#### 7.2.1"):text.index("#### 7.2.2")]
    assert "per-test" in nat or "for that one\ntest" in nat
    assert "never** used for `factory-isolated-macos`" in nat
    assert "factory-112" in nat


def test_fetch_models_error_is_empty():
    assert served.fetch_models("http://127.0.0.1:8000/v1",
                               opener=MagicMock(side_effect=OSError("refused"))) == []

def test_repo_inkling_default_window_is_65536():
    """The configured Inkling :8000 model is planned at 65536, not the leftover 131072 yaml cap."""
    assert served.default_model() == "mlx-community/Inkling-2-Mini-4bit"
    assert served.default_context() == 65536
    assert served.context_for_model_id("mlx-community/Inkling-2-Mini-4bit") == 65536
    assert served.context_for_model_id("inkling-2-mini-4bit") == 65536
    assert served.context_for_model_id("qwen3.6-35b-4bit") == 131072
