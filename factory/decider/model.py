"""S5 decider model layer (factory-52): config-driven d3 model, shadow only.

The heuristic ``decide()`` (factory/decider/decider.py) stays the source of the
hard rules and the eligible option set.  This module optionally asks a
System One decision model (default vLLM Semantic Router Decision 3.0
``vllm-sr/d3-flash``) for per-option probabilities over that eligible set and
records its pick in the shadow row.  It never changes live routing.

Everything about the model is config, not code (``config/decider.yaml``)::

    decider:
      model: vllm-sr/d3-flash          # or vllm-sr/d3-mini, vllm-sr/d3, any served id
      backend: vllm-metal              # vllm-metal | systemone | openai_compatible | heuristic
      endpoint: http://127.0.0.1:8020  # never :8000 (Qwen3.6-35B serves there)
      fallback_model: vllm-sr/d3-mini
      revision: null                   # optional pinned Hugging Face revision

Selection chain (``plan_models`` + ``model_shadow``), never raises:

1. ``backend: heuristic`` or an invalid config  -> heuristic ``decide()`` only.
2. Hard-rule / single-option decisions (class P, kill switch, nothing else
   eligible) -> heuristic (the model is not asked; nothing to choose).
3. For ``model`` then ``fallback_model``: a candidate is usable when the
   endpoint already serves it (it is resident) or the 43f ``headroom()``
   probe shows room for its footprint (``models`` sizes + margin).  Remote
   (non-loopback) endpoints skip the memory check.  The first usable
   candidate that answers with probabilities wins.
4. Otherwise -> heuristic ``decide()``.

The factory process never loads model weights itself (no transformers
``from_pretrained``): the model is served by vllm-metal (MLX backend) or a
pinned System One endpoint.  ``serve_command()`` prints the operator command;
official ``vllm-sr/*`` checkpoints need ``--trust-remote-code`` and should pin
``--revision``.  See docs/s5-decider.md.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from factory.decider.decider import Decision

__all__ = [
    "BACKENDS",
    "DEFAULT_ENDPOINT",
    "DEFAULT_FALLBACK_MODEL",
    "DEFAULT_MODEL",
    "DeciderModelConfig",
    "ModelShadow",
    "config_path_for",
    "hf_load_kwargs",
    "load_decider_config",
    "model_shadow",
    "plan_models",
    "serve_command",
]

DEFAULT_MODEL = "vllm-sr/d3-flash"
DEFAULT_FALLBACK_MODEL = "vllm-sr/d3-mini"
DEFAULT_BACKEND = "vllm-metal"
# Loopback, not :8000 (Qwen3.6-35B), :8001 (LoRA candidate) or :18000 (token proxy).
DEFAULT_ENDPOINT = "http://127.0.0.1:8020"
DEFAULT_TIMEOUT_SEC = 10.0
DEFAULT_HEADROOM_MARGIN_MB = 2048
BACKENDS = ("vllm-metal", "systemone", "openai_compatible", "heuristic")
_BACKEND_ALIASES = {
    "vllm_metal": "vllm-metal",
    "vllm-metal": "vllm-metal",
    "systemone": "systemone",
    "system_one": "systemone",
    "openai_compatible": "openai_compatible",
    "openai-compatible": "openai_compatible",
    "openai": "openai_compatible",
    "heuristic": "heuristic",
}
RESERVED_PORTS = (8000,)

# Resident-memory footprint (MB) used by the headroom gate.  d3-flash is the
# official checkpoint size (~16.8 GB).  The others are estimates: override them
# in config/decider.yaml (decider.models) once measured.
DEFAULT_MODEL_SIZES_MB: Dict[str, int] = {
    "vllm-sr/d3-flash": 16800,
    "vllm-sr/d3-mini": 5000,
    "vllm-sr/d3-nano": 2500,
    "vllm-sr/d3": 34000,
}


@dataclass(frozen=True)
class DeciderModelConfig:
    model: str = DEFAULT_MODEL
    backend: str = DEFAULT_BACKEND
    endpoint: str = DEFAULT_ENDPOINT
    fallback_model: Optional[str] = DEFAULT_FALLBACK_MODEL
    revision: Optional[str] = None
    timeout_sec: float = DEFAULT_TIMEOUT_SEC
    headroom_margin_mb: int = DEFAULT_HEADROOM_MARGIN_MB
    model_sizes_mb: Dict[str, int] = field(default_factory=lambda: dict(DEFAULT_MODEL_SIZES_MB))
    error: str = ""  # non-empty => config invalid, heuristic only

    def size_mb(self, model: str) -> Optional[int]:
        v = self.model_sizes_mb.get(model)
        return int(v) if isinstance(v, (int, float)) and v > 0 else None

    @property
    def is_loopback(self) -> bool:
        host = (urlparse(self.endpoint).hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1") or host.startswith("127.")

    def candidates(self) -> List[str]:
        out = [self.model]
        if self.fallback_model and self.fallback_model not in out:
            out.append(self.fallback_model)
        return [m for m in out if m]


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def config_path_for(flags_path: Optional[str]) -> str:
    """config/decider.yaml next to the flags file (default: the repo's config/)."""
    env = os.environ.get("FACTORY_DECIDER_CONFIG")
    if env:
        return env
    if flags_path:
        return os.path.join(os.path.dirname(os.path.abspath(flags_path)), "decider.yaml")
    from factory.flags import REPO_ROOT
    return os.path.join(REPO_ROOT, "config", "decider.yaml")


def _endpoint_port(endpoint: str) -> Optional[int]:
    try:
        u = urlparse(endpoint)
        if u.port is not None:
            return u.port
        return {"http": 80, "https": 443}.get(u.scheme)
    except ValueError:
        return None


def parse_decider_config(data: Any) -> DeciderModelConfig:
    """Build a config from the ``decider:`` mapping (or a whole file mapping)."""
    if isinstance(data, dict) and isinstance(data.get("decider"), dict):
        data = data["decider"]
    if not isinstance(data, dict):
        return DeciderModelConfig()
    errors: List[str] = []

    def _s(key: str, default: Optional[str]) -> Optional[str]:
        v = data.get(key, default)
        if v is None or v is False:
            return None if key in ("fallback_model", "revision") else default
        return str(v).strip() or default

    model = _s("model", DEFAULT_MODEL) or DEFAULT_MODEL
    raw_backend = (_s("backend", DEFAULT_BACKEND) or DEFAULT_BACKEND).lower()
    backend = _BACKEND_ALIASES.get(raw_backend)
    if backend is None:
        errors.append(f"unknown decider.backend {raw_backend!r} (allowed: {', '.join(BACKENDS)})")
        backend = "heuristic"
    endpoint = (_s("endpoint", DEFAULT_ENDPOINT) or DEFAULT_ENDPOINT).rstrip("/")
    u = urlparse(endpoint)
    if u.scheme not in ("http", "https") or not u.hostname:
        errors.append(f"decider.endpoint {endpoint!r} is not an http(s) URL")
    elif _endpoint_port(endpoint) in RESERVED_PORTS:
        errors.append(f"decider.endpoint {endpoint!r} uses reserved port 8000 (Qwen3.6-35B)")
    sizes = dict(DEFAULT_MODEL_SIZES_MB)
    extra = data.get("models")
    if isinstance(extra, dict):
        for k, v in extra.items():
            mb = v.get("size_mb") if isinstance(v, dict) else v
            try:
                sizes[str(k)] = int(mb)
            except (TypeError, ValueError):
                errors.append(f"decider.models[{k!r}] size is not an integer")
    try:
        timeout = float(data.get("timeout_sec", DEFAULT_TIMEOUT_SEC))
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_SEC
    try:
        margin = int(data.get("headroom_margin_mb", DEFAULT_HEADROOM_MARGIN_MB))
    except (TypeError, ValueError):
        margin = DEFAULT_HEADROOM_MARGIN_MB
    return DeciderModelConfig(
        model=model,
        backend=backend,
        endpoint=endpoint,
        fallback_model=_s("fallback_model", DEFAULT_FALLBACK_MODEL),
        revision=_s("revision", None),
        timeout_sec=max(0.1, timeout),
        headroom_margin_mb=max(0, margin),
        model_sizes_mb=sizes,
        error="; ".join(errors),
    )


def load_decider_config(path: Optional[str] = None, *, flags_path: Optional[str] = None
                        ) -> DeciderModelConfig:
    """Load config/decider.yaml; missing file => defaults; unreadable => heuristic only."""
    path = path or config_path_for(flags_path)
    try:
        with open(path, encoding="utf-8") as f:
            import yaml
            data = yaml.safe_load(f)
    except FileNotFoundError:
        return DeciderModelConfig()
    except Exception as exc:  # parse error: never crash the round
        return DeciderModelConfig(backend="heuristic", error=f"cannot load {path}: {exc}")
    return parse_decider_config(data or {})


# ---------------------------------------------------------------------------
# Serving helpers (operator side; the factory never loads weights in-process)
# ---------------------------------------------------------------------------

def _is_official_repo(model: str) -> bool:
    return model.startswith("vllm-sr/")


def hf_load_kwargs(cfg: DeciderModelConfig, model: Optional[str] = None) -> Dict[str, Any]:
    """kwargs any transformers-based loader of an official d3 repo must pass."""
    model = model or cfg.model
    kw: Dict[str, Any] = {}
    if _is_official_repo(model):
        kw["trust_remote_code"] = True
    if cfg.revision:
        kw["revision"] = cfg.revision
    return kw


def serve_command(cfg: DeciderModelConfig, model: Optional[str] = None) -> Tuple[Dict[str, str], List[str]]:
    """(env, argv) to serve ``model`` on the configured endpoint port.

    vllm-metal: ``VLLM_METAL_BACKEND=mlx vllm serve <model> --port <p>``.  Not
    ``vllm-sr serve`` (no Metal platform).  Other backends are served externally.
    """
    model = model or cfg.model
    port = _endpoint_port(cfg.endpoint) or 8020
    host = urlparse(cfg.endpoint).hostname or "127.0.0.1"
    if cfg.backend != "vllm-metal":
        raise ValueError(f"backend {cfg.backend!r} is served externally; no serve command")
    argv = ["vllm", "serve", model, "--host", host, "--port", str(port)]
    kw = hf_load_kwargs(cfg, model)
    if kw.get("trust_remote_code"):
        argv.append("--trust-remote-code")
    if kw.get("revision"):
        argv += ["--revision", str(kw["revision"])]
    return {"VLLM_METAL_BACKEND": "mlx"}, argv


# ---------------------------------------------------------------------------
# Headroom gate (reuses the 43f headroom() probe result)
# ---------------------------------------------------------------------------

def _free_mb(headroom: Any) -> Optional[int]:
    """MB below the wired limit, from a HeadroomResult / dict; None if unknown."""
    if headroom is None:
        return None
    get = (lambda k: headroom.get(k)) if isinstance(headroom, dict) else (lambda k: getattr(headroom, k, None))
    limit, wired = get("wired_limit_mb"), get("wired_mb")
    if not limit or wired is None:
        return None
    # headroom_from_probes() maps an unreadable vm_stat to wired_mb=0 with a reason.
    if "wired memory unknown" in str(get("reason") or ""):
        return None
    return int(limit) - int(wired)


def fits(cfg: DeciderModelConfig, model: str, headroom: Any) -> Tuple[bool, str]:
    """Is there room to load ``model`` next to what is already wired?"""
    size = cfg.size_mb(model)
    if size is None:
        return False, f"{model}: footprint unknown (set decider.models)"
    free = _free_mb(headroom)
    if free is None:
        return False, f"{model}: memory headroom unknown"
    need = size + cfg.headroom_margin_mb
    if free < need:
        return False, f"{model}: headroom {free}MB < {need}MB needed"
    return True, f"{model}: headroom {free}MB >= {need}MB needed"


def plan_models(cfg: DeciderModelConfig, headroom: Any, served: Optional[Sequence[str]]
                ) -> Tuple[List[str], List[str]]:
    """(usable candidates in order, reasons for skipped ones).  Pure."""
    usable: List[str] = []
    notes: List[str] = []
    served_set = set(served or ())
    for m in cfg.candidates():
        if m in served_set:
            usable.append(m)
            notes.append(f"{m}: already served")
        elif not cfg.is_loopback:
            usable.append(m)
            notes.append(f"{m}: remote endpoint (no local memory check)")
        else:
            ok, why = fits(cfg, m, headroom)
            notes.append(why)
            if ok:
                usable.append(m)
    return usable, notes


# ---------------------------------------------------------------------------
# HTTP client (injectable transport for tests)
# ---------------------------------------------------------------------------

Transport = Callable[[str, str, Optional[dict], float], Any]


def _http_json(method: str, url: str, body: Optional[dict], timeout: float) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL comes from local config or env, not request input
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (configured endpoint)
        return json.loads(resp.read().decode("utf-8", errors="replace") or "null")


def _base(cfg: DeciderModelConfig) -> str:
    e = cfg.endpoint.rstrip("/")
    return e[:-3] if e.endswith("/v1") else e


def served_models(cfg: DeciderModelConfig, transport: Optional[Transport] = None) -> Optional[List[str]]:
    """Model ids the endpoint serves (``/v1/models``); None if unreachable."""
    transport = transport or _http_json
    try:
        data = transport("GET", _base(cfg) + "/v1/models", None, min(cfg.timeout_sec, 2.0))
    except Exception:
        return None
    items = data.get("data") if isinstance(data, dict) else data
    out: List[str] = []
    for it in items or []:
        mid = it.get("id") if isinstance(it, dict) else it
        if mid:
            out.append(str(mid))
    return out


def _parse_probabilities(data: Any, options: Sequence[str]) -> Optional[Dict[str, float]]:
    """Accept {"probabilities": {opt: p}}, {"options": [{"option"|"label", "probability"}]},
    or an OpenAI chat completion whose message content is such a JSON object."""
    if isinstance(data, dict) and isinstance(data.get("choices"), list) and data["choices"]:
        ch = data["choices"][0] or {}
        content = (ch.get("message") or {}).get("content") if isinstance(ch, dict) else None
        if isinstance(content, str):
            try:
                data = json.loads(content)
            except ValueError:
                return None
    if not isinstance(data, dict):
        return None
    probs: Dict[str, float] = {}
    raw = data.get("probabilities")
    if isinstance(raw, dict):
        for k, v in raw.items():
            probs[str(k)] = v
    elif isinstance(data.get("options"), list):
        for it in data["options"]:
            if isinstance(it, dict):
                k = it.get("option", it.get("label", it.get("name")))
                v = it.get("probability", it.get("prob"))
                if k is not None:
                    probs[str(k)] = v
    clean: Dict[str, float] = {}
    for k, v in probs.items():
        if k in options:
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if not math.isnan(f) and f >= 0:
                clean[k] = f
    total = sum(clean.values())
    if not clean or total <= 0:
        return None
    return {k: round(v / total, 6) for k, v in clean.items()}


def query_model(cfg: DeciderModelConfig, model: str, state: Dict[str, Any], options: Sequence[str],
                transport: Optional[Transport] = None) -> Optional[Dict[str, float]]:
    """Per-option probabilities from ``model`` (normalized over ``options``); None on any failure."""
    transport = transport or _http_json
    base = _base(cfg)
    try:
        if cfg.backend in ("vllm-metal", "systemone"):
            body = {"model": model, "input": json.dumps(state, sort_keys=True),
                    "options": list(options)}
            data = transport("POST", base + "/v1/systemone", body, cfg.timeout_sec)
        elif cfg.backend == "openai_compatible":
            body = {
                "model": model,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": (
                        "Choose the engine for this factory card. Reply with JSON only: "
                        '{"probabilities": {<option>: <probability>}} over exactly these options: '
                        + ", ".join(options))},
                    {"role": "user", "content": json.dumps(state, sort_keys=True)},
                ],
            }
            data = transport("POST", base + "/v1/chat/completions", body, cfg.timeout_sec)
        else:
            return None
    except Exception:
        return None
    return _parse_probabilities(data, options)


