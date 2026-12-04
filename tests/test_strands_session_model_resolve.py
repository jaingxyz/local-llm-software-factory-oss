"""Tests for strands_session._resolve_model_id and offline agent_factory isolation.

Verifies:
- STRANDS_MODEL env var override is returned immediately without network call.
- factory-119: FACTORY_MODEL_ID (the setting shared with the builder profile) is used next.
- GET /v1/models response with "data": [{"id": ...}] extracts the model id.
- GET /v1/models response with "models": [{"slug": ...}] extracts the model slug.
- factory-119: with model_registry off a small served model's id is used (fake /v1/models).
- Network errors or malformed json fall back to factory.model.served.default_model().
- Injected agent_factory avoids calling _resolve_model_id altogether.
"""
from __future__ import annotations

import io
import json
from unittest.mock import MagicMock, patch

import pytest

from factory.engine import strands_session
from factory.model import served

# conftest stubs _served_models (never the live :8000); these tests fake urlopen instead.
_REAL_SERVED_MODELS = strands_session._served_models


@pytest.fixture(autouse=True)
def _real_fetch_with_fake_http(monkeypatch):
    monkeypatch.setattr(strands_session, "_served_models", _REAL_SERVED_MODELS)


def _resp(payload) -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.read.return_value = json.dumps(payload).encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp
    return mock_resp


def test_resolve_model_id_env_override(monkeypatch):
    """When STRANDS_MODEL is set, return it without making HTTP requests."""
    monkeypatch.setenv("STRANDS_MODEL", "custom-model-id")
    monkeypatch.setenv("FACTORY_MODEL_ID", "other-model")
    with patch("urllib.request.urlopen") as mock_open:
        res = strands_session._resolve_model_id("http://127.0.0.1:8000/v1")
        assert res == "custom-model-id"
        mock_open.assert_not_called()


def test_resolve_model_id_factory_setting(monkeypatch, baseline_flags_off):
    """FACTORY_MODEL_ID is used without a GET when STRANDS_MODEL is unset."""
    monkeypatch.setenv("FACTORY_MODEL_ID", "qwen3.5-4b-4bit")
    with patch("urllib.request.urlopen") as mock_open:
        assert strands_session._resolve_model_id("http://127.0.0.1:8000/v1") == "qwen3.5-4b-4bit"
        mock_open.assert_not_called()


def test_resolve_model_id_from_data_array(monkeypatch, baseline_flags_off):
    """Parses OpenAI-style { 'data': [{'id': 'mlx-model'}] } from /v1/models."""
    with patch("urllib.request.urlopen",
               return_value=_resp({"data": [{"id": "mlx-community/Qwen3.6-35B-A3B-4bit"}]})):
        res = strands_session._resolve_model_id("http://127.0.0.1:8000/v1")
        assert res == "mlx-community/Qwen3.6-35B-A3B-4bit"


def test_resolve_model_id_from_models_slug_array(monkeypatch, baseline_flags_off):
    """Parses alternate { 'models': [{'slug': 'served-slug'}] } format."""
    with patch("urllib.request.urlopen", return_value=_resp({"models": [{"slug": "qwen-slug-model"}]})):
        res = strands_session._resolve_model_id("http://127.0.0.1:8000/v1")
        assert res == "qwen-slug-model"


def test_registry_off_small_served_model_is_used(monkeypatch, baseline_flags_off):
    """factory-119: registry off, no override, a small model served -> its id, not the 35B."""
    payload = {"object": "list", "data": [
        {"id": "mlx-community/Qwen3.5-4B-MLX-4bit", "object": "model", "context_length": 65536}]}
    with patch("urllib.request.urlopen", return_value=_resp(payload)) as mock_open:
        res = strands_session._resolve_model_id("http://127.0.0.1:8000/v1")
    assert res == "mlx-community/Qwen3.5-4B-MLX-4bit"
    assert mock_open.call_args[0][0].full_url == "http://127.0.0.1:8000/v1/models"


def test_registry_off_prefers_loaded_entry(monkeypatch, baseline_flags_off):
    """A listing with several entries: the one marked loaded wins."""
    payload = {"data": [{"id": "some-catalog-model"},
                        {"id": "mlx-community/Qwen3.5-4B-MLX-4bit", "status": "loaded"}]}
    with patch("urllib.request.urlopen", return_value=_resp(payload)):
        assert strands_session._resolve_model_id("http://127.0.0.1:8000/v1") == \
            "mlx-community/Qwen3.5-4B-MLX-4bit"


