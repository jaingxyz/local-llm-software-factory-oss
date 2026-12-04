"""Unit tests for S1 model registry, CLI, and client (no network)."""
import dataclasses
import json
import urllib.request
import pytest

from factory.model import registry
from factory.model.registry import (
    Endpoint,
    DIRECT_ENDPOINT,
    UnknownEndpointError,
    EndpointConfigError,
    resolve,
    get_endpoint,
    load_registry,
    is_loopback_url,
    ModelClient,
    ModelsResponse,
)
from factory.model import cli


def make_yaml(path, data):
    import yaml
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f)
    return str(path)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Ensure tests run isolated from external environment variables."""
    monkeypatch.delenv("MODEL_ENDPOINT", raising=False)
    monkeypatch.delenv("MODEL_ENDPOINT_NAME", raising=False)
    monkeypatch.delenv("MODEL_BASE_URL", raising=False)
    monkeypatch.delenv("MODEL_NAME", raising=False)


# -----------------------------------------------------------------------------
# Loopback URL helper tests
# -----------------------------------------------------------------------------

def test_is_loopback_url():
    assert is_loopback_url("http://127.0.0.1:8000/v1") is True
    assert is_loopback_url("http://localhost:8000/v1") is True
    assert is_loopback_url("http://[::1]:8000/v1") is True
    assert is_loopback_url("http://127.0.0.2:8000/v1") is True
    assert is_loopback_url("https://api.openai.com/v1") is False
    assert is_loopback_url("http://192.168.1.100:8000/v1") is False
    assert is_loopback_url(None) is False
    assert is_loopback_url("") is False


# -----------------------------------------------------------------------------
# Flag off/on & registry resolution tests
# -----------------------------------------------------------------------------

def test_flag_off_returns_direct(tmp_path):
    flags = make_yaml(tmp_path / "flags.yaml", {"model_registry": "off"})
    cfg = make_yaml(tmp_path / "models.yaml", {
        "MODEL_ENDPOINT": "rapid-mlx-local",
        "endpoints": {
            "rapid-mlx-local": {
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "qwen3.6-35b-4bit",
                "api_key_env": None,
                "context_limit": 262144,
                "local": True,
                "supports": ["chat", "stream", "tools"],
            }
        }
    })
    ep = resolve(config_path=cfg, flags_path=flags)
    assert ep.name == "DIRECT"
    assert ep.base_url == "http://localhost:8000/v1"
    assert ep.model == "mlx-community/Inkling-2-Mini-4bit"
    assert ep.local is True


def test_flag_on_returns_configured_endpoint(tmp_path):
    flags = make_yaml(tmp_path / "flags.yaml", {"model_registry": "on"})
    cfg = make_yaml(tmp_path / "models.yaml", {
        "MODEL_ENDPOINT": "rapid-mlx-local",
        "endpoints": {
            "rapid-mlx-local": {
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "qwen3.6-35b-4bit",
                "api_key_env": None,
                "context_limit": 262144,
                "local": True,
                "supports": ["chat", "stream", "tools"],
            }
        }
    })
    ep = resolve(config_path=cfg, flags_path=flags)
    assert ep.name == "rapid-mlx-local"
    assert ep.base_url == "http://127.0.0.1:8000/v1"
    assert ep.model == "qwen3.6-35b-4bit"
    assert ep.context_limit == 262144
    assert ep.local is True
    assert ep.supports == ("chat", "stream", "tools")


def test_env_override(tmp_path, monkeypatch):
    flags = make_yaml(tmp_path / "flags.yaml", {"model_registry": "on"})
    cfg = make_yaml(tmp_path / "models.yaml", {
        "MODEL_ENDPOINT": "rapid-mlx-local",
        "endpoints": {
            "rapid-mlx-local": {
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "qwen3.6-35b-4bit",
                "local": True,
            },
            "custom-cloud": {
                "base_url": "https://api.openai.com/v1",
                "model": "gpt-4o",
                "api_key_env": "CUSTOM_KEY",
                "local": False,
            },
        }
    })
    monkeypatch.setenv("MODEL_ENDPOINT", "custom-cloud")
    monkeypatch.setenv("CUSTOM_KEY", "secret-token")

    # When killswitch is off, custom-cloud resolves
    caps = make_yaml(tmp_path / "caps.yaml", {"kill_switch": "off"})
    kill_file = str(tmp_path / "NO_KILL")
    ep = resolve(config_path=cfg, flags_path=flags, caps_path=caps, kill_file=kill_file)
    assert ep.name == "custom-cloud"
    assert ep.base_url == "https://api.openai.com/v1"
    assert ep.model == "gpt-4o"
    assert ep.api_key == "secret-token"
    assert ep.local is False


def test_unknown_name_raises(tmp_path, monkeypatch):
    flags = make_yaml(tmp_path / "flags.yaml", {"model_registry": "on"})
    cfg = make_yaml(tmp_path / "models.yaml", {
        "MODEL_ENDPOINT": "rapid-mlx-local",
        "endpoints": {
            "rapid-mlx-local": {
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "qwen3.6-35b-4bit",
            }
        }
    })
    monkeypatch.setenv("MODEL_ENDPOINT", "does-not-exist")
    with pytest.raises(UnknownEndpointError):
        resolve(config_path=cfg, flags_path=flags)

    with pytest.raises(UnknownEndpointError):
        get_endpoint("nonexistent", config_path=cfg)


def test_endpoint_immutable():
    """#11: Endpoint instances are frozen and immutable."""
    with pytest.raises(dataclasses.FrozenInstanceError):
        DIRECT_ENDPOINT.base_url = "http://tampered:8000"
    with pytest.raises(dataclasses.FrozenInstanceError):
        DIRECT_ENDPOINT.name = "TAMPERED"