# ---------------------------------------------------------------------------
# Shadow combination
# ---------------------------------------------------------------------------

@dataclass
class ModelShadow:
    """What the model layer did for one shadow row."""

    decision: Decision                # final shadow pick (model or heuristic)
    source: str                       # "model" | "heuristic"
    model: Optional[str] = None       # model id that answered
    backend: str = ""
    probabilities: Dict[str, float] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)

    def row_fields(self) -> Dict[str, Any]:
        return {
            "decider_source": self.source,
            "decider_model": self.model,
            "decider_backend": self.backend,
            "decider_probabilities": dict(self.probabilities),
            "decider_notes": list(self.notes),
        }


def _state(card_meta: Dict[str, Any], heuristic: Decision, applied_engine: str,
           headroom: Any, breaker_states: Optional[Dict[str, str]]) -> Dict[str, Any]:
    get = (lambda k: headroom.get(k)) if isinstance(headroom, dict) else (lambda k: getattr(headroom, k, None))
    return {
        "task": "factory engine route (S5 decider, shadow)",
        "card": {"id": card_meta.get("id"), "data_class": card_meta.get("data_class")},
        "applied_engine": applied_engine,
        "heuristic": {"engine": heuristic.engine, "reason": heuristic.reason,
                      "confidence": heuristic.confidence},
        "options": [heuristic.engine, *heuristic.alternatives],
        "breakers": dict(breaker_states or {}),
        "headroom": {"ok": get("ok"), "headroom_mb": get("headroom_mb"),
                     "headroom_tokens": get("headroom_tokens")} if headroom is not None else None,
    }


