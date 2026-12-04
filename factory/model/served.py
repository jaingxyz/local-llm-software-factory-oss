"""Served model id + context window for the local Rapid-MLX server (factory-119).

One place that answers "which model does :8000 serve, and with what window?" for both the
Strands session (factory/engine/strands_session.py) and the Hermes builder profile install
(factory/runner/hermes_builder.py). Resolution order:

1. ``FACTORY_MODEL_ID`` (+ optional ``FACTORY_MODEL_CONTEXT``): the single documented setting
   for a non-default model (docs/SETUP.md §3.2). Nothing is fetched.
2. ``GET <base_url>/models`` on a loopback URL only. When the default 35B model is listed
   (as ``qwen3.6-35b-4bit`` or its repo id) its window stays 131072. Otherwise the served model
   (an entry marked loaded, else the first) is used, with the window the server reports
   (``context_length`` / ``max_model_len`` / ``max_context_length``), else ``MIN_CONTEXT``.
3. Server unreachable or an unusable answer: the ``model`` and ``context_limit`` of
   ``rapid-mlx-local`` in config/model-endpoints.yaml.

No feature flag changes; non-loopback URLs are never fetched.

factory-128: ``runtime_version`` names the server software behind the loopback URL (e.g.
``rapid-mlx-1.1.3``) for the per-round model record (factory/model/round_record.py).
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, List, Optional

from factory.model.registry import DIRECT_LOOPBACK_URL, is_loopback_url

# Fallback only if config/model-endpoints.yaml cannot be read.
_FALLBACK_MODEL = "qwen3.6-35b-4bit"
_FALLBACK_CONTEXT = 131072
# Hermes refuses a window below 64K (factory-117); a small model must be served with
# --context-length >= 65536.
MIN_CONTEXT = 65536
ENV_MODEL = "FACTORY_MODEL_ID"
ENV_CONTEXT = "FACTORY_MODEL_CONTEXT"
ENDPOINT_NAME = "rapid-mlx-local"
_VERSION_KEYS = ("revision", "model_version", "version")
_CONTEXT_KEYS = ("context_length", "max_model_len", "maxModelLen", "max_context_length")
# Ids end up in YAML (builder profile): plain model names or paths only (no spaces, quotes,
# colons-with-space or newlines).
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9/][A-Za-z0-9._:/@+~-]{0,511}$")
# A promoted LoRA fused copy (ops/tuning/serve-lib.sh); keep the configured host window.
_ADAPTER_RE = re.compile(r"adapter-\d{8}-\d")


def configured_served_default() -> tuple[str, int]:
    """``(model, context_limit)`` of the :8000 endpoint in config/model-endpoints.yaml."""
    try:
        from factory.model.registry import UnknownEndpointError, get_endpoint

        ep = get_endpoint(ENDPOINT_NAME)
        mid = (ep.model or "").strip() or _FALLBACK_MODEL
        ctx = int(ep.context_limit) if ep.context_limit else _FALLBACK_CONTEXT
        # A known installer choice carries the window that model is actually served with
        # (Inkling 65536), which may be tighter than a leftover context_limit in the yaml.
        for _token, (cid, cctx) in MODEL_CHOICES.items():
            if _ids_match(mid, cid):
                ctx = cctx
                break
        if ctx < MIN_CONTEXT:
            ctx = MIN_CONTEXT
        return mid, ctx
    except Exception:  # noqa: BLE001 -- missing yaml, bad entry: last-resort constants
        return _FALLBACK_MODEL, _FALLBACK_CONTEXT


def default_model() -> str:
    return configured_served_default()[0]


def default_context() -> int:
    return configured_served_default()[1]


def _id_keys(model_id: str) -> set:
    raw = model_id.strip().lower()
    if not raw:
        return set()
    base = raw.rsplit("/", 1)[-1]
    # qwen3.6-35b-a3b-4bit and qwen3.6-35b-4bit are the same served model
    compact = re.sub(r"-(?:a\d+b|mlx|hf)(?=-|$)", "", base)
    return {raw, base, compact}


def _ids_match(a: Optional[str], b: Optional[str]) -> bool:
    return bool(a and b and (_id_keys(a) & _id_keys(b)))


def is_default_model(model_id: Optional[str]) -> bool:
    """True when *model_id* names the configured :8000 model (repo id, short alias,
    ``serve_model`` / ``base_aliases`` in config/lora.yaml) or a fused LoRA adapter id."""
    if not model_id:
        return False
    if _ADAPTER_RE.search(model_id):
        return True
    keys = _id_keys(default_model())
    try:
        from factory.tuning import lora_config

        cfg = lora_config.load_config()
        extras = [cfg.get("serve_model"), cfg.get("base_model")]
        extras.extend(cfg.get("base_aliases") or [])
        try:
            extras.append(lora_config.resolve_base_model(cfg=cfg).id)
        except Exception:
            pass
        for a in extras:
            if a:
                keys |= _id_keys(str(a))
    except Exception:  # noqa: BLE001 -- LoRA config is optional for this probe
        pass
    return bool(keys & _id_keys(model_id))


def launchagent_for_model(model_id: Optional[str] = None) -> str:
    """LaunchAgent label that should serve *model_id* on :8000.

    A known installer choice (``MODEL_CHOICES``) has a fixed label; otherwise the
    host's ``serve_launchagent_label`` in config/lora.yaml is used.
    """
    if model_id:
        for token, (mid, _ctx) in MODEL_CHOICES.items():
            if _ids_match(model_id, mid):
                return CHOICE_LAUNCHAGENT.get(token, "com.example.rapidmlx")
    try:
        from factory.tuning import lora_config

        label = (lora_config.load_config().get("serve_launchagent_label") or "").strip()
        if label:
            return label
    except Exception:  # noqa: BLE001
        pass
    return "com.example.rapidmlx-inkling"


def launchagent_launcher(label: str) -> tuple[str, str]:
    """(binary basename, serve log name) for a Rapid-MLX LaunchAgent label."""
    if label.endswith("-inkling"):
        return "rapid-mlx-inkling", "serve-inkling.log"
    return "rapid-mlx", "serve.log"


def __getattr__(name: str):
    if name == "DEFAULT_MODEL":
        return default_model()
    if name == "DEFAULT_CONTEXT":
        return default_context()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass(frozen=True)
class ServedModel:
    model_id: str
    context_length: int
    source: str  # env | server | default

    @property
    def is_default(self) -> bool:
        return is_default_model(self.model_id)


@dataclass(frozen=True)
class Listed:
    model_id: str
    context_length: Optional[int]
    loaded: bool
    version: Optional[str] = None  # factory-128: a revision/version the server reports, if any


def _as_context(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_SAFE_ID_RE.match(value))


def parse_models(data: Any) -> List[Listed]:
    """Entries of an OpenAI-style ``{"data": [{"id": ...}]}`` or ``{"models": [{"slug": ...}]}``
    /v1/models answer. Entries without a plain model id are dropped."""
    if not isinstance(data, dict):
        return []
    out: List[Listed] = []
    for key, id_key in (("data", "id"), ("models", "slug")):
        items = data.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or not _valid_id(item.get(id_key)):
                continue
            ctx = next((c for c in (_as_context(item.get(k)) for k in _CONTEXT_KEYS) if c), None)
            status = str(item.get("status") or "").lower()
            loaded = item.get("loaded") is True or status in ("loaded", "ready", "active")
            ver = next((str(item[k]) for k in _VERSION_KEYS
                        if isinstance(item.get(k), (str, int)) and str(item[k]).strip()), None)
            out.append(Listed(item[id_key], ctx, loaded, ver))
        if out:
            break
    return out


def fetch_models(base_url: str = DIRECT_LOOPBACK_URL, timeout: float = 2.0,
                 opener: Optional[Callable[..., Any]] = None,
                 user_agent: str = "factory-served-model") -> List[Listed]:
    """GET <base_url>/models (loopback only). Any error -> []."""
    if not is_loopback_url(base_url):
        return []
    import urllib.request
    url = f"{base_url.rstrip('/')}/models"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": user_agent})
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
            return parse_models(json.loads(resp.read().decode("utf-8")))
    except Exception:
        return []


def pick_served(listed: List[Listed]) -> Optional[Listed]:
    """The default model when listed, else an entry marked loaded, else the first."""
    if not listed:
        return None
    for entry in listed:
        if is_default_model(entry.model_id):
            return entry
    return next((e for e in listed if e.loaded), listed[0])


def env_override(env: Optional[dict] = None) -> Optional[ServedModel]:
    """FACTORY_MODEL_ID [+ FACTORY_MODEL_CONTEXT], or None. Raises ValueError on a bad value."""
    env = os.environ if env is None else env
    model_id = (env.get(ENV_MODEL) or "").strip()
    raw_ctx = (env.get(ENV_CONTEXT) or "").strip()
    if not model_id:
        if raw_ctx:
            raise ValueError(f"{ENV_CONTEXT} is set but {ENV_MODEL} is not")
        return None
    if not _valid_id(model_id):
        raise ValueError(f"{ENV_MODEL} is not a plain model id: {model_id!r}")
    if raw_ctx:
        ctx = _as_context(raw_ctx)
        if ctx is None or ctx < MIN_CONTEXT:
            raise ValueError(f"{ENV_CONTEXT} must be an integer >= {MIN_CONTEXT}, got {raw_ctx!r}")
    else:
        ctx = context_for_model_id(model_id)
    return ServedModel(model_id, ctx, "env")


def resolve_served_model(base_url: str = DIRECT_LOOPBACK_URL, env: Optional[dict] = None,
                         fetch: Optional[Callable[[str], List[Listed]]] = None) -> ServedModel:
    """FACTORY_MODEL_ID, else what the loopback server serves, else the configured endpoint."""
    override = env_override(env)
    if override is not None:
        return override
    entry = pick_served((fetch or fetch_models)(base_url))
    if entry is None:
        mid, ctx = configured_served_default()
        return ServedModel(mid, ctx, "default")
    if is_default_model(entry.model_id):
        # The configured host model keeps its config window whatever the server reports.
        return ServedModel(entry.model_id, default_context(), "server")
    ctx = entry.context_length if entry.context_length and entry.context_length >= MIN_CONTEXT \
        else MIN_CONTEXT
    return ServedModel(entry.model_id, ctx, "server")


# factory-130: model choices offered by ops/install.sh (--model / FACTORY_MODEL_CHOICE), as
# documented in docs/SETUP.md §3.1–3.2. The installer looks the id and window up here
# (python -m factory.model.served choice <token>) instead of copying them into shell.
MODEL_CHOICES = {
    "qwen35b": ("qwen3.6-35b-4bit", 131072),
    "inkling2mini": ("mlx-community/Inkling-2-Mini-4bit", MIN_CONTEXT),
    "small": ("qwen3.5-4b-4bit", MIN_CONTEXT),
}

# Label used when the installer is asked to create the :8000 agent for a choice.
CHOICE_LAUNCHAGENT = {
    "qwen35b": "com.example.rapidmlx",
    "inkling2mini": "com.example.rapidmlx-inkling",
    "small": "com.example.rapidmlx",
}


def default_choice() -> str:
    """Installer token for the configured :8000 model, else ``qwen35b``."""
    mid, _ = configured_served_default()
    for token, (cid, _ctx) in MODEL_CHOICES.items():
        if _ids_match(mid, cid):
            return token
    return "qwen35b"


def context_for_model_id(model_id: str) -> int:
    """Window for an explicit model id: a known installer choice, else the configured
    host window, else MIN_CONTEXT. Choice wins so Qwen keeps 131072 and Inkling 65536
    even when aliases also count as the host default."""
    for _token, (mid, ctx) in MODEL_CHOICES.items():
        if _ids_match(model_id, mid):
            return ctx
    if is_default_model(model_id):
        return default_context()
    return MIN_CONTEXT


def model_for_choice(choice: Optional[str]) -> ServedModel:
    """Id and window for an installer choice token (empty => the configured host model).
    Raises ValueError on an unknown token."""
    token = (choice or "").strip() or default_choice()
    if token not in MODEL_CHOICES:
        raise ValueError(f"unknown model choice {token!r} "
                         f"(expected one of: {', '.join(MODEL_CHOICES)})")
    model_id, ctx = MODEL_CHOICES[token]
    return ServedModel(model_id, ctx, "choice")


ENV_RUNTIME = "FACTORY_RUNTIME_VERSION"
# Rapid-MLX installs live in versioned dirs (~/.rapid-mlx-1.1.3); the listening process's
# command line or RAPID_MLX_BIN names that dir.
_RUNTIME_RE = re.compile(r"rapid[-_]mlx[-_/ ]v?(\d+(?:\.\d+)+)", re.I)


def runtime_from_text(text: Optional[str]) -> Optional[str]:
    """``rapid-mlx-X.Y.Z`` from a path or command line naming a versioned install, else None."""
    m = _RUNTIME_RE.search(text or "")
    return f"rapid-mlx-{m.group(1)}" if m else None


def _listener_cmdline(port: int) -> str:
    """Command line of the process listening on loopback *port* (read-only lsof + ps)."""
    import subprocess
    pids = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                          capture_output=True, text=True, timeout=3).stdout.split()
    if not pids:
        return ""
    return subprocess.run(["ps", "-o", "command=", "-p", pids[0]],
                          capture_output=True, text=True, timeout=3).stdout


def runtime_version(base_url: str = DIRECT_LOOPBACK_URL, env: Optional[dict] = None,
                    cmdline: Optional[Callable[[int], str]] = None) -> str:
    """``FACTORY_RUNTIME_VERSION``, else ``rapid-mlx-X.Y.Z`` from the command line of the process
    listening on the loopback port, else from ``RAPID_MLX_BIN``, else ``unknown``. Never raises."""
    env = os.environ if env is None else env
    override = (env.get(ENV_RUNTIME) or "").strip()
    if override:
        return override
    if not is_loopback_url(base_url):
        return "unknown"
    try:
        from urllib.parse import urlparse
        port = urlparse(base_url).port or 80
        found = runtime_from_text((cmdline or _listener_cmdline)(port))
    except Exception:
        found = None
    return found or runtime_from_text(env.get("RAPID_MLX_BIN")) or "unknown"


def main(argv: Optional[List[str]] = None) -> int:
    """``choice <token>``: print ``<model id> <context>`` for an installer choice (factory-130).
    Exit 2 with a message on stderr for a bad call or an unknown token."""
    import sys
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or args[0] != "choice":
        print("usage: python -m factory.model.served choice <" + "|".join(MODEL_CHOICES) + ">",
              file=sys.stderr)
        return 2
    try:
        model = model_for_choice(args[1])
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"{model.model_id} {model.context_length}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