def test_missing_required_keys_raises_config_error(tmp_path):
    """#12: Missing base_url or model raises EndpointConfigError naming the missing key."""
    cfg_no_base = make_yaml(tmp_path / "no_base.yaml", {
        "endpoints": {
            "broken": {
                "model": "qwen3.6-35b-4bit",
            }
        }
    })
    with pytest.raises(EndpointConfigError, match="missing required key: 'base_url'"):
        get_endpoint("broken", config_path=cfg_no_base)

    cfg_no_model = make_yaml(tmp_path / "no_model.yaml", {
        "endpoints": {
            "broken": {
                "base_url": "http://127.0.0.1:8000/v1",
            }
        }
    })
    with pytest.raises(EndpointConfigError, match="missing required key: 'model'"):
        get_endpoint("broken", config_path=cfg_no_model)


def test_resolve_reads_registry_once(tmp_path, monkeypatch):
    """#13: resolve() reads the registry YAML only once."""
    flags = make_yaml(tmp_path / "flags.yaml", {"model_registry": "on"})
    cfg = make_yaml(tmp_path / "models.yaml", {
        "MODEL_ENDPOINT": "local-ep",
        "endpoints": {
            "local-ep": {
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "qwen3.6-35b-4bit",
                "local": True,
            }
        }
    })

    call_count = 0
    orig_load_registry = registry.load_registry

    def counting_load(path=None):
        nonlocal call_count
        call_count += 1
        return orig_load_registry(path)

    monkeypatch.setattr(registry, "load_registry", counting_load)
    ep = resolve(config_path=cfg, flags_path=flags)
    assert ep.name == "local-ep"
    assert call_count == 1


# -----------------------------------------------------------------------------
# Kill switch tests
# -----------------------------------------------------------------------------

def test_killswitch_refuses_non_local_and_returns_direct(tmp_path):
    flags = make_yaml(tmp_path / "flags.yaml", {"model_registry": "on", "kill_switch": "on"})
    cfg = make_yaml(tmp_path / "models.yaml", {
        "MODEL_ENDPOINT": "cloud-model",
        "endpoints": {
            "cloud-model": {
                "base_url": "https://api.cloud.example.com/v1",
                "model": "cloud-35b",
                "local": False,
            },
            "local-model": {
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "qwen3.6-35b-4bit",
                "local": True,
            },
        }
    })

    # Under kill switch, non-local is refused -> DIRECT returned
    ep = resolve(name="cloud-model", config_path=cfg, flags_path=flags)
    assert ep == DIRECT_ENDPOINT
    assert ep.name == "DIRECT"
    assert ep.base_url == "http://localhost:8000/v1"

    # Under kill switch, a local endpoint is NOT refused
    ep_local = resolve(name="local-model", config_path=cfg, flags_path=flags)
    assert ep_local.name == "local-model"
    assert ep_local.local is True

    # State KILL file also engages kill switch
    flags_off = make_yaml(tmp_path / "flags_off.yaml", {"model_registry": "on", "kill_switch": "off"})
    kill_file = tmp_path / "KILL"
    kill_file.write_text("kill")
    ep_killed = resolve(name="cloud-model", config_path=cfg, flags_path=flags_off, kill_file=str(kill_file))
    assert ep_killed == DIRECT_ENDPOINT