def model_shadow(
    cfg: DeciderModelConfig,
    heuristic: Decision,
    *,
    card_meta: Optional[Dict[str, Any]] = None,
    applied_engine: str = "",
    headroom: Any = None,
    breaker_states: Optional[Dict[str, str]] = None,
    transport: Optional[Transport] = None,
) -> ModelShadow:
    """Ask the configured d3 model to pick among the heuristic's eligible options.

    Never raises: any failure falls through the chain to the heuristic decision.
    """
    out = ModelShadow(decision=heuristic, source="heuristic", backend=cfg.backend)
    try:
        if cfg.error:
            out.notes.append(f"config invalid: {cfg.error}")
            return out
        if cfg.backend == "heuristic":
            out.notes.append("backend heuristic")
            return out
        options = [heuristic.engine, *[a for a in heuristic.alternatives if a != heuristic.engine]]
        if len(options) < 2:
            out.notes.append("single eligible option (hard rule or exclusions); model not asked")
            return out
        served = served_models(cfg, transport)
        if served is None:
            out.notes.append(f"endpoint {cfg.endpoint} unreachable")
            return out
        usable, notes = plan_models(cfg, headroom, served)
        out.notes.extend(notes)
        state = _state(card_meta or {}, heuristic, applied_engine, headroom, breaker_states)
        for m in usable:
            probs = query_model(cfg, m, state, options, transport)
            if not probs:
                out.notes.append(f"{m}: no usable probabilities")
                continue
            best = max(options, key=lambda o: (probs.get(o, 0.0), o == heuristic.engine))
            alts = tuple(o for o in options if o != best)
            out.decision = Decision(
                engine=best,
                reason=f"model {m}: p={probs.get(best, 0.0):.2f} (heuristic: {heuristic.engine})",
                confidence=round(probs.get(best, 0.0), 2),
                alternatives=alts,
            )
            out.source, out.model, out.probabilities = "model", m, probs
            return out
        out.notes.append("no candidate model usable; heuristic decide()")
        return out
    except Exception as exc:  # never crash the round
        out.decision, out.source = heuristic, "heuristic"
        out.notes.append(f"model layer error: {exc}")
        return out


