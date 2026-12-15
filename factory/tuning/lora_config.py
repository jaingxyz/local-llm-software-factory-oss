"""One place for the LoRA job's model and gate settings (config-driven, no model ids in code).

Source of truth for the **base model** (first one that is set wins):

1. ``FACTORY_LORA_BASE_MODEL`` (environment; a one-off override),
2. ``base_model`` in ``config/lora.yaml`` (pin the training base explicitly),
3. ``model`` of the ``rapid-mlx-local`` endpoint in ``config/model-endpoints.yaml`` -- the
   model the host serves on :8000, the same line the rest of the factory follows.

So swapping models is a single line: change ``model:`` in ``config/model-endpoints.yaml``
(and serve that model on :8000). Nothing is hard-coded: if no base model resolves, or the
only value is a server alias that is not a Hugging Face repo id or local path, the job stops
with an error that names the setting to fix.

Everything model-specific hangs off the resolved id:

* adapters are written to ``<adapters dir>/<base slug>/adapter-YYYYMMDD-N`` (``base_slug``),
  so adapters for different bases never mix;
* each adapter's ``lora_config.yaml`` records the base it was trained on, and an adapter is
  only served when that base matches the live one (``bases_match``);
* ``lora-serving-state.json`` records the real base (``record_live_base``).

Other settings (``min_pairs`` and friends) live in ``config/lora.yaml`` with defaults that
match the old constants.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from factory.flags import REPO_ROOT

CONFIG_ENV = "FACTORY_LORA_CONFIG"
BASE_MODEL_ENV = "FACTORY_LORA_BASE_MODEL"
TRAINER_PYTHON_ENV = "FACTORY_LORA_TRAINER_PYTHON"
ENDPOINT_NAME = "rapid-mlx-local"  # config/model-endpoints.yaml: the model :8000 serves
DEFAULT_MIN_PAIRS = 30  # the maintainer 2026-12-03 (was 133)

DEFAULTS: Dict[str, Any] = {
    "base_model": None,
    "min_pairs": DEFAULT_MIN_PAIRS,
    # Extra ids the :8000 server may report for the base (server aliases), besides base_model.
    "base_aliases": [],
    # LaunchAgent that serves :8000 (ops/tuning/promote-adapter.sh and rollback-adapter.sh edit it).
    "serve_launchagent_label": "com.example.rapidmlx-inkling",
    # What the server is started with for the base model (a server alias is fine here).
    "serve_model": None,
    # --context-length the candidate server (and a plist built from scratch) uses; the live plist's own value is kept.
    "serve_context_length": 262144,
    # Interpreter for mlx_lm. None => the job's own interpreter. Never the :8000 Rapid-MLX venv.
    "trainer_python": None,
    # Available host memory (GB: free + inactive + speculative + purgeable) required before training
    # starts; below it the run is skipped with the measured and required figures.
    "min_free_mem_gb": 16,
    # Eval scoring (benchmark and held-out), the same for the base and the candidate arm.
    "eval_request_timeout_s": 600,
    "eval_max_tokens": 4096,
    "eval_retries": 1,
    "eval_min_ok_share": 0.8,
    "eval_warmup": True,
    "eval_max_consecutive_failures": 3,
}


@dataclass(frozen=True)
class EvalSettings:
    """How each eval request is made; one instance serves both arms."""
    request_timeout_s: float = 600.0
    max_tokens: int = 4096
    retries: int = 1
    min_ok_share: float = 0.8
    warmup: bool = True
    max_consecutive_failures: int = 3


def eval_settings(cfg: Optional[Mapping[str, Any]] = None) -> EvalSettings:
    """The eval_* settings from config/lora.yaml, validated."""
    c = cfg if cfg is not None else load_config()

    def get(key: str) -> Any:
        return c.get(key, DEFAULTS[key])

    def bad(key: str, want: str) -> LoraConfigError:
        return LoraConfigError(f"{key} must be {want} in {config_path()}, got {get(key)!r}")

    timeout, tokens, retries, share, warm = (get("eval_request_timeout_s"), get("eval_max_tokens"),
                                             get("eval_retries"), get("eval_min_ok_share"), get("eval_warmup"))
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 7200:
        raise bad("eval_request_timeout_s", "a number of seconds in [1, 7200]")
    if isinstance(tokens, bool) or not isinstance(tokens, int) or not 16 <= tokens <= 262144:
        raise bad("eval_max_tokens", "an integer in [16, 262144]")
    if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= 5:
        raise bad("eval_retries", "an integer in [0, 5]")
    if isinstance(share, bool) or not isinstance(share, (int, float)) or not 0 < share <= 1:
        raise bad("eval_min_ok_share", "a number in (0, 1]")
    if not isinstance(warm, bool):
        raise bad("eval_warmup", "true or false")
    streak = get("eval_max_consecutive_failures")
    if isinstance(streak, bool) or not isinstance(streak, int) or not 1 <= streak <= 1000:
        raise bad("eval_max_consecutive_failures", "an integer in [1, 1000]")
    return EvalSettings(float(timeout), tokens, retries, float(share), warm, streak)


class LoraConfigError(RuntimeError):
    """The LoRA settings are missing or unusable; the message names the fix."""


def config_path() -> Path:
    return Path(os.environ.get(CONFIG_ENV) or Path(REPO_ROOT) / "config" / "lora.yaml")


def load_config(path: Optional[Path] = None) -> Dict[str, Any]:
    """config/lora.yaml merged over DEFAULTS. A missing file means all defaults."""
    p = Path(path) if path else config_path()
    cfg = dict(DEFAULTS)
    if not p.is_file():
        return cfg
    try:
        import yaml

        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception as e:  # noqa: BLE001 -- yaml or io error: say which file
        raise LoraConfigError(f"cannot read LoRA config {p}: {e}") from e
    if not isinstance(raw, dict):
        raise LoraConfigError(f"LoRA config {p} must be a mapping")
    unknown = sorted(set(raw) - set(DEFAULTS))
    if unknown:
        raise LoraConfigError(f"unknown key(s) in {p}: {', '.join(unknown)} (known: {', '.join(sorted(DEFAULTS))})")
    cfg.update({k: v for k, v in raw.items() if v is not None or k in ("base_model", "serve_model")})
    return cfg


def serve_context_length(cfg: Optional[Mapping[str, Any]] = None) -> int:
    value = (cfg if cfg is not None else load_config()).get("serve_context_length", 262144)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1024:
        raise LoraConfigError(f"serve_context_length must be an integer >= 1024 in {config_path()}, got {value!r}")
    return value


def min_pairs(cfg: Optional[Mapping[str, Any]] = None) -> int:
    value = (cfg if cfg is not None else load_config()).get("min_pairs", DEFAULT_MIN_PAIRS)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise LoraConfigError(f"min_pairs must be a positive integer in {config_path()}, got {value!r}")
    return value


def min_free_mem_gb(cfg: Optional[Mapping[str, Any]] = None) -> float:
    value = (cfg if cfg is not None else load_config()).get("min_free_mem_gb", DEFAULTS["min_free_mem_gb"])
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 1024:
        raise LoraConfigError(f"min_free_mem_gb must be a number in (0, 1024] in {config_path()}, got {value!r}")
    return float(value)


def trainer_python(cfg: Optional[Mapping[str, Any]] = None) -> str:
    """Interpreter that runs mlx_lm (lora / fuse / generate, and the architecture check).

    Precedence: env ``FACTORY_LORA_TRAINER_PYTHON``, then ``trainer_python`` in
    ``config/lora.yaml`` (``~`` is expanded), then ``sys.executable``. A set but
    missing/non-executable path raises ``LoraConfigError``.
    """
    import sys

    env = (os.environ.get(TRAINER_PYTHON_ENV) or "").strip()
    raw = env or (cfg if cfg is not None else load_config()).get("trainer_python") or ""
    if not raw:
        return sys.executable
    p = Path(str(raw)).expanduser()
    if not p.is_file() or not os.access(p, os.X_OK):
        raise LoraConfigError(f"trainer_python is not an executable file: {p}")
    # abspath, not resolve(): venv bin/python is a symlink to a shared CPython, and
    # following it would drop pyvenv.cfg and run the bare interpreter.
    abs_p = os.path.abspath(str(p))
    try:
        # resolve only the venv directory, not the python symlink, so a venv that
        # is itself a symlink to ~/.rapid-mlx* is rejected without dropping pyvenv.cfg
        venv_real = str(Path(abs_p).parent.parent.resolve())
    except OSError:
        venv_real = abs_p
    if "/.rapid-mlx" in abs_p.replace(os.sep, "/") or "/.rapid-mlx" in venv_real.replace(os.sep, "/"):
        raise LoraConfigError(
            f"trainer_python {abs_p} is the Rapid-MLX :8000 environment; give the LoRA job its own venv"
        )
    return abs_p


def _mlx_lm_supports_in_this_process(model_type: str) -> Optional[bool]:
    import importlib.util

    try:
        from mlx_lm.utils import MODEL_REMAPPING  # model types mlx_lm maps onto another module

        model_type = MODEL_REMAPPING.get(model_type, model_type)
    except Exception:  # noqa: BLE001 -- older mlx_lm, or mlx not importable here
        pass
    try:
        return importlib.util.find_spec(f"mlx_lm.models.{model_type}") is not None
    except (ImportError, ValueError):
        return None


def _endpoint_model() -> Optional[str]:
    from factory.model.registry import UnknownEndpointError, get_endpoint

    try:
        model = get_endpoint(ENDPOINT_NAME).model
    except UnknownEndpointError:
        return None
    return model if isinstance(model, str) and model.strip() else None


def is_trainable_id(model: str) -> bool:
    """A Hugging Face repo id (org/name) or an existing local directory.

    A bare server alias (e.g. ``inkling-2-mini-4bit``) is what ``rapid-mlx serve`` accepts but
    mlx_lm cannot load, so it is not enough to train on.
    """
    return ("/" in model and not model.endswith("/") and " " not in model) or Path(model).expanduser().is_dir()


@dataclass(frozen=True)
class BaseModel:
    id: str
    source: str  # env | config/lora.yaml | config/model-endpoints.yaml


def resolve_base_model(env: Optional[Mapping[str, str]] = None,
                       cfg: Optional[Mapping[str, Any]] = None) -> BaseModel:
    """The base model to train on, read fresh from config each call. Raises LoraConfigError."""
    env = os.environ if env is None else env
    cfg = load_config() if cfg is None else cfg
    candidates = [
        ("env " + BASE_MODEL_ENV, (env.get(BASE_MODEL_ENV) or "").strip() or None),
        (f"base_model in {config_path()}", (cfg.get("base_model") or None)),
        (f"model of endpoint {ENDPOINT_NAME} in config/model-endpoints.yaml", _endpoint_model()),
    ]
    for source, value in candidates:
        if value is None:
            continue
        if not isinstance(value, str) or not is_trainable_id(value.strip()):
            raise LoraConfigError(
                f"base model {value!r} (from {source}) is not a Hugging Face repo id (org/name) or a local "
                f"directory, so mlx_lm cannot train on it. Set base_model in {config_path()} to the "
                "repo id of the model :8000 serves."
            )
        return BaseModel(id=value.strip(), source=source)
    raise LoraConfigError(
        "no LoRA base model configured: set base_model in "
        f"{config_path()}, or model for endpoint {ENDPOINT_NAME} in config/model-endpoints.yaml "
        f"(or {BASE_MODEL_ENV})"
    )


def base_slug(model: str) -> str:
    """Filesystem-safe slug of a base model id: 'mlx-community/Inkling-2-Mini-4bit' ->
    'mlx-community--inkling-2-mini-4bit'. Deterministic; ids that needed cleaning (paths, odd
    characters) or are very long get a short hash so different ids never share a folder."""
    raw = model.strip()
    parts = [re.sub(r"[^a-z0-9._-]+", "-", p.lower()).strip("-.") for p in raw.strip("/").split("/")]
    slug = "--".join(p for p in parts if p)
    if not slug:
        raise LoraConfigError(f"cannot make an adapter folder name from base model {model!r}")
    clean = raw == raw.strip("/") and slug == raw.lower().replace("/", "--") and ".." not in raw
    if not clean or len(slug) > 80:
        # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1 -- non-security identifier, not used for integrity
        slug = f"{slug[:60].rstrip('-.')}-{hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()[:8]}"
    return slug


def _norm(model: Optional[str]) -> str:
    return (model or "").strip().lower().rstrip("/")


def bases_match(a: Optional[str], b: Optional[str], aliases: Optional[List[str]] = None) -> bool:
    """True when *a* and *b* name the same base: the same id (case-insensitive), the same name when
    only one side carries an org, or both listed in ``base_aliases``. Different orgs and different
    quantisations never match."""
    if not a or not b:
        return False

    def short(x: str) -> str:
        return _norm(x).rsplit("/", 1)[-1]

    if _norm(a) == _norm(b):
        return True
    # Same name with the org (or path) on only one side, e.g. a served name vs a repo id. Two
    # different orgs are two different weight sets, even with the same short name.
    if ("/" not in _norm(a) or "/" not in _norm(b)) and short(a) == short(b):
        return True
    group = {short(x) for x in (aliases or []) if isinstance(x, str)}
    return short(a) in group and short(b) in group


def configured_aliases(base: BaseModel, cfg: Optional[Mapping[str, Any]] = None) -> List[str]:
    """Names the :8000 server may use for *base*: its id plus ``base_aliases`` (config/lora.yaml)."""
    cfg = load_config() if cfg is None else cfg
    return [base.id] + [x for x in (cfg.get("base_aliases") or []) if isinstance(x, str)]


# ---------------------------------------------------------------------------
# Adapter folders: <adapters dir>/<base slug>/<adapter id>
# ---------------------------------------------------------------------------


def adapters_root(adapters_dir: Path, base_model: str) -> Path:
    return Path(adapters_dir) / base_slug(base_model)


def find_adapter_dir(adapters_dir: Path, adapter_id: str, base_model: Optional[str] = None) -> Optional[Path]:
    """Where *adapter_id* lives: the given base's folder first, then any base's folder, then the
    old flat layout (adapters/<id>, written before adapters were grouped by base)."""
    root = Path(adapters_dir)
    tries: List[Path] = []
    if base_model:
        tries.append(adapters_root(root, base_model) / adapter_id)
    if root.is_dir():
        tries += sorted(p / adapter_id for p in root.iterdir() if p.is_dir() and not p.name.startswith("adapter-"))
    tries.append(root / adapter_id)
    for p in tries:
        if p.is_dir():
            return p
    return None


def adapter_recorded_base(adapter_dir: Path) -> Optional[str]:
    """The base an adapter was trained on, from its lora_config.yaml ('model')."""
    cfg_path = Path(adapter_dir) / "lora_config.yaml"
    try:
        text = cfg_path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        import yaml

        data = yaml.safe_load(text)
    except Exception:  # noqa: BLE001
        try:
            data = json.loads(text)
        except ValueError:
            return None
    model = data.get("model") if isinstance(data, dict) else None
    return model if isinstance(model, str) and model else None


def next_adapter_seq(adapters_dir: Path, date_compact: str, fused_dir: Optional[Path] = None) -> int:
    """Next adapter number for the day: one past the highest across every base, so ids stay unique
    (the fused copies and the serving state key on the id alone)."""
    root = Path(adapters_dir)
    names = set()
    if root.is_dir():
        for p in root.glob(f"adapter-{date_compact}-*"):
            if p.is_dir():
                names.add(p.name)
        for sub in root.iterdir():
            if sub.is_dir() and not sub.name.startswith("adapter-"):
                names.update(p.name for p in sub.glob(f"adapter-{date_compact}-*") if p.is_dir())
    if fused_dir is not None and Path(fused_dir).is_dir():  # a stale fused copy keeps its id taken too
        names.update(p.name.split(".")[0] for p in Path(fused_dir).glob(f"adapter-{date_compact}-*"))
    taken = [int(n.rsplit("-", 1)[-1]) for n in names if n.rsplit("-", 1)[-1].isdigit()]
    return max(taken, default=0) + 1  # one past the highest, so a deleted id is never reused


# ---------------------------------------------------------------------------
# Model support + live-base guards
# ---------------------------------------------------------------------------


def model_type_of(base_model: str) -> Optional[str]:
    """``model_type`` from the local copy's config.json (HF cache or a local directory)."""
    from factory.tuning import gpu_fit

    for d in gpu_fit._model_dirs(base_model):  # noqa: SLF001 -- same lookup the memory estimate uses
        try:
            raw = json.loads((d / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        mt = raw.get("model_type") if isinstance(raw, dict) else None
        if isinstance(mt, str) and mt:
            return mt
    return None


def mlx_lm_supports(model_type: Optional[str], python: Optional[str] = None) -> Optional[bool]:
    """Does the trainer's mlx_lm have a module for *model_type* (after remapping)?

    Uses ``trainer_python`` when it is a different interpreter, so the factory
    venv can stay on the released mlx_lm while the trainer venv has Inkling
    support. Returns None when unknown (no model_type, or mlx_lm not installed).
    Never loads weights.
    """
    if not model_type:
        return None
    import subprocess
    import sys

    try:
        py = python or trainer_python()
    except LoraConfigError:
        return None
    if os.path.abspath(py) == os.path.abspath(sys.executable):
        return _mlx_lm_supports_in_this_process(model_type)
    code = (
        "import importlib.util, sys\n"
        "mt = sys.argv[1]\n"
        "try:\n"
        "    from mlx_lm.utils import MODEL_REMAPPING\n"
        "    mt = MODEL_REMAPPING.get(mt, mt)\n"
        "except Exception:\n"
        "    pass\n"
        "try:\n"
        "    ok = importlib.util.find_spec(f'mlx_lm.models.{mt}') is not None\n"
        "except Exception:\n"
        "    ok = False\n"
        "sys.exit(0 if ok else 3)\n"
    )
    try:
        r = subprocess.run([py, "-c", code, model_type], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode == 0:
        return True
    if r.returncode == 3:
        return False
    return None
