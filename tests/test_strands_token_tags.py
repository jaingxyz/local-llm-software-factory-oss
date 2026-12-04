"""factory-59: Strands tags every :8000 call and can opt into the token proxy."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SESSION = Path(__file__).resolve().parent.parent / "factory" / "engine" / "strands_session.py"


@pytest.fixture
def mod(baseline_flags_off):
    spec = importlib.util.spec_from_file_location("strands_session_tags", _SESSION)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_default_is_still_direct_8000(mod):
    assert mod._model_url() == "http://127.0.0.1:8000/v1"
    with pytest.raises(ValueError):
        mod._validate_model_url("http://127.0.0.1:18000/v1")  # proxy not opted in


def test_proxy_url_opt_in(mod, monkeypatch):
    monkeypatch.setenv("FACTORY_TOKEN_PROXY_URL", "http://127.0.0.1:18000/v1")
    monkeypatch.setattr(mod, "_proxy_alive", lambda url, timeout=1.0: True)
    assert mod._model_url() == "http://127.0.0.1:18000/v1"
    mod._validate_model_url("http://127.0.0.1:18000/v1")


def test_non_loopback_proxy_ignored(mod, monkeypatch):
    monkeypatch.setenv("FACTORY_TOKEN_PROXY_URL", "http://10.1.2.3:18000/v1")
    assert mod._model_url() == "http://127.0.0.1:8000/v1"
    with pytest.raises(ValueError):
        mod._validate_model_url("http://10.1.2.3:18000/v1")


def test_tag_headers_from_prompt_file(mod, monkeypatch):
    monkeypatch.setattr(mod, "_PROMPT_FILE", "/jobs/factory-59-engine-token-attribution.r2.prompt")
    assert mod._tag_headers() == {
        "X-Factory-Engine": "strands",
        "X-Factory-Card": "factory-59-engine-token-attribution",
        "X-Factory-Round": "2",
    }


def test_tag_headers_without_card_still_tag_engine(mod, monkeypatch):
    monkeypatch.setattr(mod, "_PROMPT_FILE", None)
    assert mod._tag_headers() == {"X-Factory-Engine": "strands"}


def test_proxy_down_falls_back_to_direct_8000(mod, monkeypatch, capsys):
    """factory-82: a dead proxy never fails the round; Strands goes straight to :8000."""
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.close()  # nothing listens on this port now
    monkeypatch.setenv("FACTORY_TOKEN_PROXY_URL", f"http://127.0.0.1:{port}/v1")
    assert mod._model_url() == "http://127.0.0.1:8000/v1"
    assert "TOKEN PROXY DOWN" in capsys.readouterr().err


def test_proxy_alive_detects_listener(mod, monkeypatch):
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(64)  # two probes connect without accept(); keep room in the backlog
    try:
        url = f"http://127.0.0.1:{srv.getsockname()[1]}/v1"
        assert mod._proxy_alive(url)
        monkeypatch.setenv("FACTORY_TOKEN_PROXY_URL", url)
        assert mod._model_url() == url
    finally:
        srv.close()