def test_killswitch_refuses_fake_local_with_remote_url(tmp_path):
    """Defensive check: entry claiming local: true with remote base_url is refused under kill switch."""
    flags = make_yaml(tmp_path / "flags.yaml", {"model_registry": "on", "kill_switch": "on"})
    cfg = make_yaml(tmp_path / "models.yaml", {
        "MODEL_ENDPOINT": "fake-local",
        "endpoints": {
            "fake-local": {
                "base_url": "https://api.remote.com/v1",
                "model": "remote-qwen",
                "local": True,  # Claims to be local, but base_url is remote
            }
        }
    })
    ep = resolve(name="fake-local", config_path=cfg, flags_path=flags)
    assert ep == DIRECT_ENDPOINT
    assert ep.name == "DIRECT"


# -----------------------------------------------------------------------------
# Minimal OpenAI-compatible client tests (stdlib urllib, mocked)
# -----------------------------------------------------------------------------

class MockHTTPResponse:
    def __init__(self, data: bytes, lines: list[bytes] | None = None):
        self._data = data
        self._lines = lines or [data]
        self._idx = 0

    def read(self) -> bytes:
        return self._data

    def __iter__(self):
        return iter(self._lines)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass


def test_client_models(monkeypatch):
    ep = Endpoint(
        name="test-endpoint",
        base_url="http://127.0.0.1:8000/v1",
        model="qwen3.6-35b-4bit",
        local=True,
    )
    client = ModelClient(ep)

    recorded_req = []

    def mock_urlopen(req, timeout=None):
        recorded_req.append(req)
        body = json.dumps({
            "object": "list",
            "data": [
                {"id": "qwen3.6-35b-4bit", "object": "model"},
                {"id": "other-model", "object": "model"},
            ]
        }).encode("utf-8")
        return MockHTTPResponse(body)

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    res = client.models()
    assert recorded_req[0].get_full_url() == "http://127.0.0.1:8000/v1/models"
    assert recorded_req[0].get_method() == "GET"

    # Verify list behaviors (Finding 8: plain list of model id strings)
    assert isinstance(res, list)
    assert "qwen3.6-35b-4bit" in res
    assert "other-model" in res
    assert len(res) == 2
    assert list(res) == ["qwen3.6-35b-4bit", "other-model"]
    assert res.raw.get("object") == "list"


def test_client_chat(monkeypatch):
    ep = Endpoint(
        name="test-endpoint",
        base_url="http://127.0.0.1:8000/v1",
        model="qwen3.6-35b-4bit",
        local=True,
    )
    client = ModelClient(ep)

    recorded_req = []

    def mock_urlopen(req, timeout=None):
        recorded_req.append(req)
        body = json.dumps({
            "id": "chatcmpl-123",
            "choices": [{"message": {"role": "assistant", "content": "Hello world!"}}]
        }).encode("utf-8")
        return MockHTTPResponse(body)

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    res = client.chat(
        messages=[{"role": "user", "content": "Hi"}],
        max_tokens=16,
        chat_template_kwargs={"enable_thinking": False},
    )
    assert recorded_req[0].get_full_url() == "http://127.0.0.1:8000/v1/chat/completions"
    payload = json.loads(recorded_req[0].data.decode("utf-8"))
    assert payload["model"] == "qwen3.6-35b-4bit"
    assert payload["messages"] == [{"role": "user", "content": "Hi"}]
    assert payload["stream"] is False
    assert payload["max_tokens"] == 16
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert res["choices"][0]["message"]["content"] == "Hello world!"


def test_client_chat_with_stream_flag_routes_to_chat_stream(monkeypatch):
    """Finding 9: chat(stream=True) routes cleanly to chat_stream."""
    ep = Endpoint(
        name="test-endpoint",
        base_url="http://127.0.0.1:8000/v1",
        model="qwen3.6-35b-4bit",
        local=True,
    )
    client = ModelClient(ep)

    sse_lines = [
        b'data: {"id": "1", "choices": [{"delta": {"content": "Hello"}}]}\n',
        b'data: [DONE]\n',
    ]

    def mock_urlopen(req, timeout=None):
        return MockHTTPResponse(b"".join(sse_lines), lines=sse_lines)

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    chunks = list(client.chat(messages=[{"role": "user", "content": "Hi"}], stream=True))
    assert len(chunks) == 1
    assert chunks[0]["choices"][0]["delta"]["content"] == "Hello"


