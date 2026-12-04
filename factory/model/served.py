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
3. Server unreachable or an unusable answer: the default ``qwen3.6-35b-4bit`` / 131072
   (config/model-endpoints.yaml, factory-103).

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

DEFAULT_MODEL = "qwen3.6-35b-4bit"
DEFAULT_CONTEXT = 131072
# Hermes refuses a window below 64K (factory-117); a small model must be served with
# --context-length >= 65536.
MIN_CONTEXT = 65536
ENV_MODEL = "FACTORY_MODEL_ID"
ENV_CONTEXT = "FACTORY_MODEL_CONTEXT"
_VERSION_KEYS = ("revision", "model_version", "version")
_CONTEXT_KEYS = ("context_length", "max_model_len", "maxModelLen", "max_context_length")
# Ids end up in YAML (builder profile): plain model names or paths only (no spaces, quotes,
# colons-with-space or newlines).
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9/][A-Za-z0-9._:/@+~-]{0,511}$")
# Served ids that are the default 35B model under another name (the alias, or the Hugging Face
# repo id Rapid-MLX may report, e.g. mlx-community/Qwen3.6-35B-A3B-4bit), or a promoted LoRA
# adapter of it (ops/tuning/serve-lib.sh serves the fused copy, id contains adapter-YYYYMMDD-N).
_DEFAULT_RE = re.compile(r"^(?:[\w.-]+/)?qwen3\.6-35b(?:-a3b)?(?:-mlx)?-4bit$", re.I)
_ADAPTER_RE = re.compile(r"adapter-\d{8}-\d")


def is_default_model(model_id: Optional[str]) -> bool:
    """True when *model_id* names the reference 35B model: alias, served repo id, or a fused
    LoRA adapter of it. Those keep today's id/window everywhere (factory-119 changes nothing
    on the reference host)."""
    return bool(_DEFAULT_RE.match(model_id or "") or _ADAPTER_RE.search(model_id or ""))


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
        ctx = DEFAULT_CONTEXT if is_default_model(model_id) else MIN_CONTEXT
    return ServedModel(model_id, ctx, "env")


def resolve_served_model(base_url: str = DIRECT_LOOPBACK_URL, env: Optional[dict] = None,
                         fetch: Optional[Callable[[str], List[Listed]]] = None) -> ServedModel:
    """FACTORY_MODEL_ID, else what the loopback server serves, else the 35B default."""
    override = env_override(env)
    if override is not None:
        return override
    entry = pick_served((fetch or fetch_models)(base_url))
    if entry is None:
        return ServedModel(DEFAULT_MODEL, DEFAULT_CONTEXT, "default")
    if is_default_model(entry.model_id):
        # The 35B model keeps today's window (factory-103) whatever the server reports.
        return ServedModel(entry.model_id, DEFAULT_CONTEXT, "server")
    ctx = entry.context_length if entry.context_length and entry.context_length >= MIN_CONTEXT \
        else MIN_CONTEXT
    return ServedModel(entry.model_id, ctx, "server")


# factory-130: model choices offered by ops/install.sh (--model / FACTORY_MODEL_CHOICE), as
# documented in docs/SETUP.md §3.1–3.2. The installer looks the id and window up here
# (python -m factory.model.served choice <token>) instead of copying them into shell.
DEFAULT_CHOICE = "qwen35b"
MODEL_CHOICES = {
    "qwen35b": (DEFAULT_MODEL, DEFAULT_CONTEXT),
    "inkling2mini": ("mlx-community/Inkling-2-Mini-4bit", MIN_CONTEXT),
    "small": ("qwen3.5-4b-4bit", MIN_CONTEXT),
}


def model_for_choice(choice: Optional[str]) -> ServedModel:
    """Id and window for an installer choice token (empty => the 35B default).
    Raises ValueError on an unknown token."""
    token = (choice or "").strip() or DEFAULT_CHOICE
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
