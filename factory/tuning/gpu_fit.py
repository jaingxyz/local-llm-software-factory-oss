"""GPU fit for weekly LoRA training beside the live :8000 server (factory-99).

Weekly training launches a second process (``python -m mlx_lm.lora``) that
loads the same base model that Rapid-MLX already serves on :8000 (the configured
base, see factory/tuning/lora_config.py; the 2026-11-26 numbers below are the 35B-A3B 4-bit one).  On 2026-11-26 that crashed at the first ``mx.eval`` with a Metal
"Insufficient Memory" error: :8000 held 21 GB (20 GB IOAccelerator) of the
48 GB Metal ceiling (``iogpu.wired_limit_mb`` = 49152), and the run used
batch 4 x 2048 tokens on the top 8 layers.

This module answers one question before any ``mlx_lm.lora`` starts: does the
chosen config fit in what :8000 leaves free?  It never stops, unloads or
restarts :8000; it only reads.

Measurement (all read-only; any missing piece => ``available=False`` and the
caller fails closed, i.e. skips without training):

* ceiling: ``sysctl iogpu.wired_limit_mb`` (0 => 75 % of ``hw.memsize``, the
  macOS default, same rule as factory/runner/memory_admission.py);
* :8000: the listening pid(s) (``lsof -nP -iTCP:8000 -sTCP:LISTEN -t``) and
  their ``footprint`` IOAccelerator (GPU) rows -- the figure the 2026-11-26
  incident was measured with;
* host GPU in use: ``ioreg -c IOAccelerator`` "In use system memory", when
  present; the larger of it and the :8000 figure counts as used.

``memory_admission.metal_headroom_mb`` (wired pages) is *not* used: it read
~43 GB free while :8000 already held 20 GB of IOAccelerator memory.
``FUSE_MIN_FREE_GB`` is disk, not GPU.

Estimate (``estimate_peak``): base weights (safetensors bytes in the HF
cache, else the :8000 IOAccelerator figure, since it serves the same model)
+ LoRA state (A/B + grads + 2 Adam moments, fp32, on every linear and expert
projection of the trained layers) + logits (batch x seq x vocab, ~10 bytes
each: bf16 logits, fp32 log-softmax, fp32 grad) + activations + a fixed
allocator/runtime overhead.  The constants are deliberately conservative and
are calibrated against the one measured point: the 2026-11-26 config
estimates ~48 GiB, far above the ~26 GiB :8000 leaves, matching the OOM at
step 1.  The dry-run prints every term so a human can check them on the
host before the next weekly run.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

MiB = 1024 * 1024
Runner = Callable[[List[str]], Any]

# ---------------------------------------------------------------------------
# Ladder (default first, then smaller).  Every rung keeps grad_checkpoint on
# and writes max_seq_length explicitly (mlx_lm.lora defaults to 2048).
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Rung:
    name: str
    batch_size: int
    num_layers: int
    max_seq_length: int
    rank: int = 16
    iters: int = 100
    note: str = ""

    def label(self) -> str:
        return (f"{self.name} (batch {self.batch_size}, {self.num_layers} layers, "
                f"max_seq_length {self.max_seq_length}, rank {self.rank}, iters {self.iters})")


# Estimated peaks (GiB) with the 2026-11-26 measurements: ceiling 48.0, :8000
# 20.0 GPU => 28.0 free, minus the 2.0 margin => 26.0 budget; weights 19.3:
#   2026-11-26 run (b4, 8 layers, 2048)  48.3  NO FIT (the OOM)
#   r0 25.1   r1 24.0   r2 23.3   r3 22.5
# r0 leaves ~0.9 GiB beyond the margin; at 21 GiB on :8000 pre-flight drops to r1.
# tests/test_factory99_lora_fit.py pins these numbers.
LADDER: Tuple[Rung, ...] = (
    Rung("r0-default", 1, 4, 768, 16, 100,
         "default: 1 x 768 tokens per step on the top 4 layers, rank 16; pairs longer "
         "than 768 tokens are truncated (the 2026-11-26 run used 4 x 2048 on 8 layers)"),
    Rung("r1-2layers", 1, 2, 768, 16, 100,
         "top 2 layers: about half the adapter capacity of r0"),
    Rung("r2-2layers-seq512", 1, 2, 512, 16, 100,
         "top 2 layers, 512 tokens: long pairs lose more of their fix text"),
    Rung("r3-smallest", 1, 1, 512, 8, 100,
         "smallest: top layer only, rank 8 -- expect a weaker adapter; "
         "it must still beat :8000 by the promotion margin to be kept"),
)

# ---------------------------------------------------------------------------
# Estimate constants (see module docstring)
# ---------------------------------------------------------------------------

LOGIT_BYTES_PER_TOKEN_VOCAB = 10      # bf16 logits + fp32 log-softmax + fp32 grad
LORA_BYTES_PER_PARAM = 16             # fp32 weight + grad + Adam m + v
ACT_EXTRA_LAYERS = 64                 # one-layer recompute working set (MoE + attention), in hidden-size units
OVERHEAD_MB = 1536                    # Metal allocator cache, Python, mlx runtime
OVERHEAD_FRACTION = 0.10              # of the non-weight terms
DEFAULT_MARGIN_MB = 2048              # kept free beside :8000 (env FACTORY_LORA_GPU_MARGIN_MB)

# Architecture of the 35B-A3B reference model.  Only the *shape* of the estimate (key names) and
# the unit tests use it: model_info() never falls back to it for another model (a base whose
# config.json is missing or incomplete is reported "architecture unknown" and the fit check
# fails closed instead of estimating with the wrong model's numbers).
DEFAULT_ARCH = {
    "vocab_size": 248320,
    "hidden_size": 2048,
    "num_experts": 256,
    "moe_intermediate_size": 512,
    "shared_expert_intermediate_size": 512,
}


@dataclass
class ModelInfo:
    weights_mb: Optional[int] = None
    weights_source: str = "unknown"
    arch: Dict[str, int] = field(default_factory=lambda: dict(DEFAULT_ARCH))
    arch_source: str = "defaults (config.json not found)"
    arch_known: bool = True  # False: config.json missing/incomplete; estimate_peak() returns None


@dataclass
class GpuSnapshot:
    """What the GPU looks like right now (MB; None = not measured)."""
    ceiling_mb: Optional[int] = None
    server_pids: List[int] = field(default_factory=list)
    server_gpu_mb: Optional[int] = None      # IOAccelerator of the :8000 process(es)
    server_footprint_mb: Optional[int] = None
    host_in_use_mb: Optional[int] = None     # ioreg "In use system memory" (optional)
    port: int = 8000
    errors: List[str] = field(default_factory=list)

    @property
    def used_mb(self) -> Optional[int]:
        if self.server_gpu_mb is None:
            return None
        return max(self.server_gpu_mb, self.host_in_use_mb or 0)

    @property
    def free_mb(self) -> Optional[int]:
        if self.ceiling_mb is None or self.used_mb is None:
            return None
        return self.ceiling_mb - self.used_mb

    @property
    def available(self) -> bool:
        return self.free_mb is not None


@dataclass
class Estimate:
    weights_mb: int
    lora_mb: int
    logits_mb: int
    activations_mb: int
    overhead_mb: int

    @property
    def peak_mb(self) -> int:
        return self.weights_mb + self.lora_mb + self.logits_mb + self.activations_mb + self.overhead_mb

    def terms(self) -> str:
        return (f"weights {self.weights_mb} + LoRA state {self.lora_mb} + logits {self.logits_mb} "
                f"+ activations {self.activations_mb} + overhead {self.overhead_mb} = {self.peak_mb} MB")


@dataclass
class FitResult:
    rung: Rung
    fits: bool
    available: bool
    reason: str
    estimate: Optional[Estimate] = None
    snapshot: Optional[GpuSnapshot] = None
    margin_mb: int = DEFAULT_MARGIN_MB

    def line(self) -> str:
        return f"pre-flight {self.rung.label()}: {'FIT' if self.fits else 'NO FIT'} — {self.reason}"


# ---------------------------------------------------------------------------
# Parsers (pure; fixture-tested)
# ---------------------------------------------------------------------------

_UNITS = {"B": 1, "KB": 1024, "MB": MiB, "GB": 1024 * MiB, "TB": 1024 * 1024 * MiB}
_SIZE = r"([\d.]+)\s*(B|KB|MB|GB|TB)"
_FP_ROW_RE = re.compile(rf"^\s*{_SIZE}\s+{_SIZE}\s+{_SIZE}\s+(\d+)\s+(.+?)\s*$")
_FP_TOTAL_RE = re.compile(rf"Footprint:\s*{_SIZE}")
_IOREG_INUSE_RE = re.compile(r'"In use system memory"\s*=\s*(\d+)')


def _to_mb(num: str, unit: str) -> int:
    return int(round(float(num) * _UNITS[unit] / MiB))


def parse_footprint(text: str) -> Tuple[Optional[int], Optional[int]]:
    """(IOAccelerator dirty MB, total footprint MB) from ``footprint <pid>``.

    IOAccelerator is None when no IOAccelerator row is present (not measured)."""
    gpu: Optional[int] = None
    for line in (text or "").splitlines():
        m = _FP_ROW_RE.match(line)
        if m and m.group(8).startswith("IOAccelerator"):
            gpu = (gpu or 0) + _to_mb(m.group(1), m.group(2))
    t = _FP_TOTAL_RE.search(text or "")
    return gpu, (_to_mb(t.group(1), t.group(2)) if t else None)


def parse_ioreg_in_use(text: str) -> Optional[int]:
    vals = [int(v) for v in _IOREG_INUSE_RE.findall(text or "")]
    return int(round(sum(vals) / MiB)) if vals else None


def parse_sysctl_int(text: str, key: str) -> Optional[int]:
    m = re.search(rf"^{re.escape(key)}:\s*(\d+)", text or "", re.M)
    return int(m.group(1)) if m else None


def parse_pids(text: str) -> List[int]:
    return sorted({int(t) for t in (text or "").split() if t.isdigit()})


# ---------------------------------------------------------------------------
# Probe (read-only)
# ---------------------------------------------------------------------------


def _out(runner: Optional[Runner], cmd: List[str]) -> Tuple[int, str]:
    try:
        if runner is not None:
            res = runner(cmd)
        else:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        return int(getattr(res, "returncode", 1) or 0), str(getattr(res, "stdout", "") or "")
    except Exception as e:  # missing binary, timeout
        return 1, f"{type(e).__name__}: {e}"


def probe_gpu(runner: Optional[Runner] = None, port: int = 8000) -> GpuSnapshot:
    """Measure the Metal ceiling and the live :port GPU footprint. Never raises."""
    snap = GpuSnapshot(port=port)
    rc, out = _out(runner, ["sysctl", "iogpu.wired_limit_mb", "hw.memsize"])
    limit = parse_sysctl_int(out, "iogpu.wired_limit_mb") if rc == 0 else None
    if limit is not None and limit <= 0:
        ram = parse_sysctl_int(out, "hw.memsize")
        limit = int(0.75 * ram / MiB) if ram else None
    if limit:
        snap.ceiling_mb = limit
    else:
        snap.errors.append("Metal ceiling unknown (sysctl iogpu.wired_limit_mb)")

    rc, out = _out(runner, ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"])
    snap.server_pids = parse_pids(out) if rc == 0 else []
    if not snap.server_pids:
        snap.errors.append(f"no process listening on :{port} (cannot measure its GPU footprint)")
    gpu_total, fp_total, ok = 0, 0, bool(snap.server_pids)
    for pid in snap.server_pids:
        rc, out = _out(runner, ["footprint", str(pid)])
        gpu, total = parse_footprint(out) if rc == 0 else (None, None)
        if gpu is None:
            ok = False
            snap.errors.append(f"footprint {pid}: no IOAccelerator row (rc {rc})")
            continue
        gpu_total += gpu
        fp_total += total or 0
    if ok:
        snap.server_gpu_mb = gpu_total
        snap.server_footprint_mb = fp_total or None

    rc, out = _out(runner, ["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"])
    snap.host_in_use_mb = parse_ioreg_in_use(out) if rc == 0 else None
    return snap


# ---------------------------------------------------------------------------
# Model info + estimate
# ---------------------------------------------------------------------------


def _hub_dir(base_model: str) -> Path:
    hub = Path(
        os.environ.get("HF_HUB_CACHE")
        or os.path.join(os.environ.get("HF_HOME") or "~/.cache/huggingface", "hub")
    ).expanduser()
    return hub / ("models--" + base_model.replace("/", "--"))


def _model_dirs(base_model: str) -> List[Path]:
    dirs: List[Path] = []
    local = Path(base_model).expanduser()
    if local.is_dir():
        dirs.append(local)
    snaps = _hub_dir(base_model) / "snapshots"
    if snaps.is_dir():
        dirs.extend(sorted(p for p in snaps.iterdir() if p.is_dir()))
    return dirs


def model_info(base_model: str) -> ModelInfo:
    """Weights size (safetensors bytes) and architecture from the local model copy."""
    info = ModelInfo()
    best = 0
    for d in _model_dirs(base_model):
        size = 0
        for f in d.glob("*.safetensors"):
            try:
                size += f.stat().st_size  # follows the HF cache blob symlink
            except OSError:
                pass
        if size > best:
            best = size
            info.weights_mb = int(size / MiB) + 1
            info.weights_source = f"safetensors in {d}"
        cfg = d / "config.json"
        if cfg.is_file() and info.arch_source.startswith("defaults"):
            try:
                raw = json.loads(cfg.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            merged = dict(raw.get("text_config") or {}, **{k: v for k, v in raw.items() if k != "text_config"})
            arch, ok = _arch_from_config(merged)
            info.arch.update(arch)
            info.arch_known = ok
            info.arch_source = str(cfg) if ok else f"{cfg} (incomplete: architecture unknown)"
    if info.arch_source.startswith("defaults"):
        info.arch_known = False  # no config.json for this base: never assume another model's shape
        info.arch_source = "unknown (config.json not found for this base model)"
    return info


def _pos_int(cfg: Dict[str, Any], *keys: str) -> Optional[int]:
    for k in keys:
        v = cfg.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    return None


def _arch_from_config(cfg: Dict[str, Any]) -> Tuple[Dict[str, int], bool]:
    """Estimator terms from a HF config.json, for MoE (routed + optional shared experts) and dense
    models alike. A dense MLP counts as one expert and no shared expert. (arch, complete)."""
    hidden = _pos_int(cfg, "hidden_size", "n_embd", "d_model")
    vocab = _pos_int(cfg, "vocab_size")
    experts = _pos_int(cfg, "num_experts", "num_local_experts", "n_routed_experts")
    inter = _pos_int(cfg, "moe_intermediate_size", "intermediate_size")
    shared = _pos_int(cfg, "shared_expert_intermediate_size")
    if shared is None and experts and inter and _pos_int(cfg, "n_shared_experts", "num_shared_experts"):
        shared = inter * (_pos_int(cfg, "n_shared_experts", "num_shared_experts") or 0)
    arch: Dict[str, int] = {}
    if hidden:
        arch["hidden_size"] = hidden
    if vocab:
        arch["vocab_size"] = vocab
    if inter:
        arch["moe_intermediate_size"] = inter
    arch["num_experts"] = experts or 1  # dense: the one MLP
    arch["shared_expert_intermediate_size"] = shared or 0
    return arch, bool(hidden and vocab and inter)


def estimate_peak(rung: Rung, info: ModelInfo, snap: Optional[GpuSnapshot] = None) -> Optional[Estimate]:
    """Estimated training peak for *rung*; None when the weights size is unknown."""
    if not info.arch_known:
        return None
    weights = info.weights_mb
    if weights is None and snap is not None and snap.server_gpu_mb:
        weights = snap.server_gpu_mb  # :8000 serves the same model (upper bound: includes its KV cache)
    if weights is None:
        return None
    a = info.arch
    h = a["hidden_size"]
    per_layer = rung.rank * (
        4 * 2 * h                                                        # attention projections
        + a["num_experts"] * 3 * (h + a["moe_intermediate_size"])         # routed experts
        + (3 * (h + a["shared_expert_intermediate_size"]) if a["shared_expert_intermediate_size"] else 0)  # shared expert
    )
    lora = per_layer * rung.num_layers * LORA_BYTES_PER_PARAM
    tokens = rung.batch_size * rung.max_seq_length
    logits = tokens * a["vocab_size"] * LOGIT_BYTES_PER_TOKEN_VOCAB
    acts = tokens * h * 2 * (rung.num_layers + ACT_EXTRA_LAYERS)
    extra = (lora + logits + acts) / MiB
    return Estimate(
        weights_mb=int(weights),
        lora_mb=int(lora / MiB) + 1,
        logits_mb=int(logits / MiB) + 1,
        activations_mb=int(acts / MiB) + 1,
        overhead_mb=int(OVERHEAD_MB + OVERHEAD_FRACTION * extra),
    )


def margin_mb() -> int:
    raw = os.environ.get("FACTORY_LORA_GPU_MARGIN_MB")
    try:
        return max(0, int(raw)) if raw else DEFAULT_MARGIN_MB
    except ValueError:
        return DEFAULT_MARGIN_MB


def check_fit(rung: Rung, snap: GpuSnapshot, info: ModelInfo, margin: Optional[int] = None) -> FitResult:
    """Fit verdict for *rung*: estimated peak + margin <= ceiling - used.  Fails closed."""
    m = margin_mb() if margin is None else margin
    if not snap.available:
        why = "; ".join(snap.errors) or "GPU measurement unavailable"
        return FitResult(rung, False, False, f"cannot measure GPU memory, failing closed ({why})",
                         snapshot=snap, margin_mb=m)
    est = estimate_peak(rung, info, snap)
    if est is None:
        why = (f"model architecture unknown: {info.arch_source}" if not info.arch_known
               else "base weights size unknown")
        return FitResult(rung, False, False, f"cannot estimate the training peak ({why})",
                         snapshot=snap, margin_mb=m)
    free = snap.free_mb or 0
    fits = est.peak_mb + m <= free
    reason = (f"estimated peak {est.peak_mb} MB + margin {m} MB {'<=' if fits else '>'} free {free} MB "
              f"(ceiling {snap.ceiling_mb} MB - in use {snap.used_mb} MB; :{snap.port} GPU {snap.server_gpu_mb} MB)")
    return FitResult(rung, fits, True, reason, estimate=est, snapshot=snap, margin_mb=m)


def first_fit(ladder: Sequence[Rung], snap: GpuSnapshot, info: ModelInfo,
              margin: Optional[int] = None) -> Tuple[Optional[Rung], List[FitResult]]:
    results = [check_fit(r, snap, info, margin) for r in ladder]
    for r in results:
        if r.fits:
            return r.rung, results
    return None, results


# The trainer's Metal OOM as mlx prints it (2026-11-26 incident).
OOM_RE = re.compile(
    r"kIOGPUCommandBufferCallbackErrorOutOfMemory|Insufficient Memory|\[METAL\][^\n]*out of memory|"
    r"\bout of memory\b",
    re.IGNORECASE,
)


def is_oom(text: str) -> bool:
    return bool(OOM_RE.search(text or ""))