def test_registry_off_loopback_guard_still_applies(monkeypatch, baseline_flags_off):
    """No override: a non-allowed base URL is refused before any GET."""
    with patch("urllib.request.urlopen") as mock_open:
        with pytest.raises(ValueError):
            strands_session._resolve_model_id("http://10.0.0.5:8000/v1")
        mock_open.assert_not_called()


def _registry_on(monkeypatch, model="qwen3.6-35b-4bit"):
    from factory.model.registry import Endpoint
    ep = Endpoint(name="rapid-mlx-local", base_url="http://127.0.0.1:8000/v1", model=model,
                  context_limit=131072, local=True)
    monkeypatch.setattr(strands_session, "_registry_endpoint", lambda: ep)


def test_registry_on_small_served_model_replaces_35b_id(monkeypatch, capsys):
    """factory-119: registry on (the shipped flag) but :8000 serves only the small model ->
    its id, not the 35B id that 404s."""
    _registry_on(monkeypatch)
    payload = {"data": [{"id": "mlx-community/Qwen3.5-4B-MLX-4bit"}]}
    with patch("urllib.request.urlopen", return_value=_resp(payload)):
        assert strands_session._resolve_model_id("http://127.0.0.1:8000/v1") == \
            "mlx-community/Qwen3.5-4B-MLX-4bit"
    assert "not served" in capsys.readouterr().err


@pytest.mark.parametrize("payload", [
    {"data": [{"id": "mlx-community/Qwen3.6-35B-A3B-4bit"}]},
    {"data": [{"id": "qwen3.6-35b-4bit"}]},
    {"data": [{"id": "$HOME/fused-models/adapter-20261101-1"}]},  # promoted LoRA (serve-lib.sh)
    {"data": []},
])
def test_registry_on_reference_host_unchanged(monkeypatch, payload):
    """The 35B model (or a fused adapter of it) served, or nothing listed -> registry model."""
    _registry_on(monkeypatch)
    with patch("urllib.request.urlopen", return_value=_resp(payload)):
        assert strands_session._resolve_model_id("http://127.0.0.1:8000/v1") == "qwen3.6-35b-4bit"


def test_registry_on_unreachable_keeps_registry_model(monkeypatch):
    _registry_on(monkeypatch)
    with patch("urllib.request.urlopen", side_effect=OSError("refused")):
        assert strands_session._resolve_model_id("http://127.0.0.1:8000/v1") == "qwen3.6-35b-4bit"


def test_registry_on_non_default_entry_is_not_second_guessed(monkeypatch):
    _registry_on(monkeypatch, model="custom-local")
    with patch("urllib.request.urlopen") as mock_open:
        assert strands_session._resolve_model_id("http://127.0.0.1:8000/v1") == "custom-local"
        mock_open.assert_not_called()


def test_conftest_never_reaches_live_server(monkeypatch, baseline_flags_off):
    """Outside this module's fixture, tests see an empty /v1/models (configured default)."""
    monkeypatch.setattr(strands_session, "_served_models", lambda _u: [])
    with patch("urllib.request.urlopen") as mock_open:
        assert strands_session._resolve_model_id("http://127.0.0.1:8000/v1") == served.DEFAULT_MODEL
        mock_open.assert_not_called()


def test_resolve_model_id_fallback_on_network_error(monkeypatch, capsys, baseline_flags_off):
    """Falls back to the configured default if HTTP call fails or returns non-dict."""
    with patch("urllib.request.urlopen", side_effect=OSError("connection refused")):
        res = strands_session._resolve_model_id("http://127.0.0.1:8000/v1")
        assert res == served.DEFAULT_MODEL
    assert "FACTORY_MODEL_ID" in capsys.readouterr().err


def test_offline_session_does_not_call_resolve_model_id(tmp_path, monkeypatch):
    """When agent_factory is injected, _resolve_model_id is never called."""
    pf = tmp_path / "prompt.txt"
    pf.write_text("hello")

    fake_agent = MagicMock()
    fake_res = MagicMock(message={"role": "assistant", "content": [{"text": "hi"}]})
    fake_res.metrics = MagicMock(accumulated_usage={})
    fake_agent.return_value = fake_res

    with patch.object(strands_session, "_resolve_model_id") as mock_resolve:
        strands_session._strands_session(
            workdir=str(tmp_path),
            prompt_file=str(pf),
            agent_factory=lambda: fake_agent,
        )
        mock_resolve.assert_not_called()