# ---------------------------------------------------------------------------
# CLI: python -m factory.decider.model {show,serve-cmd}
# ---------------------------------------------------------------------------

EXIT_NO_HEADROOM = 3


def probe_headroom() -> Any:
    """Current wired memory vs limit via the 43e/43f probes (read-only)."""
    from factory.runner import preflight_headroom as ph
    limit = ph._read_iogpu_wired_limit_mb()
    return ph.headroom_from_probes(
        wired_mb=ph._read_vm_stat_wired(), wired_limit_mb=limit, context_length=0,
        prompt_tokens=0, port_8001_busy=False, ram_mb=ph._get_ram_mb() if limit == 0 else 0)


def main(argv: Optional[List[str]] = None, *, headroom_probe: Optional[Callable[[], Any]] = None) -> int:
    """``show``: print the effective config (rc 1 if invalid).
    ``serve-cmd``: print the vllm-metal command for the first of model / fallback_model that fits
    memory headroom (rc 3 = neither fits: the shadow decider stays on the heuristic)."""
    ap = argparse.ArgumentParser(description="S5 decider model config (factory-52)")
    ap.add_argument("cmd", choices=("show", "serve-cmd"))
    ap.add_argument("--config", default=None, help="decider.yaml (default config/decider.yaml)")
    ap.add_argument("--model", default=None, help="serve-cmd: model to serve (skips the fallback chain)")
    ap.add_argument("--no-headroom-check", action="store_true", help="serve-cmd: skip the memory check")
    a = ap.parse_args(argv)
    cfg = load_decider_config(a.config)
    if a.cmd == "show":
        print(json.dumps(dict(cfg.__dict__), indent=2, sort_keys=True))
        return 1 if cfg.error else 0
    if cfg.error:
        print(f"decider config invalid: {cfg.error}", file=sys.stderr)
        return 1
    model = a.model
    if model is None:
        if a.no_headroom_check:
            model = cfg.model
        else:
            hr = (headroom_probe or probe_headroom)()
            usable, notes = plan_models(cfg, hr, served=())
            for n in notes:
                print(f"# {n}", file=sys.stderr)
            if not usable:
                print("# no decider model fits; shadow decider uses the heuristic", file=sys.stderr)
                return EXIT_NO_HEADROOM
            model = usable[0]
    try:
        env, cmd = serve_command(cfg, model)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(" ".join([f"{k}={v}" for k, v in env.items()] + cmd))
    return 0


if __name__ == "__main__":
    sys.exit(main())