def test_client_chat_stream(monkeypatch):
    ep = Endpoint(
        name="test-endpoint",
        base_url="http://127.0.0.1:8000/v1",
        model="qwen3.6-35b-4bit",
        local=True,
    )
    client = ModelClient(ep)

    sse_lines = [
        b'data: {"id": "1", "choices": [{"delta": {"content": "Hello"}}]}\n',
        b'\n',
        b': ping comment\n',
        b'data: {"id": "2", "choices": [{"delta": {"content": " world"}}]}\n',
        b'data: [DONE]\n',
    ]

    def mock_urlopen(req, timeout=None):
        return MockHTTPResponse(b"".join(sse_lines), lines=sse_lines)

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    chunks = list(client.chat_stream(messages=[{"role": "user", "content": "Say hello"}]))
    assert len(chunks) == 2
    assert chunks[0]["choices"][0]["delta"]["content"] == "Hello"
    assert chunks[1]["choices"][0]["delta"]["content"] == " world"


# -----------------------------------------------------------------------------
# CLI tests: env | json | check-hermes (isolated via tmp files)
# -----------------------------------------------------------------------------

@pytest.fixture
def cli_isolated_env(tmp_path, monkeypatch):
    """Isolate CLI tests using temporary config, flags, and killswitch files."""
    cfg = make_yaml(tmp_path / "model-endpoints.yaml", {
        "MODEL_ENDPOINT": "rapid-mlx-local",
        "endpoints": {
            "rapid-mlx-local": {
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "qwen3.6-35b-4bit",
                "local": True,
                "supports": ["chat", "stream", "tools"],
            }
        }
    })
    flags = make_yaml(tmp_path / "factory-flags.yaml", {"model_registry": "off"})
    kill_file = tmp_path / "NO_KILL"
    cost_caps = make_yaml(tmp_path / "cost-caps.yaml", {"kill_switch": "off"})

    monkeypatch.setattr(registry, "CONFIG_PATH", cfg)
    monkeypatch.setattr(registry, "FLAGS_PATH", flags)
    monkeypatch.setattr("factory.s0.killswitch.KILL_FILE", str(kill_file))
    monkeypatch.setattr("factory.s0.killswitch.COST_CAPS", cost_caps)

    return {"cfg": cfg, "flags": flags, "tmp_path": tmp_path}


def test_cli_env_flag_off(cli_isolated_env, capsys):
    """When flag is off, prints MODEL_ENDPOINT_NAME=DIRECT and omits MODEL_ENDPOINT."""
    rc = cli.main(["env"])
    assert rc == 0
    out = capsys.readouterr().out
    lines = dict(line.split("=", 1) for line in out.strip().splitlines())
    assert lines["MODEL_ENDPOINT_NAME"] == "DIRECT"
    assert lines["MODEL_BASE_URL"] == "http://localhost:8000/v1"
    assert lines["MODEL_NAME"] == "mlx-community/Inkling-2-Mini-4bit"
    # Finding 4: do not emit MODEL_ENDPOINT=DIRECT
    assert "MODEL_ENDPOINT" not in lines


def test_cli_env_flag_on(cli_isolated_env, monkeypatch, capsys):
    """When flag is on, emits MODEL_ENDPOINT_NAME and MODEL_ENDPOINT."""
    flags_on = make_yaml(cli_isolated_env["tmp_path"] / "flags_on.yaml", {"model_registry": "on"})
    monkeypatch.setattr(registry, "FLAGS_PATH", flags_on)

    rc = cli.main(["env"])
    assert rc == 0
    out = capsys.readouterr().out
    lines = dict(line.split("=", 1) for line in out.strip().splitlines())
    assert lines["MODEL_ENDPOINT_NAME"] == "rapid-mlx-local"
    assert lines["MODEL_ENDPOINT"] == "rapid-mlx-local"
    assert lines["MODEL_BASE_URL"] == "http://127.0.0.1:8000/v1"


def test_cli_json(cli_isolated_env, capsys):
    rc = cli.main(["json"])
    assert rc == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["name"] == "DIRECT"
    assert data["base_url"] == "http://localhost:8000/v1"
    assert data["model"] == "mlx-community/Inkling-2-Mini-4bit"


