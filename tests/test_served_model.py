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


def test_env_default_model_keeps_131072():
    sm = served.resolve_served_model(env={"FACTORY_MODEL_ID": "qwen3.6-35b-4bit"})
    assert sm.context_length == 131072 and sm.is_default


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
    sm = served.resolve_served_model(env={}, fetch=_fetch(
        {"data": [{"id": "other"}, {"id": "mlx-community/Qwen3.6-35B-A3B-4bit", "context_length": 262144}]}))
    assert sm.is_default and sm.context_length == 131072


def test_unreachable_or_garbage_is_default():
    for listed in ([], served.parse_models("nope"), served.parse_models({"data": [{"x": 1}]})):
        sm = served.resolve_served_model(env={}, fetch=lambda _u, l=listed: l)
        assert (sm.model_id, sm.context_length, sm.source) == ("qwen3.6-35b-4bit", 131072, "default")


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


@pytest.mark.parametrize("model_id,default", [
    ("qwen3.6-35b-4bit", True),
    ("mlx-community/Qwen3.6-35B-A3B-4bit", True),
    ("$HOME/fused-models/adapter-20261101-1", True),  # promoted LoRA of the 35B
    ("mlx-community/Qwen3.5-4B-MLX-4bit", False),
    ("qwen3.5-4b-4bit", False),
])
def test_is_default_model(model_id, default):
    assert served.is_default_model(model_id) is default


def test_fused_adapter_keeps_reference_window():
    sm = served.resolve_served_model(env={}, fetch=_fetch(
        {"data": [{"id": "$HOME/fused-models/adapter-20261101-1"}]}))
    assert sm.is_default and sm.context_length == 131072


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
