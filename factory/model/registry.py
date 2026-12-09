"""Model endpoint registry (plan v3 step S1).

Provides endpoint indirection for models used in the factory and Hermes.
When feature flag `model_registry` in config/factory-flags.yaml is off, returns
the DIRECT endpoint (http://localhost:8000/v1). When on, resolves the endpoint
named by environment variable MODEL_ENDPOINT, or the default in config/model-endpoints.yaml.
Under kill switch engagement (factory.s0.killswitch.is_killed), non-local endpoints
are refused and DIRECT is returned.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import os
from typing import Any, Iterator
import urllib.parse
import urllib.request
import yaml

from factory.flags import get_flag, REPO_ROOT
from factory.s0 import killswitch

CONFIG_PATH = os.path.join(REPO_ROOT, "config", "model-endpoints.yaml")
FLAGS_PATH = os.path.join(REPO_ROOT, "config", "factory-flags.yaml")


class UnknownEndpointError(KeyError):
    """Raised when an unknown endpoint name is requested."""
    pass


class EndpointConfigError(UnknownEndpointError):
    """Raised when an endpoint configuration entry is missing required fields."""
    pass


class NonLocalEndpointError(ValueError):
    """Raised when an engine that must stay local resolves a non-local endpoint."""
    pass


def is_loopback_url(url: str | None) -> bool:
    """Check defensively whether a URL points to a loopback host."""
    if not url:
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname
        if not host:
            return False
        if host == "localhost":
            return True
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class Endpoint:
    name: str
    base_url: str
    model: str
    api_key_env: str | None = None
    context_limit: int = 262144
    local: bool = True
    supports: tuple[str, ...] = ("chat", "stream", "tools")

    def __post_init__(self) -> None:
        if not isinstance(self.supports, tuple):
            object.__setattr__(self, "supports", tuple(self.supports))

    @property
    def api_key(self) -> str | None:
        if self.api_key_env:
            return os.environ.get(self.api_key_env)
        return None

    def client(self, timeout: float = 60.0, api_key: str | None = None) -> ModelClient:
        return ModelClient(self, timeout=timeout, api_key=api_key)


DIRECT_ENDPOINT = Endpoint(
    name="DIRECT",
    base_url="http://localhost:8000/v1",
    model="mlx-community/Inkling-2-Mini-4bit",
    api_key_env=None,
    context_limit=262144,
    local=True,
    supports=("chat", "stream", "tools"),
)


# IPv4 loopback form of DIRECT.  Engines that historically pinned 127.0.0.1
# (the Strands session) keep using it with the flag off, so off => unchanged.
DIRECT_LOOPBACK_URL = "http://127.0.0.1:8000/v1"


def is_class_p(data_class: str | None) -> bool:
    """True when *data_class* names class P (personal data)."""
    return str(data_class or "").strip().lower() in ("p", "class-p", "class_p")


def load_registry(config_path: str | None = None) -> dict[str, Any]:
    path = config_path or CONFIG_PATH
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data if isinstance(data, dict) else {}


def get_endpoint(
    name: str,
    config_path: str | None = None,
    registry_data: dict[str, Any] | None = None,
) -> Endpoint:
    data = registry_data if registry_data is not None else load_registry(config_path)
    endpoints = data.get("endpoints", {})
    if name not in endpoints:
        raise UnknownEndpointError(f"Unknown model endpoint: {name!r}")
    entry = endpoints[name]
    if not isinstance(entry, dict):
        raise EndpointConfigError(f"Endpoint {name!r} entry must be a dictionary")
    for key in ("base_url", "model"):
        if key not in entry:
            raise EndpointConfigError(f"Endpoint {name!r} missing required key: {key!r}")
    return Endpoint(
        name=name,
        base_url=entry["base_url"],
        model=entry["model"],
        api_key_env=entry.get("api_key_env"),
        context_limit=int(entry.get("context_limit", 262144)),
        local=bool(entry.get("local", False)),
        supports=tuple(entry.get("supports", ["chat", "stream", "tools"])),
    )


def resolve(
    name: str | None = None,
    config_path: str | None = None,
    flags_path: str | None = None,
    caps_path: str | None = None,
    kill_file: str | None = None,
) -> Endpoint:
    """Resolve active model endpoint according to feature flag, env, and killswitch."""
    flags_file = flags_path or FLAGS_PATH
    cfg_file = config_path or CONFIG_PATH

    flag = get_flag("model_registry", default="off", path=flags_file)
    if flag != "on":
        return DIRECT_ENDPOINT

    data = load_registry(cfg_file)
    target_name = name or os.environ.get("MODEL_ENDPOINT") or data.get("MODEL_ENDPOINT")

    if not target_name:
        raise UnknownEndpointError("Unknown model endpoint: None")

    endpoint = get_endpoint(target_name, config_path=cfg_file, registry_data=data)

    # Under kill switch, refuse any endpoint that is not truly local and loopback
    is_safe_local = endpoint.local and is_loopback_url(endpoint.base_url)
    if not is_safe_local and killswitch.is_killed(
        flags_path=flags_file, caps_path=caps_path, kill_file=kill_file
    ):
        return DIRECT_ENDPOINT

    return endpoint


def resolve_for_engine(
    data_class: str | None = None,
    loopback_only: bool = False,
    **resolve_kwargs: Any,
) -> Endpoint:
    """Resolve the endpoint for a coding engine, enforcing locality.

    Registry errors (unknown name, malformed entry) propagate.  Class P
    always requires a local loopback endpoint; *loopback_only* engines
    (Strands) require a loopback host for every class.  Raises
    NonLocalEndpointError instead of silently falling back.
    """
    endpoint = resolve(**resolve_kwargs)
    loopback = is_loopback_url(endpoint.base_url)
    if is_class_p(data_class) and not (endpoint.local and loopback):
        raise NonLocalEndpointError(
            f"Class P requires a local loopback endpoint; "
            f"{endpoint.name!r} resolves to {endpoint.base_url!r}"
        )
    if loopback_only and not loopback:
        raise NonLocalEndpointError(
            f"Endpoint {endpoint.name!r} ({endpoint.base_url!r}) is not loopback; "
            "this engine only calls local models"
        )
    return endpoint


class ModelsResponse(list):
    """List of model ID strings with access to raw payload if present."""
    def __init__(self, raw: dict | list | None = None):
        self.raw: dict[str, Any] = raw if isinstance(raw, dict) else {}
        ids: list[str] = []
        if isinstance(raw, dict):
            data = raw.get("data")
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and "id" in item:
                        ids.append(str(item["id"]))
                    elif isinstance(item, str):
                        ids.append(item)
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict) and "id" in item:
                    ids.append(str(item["id"]))
                elif isinstance(item, str):
                    ids.append(item)
        super().__init__(ids)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, ModelsResponse):
            return super().__eq__(other) and self.raw == other.raw
        return super().__eq__(other)


class ModelClient:
    """Minimal stdlib (urllib) OpenAI-compatible client."""
    def __init__(
        self,
        endpoint: Endpoint | None = None,
        timeout: float = 60.0,
        api_key: str | None = None,
    ):
        self.endpoint = endpoint or resolve()
        self.timeout = timeout
        self.api_key = api_key

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {"Accept": "application/json"}
        key = self.api_key or self.endpoint.api_key
        if key:
            h["Authorization"] = f"Bearer {key}"
        if extra:
            h.update(extra)
        return h

    def models(self) -> ModelsResponse:
        url = f"{self.endpoint.base_url.rstrip('/')}/models"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL comes from local config or env, not request input
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = resp.read().decode("utf-8")
            data = json.loads(body)
        return ModelsResponse(data)

    def chat(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any] | Iterator[dict[str, Any]]:
        if stream or kwargs.get("stream"):
            kwargs_clean = {k: v for k, v in kwargs.items() if k != "stream"}
            return self.chat_stream(messages=messages, model=model, **kwargs_clean)

        url = f"{self.endpoint.base_url.rstrip('/')}/chat/completions"
        payload = {
            "model": model or self.endpoint.model,
            "messages": messages,
            "stream": False,
            **kwargs,
        }
        data = json.dumps(payload).encode("utf-8")
        headers = self._headers({"Content-Type": "application/json"})
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL comes from local config or env, not request input
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body)

    def chat_stream(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        **kwargs: Any,
    ) -> Iterator[dict[str, Any]]:
        url = f"{self.endpoint.base_url.rstrip('/')}/chat/completions"
        payload = {
            "model": model or self.endpoint.model,
            "messages": messages,
            "stream": True,
            **kwargs,
        }
        data = json.dumps(payload).encode("utf-8")
        headers = self._headers({"Content-Type": "application/json", "Accept": "text/event-stream"})
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL comes from local config or env, not request input
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8").strip()
                if not line:
                    continue
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        yield json.loads(data_str)
                    except json.JSONDecodeError:
                        continue


def get_client(endpoint: Endpoint | None = None, timeout: float = 60.0) -> ModelClient:
    return ModelClient(endpoint=endpoint, timeout=timeout)


def models() -> ModelsResponse:
    return ModelClient().models()


def chat(
    messages: list[dict[str, Any]],
    model: str | None = None,
    stream: bool = False,
    **kwargs: Any,
) -> dict[str, Any] | Iterator[dict[str, Any]]:
    return ModelClient().chat(messages=messages, model=model, stream=stream, **kwargs)


def chat_stream(
    messages: list[dict[str, Any]],
    model: str | None = None,
    **kwargs: Any,
) -> Iterator[dict[str, Any]]:
    return ModelClient().chat_stream(messages=messages, model=model, **kwargs)