def test_cli_check_hermes_match(cli_isolated_env, capsys):
    # Flag off -> resolve() returns DIRECT (http://localhost:8000/v1)
    # Hermes config with 127.0.0.1:8000/v1 should match because localhost == 127.0.0.1
    hermes_cfg = make_yaml(cli_isolated_env["tmp_path"] / "hermes_config.yaml", {
        "model": {
            "base_url": "http://127.0.0.1:8000/v1",
            "default": "qwen3.6-35b-4bit",
        }
    })
    rc = cli.main(["check-hermes", hermes_cfg])
    assert rc == 0
    out = capsys.readouterr().out
    assert "OK:" in out


def test_cli_check_hermes_drift(cli_isolated_env, capsys):
    hermes_cfg = make_yaml(cli_isolated_env["tmp_path"] / "hermes_config.yaml", {
        "model": {
            "base_url": "http://127.0.0.1:9000/v1",
            "default": "qwen3.6-35b-4bit",
        }
    })
    rc = cli.main(["check-hermes", hermes_cfg])
    assert rc == 2
    err = capsys.readouterr().err
    assert "DRIFT:" in err


def test_cli_check_hermes_missing_file(cli_isolated_env, capsys):
    rc = cli.main(["check-hermes", str(cli_isolated_env["tmp_path"] / "missing.yaml")])
    assert rc == 2
    err = capsys.readouterr().err
    assert "Error:" in err


def test_cli_check_hermes_no_args(capsys):
    rc = cli.main(["check-hermes"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "requires path" in err


def test_cli_check_hermes_model_section_as_string(cli_isolated_env, capsys):
    """Finding 5: when model section is a string, exit 2 without traceback."""
    hermes_cfg = make_yaml(cli_isolated_env["tmp_path"] / "hermes_invalid_model.yaml", {
        "model": "qwen3.6-35b-4bit"
    })
    rc = cli.main(["check-hermes", hermes_cfg])
    assert rc == 2
    err = capsys.readouterr().err
    assert "missing or invalid 'model' section" in err


def test_cli_check_hermes_unknown_endpoint_exits_2(cli_isolated_env, monkeypatch, capsys):
    """Finding 5: when resolve() raises UnknownEndpointError, exit 2 without traceback."""
    flags_on = make_yaml(cli_isolated_env["tmp_path"] / "flags_on.yaml", {"model_registry": "on"})
    monkeypatch.setattr(registry, "FLAGS_PATH", flags_on)
    monkeypatch.setenv("MODEL_ENDPOINT", "unknown-endpoint-name")

    hermes_cfg = make_yaml(cli_isolated_env["tmp_path"] / "hermes_config.yaml", {
        "model": {
            "base_url": "http://127.0.0.1:8000/v1",
        }
    })
    rc = cli.main(["check-hermes", hermes_cfg])
    assert rc == 2
    err = capsys.readouterr().err
    assert "Error resolving model endpoint:" in err


def test_cli_unknown_subcmd(capsys):
    rc = cli.main(["badcmd"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "Unknown subcommand" in err


# -----------------------------------------------------------------------------
# Default local model id tracks what the loopback server serves
# -----------------------------------------------------------------------------

SERVED_LOCAL_MODEL = "mlx-community/Inkling-2-Mini-4bit"


def _served_by_loopback(base_url):
    """Resolve the served model for *base_url* from a faked /v1/models listing (no network)."""
    from factory.model import served

    assert is_loopback_url(base_url)
    return served.resolve_served_model(
        base_url, env={},
        fetch=lambda url: [served.Listed(SERVED_LOCAL_MODEL, 65536, True)],
    ).model_id


def test_repo_registry_default_matches_served_model():
    reg = load_registry()  # the repo's config/model-endpoints.yaml
    ep = get_endpoint(reg["MODEL_ENDPOINT"], registry_data=reg)
    assert ep.local is True
    assert ep.model == SERVED_LOCAL_MODEL
    assert ep.model == _served_by_loopback(ep.base_url)


def test_direct_endpoint_default_matches_served_model():
    assert DIRECT_ENDPOINT.model == SERVED_LOCAL_MODEL
    assert DIRECT_ENDPOINT.model == _served_by_loopback(DIRECT_ENDPOINT.base_url)
