"""factory.tuning — QLoRA fine-tuning of the served base model on review/fix pairs (card 38).

Design:
  - Flag-gated: only runs when ``qwen_lora`` flag is ``on``.
  - Data: JSONL from factory-37 ($KB_MEMORY_ROOT/datasets/); converted to
    chat format; deduped; split train/valid with a fixed held-out set never
    trained on.
  - Weekly overnight job (Hermes cron, e.g. Sat ~01:00 PT) that runs only if
    qwen_lora=on AND >= 133 new pairs since last training AND the factory is
    idle (same idle check as the orchestrator tick; never runs alongside a
    round or the dreaming job; never kills anything).  Otherwise logs a skip
    reason.
  - Eval: the adapter is fused (mlx_lm.fuse) into its own copy under
    FUSED_MODELS_DIR (the base model is never written to) and served by
    Rapid-MLX on a second port (default 8001, model_registry route
    ``lora-candidate``) while :8000 keeps serving.  The same benchmark
    (default bench/canary-cards) and held-out fix pairs are scored against
    :8000 and the candidate, then the candidate is stopped.  Report to
    $KB_MEMORY_ROOT/reports/lora-<date>.md.
  - Promotion only if the candidate wins clearly (configurable margin, no
    benchmark regression; 0.0 vs 0.0 is never a win): :8000 is switched to
    the fused copy by ops/tuning/promote-adapter.sh, which records the model
    it replaced.  Rapid-MLX has no --adapter-path, so nothing serves a raw
    adapter.
  - First real promotion must NOT be silent: if no prior promotion exists,
    stop at "candidate ready", notify the maintainer via factory-report.sh, and wait
    for an explicit approve step (ops/tuning/promote-adapter.sh <id>).
  - One-command rollback: ops/tuning/rollback-adapter.sh stops any
    candidate server and puts :8000 back on the base model (or --previous,
    or a given adapter's fused copy).
  - factory-66 (factory/tuning/promotion_gate.py): every eval is recorded
    and promote-adapter.sh refuses an adapter without a recorded win; the
    standing approval (FACTORY_LORA_STANDING_APPROVAL) replaces the manual
    first-promote step; ``guard`` auto-rolls back an adapter that fails the
    health check or regresses below the recorded baseline; ``--dry-run``
    checks everything and changes nothing.
  - factory-100: the job's idle checks ignore only this LoRA run (its own
    process tree and cron 16583f8854d4; a failed nested ``hermes cron list``
    falls back to cron/jobs.json), the collector/factory-job pause is held
    through candidate serve/eval, and ``--eval-only <adapter-id>`` evaluates
    (and may promote) an already-trained adapter without retraining.

All training data is class P and stays under $KB_MEMORY_ROOT/datasets/
(the external KB directory, default in factory/external_names.py)
— never committed or pushed.  Everything runs local on the Mac with
mlx-lm; $0, no cloud.
"""
from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import logging
import os
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from factory import external_names
from factory.flags import REPO_ROOT, get_flag
from factory.runner import lora_pause
from factory.tuning import gpu_fit
from factory.tuning import lora_config
from factory.tuning.lora_config import LoraConfigError

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_KB_ROOT = Path(external_names.DEFAULT_KB_ROOT)  # external KB directory
LA_TZ = ZoneInfo("America/Los_Angeles")
REPORTS_DIR = "reports"
DATASETS_DIR = "datasets"
ADAPTERS_DIR = Path(
    os.environ.get("FACTORY_LORA_ADAPTERS_DIR")
    or os.path.expanduser("~/.cache/factory-lora/adapters")
)
FUSED_MODELS_DIR = Path(
    os.environ.get("FACTORY_LORA_FUSED_MODELS_DIR")
    or os.path.expanduser("~/.cache/factory-lora/fused")
)
BENCHMARK_FILE = "lora-benchmark.jsonl"
DEFAULT_BENCHMARK_PATH = Path(REPO_ROOT) / "bench" / "canary-cards"
# The pair gate (default 133, the maintainer 2026-11-26) is `min_pairs` in config/lora.yaml:
# use min_pairs() at runtime; job.MIN_PAIRS resolves to the same value on access.
PROMOTION_MARGIN = 0.05  # 5% clear win required
BENCHMARK_REGRESSION = 0.0  # no regression on benchmark allowed
PORT = 8000
CANDIDATE_PORT = 8001  # second port for candidate serving
# No base-model constant: the base is read from config at runtime (factory/tuning/lora_config.py,
# resolve_base_model()). job.BASE_MODEL resolves to that id on access (raises LoraConfigError).
LORA_RANK = 16
LORA_TARGET_MODULES = ["q_proj", "v_proj", "k_proj", "o_proj",
                       "gate_proj", "up_proj", "down_proj"]
# factory-99: defaults = gpu_fit.LADDER[0], sized to train beside the live :8000
# server (21 GB, 20 GB of it GPU, inside the 48 GB Metal ceiling).  The
# 2026-11-26 run (batch 4, 8 layers, mlx_lm's implicit 2048 tokens) hit a
# Metal OOM on its first step; see factory/tuning/gpu_fit.py.
LORA_NUM_HIDDEN_LAYERS = gpu_fit.LADDER[0].num_layers  # tune top N layers (4)
LORA_LEARNING_RATE = 2e-4
LORA_ITERS = gpu_fit.LADDER[0].iters
LORA_BATCH_SIZE = gpu_fit.LADDER[0].batch_size  # 1
LORA_MAX_SEQ_LENGTH = gpu_fit.LADDER[0].max_seq_length  # 768, always written to lora_config.yaml
LORA_GRAD_CHECKPOINT = True



def min_pairs() -> int:
    """The pair gate, read from config/lora.yaml each call (default 133)."""
    return lora_config.min_pairs()


def resolve_base_model() -> str:
    """The base model id to train on and evaluate against (LoraConfigError when not configured)."""
    return lora_config.resolve_base_model().id


def __getattr__(name: str) -> Any:  # PEP 562: read-through for the old constants
    if name == "BASE_MODEL":
        return resolve_base_model()
    if name == "MIN_PAIRS":
        return min_pairs()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# State file for tracking promotions
PROMOTION_STATE_FILE = "lora-promotion-state.json"

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class TrainingConfig:
    """Configuration for a single QLoRA training run."""
    adapter_id: str
    date: str
    rank: int = LORA_RANK
    target_modules: List[str] = field(default_factory=lambda: list(LORA_TARGET_MODULES))
    num_hidden_layers: int = LORA_NUM_HIDDEN_LAYERS
    learning_rate: float = LORA_LEARNING_RATE
    iters: int = LORA_ITERS
    batch_size: int = LORA_BATCH_SIZE
    max_seq_length: int = LORA_MAX_SEQ_LENGTH
    gradient_checkpointing: bool = LORA_GRAD_CHECKPOINT
    rung: str = gpu_fit.LADDER[0].name
    train_path: str = ""
    valid_path: str = ""
    heldout_path: str = ""
    base_model: str = ""  # "" = read from config at creation (resolve_base_model)
    heldout_ids: List[str] = field(default_factory=list)
    details: List[str] = field(default_factory=list)
    adapter_path: Optional[Path] = None  # an existing adapter's folder (eval-only); else derived

    def __post_init__(self) -> None:
        if not self.base_model:
            self.base_model = resolve_base_model()

    @property
    def adapter_dir(self) -> Path:
        # <adapters>/<base slug>/<adapter id>: adapters for different bases never mix.
        if self.adapter_path is not None:
            return Path(self.adapter_path)
        return lora_config.adapters_root(ADAPTERS_DIR, self.base_model) / self.adapter_id

    def apply_rung(self, rung: "gpu_fit.Rung") -> None:
        """Use one ladder rung's size (grad checkpointing always stays on)."""
        self.rung = rung.name
        self.batch_size = rung.batch_size
        self.num_hidden_layers = rung.num_layers
        self.max_seq_length = rung.max_seq_length
        self.rank = rung.rank
        self.iters = rung.iters
        self.gradient_checkpointing = True


class TrainingOOM(RuntimeError):
    """mlx_lm.lora died of a Metal out-of-memory error (retry at a smaller rung)."""


@dataclass
class TrainingReport:
    """Result of a training run."""
    adapter_id: str
    date: str
    train_pairs: int = 0
    valid_pairs: int = 0
    heldout_pairs: int = 0
    training_loss: float = 0.0
    valid_loss: float = 0.0
    # None = benchmark could not be run with the adapter applied (n/a).
    benchmark_score_base: Optional[float] = 0.0
    benchmark_score_adapter: Optional[float] = 0.0
    # None = that held-out arm ran but has no valid score (see eval_error).
    heldout_score_base: Optional[float] = 0.0
    heldout_score_adapter: Optional[float] = 0.0
    promoted: bool = False
    promoted_id: str = ""
    rolled_back: bool = False
    skipped: bool = False
    skipped_reason: str = ""
    details: List[str] = field(default_factory=list)
    # Set when an arm has no valid score: the eval is an error, not a result.
    eval_error: str = ""
    # n_ok/n_total per arm, e.g. {"benchmark_adapter": "0/5"}.
    eval_counts: Dict[str, str] = field(default_factory=dict)
    # What happened to serving (for the closing check-in): promoted | rolled_back |
    # rollback_failed | promote_failed | report_only | candidate_ready | kept_base; "" = no eval.
    outcome: str = ""
    outcome_reason: str = ""

    def summary(self) -> str:
        if self.skipped:
            return f"LoRA training {self.date}: SKIPPED — {self.skipped_reason}"
        parts = [
            f"LoRA training {self.date}: adapter={self.adapter_id} "
            f"train={self.train_pairs} valid={self.valid_pairs} "
            f"heldout={self.heldout_pairs}",
        ]
        if self.training_loss:
            parts.append(f"train_loss={self.training_loss:.4f}")
        if self.valid_loss:
            parts.append(f"valid_loss={self.valid_loss:.4f}")
        if self.eval_error:
            parts.append(f"eval error: {self.eval_error}")
        elif self.benchmark_score_base is None or self.benchmark_score_adapter is None:
            parts.append("benchmark=n/a (not adapter-aware)")
        elif self.benchmark_score_base:
            parts.append(
                f"benchmark_base={self.benchmark_score_base:.4f} "
                f"adapter={self.benchmark_score_adapter:.4f}"
            )
        if self.heldout_score_base and self.heldout_score_adapter is not None:
            parts.append(
                f"heldout_base={self.heldout_score_base:.4f} "
                f"adapter={self.heldout_score_adapter:.4f}"
            )
        if self.promoted:
            parts.append(f"promoted={self.promoted_id}")
        if self.rolled_back:
            parts.append(f"rolled_back={self.adapter_id}")
        return " ".join(parts)


@dataclass
class PromotionDecision:
    """Result of the promotion decision logic."""
    adapter_id: str
    date: str
    promoted: bool = False
    reason: str = ""
    margin: float = 0.0
    benchmark_score: float = 0.0
    benchmark_regression: bool = False
    first_promotion: bool = False
    notify: bool = False  # first promotion: notify, don't promote
    eval_error: str = ""  # no valid score for an arm: an error, not a regression


# ---------------------------------------------------------------------------
# Flag helpers
# ---------------------------------------------------------------------------

FLAG_NAME = "qwen_lora"


def is_lora_enabled(flags_path: Optional[str] = None) -> bool:
    """Return True only when qwen_lora flag is explicitly 'on'."""
    return get_flag(FLAG_NAME, "off", flags_path, ("off", "on")) == "on"


# ---------------------------------------------------------------------------
# Idle gate (same as factory-37 dreaming, except the dreaming *schedule*)
# ---------------------------------------------------------------------------

# The dreaming cron (external_names.DREAMING_CRON_NAME) is scheduled "0,30 3-5 * * *" in America/Los_Angeles
# (03:00–05:30 PT inclusive).  An enabled schedule is not itself "busy".
DREAMING_WINDOW_START_MIN = 3 * 60        # 03:00 PT
DREAMING_WINDOW_END_MIN = 5 * 60 + 30     # 05:30 PT inclusive
_DREAMING_PROCESS_PATTERNS = (
    external_names.DREAMING_CRON_NAME,  # the dreaming cron's name
    "dreaming-cron.sh",
    "factory.memory.dreaming",
)


def _dreaming_lock_path() -> Path:
    """Lock file that, if present, means a dreaming run is in progress."""
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    return home / "logs" / "dreaming-state" / "running.lock"


def _is_dreaming_lock_held() -> bool:
    try:
        return _dreaming_lock_path().is_file()
    except OSError:
        return False


def in_dreaming_window(now: Optional[datetime] = None) -> bool:
    """True when *now* is inside the 03:00–05:30 PT dreaming run window."""
    t = now or datetime.now(LA_TZ)
    if t.tzinfo is None:
        t = t.replace(tzinfo=LA_TZ)
    else:
        t = t.astimezone(LA_TZ)
    minutes = t.hour * 60 + t.minute
    return DREAMING_WINDOW_START_MIN <= minutes <= DREAMING_WINDOW_END_MIN


def _is_dreaming_running(runner: Optional[Callable[[List[str]], Any]] = None) -> bool:
    """Check if a dreaming process is actually running (live pgrep match)."""
    try:
        for pattern in _DREAMING_PROCESS_PATTERNS:
            res = runner(["pgrep", "-f", pattern]) if runner else subprocess.run(
                ["pgrep", "-f", pattern], capture_output=True, text=True, check=False
            )
            if getattr(res, "returncode", 1) == 0 and getattr(res, "stdout", "").strip():
                return True
        return False
    except Exception:
        return False


def _is_dreaming_busy(
    runner: Optional[Callable[[List[str]], Any]] = None,
    now: Optional[datetime] = None,
) -> bool:
    """Dreaming counts as busy only when it is actually running or in-window.

    An enabled dreaming Hermes schedule (``DREAMING_CRON_NAME``) is not enough.  Busy if a
    dreaming process is live, a running.lock is present, or the clock is
    inside the 03:00–05:30 PT window (so a slot that has not started yet
    still holds the weekly LoRA job off).
    """
    if in_dreaming_window(now):
        return True
    if _is_dreaming_running(runner):
        return True
    if _is_dreaming_lock_held():
        return True
    return False


# factory-100: the weekly LoRA run itself (Hermes cron 16583f8854d4,
# qwen-lora-weekly -> ops/tuning/lora-cron-wrapper.sh -> lora-cron.sh ->
# python -m factory.tuning.job).  The post-train / --eval-only idle check
# ignores exactly this run; real factory work still counts as busy.
LORA_CRON_ID = "16583f8854d4"
LORA_CRON_NAME = "qwen-lora-weekly"
_SELF_MARKERS = (
    LORA_CRON_ID, LORA_CRON_NAME, "lora-cron-wrapper.sh", "lora-cron.sh",
    "factory.tuning.job",
)
# Same pattern as factory.kanban.probes.is_local_agent_running.
_AGENT_PATTERN = r"factory-job\.sh|strands_session\.py|hermes chat|agy build|agy -p"
_REAL_FACTORY_JOB_RE = re.compile(r"factory-job\.sh|strands_session\.py|agy build|agy -p")
_CRON_IDLE_STATES = ("paused", "completed")
CRON_LIST_ATTEMPTS = 2


def default_cron_jobs_path() -> Path:
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    return home / "cron" / "jobs.json"


def _active_cron_names_from_jobs_json(path: Optional[Path]) -> Optional[Set[str]]:
    """Live cron names from ``$HERMES_HOME/cron/jobs.json`` (no nested ``hermes``).

    Same liveness rule as ``get_active_cron_names``: a job counts unless it is
    disabled, paused or completed.  The weekly LoRA cron itself is left out.
    Only id / name / enabled / paused / state are read (never script or
    prompt).  None (fail closed) when the file is missing or unparseable.
    """
    if path is None:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    jobs = data.get("jobs", data) if isinstance(data, dict) else data
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    if not isinstance(jobs, list):
        return None
    names: Set[str] = set()
    for j in jobs:
        if not isinstance(j, dict):
            return None  # unparseable: cannot rule fj- work out
        if str(j.get("id")) == LORA_CRON_ID or j.get("name") == LORA_CRON_NAME:
            continue
        state = str(j.get("state") or "").lower()
        if j.get("enabled") is False or j.get("paused") or any(s in state for s in _CRON_IDLE_STATES):
            continue
        name = j.get("name")
        if not isinstance(name, str) or not name:
            name = str(j.get("id") or "")
        names.add(name)
    return names


def _active_cron_names_self_aware(
    runner: Optional[Callable[[List[str]], Any]],
    cron_jobs_path: Optional[Path],
) -> Optional[Set[str]]:
    """``hermes cron list`` (retried), else jobs.json; None only if both fail.

    A nested ``hermes cron list`` from inside ``hermes cron run
    16583f8854d4`` can fail even though nothing else runs (27 Nov 2026), so
    that alone does not make the factory busy -- but a jobs.json that cannot
    be read either still fails closed.
    """
    from factory.kanban.probes import get_active_cron_names

    for _ in range(CRON_LIST_ATTEMPTS):
        names = get_active_cron_names(runner=runner)
        if names is not None:
            return {n for n in names if n not in (LORA_CRON_NAME, LORA_CRON_ID)}
    return _active_cron_names_from_jobs_json(cron_jobs_path)


def _local_agent_running_excluding_self(
    runner: Optional[Callable[[List[str]], Any]],
    self_pid: int,
) -> bool:
    """Like ``is_local_agent_running`` but ignores only this LoRA run.

    Excluded: *self_pid*, every descendant of it, and each ancestor whose
    command line is part of the weekly LoRA run (cron 16583f8854d4 /
    qwen-lora-weekly / lora-cron-wrapper.sh / lora-cron.sh /
    factory.tuning.job).  Ancestors are excluded one by one, never with
    their other children, so a sibling factory-job.sh under the same Hermes
    gateway still counts.  A real factory job (factory-job.sh, strands, agy)
    is never excluded as an ancestor.  Fails closed (True) on probe errors.
    """
    try:
        res = _run_cmd(["pgrep", "-f", _AGENT_PATTERN], runner)
        rc = getattr(res, "returncode", 0)
        if rc == 1:
            return False
        if rc != 0:
            return True
        matching = [int(p) for p in (getattr(res, "stdout", "") or "").split() if p.isdigit()]
        if not matching:
            return False
        excluded: Set[int] = {self_pid}
        ps = _run_cmd(["ps", "-eo", "pid,ppid,args"], runner)
        if getattr(ps, "returncode", 1) == 0:
            parent: Dict[int, int] = {}
            args: Dict[int, str] = {}
            for line in (getattr(ps, "stdout", "") or "").splitlines():
                parts = line.strip().split(None, 2)
                if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                    parent[int(parts[0])] = int(parts[1])
                    args[int(parts[0])] = parts[2] if len(parts) > 2 else ""
            # Ancestors that belong to this LoRA run.
            seen: Set[int] = set()
            p = parent.get(self_pid, 0)
            while p > 1 and p not in seen:
                seen.add(p)
                a = args.get(p, "")
                if any(m in a for m in _SELF_MARKERS) and not _REAL_FACTORY_JOB_RE.search(a):
                    excluded.add(p)
                p = parent.get(p, 0)
            # Everything this process started.
            desc: Set[int] = {self_pid}
            changed = True
            while changed:
                changed = False
                for pid, ppid in parent.items():
                    if pid not in desc and ppid in desc:
                        desc.add(pid)
                        changed = True
            excluded |= desc
        return any(p not in excluded for p in matching)
    except Exception:
        return True


def factory_busy_reason(
    runner: Optional[Callable[[List[str]], Any]] = None,
    jobs_dir: Optional[Path] = None,
    now: Optional[datetime] = None,
    exclude_self: bool = False,
    self_pid: Optional[int] = None,
    cron_jobs_path: Optional[Path] = None,
) -> Optional[str]:
    """Why the factory is busy, or None when it is idle.  See ``is_factory_idle``."""
    if exclude_self:
        agent_running = _local_agent_running_excluding_self(
            runner, self_pid if self_pid is not None else os.getpid(),
        )
        crons: Optional[Any] = _active_cron_names_self_aware(
            runner, cron_jobs_path if cron_jobs_path is not None else default_cron_jobs_path(),
        )
    else:
        # Try the real orchestrator module; fall back to process checks if not installed.
        try:
            from factory.kanban.orchestrator import (
                get_active_cron_names,
                is_local_agent_running,
            )
            agent_running = is_local_agent_running(runner=runner)
            crons = get_active_cron_names(runner=runner)
        except ImportError:
            agent_running = _is_local_agent_running_real(runner)
            crons = _get_active_cron_names_real(runner)

    if agent_running:
        return "a factory job / local agent is running"
    if crons is None:
        if exclude_self:
            return "cron probe failed (hermes cron list and cron/jobs.json both unreadable)"
        return "cron probe failed (hermes cron list)"  # fail closed
    fj = sorted(c for c in crons if c.startswith("fj-"))
    if fj:
        return f"fj- cron active ({', '.join(fj)})"
    if _is_dreaming_busy(runner, now=now):
        return "dreaming running or in its 03:00-05:30 PT window"
    if jobs_dir and jobs_dir.is_dir():
        for status_file in sorted(jobs_dir.glob("*.status")):
            try:
                st = status_file.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if st.startswith(("running", "started", "failed engine=")):
                return f"round status {status_file.name}: {st.split(chr(10))[0][:60]}"
    return None


def is_factory_idle(
    runner: Optional[Callable[[List[str]], Any]] = None,
    jobs_dir: Optional[Path] = None,
    now: Optional[datetime] = None,
    exclude_self: bool = False,
    self_pid: Optional[int] = None,
    cron_jobs_path: Optional[Path] = None,
) -> bool:
    """Check if the factory is idle (no active rounds, no fj- crons, no live dreaming).

    An enabled dreaming schedule is not busy by itself; see
    ``_is_dreaming_busy``.  Other idle conditions are unchanged: a running
    local agent / factory-job, any enabled ``fj-`` cron, or a jobs/*.status
    file starting with running / started / failed engine=.  Fails closed:
    a failing check counts as busy.

    factory-100: with *exclude_self* (the LoRA job's own gates, post-train
    serve/eval and ``--eval-only``) the current LoRA run -- *self_pid*
    (default this process), its descendants, its lora-run ancestors and
    cron 16583f8854d4 / qwen-lora-weekly -- is ignored, and a failed
    ``hermes cron list`` is retried, then read from *cron_jobs_path*
    (``$HERMES_HOME/cron/jobs.json``) instead of failing closed on its own.
    Every other busy signal still counts.
    """
    return factory_busy_reason(
        runner=runner, jobs_dir=jobs_dir, now=now, exclude_self=exclude_self,
        self_pid=self_pid, cron_jobs_path=cron_jobs_path,
    ) is None


def _is_local_agent_running_real(
    runner: Optional[Callable[[List[str]], Any]] = None,
) -> bool:
    """Check for running local agent processes (no orchestrator module)."""
    try:
        res = runner(["pgrep", "-f", "factory-job.sh"]) if runner else subprocess.run(
            ["pgrep", "-f", "factory-job.sh"], capture_output=True, text=True
        )
        if res.returncode == 0 and res.stdout.strip():
            # Verify with ps
            ps_res = runner(["ps", "-eo", "pid,ppid,comm,args"]) if runner else subprocess.run(
                ["ps", "-eo", "pid,ppid,comm,args"], capture_output=True, text=True
            )
            return bool(ps_res.stdout.strip())
    except Exception:
        pass
    return False


def _get_active_cron_names_real(
    runner: Optional[Callable[[List[str]], Any]] = None,
) -> Optional[List[str]]:
    """List active cron job names (no orchestrator module)."""
    try:
        res = runner(["hermes", "cron", "list"]) if runner else subprocess.run(
            ["hermes", "cron", "list"], capture_output=True, text=True
        )
        if res.returncode != 0:
            return None
        names = []
        for line in res.stdout.strip().splitlines():
            line = line.strip()
            if line.startswith("Name:"):
                name = line.split(":", 1)[1].strip()
                if name:
                    names.append(name)
        return names
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Host gates checked once before training starts: :8000 clients, free memory.
# Read-only (GET /v1/status, lsof, ps, vm_stat). Freeing :8000 for memory goes only through the guarded
# stop/start in factory/model/server_restart.py (LoRATrainingJob._train_freeing_8000).
# ---------------------------------------------------------------------------

def port_busy_reason(port: int, self_pid: int, runner: Optional[Callable[[List[str]], Any]] = None,
                     samples: Optional[int] = None, gap_s: Optional[float] = None,
                     sleep: Callable[[float], None] = time.sleep,
                     http: Optional[Callable[..., tuple]] = None) -> Optional[str]:
    """Why the model server on *port* is doing work right now, else None. Delegates to the one
    shared idle probe, ``server_restart.busy_reason`` (the server's in-flight signal first;
    without it, client sockets outside this run's process tree and its ancestors), two samples
    by default. Starts with "factory is not idle" (retry later, exit code 2)."""
    from factory.model import server_restart
    kw: Dict[str, Any] = {"port": port}
    if samples is not None:
        kw["samples"] = samples
    if gap_s is not None:
        kw["gap_s"] = gap_s
    why = server_restart.busy_reason(self_pid, runner or _default_subprocess_runner, http, sleep, **kw)
    return f"factory is not idle: {why}" if why else None


def available_mem_gb(runner: Optional[Callable[[List[str]], Any]] = None) -> Optional[float]:
    """Available memory (free + inactive + speculative + purgeable, from vm_stat) in GB; None = unknown."""
    from factory.runner import memory_admission

    try:
        res = runner(["vm_stat"]) if runner else subprocess.run(
            ["vm_stat"], capture_output=True, text=True, timeout=10, check=False)
    except Exception:  # noqa: BLE001
        return None
    avail_mb, _ = memory_admission.parse_vm_stat(str(getattr(res, "stdout", "") or ""))
    return None if avail_mb is None else avail_mb / 1024.0


# ---------------------------------------------------------------------------
# Data pipeline
# ---------------------------------------------------------------------------

def count_new_pairs(kb_root: Optional[Path] = None) -> int:
    """Count new review/fix pairs since last training from the manifest."""
    kb = kb_root or DEFAULT_KB_ROOT
    manifest_path = kb / DATASETS_DIR / "manifest.json"
    if not manifest_path.exists():
        return 0
    try:
        manifest = json.loads(manifest_path.read_text())
        return int(manifest.get("new_since_last_training", 0))
    except (ValueError, TypeError, KeyError):
        return 0


def update_manifest_after_training(
    kb_root: Optional[Path] = None, trained_count: Optional[int] = None
) -> None:
    """Reset or decrement new_since_last_training after a successful training."""
    kb = kb_root or DEFAULT_KB_ROOT
    manifest_path = kb / DATASETS_DIR / "manifest.json"
    if not manifest_path.exists():
        return
    try:
        manifest = json.loads(manifest_path.read_text())
        if trained_count is not None:
            manifest["new_since_last_training"] = max(0, manifest.get("new_since_last_training", 0) - trained_count)
        else:
            manifest["new_since_last_training"] = 0
        manifest["last_training_at"] = datetime.now(timezone.utc).isoformat()
        manifest_path.write_text(json.dumps(manifest, indent=2))
    except (ValueError, TypeError, OSError):
        pass


def persist_heldout_ids(
    heldout_ids: List[str], kb_root: Optional[Path] = None
) -> None:
    """Persist the fixed held-out record IDs so they don't change between runs."""
    kb = kb_root or DEFAULT_KB_ROOT
    ids_path = kb / DATASETS_DIR / "heldout-ids.json"
    ids_path.parent.mkdir(parents=True, exist_ok=True)
    ids_path.write_text(json.dumps({"heldout_ids": heldout_ids}, indent=2))


def load_heldout_ids(kb_root: Optional[Path] = None) -> List[str]:
    """Load previously persisted held-out record IDs, if any."""
    kb = kb_root or DEFAULT_KB_ROOT
    ids_path = kb / DATASETS_DIR / "heldout-ids.json"
    if not ids_path.exists():
        return []
    try:
        data = json.loads(ids_path.read_text())
        return data.get("heldout_ids", [])
    except (ValueError, TypeError, KeyError):
        return []


def convert_to_chat_format(
    jsonl_path: Path,
    output_path: Path,
    append: bool = False,
) -> int:
    """Convert review/fix JSONL to chat format for training.

    Each line: {"id": "...", "card": "...", "round": N, "review": "...", "fix": "..."}
    Becomes:
    {
      "id": "...",
      "messages": [
        {"role": "system", "content": "You are a code reviewer. Review the following code and provide your assessment."},
        {"role": "user", "content": "Review:\n{review}\n\nPlease fix the issues:"},
        {"role": "assistant", "content": "{fix}"}
      ]
    }

    Returns the number of records converted.
    """
    records = 0
    mode = "a" if append else "w"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(jsonl_path, "r", encoding="utf-8") as fin:
        with open(output_path, mode, encoding="utf-8") as fout:
            for line in fin:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                chat = [
                    {
                        "role": "system",
                        "content": (
                            "You are a code reviewer. Review the following code "
                            "and provide your assessment."
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"Review:\n{record.get('review', '')}\n\nPlease fix the issues:",
                    },
                    {
                        "role": "assistant",
                        "content": record.get("fix", ""),
                    },
                ]
                rec_id = str(record.get("id", f"pair-{records}"))
                fout.write(json.dumps({"id": rec_id, "messages": chat}) + "\n")
                records += 1
    return records


def dedupe_records(jsonl_path: Path, output_path: Optional[Path] = None) -> int:
    """Deduplicate records by (review, fix) content hash. Returns count removed.

    By default writes deduplicated output to a new file (leaving the source
    untouched). If output_path is None, dedupes in place (legacy behavior).
    """
    seen: Set[str] = set()
    unique_lines: List[str] = []
    removed = 0
    with open(jsonl_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                unique_lines.append(line)
                continue
            review = record.get("review", "")
            fix = record.get("fix", "")
            if not review and "messages" in record:
                msgs = record.get("messages", [])
                if len(msgs) >= 3:
                    review = msgs[1].get("content", "")
                    fix = msgs[2].get("content", "")
            key = f"{review}\0{fix}"
            hash_key = hashlib.sha256(key.encode("utf-8")).hexdigest()
            if hash_key in seen:
                removed += 1
            else:
                seen.add(hash_key)
                unique_lines.append(line)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("\n".join(unique_lines) + "\n")
    else:
        if removed > 0:
            with open(jsonl_path, "w", encoding="utf-8") as f:
                f.write("\n".join(unique_lines) + "\n")
    return removed


def split_dataset(
    jsonl_path: Path,
    train_path: Path,
    valid_path: Path,
    heldout_path: Path,
    heldout_count: int = 50,
    fixed_heldout_ids: Optional[List[str]] = None,
) -> Tuple[int, int, int, List[str]]:
    """Split records into train/valid/heldout sets.

    Preserves fixed held-out IDs across runs so held-out pairs are never trained on.
    Remaining records are split 80/20 train/valid.

    Returns (train_count, valid_count, heldout_count, heldout_record_ids).
    """
    records: List[Dict[str, Any]] = []
    with open(jsonl_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                records.append(json.loads(line))

    heldout: List[Dict[str, Any]] = []
    candidates: List[Dict[str, Any]] = []

    if fixed_heldout_ids:
        fixed_set = set(str(i) for i in fixed_heldout_ids)
        for r in records:
            if str(r.get("id")) in fixed_set:
                heldout.append(r)
            else:
                candidates.append(r)
    else:
        candidates = records

    # If heldout set needs more records to reach heldout_count:
    if len(heldout) < heldout_count:
        needed = heldout_count - len(heldout)
        if len(candidates) <= needed:
            heldout.extend(candidates)
            candidates = []
        else:
            heldout.extend(candidates[-needed:])
            candidates = candidates[:-needed]

    # 80/20 split of remaining candidates
    split_idx = int(len(candidates) * 0.8)
    train = candidates[:split_idx]
    valid = candidates[split_idx:]

    def _write(path: Path, data: List[Dict[str, Any]]) -> int:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            for record in data:
                f.write(json.dumps(record) + "\n")
        return len(data)

    heldout_ids = [str(r.get("id", str(i))) for i, r in enumerate(heldout)]

    return (
        _write(train_path, train),
        _write(valid_path, valid),
        _write(heldout_path, heldout),
        heldout_ids,
    )


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    """Load a JSONL file into a list of dicts."""
    records: List[Dict[str, Any]] = []
    if not path.exists():
        return records
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return records


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

def evaluate_adapter(
    adapter_path: Optional[Path],
    benchmark_path: Optional[Path] = None,
    heldout_path: Optional[Path] = None,
    base_model: Optional[str] = None,
    evaluate_fn: Optional[Callable] = None,
) -> Tuple[Optional[float], float]:
    """Evaluate an adapter against the benchmark and held-out set.

    Returns (benchmark_score, heldout_score).
    benchmark_score is None when the benchmark cannot be run with the adapter
    applied (canary-card dir, missing or empty file); heldout_score is 0.0 if
    no held-out set is provided.
    """
    base_model = base_model or resolve_base_model()
    if evaluate_fn is not None:
        try:
            res = evaluate_fn(adapter_path, benchmark_path, heldout_path)
        except TypeError:
            res = evaluate_fn(adapter_path, benchmark_path, base_model)
        return _coerce_eval_result(res)

    benchmark_score: Optional[float] = None
    heldout_score = 0.0

    bench = benchmark_path
    if bench and Path(bench).is_file():
        # JSONL prompt/expected pairs: scored via _score_predictions.
        benchmark_records = load_jsonl(Path(bench))
        if benchmark_records:
            benchmark_score = _score_predictions(
                benchmark_records, adapter_path, base_model,
            )
    elif bench and Path(bench).is_dir():
        # The canary cards (bench/s2_canary.py) run through an engine against
        # the live Rapid-MLX server on :8000, which never loads the adapter,
        # and strands only accepts :8000 while model_registry is off.  Running
        # them would measure the base model twice, so don't: report the
        # benchmark as not adapter-aware and let the decision fail closed.
        logger.warning(
            "Benchmark %s is a canary-card dir and is not adapter-aware; "
            "skipping it (promotion will be refused).", bench,
        )

    if heldout_path and Path(heldout_path).exists():
        heldout_records = load_jsonl(Path(heldout_path))
        if heldout_records:
            heldout_score = _score_predictions(
                heldout_records, adapter_path, base_model,
            )

    return benchmark_score, heldout_score


def _coerce_eval_result(res: Any) -> Tuple[Optional[float], float]:
    """Normalise an evaluate_fn result to (benchmark_score|None, heldout_score)."""
    if isinstance(res, (tuple, list)) and len(res) == 2:
        bench = None if res[0] is None else float(res[0])
        return bench, float(res[1])
    if isinstance(res, (int, float)):
        return float(res), 0.0
    return None, 0.0


_GEN_STATS_RE = re.compile(
    r"^(Prompt|Generation): \d+ tokens, [0-9.]+ tokens-per-sec$"
    r"|^Peak memory: [0-9.]+ ?GB$"
)


def _strip_generate_output(out: str) -> str:
    """Return only the generated text from ``mlx_lm.generate`` stdout.

    mlx_lm.generate wraps the text in ``==========`` lines and follows it with
    token-rate / peak-memory stats; none of that is part of the answer.
    """
    lines = out.splitlines()
    seps = [i for i, line in enumerate(lines) if line.strip() == "=========="]
    if len(seps) >= 2:
        lines = lines[seps[0] + 1:seps[1]]
    elif len(seps) == 1:
        lines = lines[seps[0] + 1:]
    kept = [
        line for line in lines
        if line.strip() != "==========" and not _GEN_STATS_RE.match(line.strip())
    ]
    return "\n".join(kept).strip()


def _record_prompt_expected(record: Dict[str, Any]) -> Tuple[str, str]:
    """(prompt, expected answer) from a chat-format or review/fix record."""
    prompt = ""
    expected = ""
    if "messages" in record and isinstance(record["messages"], list):
        user_msgs = [m.get("content", "") for m in record["messages"] if m.get("role") == "user"]
        asst_msgs = [m.get("content", "") for m in record["messages"] if m.get("role") == "assistant"]
        if user_msgs:
            prompt = user_msgs[-1]
        if asst_msgs:
            expected = asst_msgs[-1]
    elif "review" in record or "fix" in record:
        prompt = f"Review:\n{record.get('review', '')}\n\nPlease fix the issues:"
        expected = record.get("fix", "")
    return prompt, expected


def _similarity(output: str, expected: str) -> float:
    """Score generated text against the reference only.

    Never parses a number out of model output (a fix containing "score 100"
    must not inflate the result).
    """
    norm_out = re.sub(r"\s+", " ", output or "").strip().lower()
    norm_exp = re.sub(r"\s+", " ", expected or "").strip().lower()
    if not norm_exp or not norm_out:
        return 0.0
    if norm_exp in norm_out:
        return 1.0
    return difflib.SequenceMatcher(None, norm_out, norm_exp).ratio()


def _score_predictions(
    records: List[Dict[str, Any]],
    adapter_path: Optional[Path],
    base_model: str,
    runner: Optional[Callable[[List[str]], Any]] = None,
) -> float:
    """Score model predictions against ground truth records."""
    if not records:
        return 0.0

    total_score = 0.0
    scored_count = 0

    has_real_adapter = (
        adapter_path is not None
        and str(adapter_path) != "/dev/null"
        and Path(adapter_path).exists()
    )

    for record in records:
        prompt, expected = _record_prompt_expected(record)
        if not prompt and not expected:
            continue

        cmd = [
            lora_config.trainer_python(), "-m", "mlx_lm.generate",
            "--model", base_model,
            "--prompt", prompt,
            "--max-tokens", "512",
            "--temp", "0.0",
        ]
        if has_real_adapter:
            cmd.extend(["--adapter-path", str(adapter_path)])

        if runner:
            res = runner(cmd)
        else:
            res = subprocess.run(cmd, capture_output=True, text=True, check=False)

        rc = getattr(res, "returncode", 0)
        out = getattr(res, "stdout", "")
        if isinstance(out, bytes):
            out = out.decode("utf-8", errors="replace")

        if rc != 0 or not out:
            # Generation failed: fail closed
            scored_count += 1
            continue

        total_score += _similarity(_strip_generate_output(out), expected)
        scored_count += 1

    if scored_count == 0:
        return 0.0
    return round(total_score / scored_count, 4)


def promotion_margin() -> float:
    """Required relative win: $FACTORY_LORA_PROMOTION_MARGIN or PROMOTION_MARGIN."""
    raw = os.environ.get("FACTORY_LORA_PROMOTION_MARGIN")
    try:
        return float(raw) if raw else PROMOTION_MARGIN
    except ValueError:
        return PROMOTION_MARGIN


def compute_promotion_decision(
    adapter_id: str,
    date: str,
    benchmark_score_base: Optional[float],
    benchmark_score_adapter: Optional[float],
    heldout_score_base: Optional[float],
    heldout_score_adapter: Optional[float],
    promotion_state_path: Path,
    first_promotion: bool = True,
    margin_required: Optional[float] = None,
    eval_error: str = "",
) -> PromotionDecision:
    """Decide whether to promote an adapter.

    Scores come from the same benchmark run against the base (:8000) and the
    fused candidate (candidate port).  *margin_required* defaults to
    $FACTORY_LORA_PROMOTION_MARGIN, else PROMOTION_MARGIN.

    Rules:
    0. A benchmark score missing for either arm (None: candidate not served,
       or nothing to run) cannot show "no regression": refuse.
    1. No regression on the benchmark (adapter score >= base score).
    2. Clear win: adapter score >= base score + margin on held-out set.
       If held-out scores are both zero, fall back to benchmark margin.
       Zero vs zero (e.g. 0.0 vs 0.0) is NEVER a win.
    3. If first promotion: notify instead of promoting (wait for approval).
    4. Otherwise: promote if both conditions are met.

    Returns a PromotionDecision with the outcome.
    """
    decision = PromotionDecision(
        adapter_id=adapter_id,
        date=date,
        first_promotion=first_promotion,
        benchmark_score=benchmark_score_adapter or 0.0,
    )

    if margin_required is None:
        margin_required = promotion_margin()

    if eval_error:
        # An arm without a valid score is an eval error: not a regression, not a 0.0 score.
        decision.eval_error = eval_error
        decision.reason = f"eval error: {eval_error}; not promoted (retry with --eval-only)"
        return decision
    heldout_score_base = heldout_score_base or 0.0
    heldout_score_adapter = heldout_score_adapter or 0.0

    if benchmark_score_base is None or benchmark_score_adapter is None:
        decision.reason = (
            "no candidate-vs-base benchmark score: cannot verify no-regression "
            f"(held-out adapter={heldout_score_adapter:.4f}, "
            f"base={heldout_score_base:.4f}); promotion refused"
        )
        return decision

    # Fail closed if no real benchmark score exists
    if benchmark_score_base <= 0.0 or benchmark_score_adapter <= 0.0:
        if heldout_score_base <= 0.0 and heldout_score_adapter <= 0.0:
            decision.reason = (
                f"no clear win: zero scores (adapter={heldout_score_adapter:.4f}, "
                f"base={heldout_score_base:.4f})"
            )
            return decision
        decision.reason = (
            f"no real benchmark score exists (adapter={benchmark_score_adapter:.4f}, "
            f"base={benchmark_score_base:.4f}): cannot verify no-regression"
        )
        return decision

    # Check benchmark regression
    if benchmark_score_adapter < benchmark_score_base:
        decision.benchmark_regression = True
        decision.reason = (
            f"benchmark regression: adapter={benchmark_score_adapter:.4f} "
            f"< base={benchmark_score_base:.4f}"
        )
        return decision

    # Check clear win on held-out set or benchmark fallback
    margin: float = 0.0
    if heldout_score_base > 0:
        margin = (heldout_score_adapter - heldout_score_base) / heldout_score_base
        decision.margin = margin
        if margin < margin_required:
            decision.reason = (
                f"insufficient margin: {margin:.4f} < {margin_required} "
                f"(adapter={heldout_score_adapter:.4f}, base={heldout_score_base:.4f})"
            )
            return decision
    elif benchmark_score_base > 0:
        margin = (benchmark_score_adapter - benchmark_score_base) / benchmark_score_base
        decision.margin = margin
        if margin < margin_required:
            decision.reason = (
                f"insufficient margin: {margin:.4f} < {margin_required} "
                f"(no held-out score, benchmark margin={margin:.4f})"
            )
            return decision
    else:
        # Both base scores are non-positive: 0.0 vs 0.0 is not a win
        decision.reason = (
            f"no clear win: zero scores (adapter={heldout_score_adapter:.4f}, "
            f"base={heldout_score_base:.4f})"
        )
        return decision

    # Promotion decision
    if first_promotion:
        decision.notify = True
        decision.reason = (
            f"candidate ready (first promotion): notify for approval "
            f"(adapter={heldout_score_adapter:.4f}, base={heldout_score_base:.4f})"
        )
    else:
        decision.promoted = True
        decision.reason = (
            f"promoted (adapter={heldout_score_adapter:.4f}, "
            f"base={heldout_score_base:.4f}, margin={margin:.4f})"
        )

    return decision


# ---------------------------------------------------------------------------
# Promotion state management
# ---------------------------------------------------------------------------

def load_promotion_state(kb_root: Optional[Path] = None) -> Dict[str, Any]:
    """Load the promotion state file."""
    kb = kb_root or DEFAULT_KB_ROOT
    state_path = kb / REPORTS_DIR / PROMOTION_STATE_FILE
    if not state_path.exists():
        return {}
    try:
        return json.loads(state_path.read_text())
    except (ValueError, TypeError, OSError):
        return {}


def save_promotion_state(
    state: Dict[str, Any], kb_root: Optional[Path] = None
) -> None:
    """Save the promotion state file."""
    kb = kb_root or DEFAULT_KB_ROOT
    state_path = kb / REPORTS_DIR / PROMOTION_STATE_FILE
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2))


def has_prior_promotion(kb_root: Optional[Path] = None) -> bool:
    """Check if there have been any prior promotions."""
    state = load_promotion_state(kb_root)
    return bool(state.get("promotions"))


def record_promotion(
    adapter_id: str, kb_root: Optional[Path] = None
) -> None:
    """Record a promotion in the state file."""
    state = load_promotion_state(kb_root)
    if "promotions" not in state:
        state["promotions"] = []
    state["promotions"].append({
        "adapter_id": adapter_id,
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    })
    save_promotion_state(state, kb_root)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

_ADAPTER_ID_RE = re.compile(r"^adapter-\d{8}-\d+$")


def validate_adapter_id(adapter_id: str) -> bool:
    """Validate that an adapter ID matches the expected pattern."""
    return bool(_ADAPTER_ID_RE.match(adapter_id))


def promote_adapter(
    adapter_id: str, kb_root: Optional[Path] = None, force: bool = False,
) -> bool:
    """Promote an adapter (wrapper around the shell script).

    This is a thin wrapper around ops/tuning/promote-adapter.sh that
    can be called from Python.  In tests the shell script is invoked
    directly via subprocess.
    """
    script = Path(__file__).parent.parent.parent / "ops" / "tuning" / "promote-adapter.sh"
    cmd = ["bash", str(script)]
    if force:
        cmd.append("--force")
    cmd.append(adapter_id)
    env = os.environ.copy()
    if kb_root:
        env[external_names.KB_ROOT_ENV] = str(kb_root)
        env[external_names.LEGACY_KB_ROOT_ENV] = str(kb_root)  # older shell scripts
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, env=env)
    return proc.returncode == 0


# ---------------------------------------------------------------------------
# Serve command builder
# ---------------------------------------------------------------------------

def _serve_context_length() -> int:
    try:
        return lora_config.serve_context_length()
    except LoraConfigError:
        return int(lora_config.DEFAULTS["serve_context_length"])


def build_serve_invocation(
    adapter_id: Optional[str] = None,
    port: int = PORT,
    base_model: Optional[str] = None,
    fused_model_path: Optional[str] = None,
) -> List[str]:
    """Build the Rapid-MLX command that serves the base or a fused model.

    Rapid-MLX has no ``--adapter-path``, so an adapter is served as its
    fused copy (see ``fuse_adapter``).

    Args:
        adapter_id: If given, serves the fused model copy for that adapter.
        port: Port to serve on.
        base_model: Base model name (used when no adapter/fused model).
        fused_model_path: Explicit path to a fused model directory.

    Returns:
        The serve command as a list of arguments.
    """
    if fused_model_path:
        model = str(fused_model_path)
    elif adapter_id:
        model = str(fused_model_dir(adapter_id))
    else:
        model = base_model or resolve_base_model()
    return [
        "rapid-mlx",
        "serve",
        model,
        "--port", str(port),
        "--host", "127.0.0.1",
        "--no-spec-decode",
        "--context-length", str(_serve_context_length()),
    ]


# ---------------------------------------------------------------------------
# Fusing (mlx_lm.fuse) into a separate, versioned model copy
# ---------------------------------------------------------------------------

FUSED_OK_MARKER = ".fused-ok"
FUSE_MIN_FREE_GB = 40.0  # a fused 35B-A3B 4-bit copy is ~20 GB; keep headroom


def fused_model_dir(adapter_id: str, fused_root: Optional[Path] = None) -> Path:
    """Where the fused copy of *adapter_id* lives (never the base model dir)."""
    return Path(fused_root or FUSED_MODELS_DIR) / adapter_id


def _min_fuse_free_bytes() -> int:
    raw = os.environ.get("FACTORY_LORA_FUSE_MIN_FREE_GB")
    try:
        gb = float(raw) if raw is not None else FUSE_MIN_FREE_GB
    except ValueError:
        gb = FUSE_MIN_FREE_GB
    return int(gb * 1024 ** 3)


def _free_bytes(path: Path) -> Optional[int]:
    """Free bytes on the volume holding *path* (or its nearest existing parent)."""
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        st = os.statvfs(p)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize


def _base_model_dirs(base_model: str) -> List[Path]:
    """Directories that hold the base model weights (HF cache, or a local path)."""
    hub = Path(
        os.environ.get("HF_HUB_CACHE")
        or os.path.join(os.environ.get("HF_HOME") or "~/.cache/huggingface", "hub")
    ).expanduser()
    dirs = [hub / ("models--" + base_model.replace("/", "--"))]
    local = Path(base_model).expanduser()
    if local.exists():
        dirs.append(local)
    return dirs


def _overlaps(a: Path, b: Path) -> bool:
    a, b = Path(a).resolve(), Path(b).resolve()
    return a == b or b in a.parents or a in b.parents


# Files that decide when generation stops and how the chat is framed.  A LoRA
# changes weights only, so the fused copy must carry the base model's versions.
STOP_CONFIG_FILES = ("generation_config.json", "tokenizer_config.json",
                     "special_tokens_map.json", "chat_template.jinja")


def _base_snapshot_dirs(base_model: str) -> List[Path]:
    """Directories that hold the base model's config files (local dir, or HF snapshots)."""
    out: List[Path] = []
    for d in _base_model_dirs(base_model):
        try:
            if (d / "config.json").is_file():
                out.append(d)
            snaps = d / "snapshots"
            if snaps.is_dir():
                out += sorted((p for p in snaps.iterdir() if p.is_dir()),
                              key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            continue
    return out


def restore_base_stop_config(fused_dir: Path, base_model: str) -> List[str]:
    """Guard: give the fused copy the base model's stop-token config.

    mlx_lm.fuse re-saves the tokenizer and config.  A LoRA changes weights
    only, so the fused copy should carry the base's stop tokens; this keeps
    that true if a fuse ever writes different ones.  It is a guard, not the
    fix for the runaway replies seen in the 2026-12-14 eval: there the fused
    copy's stop config already matched the base's.  The base's stop-token
    files are copied over the fused copy and
    ``config.json``'s ``eos_token_id`` is set to the base's.  Returns what was
    changed; when the base model's files cannot be found nothing changes.
    """
    changed: List[str] = []
    fused_dir = Path(fused_dir)
    snaps = _base_snapshot_dirs(base_model)
    for name in STOP_CONFIG_FILES:
        src = next((d / name for d in snaps if (d / name).is_file()), None)
        if src is None:
            continue
        dst = fused_dir / name
        try:
            data = src.read_bytes()
            if dst.is_file() and dst.read_bytes() == data:
                continue
            dst.write_bytes(data)
        except OSError as e:
            logger.warning("Could not restore %s in %s: %s", name, fused_dir, e)
            continue
        changed.append(name)
    base_cfg = next((d / "config.json" for d in snaps if (d / "config.json").is_file()), None)
    fused_cfg = fused_dir / "config.json"
    if base_cfg is not None and fused_cfg.is_file():
        try:
            base_eos = json.loads(base_cfg.read_text()).get("eos_token_id")
            cfg = json.loads(fused_cfg.read_text())
            if base_eos is not None and cfg.get("eos_token_id") != base_eos:
                cfg["eos_token_id"] = base_eos
                fused_cfg.write_text(json.dumps(cfg, indent=2))
                changed.append("config.json eos_token_id")
        except (OSError, ValueError, AttributeError) as e:
            logger.warning("Could not restore eos_token_id in %s: %s", fused_cfg, e)
    if changed:
        logger.info("Fused copy %s: restored base stop config %s", fused_dir, changed)
    return changed


def fuse_adapter(
    adapter_id: str,
    base_model: Optional[str] = None,
    runner: Optional[Callable[[List[str]], Any]] = None,
    fused_root: Optional[Path] = None,
    free_bytes_fn: Optional[Callable[[Path], Optional[int]]] = None,
) -> Path:
    """Fuse an adapter into its own copy of the base model and return its path.

    The copy goes to ``<fused_root>/<adapter_id>`` (default FUSED_MODELS_DIR);
    the base model is never written to.  A completed copy (marked with
    FUSED_OK_MARKER) is reused.  An unmarked copy is a leftover from an
    interrupted fuse and is rebuilt.  mlx_lm.fuse writes to ``<id>.partial``,
    which is renamed into place only on success and removed on failure.
    Fails closed (RuntimeError) on a missing adapter, too little disk, an
    overlap with the base model directory, or a failed fuse.
    """
    if not validate_adapter_id(adapter_id):
        raise ValueError(f"invalid adapter id: {adapter_id!r}")
    base_model = base_model or resolve_base_model()
    adapter_dir = lora_config.find_adapter_dir(ADAPTERS_DIR, adapter_id, base_model)
    if adapter_dir is None:
        raise RuntimeError(f"adapter directory not found: {ADAPTERS_DIR / adapter_id}")
    recorded = lora_config.adapter_recorded_base(adapter_dir)
    if not recorded:
        raise RuntimeError(f"adapter {adapter_id} records no base model (lora_config.yaml 'model'); "
                           f"it cannot be shown to match the live base {base_model}")
    if not lora_config.bases_match(recorded, base_model):
        raise RuntimeError(
            f"adapter {adapter_id} was trained on {recorded}, but the live base model is {base_model}; "
            "refusing to fuse or serve it"
        )

    target = fused_model_dir(adapter_id, fused_root)
    partial = target.with_name(target.name + ".partial")
    for base_dir in _base_model_dirs(base_model):
        if _overlaps(target, base_dir) or _overlaps(partial, base_dir):
            raise RuntimeError(
                f"refusing to fuse into {target}: it overlaps the base model at {base_dir}"
            )

    if (target / FUSED_OK_MARKER).is_file():
        restore_base_stop_config(target, base_model)  # guard; no-op when the fuse kept them
        return target
    for stale in (target, partial):
        if stale.exists():
            logger.warning("Removing incomplete fused copy %s", stale)
            shutil.rmtree(stale)

    need = _min_fuse_free_bytes()
    free = (free_bytes_fn or _free_bytes)(target.parent)
    if free is None or free < need:
        raise RuntimeError(
            f"not enough disk to fuse {adapter_id}: need {need / 1024 ** 3:.0f} GB free "
            f"on {target.parent}, have "
            f"{'unknown' if free is None else f'{free / 1024 ** 3:.1f} GB'}"
        )
    target.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        lora_config.trainer_python(), "-m", "mlx_lm.fuse",
        "--model", base_model,
        "--adapter-path", str(adapter_dir),
        "--save-path", str(partial),
    ]
    res = _run_cmd(cmd, runner)
    rc = getattr(res, "returncode", 1)
    if rc != 0 or not partial.is_dir():
        shutil.rmtree(partial, ignore_errors=True)
        detail = getattr(res, "stderr", "") or getattr(res, "stdout", "")
        raise RuntimeError(f"mlx_lm.fuse failed for {adapter_id} (rc={rc}): {detail}".strip())
    os.replace(partial, target)
    restore_base_stop_config(target, base_model)
    (target / FUSED_OK_MARKER).write_text(json.dumps({
        "adapter_id": adapter_id,
        "base_model": base_model,
        "fused_at": datetime.now(timezone.utc).isoformat(),
    }))
    return target


def remove_fused_model(adapter_id: str, fused_root: Optional[Path] = None) -> None:
    """Delete the fused copy of an adapter that was not kept (frees ~20 GB)."""
    if not validate_adapter_id(adapter_id):
        return
    target = fused_model_dir(adapter_id, fused_root)
    for path in (target, target.with_name(target.name + ".partial")):
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)


# --- freeing :8000 for training (only through factory/model/server_restart.py) -----------------

FREE_8000_REASON = "LoRA training needs memory"
# Skip reasons from _train_freeing_8000 that are clean skips (nothing trained).
FREE_SKIP_PREFIXES = (f"could not free :{PORT}", f"not enough free memory even with :{PORT} stopped")


def _restart_deps() -> Any:
    from factory import memory_pressure
    from factory.model import server_restart
    return server_restart.Deps(escalate=memory_pressure._escalate)


def free_model_server(reason: str, jobs_dir: Path) -> Any:
    """guarded_stop of :8000 under the same guards and rate limit as the memory-pressure restart."""
    from factory import memory_pressure
    from factory.model import server_restart
    cfg = memory_pressure.config()
    return server_restart.guarded_stop(reason, str(jobs_dir), _restart_deps(),
                                       min_gap_s=float(cfg["restart_gap_s"]))


def restore_model_server(reason: str, jobs_dir: Path) -> Any:
    """guarded_start of :8000: never refused; verifies, rolls back and escalates on failure."""
    from factory import memory_pressure
    from factory.model import server_restart
    cfg = memory_pressure.config()
    return server_restart.guarded_start(reason, str(jobs_dir), _restart_deps(),
                                        verify_s=float(cfg["verify_s"]))


def _escalate_restore_failure(msg: str) -> None:
    try:
        from factory import memory_pressure
        memory_pressure._escalate(msg)
    except Exception as e:  # noqa: BLE001 -- best effort; the report line already says it
        logger.error("could not escalate: %s", e)


@contextlib.contextmanager
def _signals_raise() -> Any:
    """While :8000 is stopped for training, SIGTERM raises SystemExit (SIGINT already raises
    KeyboardInterrupt) so the restore in ``finally`` runs. Yields ``shield()``, which ignores both
    while the restore itself runs. Outside the main thread signals cannot be set: no-op."""
    if threading.current_thread() is not threading.main_thread():
        yield lambda: None
        return
    sigs = (signal.SIGTERM, signal.SIGINT)
    prev = {s: signal.getsignal(s) for s in sigs}

    def _exit(signum: int, frame: Any) -> None:
        raise SystemExit(128 + signum)

    def shield() -> None:
        for s in sigs:
            signal.signal(s, signal.SIG_IGN)

    signal.signal(signal.SIGTERM, _exit)
    try:
        yield shield
    finally:
        for s, h in prev.items():
            signal.signal(s, h if h is not None else signal.SIG_DFL)


def _run_cmd(cmd: List[str], runner: Optional[Callable[[List[str]], Any]] = None) -> Any:
    if runner:
        return runner(cmd)
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


# ---------------------------------------------------------------------------
# Candidate serving (second port, its own LaunchAgent)
# ---------------------------------------------------------------------------



def main_label() -> str:
    """The LaunchAgent that serves :8000 (serve_launchagent_label in config/lora.yaml)."""
    try:
        cfg = lora_config.load_config()
    except LoraConfigError:  # a broken lora.yaml must not stop the rollback guard finding the agent
        cfg = lora_config.DEFAULTS
    return str(cfg.get("serve_launchagent_label") or "")

CANDIDATE_LABEL = "com.example.rapidmlx.candidate"
BASE_ENDPOINT_NAME = "rapid-mlx-local"     # config/model-endpoints.yaml
CANDIDATE_ENDPOINT_NAME = "lora-candidate"  # config/model-endpoints.yaml
CANDIDATE_START_TIMEOUT_S = 900  # loading a 35B model from disk takes minutes
CANDIDATE_POLL_S = 5


class CandidateServeError(RuntimeError):
    """The candidate could not be served; the evaluation fails closed."""


@dataclass
class CandidateServer:
    adapter_id: str
    fused_dir: Path
    endpoint: Any  # factory.model.registry.Endpoint
    model_id: str


def _launch_agents_dir() -> Path:
    return Path(
        os.environ.get("LA_DIR")
        or os.environ.get("LAUNCH_AGENTS_DIR")
        or os.path.expanduser("~/Library/LaunchAgents")
    )


def candidate_plist_path() -> Path:
    return _launch_agents_dir() / f"{CANDIDATE_LABEL}.plist"


def _registry_endpoint(name: str, fallback_url: str, fallback_model: Any) -> Any:
    """The registry entry; when there is none, a loopback one for *fallback_model* (a string, or a
    callable that gives it -- only called when the fallback is actually needed)."""
    from factory.model.registry import Endpoint, UnknownEndpointError, get_endpoint

    try:
        return get_endpoint(name)
    except UnknownEndpointError:
        model = fallback_model() if callable(fallback_model) else fallback_model
        return Endpoint(name=name, base_url=fallback_url, model=model, local=True)


def base_endpoint() -> Any:
    """The live :8000 route from model_registry (what promotion would replace)."""
    from factory.model.registry import is_loopback_url

    # The registry entry (config/model-endpoints.yaml) is the source of truth; the fallback only
    # names the configured base (a missing registry never reintroduces a hard-coded model id).
    def _configured() -> str:
        try:
            return resolve_base_model()
        except LoraConfigError:  # the rollback guard must not depend on the LoRA settings being valid
            return ""

    ep = _registry_endpoint(BASE_ENDPOINT_NAME, f"http://127.0.0.1:{PORT}/v1", _configured)
    if not is_loopback_url(ep.base_url):
        raise CandidateServeError(f"base endpoint {ep.base_url} is not loopback")
    return ep


def candidate_endpoint(port: Optional[int] = None) -> Any:
    """The candidate route from model_registry, on *port* if given.

    Port order: *port*, $FACTORY_LORA_CANDIDATE_PORT, the registry entry,
    CANDIDATE_PORT.  Always 127.0.0.1 and never the live :8000 port.
    """
    import dataclasses
    ep = _registry_endpoint(
        CANDIDATE_ENDPOINT_NAME, f"http://127.0.0.1:{CANDIDATE_PORT}/v1", "lora-candidate",
    )
    if port is None:
        env_port = os.environ.get("FACTORY_LORA_CANDIDATE_PORT")
        port = int(env_port) if env_port else (urlparse(ep.base_url).port or CANDIDATE_PORT)
    if int(port) == PORT:
        raise CandidateServeError(f"candidate port must not be the live port {PORT}")
    return dataclasses.replace(ep, base_url=f"http://127.0.0.1:{int(port)}/v1", local=True)


def resolve_rapid_mlx_bin() -> Optional[str]:
    """The rapid-mlx binary the main LaunchAgent runs (same order as serve-lib.sh)."""
    env_bin = os.environ.get("RAPID_MLX_BIN")
    if env_bin:
        return env_bin if os.access(env_bin, os.X_OK) else None
    main_plist = _launch_agents_dir() / f"{main_label()}.plist"
    if main_plist.is_file():
        try:
            with open(main_plist, "rb") as f:
                args = plistlib.load(f).get("ProgramArguments", [])
            m = re.search(r"(\S*rapid-mlx\S*)(?:\s+-[-\w]+)*\s+serve\b", " ".join(str(a) for a in args))
        except Exception:
            m = None
        if m and m.group(1).startswith("/"):
            return m.group(1) if os.access(m.group(1), os.X_OK) else None
    home_bin = os.path.expanduser("~/.local/bin/rapid-mlx")
    return home_bin if os.access(home_bin, os.X_OK) else None


def build_candidate_plist(fused_dir: Path, port: int, rapid_mlx_bin: str) -> Dict[str, Any]:
    """LaunchAgent for the candidate: runs once, never restarted by launchd."""
    argv = build_serve_invocation(fused_model_path=str(fused_dir), port=port)
    argv[0] = rapid_mlx_bin
    cmd = (
        "mkdir -p /tmp/rapidmlx && exec "
        + " ".join(shlex.quote(a) for a in argv)
        + " >> /tmp/rapidmlx/candidate-serve.log 2>&1"
    )
    return {
        "Label": CANDIDATE_LABEL,
        "RunAtLoad": True,
        "KeepAlive": False,
        "ProgramArguments": ["/bin/sh", "-c", cmd],
    }


def _default_client_factory(endpoint: Any) -> Any:
    return endpoint.client(timeout=300.0)


def _list_models(client: Any) -> Optional[List[str]]:
    try:
        return list(client.models())
    except Exception:
        return None


def _candidate_alive(runner: Optional[Callable[[List[str]], Any]] = None) -> bool:
    res = _run_cmd(["launchctl", "print", f"gui/{os.getuid()}/{CANDIDATE_LABEL}"], runner)
    if getattr(res, "returncode", 1) != 0:
        return False
    return "state = not running" not in (getattr(res, "stdout", "") or "")


def wait_for_models(
    endpoint: Any,
    client_factory: Optional[Callable[[Any], Any]] = None,
    timeout_s: float = 0.0,
    alive: Optional[Callable[[], bool]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Optional[str]:
    """Poll ``/v1/models`` until it lists a model; return its id, or None.

    Returns None on timeout or as soon as *alive* reports the server exited.
    """
    client = (client_factory or _default_client_factory)(endpoint)
    deadline = clock() + timeout_s
    while True:
        ids = _list_models(client)
        if ids:
            return ids[0]
        if alive is not None and not alive():
            return None
        if clock() >= deadline:
            return None
        sleep(CANDIDATE_POLL_S)


def serve_candidate(
    adapter_id: str,
    base_model: Optional[str] = None,
    port: Optional[int] = None,
    runner: Optional[Callable[[List[str]], Any]] = None,
    jobs_dir: Optional[Path] = None,
    fused_root: Optional[Path] = None,
    client_factory: Optional[Callable[[Any], Any]] = None,
    timeout_s: Optional[float] = None,
    sleep: Callable[[float], None] = time.sleep,
    self_pid: Optional[int] = None,
    cron_jobs_path: Optional[Path] = None,
) -> CandidateServer:
    """Fuse *adapter_id* and serve the fused copy on the candidate port.

    :8000 keeps serving while this runs.  Starts only when the factory is
    idle (checked before the fuse and again before launch), never touches a
    process it did not start, and returns only once ``/v1/models`` on the
    candidate port answers.  Raises CandidateServeError otherwise; anything
    it started is stopped first.  Call ``stop_candidate`` when done.

    factory-100: the idle check ignores the LoRA run serving the candidate
    (``is_factory_idle(exclude_self=True)``; *self_pid* defaults to this
    process), so the weekly cron does not count itself as busy.
    """
    def busy() -> Optional[str]:
        return factory_busy_reason(
            runner=runner, jobs_dir=jobs_dir, exclude_self=True,
            self_pid=self_pid, cron_jobs_path=cron_jobs_path,
        )

    why = busy()
    if why:
        raise CandidateServeError(f"factory is not idle: {why}")
    endpoint = candidate_endpoint(port)
    factory = client_factory or _default_client_factory
    plist = candidate_plist_path()
    if plist.exists() and not stop_candidate(runner=runner):
        raise CandidateServeError("a previous candidate server could not be stopped")
    if _list_models(factory(endpoint)) is not None:
        raise CandidateServeError(
            f"{endpoint.base_url} is already answering; it was not started by this "
            "job, so it is left alone"
        )
    rapid_bin = resolve_rapid_mlx_bin()
    if not rapid_bin:
        raise CandidateServeError("rapid-mlx binary not found")
    try:
        fused_dir = fuse_adapter(adapter_id, base_model or None, runner=runner, fused_root=fused_root)
    except (RuntimeError, ValueError, OSError) as e:
        raise CandidateServeError(f"fuse failed: {e}") from e
    why = busy()
    if why:
        raise CandidateServeError(f"factory became busy while fusing: {why}")

    cand_port = urlparse(endpoint.base_url).port
    plist.parent.mkdir(parents=True, exist_ok=True)
    with open(plist, "wb") as f:
        plistlib.dump(build_candidate_plist(fused_dir, cand_port, rapid_bin), f)
    res = _run_cmd(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist)], runner)
    if getattr(res, "returncode", 1) != 0:
        stop_candidate(runner=runner)
        plist.unlink(missing_ok=True)
        raise CandidateServeError(
            f"launchctl bootstrap failed: {getattr(res, 'stderr', '') or ''}".strip()
        )

    if timeout_s is None:
        timeout_s = float(os.environ.get("FACTORY_LORA_CANDIDATE_TIMEOUT_S") or CANDIDATE_START_TIMEOUT_S)
    model_id = wait_for_models(
        endpoint, factory, timeout_s=timeout_s,
        alive=lambda: _candidate_alive(runner), sleep=sleep,
    )
    if not model_id:
        stop_candidate(runner=runner)
        raise CandidateServeError(
            f"candidate not healthy on {endpoint.base_url} within {timeout_s:.0f}s"
        )
    return CandidateServer(adapter_id, fused_dir, endpoint, model_id)


def stop_candidate(runner: Optional[Callable[[List[str]], Any]] = None) -> bool:
    """Stop the candidate LaunchAgent this module started, if any.

    Only the candidate label is touched.  Returns False (and keeps the plist)
    if launchd still has the service loaded after ``bootout``.
    """
    plist = candidate_plist_path()
    if not plist.exists():
        return True
    target = f"gui/{os.getuid()}/{CANDIDATE_LABEL}"
    res = _run_cmd(["launchctl", "bootout", target], runner)
    if getattr(res, "returncode", 1) != 0:
        still = _run_cmd(["launchctl", "print", target], runner)
        if getattr(still, "returncode", 1) == 0:
            logger.error("Candidate server %s still loaded after bootout", target)
            return False
    plist.unlink(missing_ok=True)
    return True


# ---------------------------------------------------------------------------
# Benchmark against an endpoint (base :8000 or the candidate port)
# ---------------------------------------------------------------------------

CODE_BENCH_PROMPT = (
    "Implement this task in Python.\n\n{spec}\n\n"
    "Reply with one fenced code block per file.  The first line inside each "
    "block must be `# file: <name>.py`.  Include the pytest test file."
)
_FILE_BLOCK_RE = re.compile(
    r"```[A-Za-z0-9_+-]*[ \t]*\n[ \t]*#\s*file:\s*([A-Za-z0-9_][A-Za-z0-9_.-]*\.py)[ \t]*\n(.*?)```",
    re.S,
)
CARD_TEST_TIMEOUT_S = 120


REASONING_ONLY = "reasoning-only reply (no answer within eval_max_tokens)"
TRUNCATED = "truncated at eval_max_tokens (no stop token)"
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)


@dataclass
class ArmScore:
    """One arm's score, or why it has none.  *score* is None unless at least
    ``min_ok_share`` of the items produced a scorable reply; it is the mean
    over those items only (a failed item is never averaged in as 0)."""
    score: Optional[float]
    n_ok: int = 0
    n_total: int = 0
    error: str = ""
    failures: Dict[str, int] = field(default_factory=dict)

    @property
    def counts(self) -> str:
        return f"{self.n_ok}/{self.n_total}"


_ARM_LABELS = {"benchmark_base": "benchmark base", "benchmark_adapter": "benchmark candidate",
               "heldout_base": "held-out base", "heldout_adapter": "held-out candidate"}


@dataclass
class EvalResult:
    """Both arms' scores.  *error* is set when any arm that ran has no valid
    score; then the eval is an error, not a result.  A held-out set that does
    not exist is not run (0.0, the benchmark decides)."""
    bench_base: Optional[float]
    bench_adapter: Optional[float]
    heldout_base: Optional[float] = 0.0
    heldout_adapter: Optional[float] = 0.0
    error: str = ""
    counts: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_arms(cls, arms: Dict[str, ArmScore]) -> "EvalResult":
        def score(key: str, default: Optional[float]) -> Optional[float]:
            return arms[key].score if key in arms else default

        errors = [f"{_ARM_LABELS[k]}: {a.error}" for k, a in arms.items() if a.score is None]
        if "benchmark_base" not in arms or "benchmark_adapter" not in arms:
            errors.insert(0, "benchmark not run for both arms")
        return cls(score("benchmark_base", None), score("benchmark_adapter", None),
                   score("heldout_base", 0.0), score("heldout_adapter", 0.0),
                   error="; ".join(errors), counts={k: a.counts for k, a in arms.items()})


def _counts_line(counts: Dict[str, str]) -> str:
    return ", ".join(f"{_ARM_LABELS.get(k, k)} {v}" for k, v in counts.items())


def _arm_result(scores: List[float], failures: Dict[str, int], n_total: int,
                settings: "lora_config.EvalSettings") -> ArmScore:
    n_ok = len(scores)
    if n_total == 0:
        return ArmScore(None, 0, 0, "nothing to score")
    if n_ok == 0 or n_ok / n_total < settings.min_ok_share:
        why = ", ".join(f"{k} x{v}" for k, v in sorted(failures.items()))
        return ArmScore(None, n_ok, n_total,
                        f"only {n_ok}/{n_total} items scorable (need {settings.min_ok_share:.0%}): {why}",
                        dict(failures))
    return ArmScore(round(sum(scores) / n_ok, 4), n_ok, n_total, "", dict(failures))


def _strip_reasoning(text: str) -> Tuple[str, bool]:
    """Remove ``<think>`` blocks (an unclosed one runs to the end); True if any was there."""
    out = _THINK_BLOCK_RE.sub("", text)
    had = out != text
    if "</think>" in out.lower():  # template opened the block in the prompt
        out, had = re.split(r"</think>", out, flags=re.I)[-1], True
    m = re.search(r"<think>", out, re.I)
    if m:
        out, had = out[:m.start()], True
    return out, had


def chat_reply(client: Any, model: str, prompt: str,
               settings: "lora_config.EvalSettings") -> Tuple[str, str]:
    """One deterministic completion: (answer text, "") or ("", why it is not scorable).

    A failed request is retried ``settings.retries`` times.  A reply with only
    reasoning (``reasoning_content`` or an unclosed ``<think>``), no text, or
    text cut off at ``max_tokens`` (``finish_reason == "length"``) is not an
    answer.  The same function and settings serve both arms.
    """
    why = "request failed"
    for _ in range(settings.retries + 1):
        try:
            body = client.chat(
                [{"role": "user", "content": prompt}],
                model=model, max_tokens=settings.max_tokens, temperature=0.0,
            )
        except Exception as e:  # noqa: BLE001 -- network, HTTP, timeout
            why = f"request failed ({type(e).__name__})"
            logger.warning("Eval request failed: %s", e)
            continue
        try:
            choice = body["choices"][0]
            msg = choice.get("message") or {}
            content = str(msg.get("content") or "")
            reasoning = msg.get("reasoning_content") or msg.get("reasoning")
        except (KeyError, IndexError, TypeError, AttributeError):
            return "", "malformed reply"
        text, had_think = _strip_reasoning(content)
        cut_off = choice.get("finish_reason") == "length"
        if text.strip():
            # A reply cut off at the cap is not an answer: its code or fix is
            # incomplete, and a model that never stops must not score as wrong.
            return ("", TRUNCATED) if cut_off else (text, "")
        if reasoning or had_think or cut_off:
            return "", REASONING_ONLY
        return "", "empty reply"
    return "", why


# Post-promotion chat smoke check: fixed prompts and the on-topic pattern each reply must match.
CHAT_CHECK_PROMPTS: Tuple[Tuple[str, str], ...] = (
    ("Say hi.", r"\b(hi|hello|hey|greetings)\b"),
    ("Write a Python function add(a, b) that returns the sum of a and b.", r"\bdef\s+add\b|\blambda\b"),
)
_LEAK_RE = re.compile(
    r"</?think>|\A\s*(thinking process|let me think|okay,? (so )?the user|the user (is asking|wants|asked))",
    re.I)


def chat_check(endpoint: Any, model: str, client_factory: Optional[Callable[[Any], Any]] = None,
               settings: Optional["lora_config.EvalSettings"] = None) -> str:
    """Send CHAT_CHECK_PROMPTS to *endpoint*; "" when every reply passes, else why one failed.

    A reply passes only with a real final answer, no leaked reasoning or think tags, a stop
    finish (``finish_reason == "stop"``) and text that matches the prompt's topic.
    """
    s = settings or lora_config.eval_settings()
    client = _eval_client(endpoint, client_factory, s)
    for prompt, topic in CHAT_CHECK_PROMPTS:
        try:
            body = client.chat([{"role": "user", "content": prompt}],
                               model=model, max_tokens=s.max_tokens, temperature=0.0)
            choice = body["choices"][0]
            content = str((choice.get("message") or {}).get("content") or "")
            finish = choice.get("finish_reason")
        except Exception as e:  # noqa: BLE001 -- network, HTTP, malformed body
            return f"chat check {prompt!r}: no usable reply ({type(e).__name__})"
        if _LEAK_RE.search(content):
            return f"chat check {prompt!r}: reply leaks reasoning or think tags"
        if not content.strip():
            return f"chat check {prompt!r}: no final answer"
        if finish != "stop":
            return f"chat check {prompt!r}: reply did not end with a stop token (finish_reason={finish})"
        if not re.search(topic, content, re.I):
            return f"chat check {prompt!r}: reply is off topic"
    return ""


def _eval_client(endpoint: Any, client_factory: Optional[Callable[[Any], Any]],
                 settings: "lora_config.EvalSettings") -> Any:
    if client_factory is not None:
        return client_factory(endpoint)
    return endpoint.client(timeout=settings.request_timeout_s)


def warm_up(endpoint: Any, model: str, client_factory: Optional[Callable[[Any], Any]] = None,
            settings: Optional["lora_config.EvalSettings"] = None) -> str:
    """One short unscored request so a freshly loaded server is warm; "" or why it failed."""
    s = settings or lora_config.eval_settings()
    return chat_reply(_eval_client(endpoint, client_factory, s), model, "Reply with: OK", s)[1]


class _Requests:
    """Sends one arm's requests.  After ``max_consecutive_failures`` requests
    in a row that got no reply (or with a *skip* reason from the start) the rest are not
    sent and count under that reason, so a hung endpoint costs a few timeouts,
    not one per item."""

    def __init__(self, client: Any, model: str, settings: "lora_config.EvalSettings",
                 skip: str = "") -> None:
        self.client, self.model, self.s, self.skip, self.streak = client, model, settings, skip, 0

    def reply(self, prompt: str) -> Tuple[str, str]:
        if self.skip:
            return "", self.skip
        text, why = chat_reply(self.client, self.model, prompt, self.s)
        # Only unanswered requests count: an empty, reasoning-only or truncated
        # reply did come back, so the server is not hung.
        self.streak = self.streak + 1 if why.startswith("request failed") else 0
        if self.streak >= self.s.max_consecutive_failures:
            self.skip = f"not sent after {self.streak} unanswered requests in a row"
        return text, why


def score_records_arm(
    records: List[Dict[str, Any]],
    endpoint: Any,
    model: str,
    client_factory: Optional[Callable[[Any], Any]] = None,
    settings: Optional["lora_config.EvalSettings"] = None,
    skip: str = "",
) -> ArmScore:
    """Score prompt/expected records (review/fix or chat) against *endpoint*.

    With *skip* set no request is sent and every item counts under that reason.
    """
    s = settings or lora_config.eval_settings()
    req = _Requests(None if skip else _eval_client(endpoint, client_factory, s), model, s, skip)
    scores: List[float] = []
    failures: Dict[str, int] = {}
    n_total = 0
    for record in records:
        prompt, expected = _record_prompt_expected(record)
        if not prompt and not expected:
            continue
        n_total += 1
        text, why = req.reply(prompt)
        if why:
            failures[why] = failures.get(why, 0) + 1
            continue
        scores.append(_similarity(text, expected))
    return _arm_result(scores, failures, n_total, s)


def score_endpoint_records(
    records: List[Dict[str, Any]],
    endpoint: Any,
    model: str,
    client_factory: Optional[Callable[[Any], Any]] = None,
) -> Optional[float]:
    """``score_records_arm`` score: None when the arm has no valid score."""
    return score_records_arm(records, endpoint, model, client_factory).score


def extract_code_files(text: str) -> Dict[str, str]:
    """``# file: name.py`` fenced blocks → {name: source}.  Bare names only."""
    return {name: body for name, body in _FILE_BLOCK_RE.findall(text or "") if "/" not in name}


def _default_test_runner(cmd: List[str], cwd: str, timeout: int) -> Any:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)


def run_card_tests(
    files: Dict[str, str],
    test_runner: Optional[Callable[[List[str], str, int], Any]] = None,
) -> Optional[bool]:
    """Write *files* to a temp dir and run pytest there; True if it passes.

    None when the test runner itself failed (timed out or could not start):
    that is no verdict on the code.
    """
    if not any(name.startswith("test_") for name in files):
        return False
    with tempfile.TemporaryDirectory(prefix="lora-bench-") as d:
        for name, body in files.items():
            (Path(d) / name).write_text(body, encoding="utf-8")
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
        try:
            res = (test_runner or _default_test_runner)(cmd, d, CARD_TEST_TIMEOUT_S)
        except (subprocess.TimeoutExpired, OSError) as e:
            logger.warning("Canary test runner failed: %s", e)
            return None
        return getattr(res, "returncode", 1) == 0


def score_canary_arm(
    cards_dir: Path,
    endpoint: Any,
    model: str,
    client_factory: Optional[Callable[[Any], Any]] = None,
    test_runner: Optional[Callable[[List[str], str, int], Any]] = None,
    settings: Optional["lora_config.EvalSettings"] = None,
    skip: str = "",
) -> ArmScore:
    """Pass rate of the class-O canary cards when *endpoint* writes the code.

    Each card's spec goes to the endpoint in one request; the returned files
    are written to a temp dir and the card passes if pytest passes there.
    A failed request, a reply with no answer or no ``# file:`` block, or a
    test-runner failure is not scorable (counted, never a fail).  Unlike
    bench/s2_canary.py (an engine bound to :8000), this measures whichever
    model *endpoint* serves.
    """
    from bench.s2_canary import load_cards

    s = settings or lora_config.eval_settings()
    try:
        cards = load_cards(cards_dir)
    except (OSError, ValueError) as e:
        logger.warning("Canary cards unusable (%s): %s", cards_dir, e)
        return ArmScore(None, error=f"canary cards unusable: {e}")
    cards = [c for c in cards if str(c.data_class).strip().lower() in ("o", "class-o", "class_o")]
    if not cards:
        return ArmScore(None, error=f"no class-O canary cards in {cards_dir}")
    req = _Requests(None if skip else _eval_client(endpoint, client_factory, s), model, s, skip)
    scores: List[float] = []
    failures: Dict[str, int] = {}
    for card in cards:
        text, why = req.reply(CODE_BENCH_PROMPT.format(spec=card.spec))
        files = extract_code_files(text) if not why else {}
        if not why and not files:
            why = "unparsable reply (no # file: block)"
        passed = run_card_tests(files, test_runner=test_runner) if not why else None
        if not why and passed is None:
            why = "test runner failed"
        if why:
            failures[why] = failures.get(why, 0) + 1
            continue
        scores.append(1.0 if passed else 0.0)
    return _arm_result(scores, failures, len(cards), s)


def score_canary_cards(
    cards_dir: Path,
    endpoint: Any,
    model: str,
    client_factory: Optional[Callable[[Any], Any]] = None,
    test_runner: Optional[Callable[[List[str], str, int], Any]] = None,
) -> Optional[float]:
    """``score_canary_arm`` score: None when the arm has no valid score."""
    return score_canary_arm(cards_dir, endpoint, model, client_factory, test_runner).score


def benchmark_arm(
    benchmark_path: Optional[Path],
    endpoint: Any,
    model: str,
    client_factory: Optional[Callable[[Any], Any]] = None,
    test_runner: Optional[Callable[[List[str], str, int], Any]] = None,
    settings: Optional["lora_config.EvalSettings"] = None,
    skip: str = "",
) -> ArmScore:
    """Score the benchmark against the model served at *endpoint*.

    A directory is read as canary cards (``score_canary_arm``), a file as
    prompt/expected JSONL (``score_records_arm``).
    """
    if benchmark_path is None or str(benchmark_path) == "":
        return ArmScore(None, error="no benchmark configured")
    bench = Path(benchmark_path)
    if bench.is_dir():
        return score_canary_arm(bench, endpoint, model, client_factory, test_runner, settings, skip)
    if not bench.is_file():
        return ArmScore(None, error=f"benchmark not found: {bench}")
    records = load_jsonl(bench)
    if not records:
        return ArmScore(None, error=f"benchmark is empty: {bench}")
    return score_records_arm(records, endpoint, model, client_factory, settings, skip)


def run_benchmark(
    benchmark_path: Optional[Path],
    endpoint: Any,
    model: str,
    client_factory: Optional[Callable[[Any], Any]] = None,
    test_runner: Optional[Callable[[List[str], str, int], Any]] = None,
) -> Optional[float]:
    """``benchmark_arm`` score: None when there is nothing to run or no valid score."""
    return benchmark_arm(benchmark_path, endpoint, model, client_factory, test_runner).score


# ---------------------------------------------------------------------------
# Training job
# ---------------------------------------------------------------------------

class LoRATrainingJob:
    """Weekly QLoRA fine-tuning job for Qwen on review/fix pairs.

    Args:
        kb_root: KB root (default $KB_MEMORY_ROOT, else the external KB directory).
        flags_path: factory-flags.yaml override (tests).
        jobs_dir: handoffs jobs dir (default $HERMES_HOME/handoffs/jobs).
        runner: subprocess runner override (tests).
        now: clock override (tests).
        benchmark_path: benchmark JSONL file or canary-card dir
            (default bench/canary-cards).
        evaluate_fn: offline evaluation override (tests); when given, no
            candidate server is started.
        fused_models_dir: where fused candidate copies go (default
            FUSED_MODELS_DIR).
        client_factory: endpoint -> OpenAI-compatible client (tests).
        sleep: sleep override for the candidate health wait (tests).
    """

    def __init__(
        self,
        kb_root: Optional[str] = None,
        flags_path: Optional[str] = None,
        jobs_dir: Optional[str] = None,
        runner: Optional[Callable[[List[str]], Any]] = None,
        now: Optional[datetime] = None,
        benchmark_path: Optional[str] = None,
        evaluate_fn: Optional[Callable] = None,
        fused_models_dir: Optional[str] = None,
        client_factory: Optional[Callable[[Any], Any]] = None,
        sleep: Callable[[float], None] = time.sleep,
        gpu_probe: Optional[Callable[[], "gpu_fit.GpuSnapshot"]] = None,
        ladder: Optional[List["gpu_fit.Rung"]] = None,
        pause: Optional[lora_pause.TrainingPause] = None,
        requeue: Optional[Callable[[Dict[str, Any]], bool]] = None,
        cron_jobs_path: Optional[str] = None,
        self_pid: Optional[int] = None,
        mem_probe: Optional[Callable[[], Optional[float]]] = None,
        port_probe: Optional[Callable[[], Optional[str]]] = None,
        server_stop: Optional[Callable[[str], Any]] = None,
        server_start: Optional[Callable[[str], Any]] = None,
        chat_check: Optional[Callable[[Any, str], str]] = None,
    ) -> None:
        # chat_check: (endpoint, model) -> "" or why; the post-promotion chat smoke check
        # (default: module chat_check with this job's client_factory). Tests pass fakes.
        self._chat_check = chat_check
        # mem_probe: available GB (None = unknown); port_probe: why :8000 is busy (None = idle).
        # Defaults are available_mem_gb / port_busy_reason; tests pass fakes.
        self._mem_probe = mem_probe
        self._port_probe = port_probe
        # server_stop / server_start: reason -> server_restart.Result; defaults are the guarded
        # stop/start of :8000 (free_model_server / restore_model_server); tests pass fakes.
        self._server_stop = server_stop
        self._server_start = server_start
        self._server_stopped = False
        # factory-100: the idle gates ignore this run (self_pid, default this
        # process) and read cron_jobs_path (default <HERMES_HOME>/cron/jobs.json,
        # derived from jobs_dir when given) if a nested `hermes cron list` fails.
        self._self_pid = self_pid if self_pid is not None else os.getpid()
        # factory-99: gpu_probe (GPU measurement), ladder (configs to try),
        # pause (collector/factory-job pause), requeue (deferred rounds on
        # release) are overridable for tests; defaults are the real ones.
        self._gpu_probe = gpu_probe
        self._ladder = list(ladder) if ladder is not None else list(gpu_fit.LADDER)
        self._pause = pause
        self._requeue = requeue
        self._kb_root = Path(
            kb_root or external_names.kb_root_from_env(str(DEFAULT_KB_ROOT))
        ).resolve()
        self._flags_path = flags_path or os.environ.get("FLAGS_PATH")
        self._jobs_dir = Path(jobs_dir) if jobs_dir else Path(
            os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
        ) / "handoffs" / "jobs"
        if cron_jobs_path:
            self._cron_jobs_path = Path(cron_jobs_path)
        elif jobs_dir:
            # <HERMES_HOME>/handoffs/jobs -> <HERMES_HOME>/cron/jobs.json
            self._cron_jobs_path = Path(jobs_dir).parent.parent / "cron" / "jobs.json"
        else:
            self._cron_jobs_path = default_cron_jobs_path()
        self._runner = runner
        self._now = now or datetime.now(timezone.utc)
        self._date = self._now.astimezone(LA_TZ).strftime("%Y-%m-%d")
        self._date_compact = self._now.astimezone(LA_TZ).strftime("%Y%m%d")
        if benchmark_path is not None:
            self._benchmark_path = Path(benchmark_path) if benchmark_path else None
        elif DEFAULT_BENCHMARK_PATH.exists():
            self._benchmark_path = DEFAULT_BENCHMARK_PATH
        else:
            self._benchmark_path = None
        self._evaluate_fn = evaluate_fn
        self._fused_models_dir = Path(fused_models_dir) if fused_models_dir else None
        self._client_factory = client_factory
        self._sleep = sleep

    def run(self) -> TrainingReport:
        """Execute one training cycle and record its outcome.

        Every outcome, a skip included, is written to the training report and to
        ``last_run`` in lora-serving-state.json so the dashboard shows the reason.
        """
        report = self._run_cycle()
        if report.skipped and not report.adapter_id:  # a gate skip; a failed train already wrote one
            try:
                self._write_report(report)
            except OSError as e:
                logger.warning("could not write the LoRA skip report: %s", e)
        try:
            from factory.tuning import promotion_gate as gate

            result = "skipped" if report.skipped else (
                "eval_error" if report.eval_error else ("promoted" if report.promoted else "trained"))
            gate.record_last_run(self._kb_root, result, report.skipped_reason or report.summary(),
                                 report.adapter_id or None)
        except OSError as e:
            logger.warning("could not record the last LoRA run: %s", e)
        return report

    def _available_gb(self) -> Optional[float]:
        return self._mem_probe() if self._mem_probe else available_mem_gb(self._runner)

    def _host_blocker(self, need_gb: float, base: Optional["lora_config.BaseModel"] = None,
                      ) -> Tuple[Optional[str], bool]:
        """(why training must not start on this host now, free_8000). Checked once, at start:
        no other client on :8000 (two samples), and at least *need_gb* GB available. When memory
        is the only shortfall and :8000 serves *base*, free_8000 is True: the run may free :8000
        through the guarded stop instead of skipping."""
        busy = self._port_probe() if self._port_probe else port_busy_reason(
            PORT, self._self_pid, self._runner, sleep=self._sleep)
        if busy:
            return busy, False
        have = self._available_gb()
        if have is None:
            return (f"available memory unknown (vm_stat unreadable); need >= {need_gb:g} GB "
                    "(min_free_mem_gb), so not training"), False
        if have < need_gb:
            short = (f"not enough free memory: {have:.1f} GB available, need >= {need_gb:g} GB "
                     f"(min_free_mem_gb)")
            if base is not None and self._serves_base(base):
                logger.info("%s; :%s serves the base, so trying the guarded stop", short, PORT)
                return None, True
            return f"{short}; :{PORT} left running", False
        return None, False

    def _serves_base(self, base: "lora_config.BaseModel") -> bool:
        """True when :8000 answers and serves *base* (so stopping it frees that model's memory)."""
        return bool(self._live_served_ids()) and self._live_mismatch(base) is None

    def _restore_8000(self, notes: List[str]) -> Tuple[str, str]:
        """Always bring :8000 back (guarded_start); returns (action, report line)."""
        try:
            start = self._server_start or (lambda r: restore_model_server(r, self._jobs_dir))
            res = start(FREE_8000_REASON)
            action = str(getattr(res, "action", "failed"))
        except Exception as e:  # noqa: BLE001 -- a restore error must not hide; say so plainly
            logger.error("restoring :%s failed: %s", PORT, e)
            action = "failed"
            _escalate_restore_failure(f"model server restart failed: restoring :{PORT} after LoRA "
                                      f"training raised {type(e).__name__}; it needs the owner")
        self._server_stopped = False
        if action == "restarted":
            line = f"Restored :{PORT} after training (restarted, verified)"
        elif action == "rolled-back":
            line = f"Restored :{PORT} after training from the last known-good settings (rolled-back, verified)"
        else:
            line = f"Restoring :{PORT} after training failed; :{PORT} is down and needs the owner (escalated)"
        notes.append(line)
        logger.info("%s", line)
        return action, line

    def _train_freeing_8000(self, config: TrainingConfig, notes: List[str], need_gb: float,
                            ) -> Tuple[Optional[Tuple[float, float]], str]:
        """Stop :8000 through the guarded path, train, and ALWAYS restore it before returning
        (also when training raises or the job gets SIGTERM/SIGINT). Returns ((losses), "") or
        (None, reason); a reason starting with FREE_SKIP_PREFIXES is a clean skip."""
        with _signals_raise() as shield:
            stop = self._server_stop or (lambda r: free_model_server(r, self._jobs_dir))
            res = stop(FREE_8000_REASON)
            action = str(getattr(res, "action", "failed"))
            if action != "stopped":
                why = f"could not free :{PORT} ({getattr(res, 'reason', '') or action})"
                if action == "refused":
                    return None, f"{why}; :{PORT} left running"
                self._server_stopped = True  # the stop got half way: bring :8000 back
                shield()
                _, line = self._restore_8000(notes)
                return None, f"{why}; {line}"
            self._server_stopped = True
            notes.append(f"Stopped :{PORT} through the guarded stop so training has memory")
            try:
                have = self._available_gb()
                if have is None or have < need_gb:
                    got = "unknown" if have is None else f"{have:.1f} GB"
                    return None, (f"not enough free memory even with :{PORT} stopped: {got} available, "
                                  f"need >= {need_gb:g} GB (min_free_mem_gb); :{PORT} restored")
                losses, why = self._train_ladder(config, notes)
            finally:
                shield()
                action, line = self._restore_8000(notes)
            if action not in ("restarted", "rolled-back"):
                return None, f"training ran but {line[0].lower()}{line[1:]}"
            return losses, why

    def _run_cycle(self) -> TrainingReport:
        # 1. Check flag
        if not is_lora_enabled(self._flags_path):
            return self._skip("qwen_lora flag is off")

        # 1b. Settings: base model and pair gate come from config (lora_config.py); an unusable
        # config is a clear skip, never a guess.
        try:
            base = lora_config.resolve_base_model()
            need_pairs = min_pairs()
            need_mem_gb = lora_config.min_free_mem_gb()
        except LoraConfigError as e:
            return self._skip(f"LoRA config error: {e}")

        # 2. Check idle
        if not self._idle():
            return self._skip("factory is not idle (active round or cron)")

        # 3. Check data volume
        new_pairs = count_new_pairs(self._kb_root)
        if new_pairs < need_pairs:
            return self._skip(
                f"only {new_pairs} new pairs since last training "
                f"(need >= {need_pairs})"
            )

        # 3b. Train only a base that :8000 serves and mlx_lm can load.
        why = self._base_blocker(base)
        if why:
            return self._skip(why)

        # 3c. Host: no other :8000 client, enough free memory (start only; no mid-run abort).
        # Memory short but :8000 serves the base: free it through the guarded stop (step 6).
        why, free_8000 = self._host_blocker(need_mem_gb, base)
        if why:
            return self._skip(why)

        # 4. Prepare dataset — read ALL review-fix files, not just today's
        datasets_dir = self._kb_root / DATASETS_DIR

        # Find all review-fix files (could be multiple from different nights)
        review_files = sorted(
            datasets_dir.glob("review-fix-*.jsonl")
        )
        if not review_files:
            return self._skip(f"no dataset files found in {datasets_dir}")

        # Combine all files into one for dedup
        combined_chat_path = datasets_dir / f"chat-combined-{self._date}.jsonl"

        all_chat_count = 0
        for i, rf in enumerate(review_files):
            converted = convert_to_chat_format(rf, combined_chat_path, append=(i > 0))
            all_chat_count += converted

        if all_chat_count == 0:
            return self._skip("no records to convert")

        # Dedupe on the combined file (copy, leave originals untouched)
        deduped_chat_path = datasets_dir / f"chat-deduped-{self._date}.jsonl"
        dedupe_records(combined_chat_path, output_path=deduped_chat_path)
        logger.info("Deduped records; %s → %s", combined_chat_path, deduped_chat_path)

        # Split dataset preserving any fixed held-out set
        train_path = datasets_dir / f"train-{self._date}.jsonl"
        valid_path = datasets_dir / f"valid-{self._date}.jsonl"
        heldout_path = datasets_dir / f"heldout-{self._date}.jsonl"

        fixed_heldout_ids = load_heldout_ids(self._kb_root)
        train_count, valid_count, heldout_count, heldout_ids = split_dataset(
            deduped_chat_path, train_path, valid_path, heldout_path,
            heldout_count=50,
            fixed_heldout_ids=fixed_heldout_ids,
        )

        # 5. Generate adapter ID: adapter-YYYYMMDD-N
        date_compact = self._date_compact
        seq = lora_config.next_adapter_seq(ADAPTERS_DIR, date_compact, self._fused_models_dir or FUSED_MODELS_DIR)
        adapter_id = f"adapter-{date_compact}-{seq}"

        config = TrainingConfig(
            adapter_id=adapter_id,
            date=self._date,
            base_model=base.id,
            train_path=str(train_path),
            valid_path=str(valid_path),
            heldout_path=str(heldout_path),
            heldout_ids=heldout_ids,
        )

        # Persist held-out IDs for future runs
        persist_heldout_ids(heldout_ids, self._kb_root)

        # 6. Train (factory-99): pause the collector and factory jobs, then
        # walk the ladder -- GPU pre-flight per rung, retry the next smaller
        # rung after a Metal OOM.  :8000 is stopped only when step 3c chose to free it, through
        # the guarded stop, and it is always restored before the candidate is served or scored.
        train_notes: List[str] = []

        def failed(reason: str, detail: str) -> TrainingReport:
            rep = TrainingReport(
                adapter_id=adapter_id, date=self._date, train_pairs=train_count,
                valid_pairs=valid_count, heldout_pairs=heldout_count,
                skipped=True, skipped_reason=reason,
            )
            rep.details.extend(train_notes)
            rep.details.append(detail)
            logger.warning("LoRA training skipped: %s", reason)
            self._write_report(rep)
            return rep

        # 7. Evaluate: the same benchmark and held-out set against the live
        # base (:8000) and the fused candidate (candidate port).  factory-100:
        # serve/eval runs inside the same pause as training; the pause is
        # released only after the candidate is stopped.
        eval_notes: List[str] = []

        def train_then_eval() -> Tuple[Optional[Tuple[float, float]], str, Any]:
            if free_8000:  # returns only after :8000 is restored: never two models at once
                losses, why = self._train_freeing_8000(config, train_notes, need_mem_gb)
            else:
                losses, why = self._train_ladder(config, train_notes)
            if losses is None:
                return None, why, None
            return losses, "", self._score_candidate(config, heldout_path, eval_notes)

        try:
            result, pause_reason = self._run_paused(
                f"weekly LoRA training {adapter_id}", adapter_id, train_notes, train_then_eval,
            )
        except Exception as e:
            logger.error("LoRA training failed: %s", e)
            return failed(f"training failed: {e}", f"Training failed: {e}")
        losses, skip_reason, scores = result if result is not None else (None, pause_reason, None)
        if losses is None:
            if skip_reason.startswith("factory is not idle"):
                return self._skip(skip_reason)
            if skip_reason.startswith(FREE_SKIP_PREFIXES):
                logger.warning("LoRA training skipped: %s", skip_reason)
                rep = self._skip(skip_reason)
                rep.details.extend(train_notes)
                return rep
            return failed(skip_reason, f"Skipped: {skip_reason}")
        training_loss, valid_loss = losses

        report = TrainingReport(
            adapter_id=adapter_id,
            date=self._date,
            train_pairs=train_count,
            valid_pairs=valid_count,
            heldout_pairs=heldout_count,
            training_loss=training_loss,
            valid_loss=valid_loss,
            benchmark_score_base=scores.bench_base,
            benchmark_score_adapter=scores.bench_adapter,
            heldout_score_base=scores.heldout_base,
            heldout_score_adapter=scores.heldout_adapter,
            eval_error=scores.error,
            eval_counts=scores.counts,
        )
        report.details.extend(eval_notes)

        # 8. Promotion decision (shared with --eval-only)
        decision = self._decide_and_promote(config, report)

        # 9. Reset manifest counter
        update_manifest_after_training(self._kb_root, trained_count=train_count + valid_count + heldout_count)

        # 10. Write report
        report.details.extend(train_notes)  # factory-99: pause, pre-flight, ladder
        self._write_report(report)
        self._write_handoff(report, decision)

        return report

    def _decide_and_promote(self, config: TrainingConfig, report: TrainingReport) -> PromotionDecision:
        """Decide, record the eval, and promote/notify under the existing rules.

        Shared by the weekly run and ``--eval-only`` (factory-100): the
        PROMOTION_MARGIN decision, the factory-66 recorded eval (promotion
        needs a recorded win), FACTORY_LORA_STANDING_APPROVAL, and the
        post-promotion guard (auto-rollback).  Fills *report* in place.
        """
        adapter_id = config.adapter_id
        benchmark_score_base = report.benchmark_score_base
        benchmark_score_adapter = report.benchmark_score_adapter
        heldout_score_base = report.heldout_score_base
        heldout_score_adapter = report.heldout_score_adapter
        # Fix: first_promotion = NOT has_prior_promotion
        # (no prior promotion => True = this is the first)
        first_promotion = not has_prior_promotion(self._kb_root)
        decision = compute_promotion_decision(
            adapter_id=adapter_id,
            date=self._date,
            benchmark_score_base=benchmark_score_base,
            benchmark_score_adapter=benchmark_score_adapter,
            heldout_score_base=heldout_score_base,
            heldout_score_adapter=heldout_score_adapter,
            promotion_state_path=self._kb_root / REPORTS_DIR / PROMOTION_STATE_FILE,
            first_promotion=first_promotion,
            eval_error=report.eval_error,
        )

        # factory-66: record the eval; promotion requires a recorded win.
        from factory.tuning import promotion_gate as gate

        gate.record_eval(
            self._kb_root, adapter_id, decision,
            benchmark_score_base, benchmark_score_adapter,
            heldout_score_base, heldout_score_adapter, promotion_margin(),
            eval_error=report.eval_error, counts=report.eval_counts,
        )
        eval_note = (
            f"Eval recorded: {gate.eval_record_path(self._kb_root, adapter_id)} "
            f"(beats baseline: {decision.promoted or decision.notify})"
        )
        if decision.notify and gate.standing_approval():
            # Standing approval (16 Nov 2026) replaces the manual first-promote
            # step when the eval beats the baseline; auto-rollback guards it.
            decision.notify = False
            decision.promoted = True
            decision.reason += "; first promotion under standing approval"

        report.outcome, report.outcome_reason = "kept_base", decision.reason
        if (decision.notify or decision.promoted) and gate.report_only():
            # FACTORY_LORA_STANDING_APPROVAL=0: report only; the recorded win (and the fused
            # copy) stay, so a manual promote-adapter.sh can still serve it.
            report.outcome = "report_only"
            report.outcome_reason = (f"{decision.reason}; not promoted: report only "
                                     f"({gate.STANDING_APPROVAL_ENV} is off)")
            report.details.append(f"Report only: {report.outcome_reason}")
        elif decision.notify:
            report.outcome = "candidate_ready"
            # First promotion: notify, don't promote
            report.details.append(
                f"CANDIDATE READY (first promotion): {decision.reason}"
            )
            self._notify_candidate(adapter_id, decision)
        elif decision.promoted:
            # Subsequent promotion: promote (and serve)
            ok = self._promote_adapter(config, decision)
            if ok:
                report.promoted = True
                report.promoted_id = adapter_id
                report.details.append(f"Promoted: {adapter_id}")
                gate.mark_promoted(self._kb_root, adapter_id)
                # Benchmark regression check, then the chat smoke check; either failing rolls
                # back (rollback-adapter.sh) and marks the eval rolled_back (never re-promoted).
                g = self._guard(health_only=False)
                report.details.append(g.summary())
                report.outcome, report.outcome_reason = "promoted", g.reason
                if g.action in ("rolled_back", "rollback_failed"):
                    report.rolled_back = g.action == "rolled_back"
                    report.promoted = False
                    report.outcome = g.action
                    health = self.health_8000()
                    report.details.append(f":{PORT} after rollback: {health}")
            else:
                report.promoted = False
                report.outcome = "promote_failed"
                report.outcome_reason = "promote-adapter.sh failed; it restores the previous serving setup"
                report.details.append("Promotion failed: server health check or script failed")
        elif decision.reason:
            report.details.append(f"Not promoted: {decision.reason}")
        report.details.append(eval_note)
        if not (decision.notify or decision.promoted):
            # Not kept: free the ~20 GB fused copy.
            remove_fused_model(adapter_id, self._fused_models_dir)
        return decision

    # -- factory-100: evaluate an already-trained adapter ------------------

    def eval_only(self, adapter_id: str) -> TrainingReport:
        """Serve/eval/promote-decide an already-trained adapter; never trains.

        For an adapter whose weekly run trained but could not evaluate (e.g.
        adapter-20261127-1, refused with "factory is not idle").  Fuses if
        needed, serves the candidate on the lora-candidate port, scores it
        against whatever :8000 serves now, records the eval and promotes only
        under the same rules as the weekly run (PROMOTION_MARGIN, recorded
        win, standing approval, auto-rollback).  No mlx_lm.lora, no pair-count
        gate, no manifest reset; :8000 is never stopped.  The collector /
        factory-job pause is held from before serve until the candidate is
        stopped.  A skipped report means nothing was evaluated; its reason
        starts with "factory is not idle" when it should be retried.
        """
        def bad(reason: str) -> TrainingReport:
            rep = self._skip(reason)
            rep.adapter_id = adapter_id if isinstance(adapter_id, str) else ""
            return rep

        if not isinstance(adapter_id, str) or not validate_adapter_id(adapter_id):
            return bad(f"invalid adapter id: {adapter_id!r} (expected adapter-YYYYMMDD-N)")
        try:
            live_base = lora_config.resolve_base_model()
        except LoraConfigError as e:
            return bad(f"LoRA config error: {e}")
        adapter_dir = lora_config.find_adapter_dir(ADAPTERS_DIR, adapter_id, live_base.id)
        if adapter_dir is None:
            return bad(f"adapter not found: {ADAPTERS_DIR / adapter_id}")
        recorded = lora_config.adapter_recorded_base(adapter_dir)
        if not recorded:
            return bad(f"adapter {adapter_id} records no base model (lora_config.yaml 'model'); it cannot be "
                       f"shown to match the live base {live_base.id}")
        if not lora_config.bases_match(recorded, live_base.id):
            return bad(f"adapter {adapter_id} was trained on {recorded}, but the live base model is "
                       f"{live_base.id}; it is not served or evaluated against a different base")
        if not list(adapter_dir.glob("*adapters.safetensors")):
            return bad(f"adapter {adapter_id} has no trained weights (*adapters.safetensors) in {adapter_dir}")
        if not is_lora_enabled(self._flags_path):
            return bad("qwen_lora flag is off")
        if not self._idle():
            return bad("factory is not idle (active round or cron)")

        config = self._config_from_adapter(adapter_id)
        heldout_path = self._heldout_for(adapter_id)
        notes: List[str] = [f"Eval-only (no training) for {adapter_id}"]
        if heldout_path is None:
            notes.append("No held-out file found under datasets/; held-out scores are 0 (benchmark decides)")
        eval_notes: List[str] = []
        try:
            scores, pause_reason = self._run_paused(
                f"LoRA eval-only {adapter_id}", adapter_id, notes,
                lambda: self._score_candidate(
                    config, heldout_path or Path("/nonexistent-heldout.jsonl"), eval_notes,
                ),
            )
        except Exception as e:  # noqa: BLE001 -- report, never crash the CLI
            logger.error("LoRA eval-only failed: %s", e)
            rep = bad(f"eval failed: {e}")
            rep.details.extend(notes)
            self._write_report(rep)
            return rep
        if scores is None:
            rep = bad(pause_reason)
            rep.details.extend(notes)
            if not pause_reason.startswith("factory is not idle"):
                self._write_report(rep)
            return rep

        report = TrainingReport(
            adapter_id=adapter_id, date=self._date,
            heldout_pairs=len(load_jsonl(heldout_path)) if heldout_path else 0,
            training_loss=0.0, valid_loss=0.0,
            benchmark_score_base=scores.bench_base, benchmark_score_adapter=scores.bench_adapter,
            heldout_score_base=scores.heldout_base, heldout_score_adapter=scores.heldout_adapter,
            eval_error=scores.error, eval_counts=scores.counts,
        )
        report.details.extend(eval_notes)
        decision = self._decide_and_promote(config, report)
        report.details.extend(notes)
        self._write_report(report)
        self._write_handoff(report, decision, name="qwen-lora-eval-only")
        return report

    def _config_from_adapter(self, adapter_id: str) -> TrainingConfig:
        """TrainingConfig for an existing adapter, sized from its lora_config.yaml."""
        m = re.match(r"^adapter-(\d{4})(\d{2})(\d{2})-\d+$", adapter_id)
        date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else self._date
        live_base = resolve_base_model()
        found = lora_config.find_adapter_dir(ADAPTERS_DIR, adapter_id, live_base)
        config = TrainingConfig(adapter_id=adapter_id, date=date, base_model=live_base,
                                heldout_ids=load_heldout_ids(self._kb_root), adapter_path=found)
        cfg_path = config.adapter_dir / "lora_config.yaml"
        try:
            import yaml
            cfg = yaml.safe_load(cfg_path.read_text()) or {}
        except Exception:  # noqa: BLE001 -- missing or JSON-written config
            try:
                cfg = json.loads(cfg_path.read_text())
            except (OSError, ValueError):
                cfg = {}
        if isinstance(cfg, dict):
            params = cfg.get("lora_parameters") or {}
            for attr, val in (("num_hidden_layers", cfg.get("num_layers")),
                              ("batch_size", cfg.get("batch_size")),
                              ("max_seq_length", cfg.get("max_seq_length")),
                              ("iters", cfg.get("iters")),
                              ("rank", params.get("rank") if isinstance(params, dict) else None)):
                if isinstance(val, int):
                    setattr(config, attr, val)
            if isinstance(cfg.get("model"), str):
                config.base_model = cfg["model"]
            config.rung = "eval-only"
        return config

    def _heldout_for(self, adapter_id: str) -> Optional[Path]:
        """The held-out file of the adapter's training day, else the newest one."""
        datasets = self._kb_root / DATASETS_DIR
        m = re.match(r"^adapter-(\d{4})(\d{2})(\d{2})-\d+$", adapter_id)
        if m:
            same_day = datasets / f"heldout-{m.group(1)}-{m.group(2)}-{m.group(3)}.jsonl"
            if same_day.is_file():
                return same_day
        files = sorted(datasets.glob("heldout-*.jsonl"))
        return files[-1] if files else None

    def _guard(self, health_only: bool) -> Any:
        from factory.tuning import promotion_gate as gate

        check = None
        if not health_only:
            check = self._chat_check or (lambda ep, model: chat_check(ep, model, self._client_factory))
        return gate.guard_serving(
            self._kb_root, health_only=health_only,
            benchmark_path=self._benchmark_path,
            client_factory=self._client_factory, sleep=self._sleep,
            fused_root=self._fused_models_dir, chat_check=check,
        )

    def health_8000(self, timeout_s: float = 60.0) -> str:
        """Plain-language :8000 health for the closing check-in (``/v1/models``)."""
        try:
            model = wait_for_models(base_endpoint(), self._client_factory, timeout_s=timeout_s,
                                    sleep=self._sleep)
        except Exception as e:  # noqa: BLE001 -- a health probe never crashes the job
            return f"not answering ({type(e).__name__})"
        return f"healthy, serving {model}" if model else "not answering"

    def _write_handoff(self, report: "TrainingReport", decision: "PromotionDecision",
                       name: str = "qwen-lora-weekly") -> None:
        from factory.tuning import promotion_gate as gate

        def f(v: Optional[float]) -> str:
            return "n/a" if v is None else f"{v:.4f}"

        lines = [
            f"# {name} — {report.date}",
            "",
            f"- Card: {gate.CARD}",
            f"- {report.summary()}",
            "",
            "## Eval (candidate vs current :8000 baseline)",
            "",
        ]
        if report.eval_error:
            lines.append(f"- eval error: {report.eval_error}")
        else:
            lines += [
                f"- Benchmark: baseline {f(report.benchmark_score_base)}, "
                f"candidate {f(report.benchmark_score_adapter)}",
                f"- Held-out: baseline {f(report.heldout_score_base)}, "
                f"candidate {f(report.heldout_score_adapter)}",
                f"- Margin: {decision.margin:.4f} (required {promotion_margin()})",
            ]
        lines += [f"- Scorable replies (n_ok/n_total): {_counts_line(report.eval_counts)}"] \
            if report.eval_counts else []
        lines += [
            f"- Decision: {decision.reason}",
            "",
            "## Serving",
            "",
            f"- Promoted: {report.promoted_id if report.promoted else 'no'}",
            f"- Auto-rolled back: {'yes' if report.rolled_back else 'no'}",
            "- Rollback command: bash ops/tuning/rollback-adapter.sh (stops lora-candidate, :8000 -> base)",
            f"- factory-54 gate: {gate.l4_gate_status(self._kb_root)['reason']}",
        ]
        if report.details:
            lines += ["", "## Details", ""] + [f"- {d}" for d in report.details]
        gate.write_handoff_report(name, lines)

    def dry_run(self) -> Tuple[List[str], str]:
        """Check imports, gates, endpoints and promotion state; change nothing.

        No training, fuse, candidate server, serving change, promotion or
        manifest reset.  Returns (report lines, verdict).
        """
        import importlib.util

        import factory
        from factory.tuning import promotion_gate as gate

        def probe(ep_fn: Callable[[], Any]) -> str:
            try:
                ep = ep_fn()
                factory_ = self._client_factory or (lambda e: e.client(timeout=10.0))
                model = wait_for_models(ep, factory_, timeout_s=0.0, sleep=self._sleep)
            except CandidateServeError as e:
                return f"error: {e}"
            return f"{ep.base_url} serving {model}" if model else f"{ep.base_url} not serving"

        flag_on = is_lora_enabled(self._flags_path)
        try:
            idle = self._idle()
        except Exception as e:  # report, don't fail the dry-run
            idle = False
            logger.warning("idle check failed: %s", e)
        new_pairs = count_new_pairs(self._kb_root)
        cfg_lines, base, need_pairs, base_blocker = self._config_lines()
        datasets = sorted((self._kb_root / DATASETS_DIR).glob("review-fix-*.jsonl"))
        try:
            trainer_py = lora_config.trainer_python()
        except LoraConfigError as e:
            trainer_py = None
            trainer_err = str(e)
        else:
            trainer_err = None
        if trainer_py and os.path.abspath(trainer_py) != os.path.abspath(sys.executable):
            try:
                mlx_ok = subprocess.run(
                    [trainer_py, "-c", "import mlx_lm"], capture_output=True, timeout=60
                ).returncode == 0
            except (OSError, subprocess.SubprocessError):
                mlx_ok = False
        else:
            mlx_ok = importlib.util.find_spec("mlx_lm") is not None
        state = load_promotion_state(self._kb_root)
        serving = gate.serving_state(self._kb_root)
        serving_adapter = gate.serving_adapter_id(self._kb_root, self._fused_models_dir)
        gate_status = gate.l4_gate_status(self._kb_root)
        fit_lines, fit_verdict, fit_rung = (
            self.fit_check() if base is not None else (["## GPU fit", "", "- skipped: no base model configured"],
                                                       "UNKNOWN (no base model)", None))

        if not flag_on:
            verdict = "would skip: qwen_lora flag is off"
        elif base is None:
            verdict = f"would skip: {base_blocker}"
        elif not idle:
            verdict = "would skip (exit 2, retry): factory is not idle"
        elif new_pairs < need_pairs:
            verdict = f"would skip: only {new_pairs} new pairs since last training (need >= {need_pairs})"
        elif base_blocker:
            verdict = f"would skip: {base_blocker}"
        elif not datasets:
            verdict = "would skip: no review-fix datasets"
        elif not mlx_ok:
            verdict = "would skip: mlx_lm not importable"
        elif fit_rung is None:
            verdict = f"would skip (pre-flight): {fit_verdict}"
        else:
            verdict = (f"would train with {fit_rung.name}, serve the fused candidate on the lora-candidate port, "
                       "eval vs :8000, and promote only if the recorded eval beats the baseline")

        lines = [
            f"# qwen-lora-weekly dry-run — {self._date}",
            "",
            f"- Card: {gate.CARD}",
            "- Dry-run: no training, no fuse, no candidate server, no serving change, no promotion.",
            "",
            "## Config (config/lora.yaml + config/model-endpoints.yaml)",
            "",
        ] + cfg_lines + [
            "",
            "## Import fix",
            "",
            f"- `factory` imported from {Path(factory.__file__).resolve().parent.parent}",
            f"- Python: {sys.executable}",
            f"- Trainer python (mlx_lm): {trainer_py or ('ERROR: ' + trainer_err)}",
            f"- cwd: {os.getcwd()}",
            f"- mlx_lm importable: {'yes' if mlx_ok else 'no'}",
            "",
            "## Gates",
            "",
            f"- qwen_lora flag: {'on' if flag_on else 'off'}",
            f"- Factory idle: {'yes' if idle else 'no'}",
            f"- New pairs since last training: {new_pairs} (gate {need_pairs})",
            f"- Pair source: {self._kb_root / DATASETS_DIR / 'manifest.json'} new_since_last_training, "
            "counted from review-fix-*.jsonl",
            f"- review-fix datasets: {len(datasets)}",
            f"- Benchmark: {self._benchmark_path or 'none'}",
            "",
            "## Serving",
            "",
            f"- :8000 (base route): {probe(base_endpoint)}",
            f"- lora-candidate: {probe(candidate_endpoint)}",
            f"- Serving state current_model: {serving.get('current_model') or 'unrecorded (base)'}",
            f"- Adapter served on :8000: {serving_adapter or 'none (base model)'}",
            "",
            "## Promotion",
            "",
            f"- Prior promotions: {len(state.get('promotions') or [])}",
            f"- Rollbacks: {len(state.get('rollbacks') or [])}",
            f"- Standing approval ({gate.STANDING_APPROVAL_ENV}): {'on' if gate.standing_approval() else 'off'}",
            f"- Promotion margin: {promotion_margin()}",
            f"- factory-54 gate: may_promote={gate_status['may_promote']} — {gate_status['reason']}",
            "",
        ] + fit_lines + [
            "",
            f"**Verdict:** {verdict}",
        ]
        return lines, verdict

    def fit_check(self) -> Tuple[List[str], str, Optional["gpu_fit.Rung"]]:
        """factory-99: does a ladder rung fit beside the live :8000 server?

        Read-only: measures the Metal ceiling and the :8000 GPU footprint,
        estimates each rung's training peak, never runs mlx_lm.lora, never
        touches :8000.  Returns (report lines, verdict, first fitting rung).
        """
        snap = self._gpu_snapshot()
        info = gpu_fit.model_info(resolve_base_model())
        rung, results = gpu_fit.first_fit(self._ladder, snap, info)

        def mb(v: Optional[int]) -> str:
            return "not measured" if v is None else f"{v} MB"

        lines = [
            "## GPU fit (factory-99; :8000 stays up)",
            "",
            f"- Metal ceiling (iogpu.wired_limit_mb): {mb(snap.ceiling_mb)}",
            f"- :{snap.port} pid(s): {', '.join(map(str, snap.server_pids)) or 'none'}",
            f"- :{snap.port} GPU (footprint IOAccelerator): {mb(snap.server_gpu_mb)}"
            f" (process footprint {mb(snap.server_footprint_mb)})",
            f"- Host GPU in use (ioreg): {mb(snap.host_in_use_mb)}",
            f"- Counted as in use: {mb(snap.used_mb)}; free under the ceiling: {mb(snap.free_mb)}",
            f"- Safety margin: {gpu_fit.margin_mb()} MB (FACTORY_LORA_GPU_MARGIN_MB)",
            f"- Base weights: {mb(info.weights_mb)} ({info.weights_source})",
            f"- Architecture: {info.arch_source}",
        ]
        for e in snap.errors:
            lines.append(f"- GAP: {e}")
        lines += ["", "| rung | config | estimated peak | verdict |", "|---|---|---|---|"]
        for r in results:
            est = r.estimate.terms() if r.estimate else "n/a"
            lines.append(f"| {r.rung.name} | batch {r.rung.batch_size}, {r.rung.num_layers} layers, "
                         f"seq {r.rung.max_seq_length}, rank {r.rung.rank}, iters {r.rung.iters} | {est} | "
                         f"{'FIT' if r.fits else 'NO FIT'} |")
        if rung is not None:
            verdict = f"FIT — {rung.label()}"
            note = rung.note
        elif results and not results[0].available:
            verdict = f"UNKNOWN, fail closed (would skip, no training): {results[0].reason}"
            note = ""
        else:
            verdict = (f"NO FIT — no ladder rung fits beside :{snap.port} "
                       f"(smallest: {results[-1].reason if results else 'no rungs'})")
            note = ""
        lines += ["", f"- **GPU fit:** {verdict}"]
        if note:
            lines.append(f"- Chosen config note: {note}")
        return lines, verdict, rung

    def _config_lines(self) -> Tuple[List[str], Optional["lora_config.BaseModel"], int, Optional[str]]:
        """Report lines + (base, pair gate, blocker) for the dry-run; never raises."""
        lines: List[str] = [f"- LoRA config file: {lora_config.config_path()}"
                            f"{'' if lora_config.config_path().is_file() else ' (absent: defaults)'}"]
        try:
            base = lora_config.resolve_base_model()
            need = min_pairs()
        except LoraConfigError as e:
            lines.append(f"- **Config error:** {e}")
            return lines, None, lora_config.DEFAULT_MIN_PAIRS, f"LoRA config error: {e}"
        slug = lora_config.base_slug(base.id)
        lines += [
            f"- Base model: `{base.id}` (from {base.source})",
            f"- Adapter output: {lora_config.adapters_root(ADAPTERS_DIR, base.id)}/adapter-YYYYMMDD-N (base slug `{slug}`)",
            f"- Pair gate (min_pairs): {need}",
        ]
        try:
            lines.append(f"- Trainer python (mlx_lm): {lora_config.trainer_python()}")
        except LoraConfigError as e:
            lines.append(f"- Trainer python (mlx_lm): ERROR: {e}")
        served = self._live_served_id()
        lines.append(f"- :{PORT} serves: {served or 'not answering'}")
        mt = lora_config.model_type_of(base.id)
        sup = lora_config.mlx_lm_supports(mt)
        lines.append(f"- model_type {mt or 'unknown'}: installed mlx_lm "
                     f"{'supports it' if sup else 'CANNOT load it' if sup is False else 'support unknown'}")
        blocker = self._base_blocker(base)
        lines.append(f"- Base check (live match + mlx_lm support): {'OK' if blocker is None else 'BLOCKED: ' + blocker}")
        return lines, base, need, blocker

    def _live_served_ids(self) -> List[str]:
        """Every model id :8000 reports right now ([] = not answering / not measurable)."""
        try:
            ep = base_endpoint()
            factory_ = self._client_factory or (lambda e: e.client(timeout=10.0))
            return list(_list_models(factory_(ep)) or [])
        except Exception as e:  # noqa: BLE001 -- unreachable/odd answer: unknown, never fatal
            logger.info("could not read :%s models: %s", PORT, e)
            return []

    def _live_served_id(self) -> Optional[str]:
        """What :8000 reports, for the report line (ids joined; None = not answering)."""
        ids = self._live_served_ids()
        return ", ".join(ids) if ids else None

    def _live_mismatch(self, base: "lora_config.BaseModel") -> Optional[str]:
        """Why the configured base is not what :8000 serves, else None (also None when :8000 is
        not answering, or lists only fused adapters). Read-only: GET /v1/models."""
        served = self._live_served_ids()
        if served:
            aliases = lora_config.configured_aliases(base)
            verdicts = []  # True: serves our base, False: a different one, None: cannot tell
            for i in served:
                m = re.search(r"adapter-\d{8}-\d+", i)
                if not m:
                    verdicts.append(lora_config.bases_match(i, base.id, aliases))
                    continue
                found = lora_config.find_adapter_dir(ADAPTERS_DIR, m.group(0), base.id)  # a fused adapter: its own base
                rec = lora_config.adapter_recorded_base(found) if found else None
                verdicts.append(None if rec is None else lora_config.bases_match(rec, base.id, aliases))
            if not any(v is not False for v in verdicts):
                return (f"configured base model {base.id} (from {base.source}) is not what :{PORT} serves "
                        f"({', '.join(served)}); training would produce an adapter that cannot be served. Change "
                        f"model in config/model-endpoints.yaml (or base_model in {lora_config.config_path()}) "
                        "to match the server, or list the server's name under base_aliases")
        return None

    def _base_blocker(self, base: "lora_config.BaseModel") -> Optional[str]:
        """Why training this base is pointless or unsafe right now, else None.

        * :8000 serves a different base than configured (the adapter could not be served);
        * the installed mlx_lm cannot load the base's architecture.
        Read-only; :8000 is never touched beyond GET /v1/models.
        """
        try:
            lora_config.trainer_python()
        except LoraConfigError as e:
            return str(e)
        why = self._live_mismatch(base)
        if why:
            return why
        mt = lora_config.model_type_of(base.id)
        if lora_config.mlx_lm_supports(mt) is False:
            return (f"trainer mlx_lm cannot load {base.id} (model_type {mt!r} has no mlx_lm.models.{mt}); "
                    "point trainer_python at a venv whose mlx_lm supports this architecture, or train a supported base")
        return None

    def _skip(self, reason: str) -> TrainingReport:
        return TrainingReport(
            adapter_id="",
            date=self._date,
            skipped=True,
            skipped_reason=reason,
        )

    # -- factory-99: GPU fit, pause, ladder ---------------------------------

    def _gpu_snapshot(self) -> gpu_fit.GpuSnapshot:
        """Measure the GPU now; a probe that raises counts as unavailable (fail closed)."""
        try:
            snap =self._gpu_probe() if self._gpu_probe is not None else gpu_fit.probe_gpu(self._runner, port=PORT)
        except Exception as e:  # noqa: BLE001
            return gpu_fit.GpuSnapshot(port=PORT, errors=[f"GPU probe failed: {type(e).__name__}: {e}"])
        if self._server_stopped and not snap.server_pids:
            # :8000 was stopped on purpose for this run (guarded_stop): it uses no GPU memory now.
            snap.errors = [e for e in snap.errors if not e.startswith("no process listening")]
            snap.server_gpu_mb = snap.server_footprint_mb = 0
        return snap

    def _wait_for_collector(self, timeout_s: float = 60.0) -> None:
        """Let an in-flight collector refresh (started before the pause) finish."""
        waited = 0.0
        while waited < timeout_s:
            try:
                res = self._runner(["pgrep", "-f", "factory.metrics.collector"]) if self._runner else \
                    subprocess.run(["pgrep", "-f", "factory.metrics.collector"],
                                   capture_output=True, text=True, check=False)
            except Exception:  # noqa: BLE001
                return
            if getattr(res, "returncode", 1) != 0 or not str(getattr(res, "stdout", "")).strip():
                return
            self._sleep(2.0)
            waited += 2.0

    def _idle(self) -> bool:
        """factory-100: the job's idle gate -- ignores only this LoRA run."""
        return is_factory_idle(
            runner=self._runner, jobs_dir=self._jobs_dir, now=self._now,
            exclude_self=True, self_pid=self._self_pid, cron_jobs_path=self._cron_jobs_path,
        )

    def _run_paused(
        self, reason: str, adapter_id: str, notes: List[str], body: Callable[[], Any],
    ) -> Tuple[Any, str]:
        """Hold the collector/factory-job pause around *body*; always release it.

        factory-99 held it for the training ladder only; factory-100 holds it
        through fuse / candidate serve / eval / candidate stop as well, so no
        kanban tick can start a factory job (or race the idle check) while
        the candidate is up.  Returns (body result, "") or (None, reason) when
        the pause could not be taken or a round slipped in before it.
        """
        pause = self._pause or lora_pause.TrainingPause()
        try:
            pause.acquire(reason, adapter_id)
        except OSError as e:
            return None, f"pre-flight: could not pause the collector and factory jobs ({e})"
        notes.append(f"Paused metrics collector and factory jobs ({pause.path})")
        try:
            # A round may have started between the idle gate and the pause.
            if not self._idle():
                return None, "factory is not idle (active round or cron)"
            self._wait_for_collector()
            return body(), ""
        finally:
            requeue = self._requeue
            if requeue is None:
                from factory.runner import memory_degrade
                requeue = memory_degrade.queue_round
            done = pause.release(requeue=requeue)
            names = ", ".join("%s r%s" % (i.get("card"), i.get("round")) for i in done)
            notes.append("Resumed metrics collector and factory jobs"
                         + (f"; re-queued {names}" if names else ""))

    def _train_ladder(
        self, config: TrainingConfig, notes: List[str],
    ) -> Tuple[Optional[Tuple[float, float]], str]:
        """Pre-flight each rung (fresh measurement); train the first that fits.

        A Metal OOM moves to the next smaller rung; anything else raises.
        Returns ((train_loss, valid_loss), "") or (None, skip reason).
        """
        info = gpu_fit.model_info(config.base_model)
        last = ""
        for i, rung in enumerate(self._ladder):
            snap = self._gpu_snapshot()
            fit = gpu_fit.check_fit(rung, snap, info)
            notes.append(fit.line())
            logger.info("%s", fit.line())
            if not fit.available:
                return None, f"pre-flight: {fit.reason}"
            if not fit.fits:
                last = f"pre-flight: no ladder rung fits beside :{PORT} (last: {fit.rung.name}: {fit.reason})"
                continue
            config.apply_rung(rung)
            try:
                losses = self._train(config)
            except TrainingOOM as e:
                msg = f"{rung.name}: Metal OOM in mlx_lm.lora ({str(e)[:200]})"
                notes.append(msg + ("; retrying at the next smaller rung" if i + 1 < len(self._ladder) else ""))
                logger.warning("%s", msg)
                self._clear_partial_adapter(config)
                last = f"training failed: Metal OOM on every ladder rung that passed pre-flight (last: {rung.name})"
                continue
            notes.append(f"Trained with {rung.label()}")
            return losses, ""
        return None, last or "no ladder rungs configured"

    @staticmethod
    def _clear_partial_adapter(config: TrainingConfig) -> None:
        for f in config.adapter_dir.glob("*adapters.safetensors"):
            try:
                f.unlink()
            except OSError:
                pass

    def _train(
        self, config: TrainingConfig
    ) -> Tuple[float, float]:
        """Train the adapter via mlx_lm.lora.

        Generates a LoRA configuration file and invokes mlx_lm.lora.  Raises
        TrainingOOM (a RuntimeError) when the trainer died of a Metal OOM.
        """
        config.adapter_dir.mkdir(parents=True, exist_ok=True)
        data_dir = Path(config.train_path).parent
        # mlx_lm.lora expects train.jsonl and valid.jsonl in the data dir
        target_train = data_dir / "train.jsonl"
        target_valid = data_dir / "valid.jsonl"
        if Path(config.train_path) != target_train and Path(config.train_path).exists():
            import shutil
            shutil.copy2(config.train_path, target_train)
        if Path(config.valid_path) != target_valid and Path(config.valid_path).exists():
            import shutil
            shutil.copy2(config.valid_path, target_valid)

        lora_cfg = {
            "model": config.base_model,
            "train": True,
            "data": str(data_dir),
            "num_layers": config.num_hidden_layers,
            "lora_parameters": {
                "rank": config.rank,
                "alpha": config.rank * 2,
                "scale": 2.0,
                "dropout": 0.0,
            },
            "batch_size": config.batch_size,
            # factory-99: always explicit; mlx_lm.lora otherwise defaults to 2048.
            "max_seq_length": config.max_seq_length,
            "iters": config.iters,
            "learning_rate": config.learning_rate,
            "grad_checkpoint": config.gradient_checkpointing,
            "adapter_path": str(config.adapter_dir),
        }
        cfg_path = config.adapter_dir / "lora_config.yaml"
        try:
            import yaml
            cfg_path.write_text(yaml.safe_dump(lora_cfg))
        except Exception:
            cfg_path.write_text(json.dumps(lora_cfg, indent=2))

        cmd = [
            lora_config.trainer_python(), "-m", "mlx_lm.lora",
            "--config", str(cfg_path),
        ]
        out_text = ""
        if self._runner:
            res = self._runner(cmd)
            rc = getattr(res, "returncode", 0)
            out_text = getattr(res, "stdout", "")
            if rc != 0:
                err = f"{getattr(res, 'stderr', '') or ''}\n{out_text or ''}"
                cls = TrainingOOM if gpu_fit.is_oom(err) else RuntimeError
                raise cls(
                    f"Training runner failed with exit code {rc}: {getattr(res, 'stderr', out_text)}"
                )
        else:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                cls = TrainingOOM if gpu_fit.is_oom(f"{proc.stderr}\n{proc.stdout}") else RuntimeError
                raise cls(
                    f"mlx_lm.lora failed with exit code {proc.returncode}: {proc.stderr or proc.stdout}"
                )
            out_text = proc.stdout

        train_loss = 0.0
        val_loss = 0.0
        m_train = re.search(r"[Tt]rain\s+loss[:\s]+([0-9.]+)", out_text)
        m_val = re.search(r"[Vv]al(?:id)?\s+loss[:\s]+([0-9.]+)", out_text)
        if m_train:
            try:
                train_loss = float(m_train.group(1))
            except ValueError:
                pass
        if m_val:
            try:
                val_loss = float(m_val.group(1))
            except ValueError:
                pass
        return train_loss, val_loss

    def _evaluate(
        self,
        adapter_path: Optional[Path],
        benchmark_path: Optional[Path] = None,
        heldout_path: Optional[Path] = None,
    ) -> Tuple[Optional[float], float]:
        """Evaluate base model or adapter on benchmark and held-out set.

        Returns (benchmark_score, heldout_score); benchmark_score is None
        when the benchmark is not adapter-aware.
        """
        return evaluate_adapter(
            adapter_path, benchmark_path, heldout_path,
            base_model=resolve_base_model(),
            evaluate_fn=self._evaluate_fn,
        )

    def _score_candidate(
        self, config: TrainingConfig, heldout_path: Path, notes: List[str],
    ) -> EvalResult:
        """Scores of both arms for *config*, or the eval error.

        Uses the offline *evaluate_fn* when given (tests), else serves the
        fused candidate (``_evaluate_candidate``).  Runs inside the pause.
        An unexpected failure is an eval error (no score), never a 0.
        """
        try:
            if self._evaluate_fn is not None:
                bb, hb = self._evaluate(Path("/dev/null"), self._benchmark_path, heldout_path=heldout_path)
                ba, ha = self._evaluate(config.adapter_dir, self._benchmark_path, heldout_path=heldout_path)
                missing = [n for n, v in (("base", bb), ("candidate", ba)) if v is None]
                err = f"no benchmark score for the {' and '.join(missing)} arm" if missing else ""
                return EvalResult(bb, ba, hb, ha, error=err)
            return self._evaluate_candidate(config.adapter_id, heldout_path, notes,
                                            base_model=config.base_model)
        except Exception as e:  # noqa: BLE001
            logger.error("Candidate eval failed: %s", e)
            notes.append(f"Candidate eval failed: {type(e).__name__}: {e}")
            if self._evaluate_fn is None and not stop_candidate(runner=self._runner):
                notes.append("WARNING: candidate server did not stop; run ops/tuning/rollback-adapter.sh")
            return EvalResult(None, None, None, None,
                              error=f"candidate eval failed: {type(e).__name__}: {e}")

    def _evaluate_candidate(
        self, adapter_id: str, heldout_path: Path, notes: List[str],
        base_model: Optional[str] = None,
    ) -> EvalResult:
        """Serve the fused candidate, score both endpoints, always stop it.

        Both arms go through the same scorer with the same settings
        (config/lora.yaml eval_*): an unscored warm-up request, then the
        benchmark and the held-out set.  An arm without a valid score makes
        the result an eval error.
        """
        settings = lora_config.eval_settings()
        try:
            base_ep = base_endpoint()
            cand = serve_candidate(
                adapter_id, base_model=base_model, runner=self._runner,
                jobs_dir=self._jobs_dir, fused_root=self._fused_models_dir,
                client_factory=self._client_factory, sleep=self._sleep,
                self_pid=self._self_pid, cron_jobs_path=self._cron_jobs_path,
            )
        except CandidateServeError as e:
            logger.error("Candidate not served: %s", e)
            notes.append(f"Candidate not served: {e}")
            return EvalResult(None, None, None, None, error=f"candidate not served: {e}")

        heldout_records = load_jsonl(heldout_path) if heldout_path.exists() else []
        arms: Dict[str, ArmScore] = {}
        try:
            # Compare against whatever :8000 serves now (base or a promoted model).
            served_base = wait_for_models(base_ep, self._client_factory)
            for arm, ep, model in (("base", base_ep, served_base),
                                   ("adapter", cand.endpoint, cand.model_id)):
                if model is None:
                    notes.append(f"Endpoint {ep.base_url} not answering")
                    arms[f"benchmark_{arm}"] = ArmScore(None, error=f"{ep.base_url} not answering")
                    if heldout_records:
                        arms[f"heldout_{arm}"] = ArmScore(None, error=f"{ep.base_url} not answering")
                    continue
                skip = ""
                if settings.warmup:
                    why = warm_up(ep, model, self._client_factory, settings)
                    if why:
                        # A server that cannot answer the warm-up is not sent every item.
                        notes.append(f"Warm-up request to {ep.base_url} not answered: {why}")
                        skip = f"not sent: warm-up {why}"
                arms[f"benchmark_{arm}"] = benchmark_arm(
                    self._benchmark_path, ep, model, self._client_factory, None, settings, skip,
                )
                if heldout_records:
                    arms[f"heldout_{arm}"] = score_records_arm(
                        heldout_records, ep, model, self._client_factory, settings, skip,
                    )
            notes.append(
                f"Candidate {adapter_id} served from {cand.fused_dir} on "
                f"{cand.endpoint.base_url}; base on {base_ep.base_url}"
            )
        finally:
            if not stop_candidate(runner=self._runner):
                notes.append("WARNING: candidate server did not stop; run ops/tuning/rollback-adapter.sh")
        return EvalResult.from_arms(arms)

    def _notify_candidate(self, adapter_id: str, decision: PromotionDecision) -> None:
        """Notify the maintainer that a candidate adapter is ready for approval."""
        report_bin = os.environ.get("FACTORY_REPORT") or os.path.expanduser("~/.hermes/bin/factory-report.sh")
        if not os.path.exists(report_bin):
            report_bin = "factory-report.sh"
        cmd = [
            report_bin,
            "factory-38-qwen-lora-tuning",
            "lora-candidate-ready",
            f"adapter={adapter_id} {decision.reason}",
        ]
        try:
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args -- argv list without a shell; the operator controls the env
            subprocess.run(cmd, capture_output=True, text=True, check=False)
        except Exception:
            pass

    def _promote_adapter(self, config: TrainingConfig, decision: PromotionDecision) -> bool:
        """Promote the adapter: save metadata, record promotion, and restart LaunchAgent."""
        config.adapter_dir.mkdir(parents=True, exist_ok=True)
        meta = {
            "adapter_id": config.adapter_id,
            "date": config.date,
            "base_model": config.base_model,
            "rank": config.rank,
            "target_modules": config.target_modules,
            "num_hidden_layers": config.num_hidden_layers,
            "learning_rate": config.learning_rate,
            "iters": config.iters,
            "batch_size": config.batch_size,
            "max_seq_length": config.max_seq_length,
            "ladder_rung": config.rung,
            "gradient_checkpointing": config.gradient_checkpointing,
            "heldout_ids": config.heldout_ids,
            "promoted": True,
            "promoted_at": datetime.now(timezone.utc).isoformat(),
            "benchmark_score": decision.benchmark_score,
            "margin": decision.margin,
        }
        meta_path = config.adapter_dir / f"adapter-{config.date}.json"
        meta_path.write_text(json.dumps(meta, indent=2))

        # Serve via ops/tuning/promote-adapter.sh: it rewrites and reloads the
        # com.example.rapidmlx LaunchAgent, verifies the running server and
        # records the promotion only on success.  Tests mock promote_adapter.
        return promote_adapter(config.adapter_id, kb_root=self._kb_root, force=True)

    def _write_report(self, report: TrainingReport) -> None:
        """Write the training report to the KB reports directory."""
        reports_dir = self._kb_root / REPORTS_DIR
        reports_dir.mkdir(parents=True, exist_ok=True)
        lines = [
            f"# LoRA training report — {report.date}",
            "",
            report.summary(),
            "",
            "## Counts",
            "",
            f"- Adapter: {report.adapter_id}",
            f"- Train pairs: {report.train_pairs}",
            f"- Valid pairs: {report.valid_pairs}",
            f"- Held-out pairs: {report.heldout_pairs}",
        ]
        if report.training_loss:
            lines += [
                "",
                "## Losses",
                "",
                f"- Training loss: {report.training_loss:.4f}",
                f"- Validation loss: {report.valid_loss:.4f}",
            ]
        bench_na = report.benchmark_score_base is None or report.benchmark_score_adapter is None
        if report.eval_error:
            lines += ["", "## Scores", "", f"- eval error: {report.eval_error}"]
            if report.eval_counts:
                lines.append(f"- Scorable replies (n_ok/n_total): {_counts_line(report.eval_counts)}")
        elif bench_na or report.benchmark_score_base or report.heldout_score_base:
            if bench_na:
                bench_lines = ["- Benchmark: n/a (no candidate-vs-base score; promotion refused)"]
            else:
                bench_lines = [
                    f"- Benchmark (base): {report.benchmark_score_base:.4f}",
                    f"- Benchmark (adapter): {report.benchmark_score_adapter:.4f}",
                ]
            lines += ["", "## Scores", ""] + bench_lines + [
                f"- Held-out (base): {report.heldout_score_base:.4f}",
                f"- Held-out (adapter): {report.heldout_score_adapter:.4f}",
            ]
        if report.promoted:
            lines += ["", f"- Promoted: {report.promoted_id}"]
        if report.skipped:
            lines += ["", f"Skipped: {report.skipped_reason}"]
        if report.details:
            lines += ["", "## Details", ""] + [f"- {d}" for d in report.details]
        path = reports_dir / f"lora-{report.date}.md"
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n\n")


def _default_subprocess_runner(cmd: List[str]) -> Any:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _record_base(job: "LoRATrainingJob", kb_root: Path) -> str:
    """Write base_model_id into lora-serving-state.json, but only when :8000 is not known to serve
    something else (best effort; never raises). Returns a one-line note."""
    from factory.tuning import promotion_gate as gate

    try:
        base = lora_config.resolve_base_model()
        blocker = job._live_mismatch(base)
        if blocker:
            return f"serving base not recorded: {blocker}"
        gate.record_serving_base(kb_root, base.id, base.source)
        return f"serving base recorded: {base.id}"
    except (LoraConfigError, OSError) as e:
        return f"serving base not recorded: {e}"


CHECKIN_STATUS = "lora result"
_OUTCOME_TEXT = {
    "promoted": "promoted the adapter; :8000 now serves it",
    "rolled_back": "promoted, then rolled back to the last good model",
    "rollback_failed": "promoted, then the rollback FAILED; :8000 needs the owner",
    "promote_failed": "promotion failed; kept the base model",
    "report_only": "report only; kept the base model (no promotion)",
    "candidate_ready": "kept the base model; the adapter won and waits for approval",
    "kept_base": "kept the base model",
}


def post_checkin(summary: str, status: str = CHECKIN_STATUS) -> bool:
    """One check-in through the deployed check-in script (same path as the other factory pings)."""
    from factory.runner.hung_engine import _post_checkin

    return _post_checkin(summary, status)


def result_message(report: Optional[TrainingReport], health: str, mode: str = "weekly run",
                   crash: str = "") -> str:
    """The plain-language closing check-in: scores, what happened to serving, :8000 health."""
    def f(v: Optional[float]) -> str:
        return "n/a" if v is None else f"{v:.2f}"

    head = f"LoRA {mode}"
    if crash:
        return f"{head} stopped with an error ({crash}). :8000 {health}."
    if report is None:
        return f"{head}: no result. :8000 {health}."
    who = f" for {report.adapter_id}" if report.adapter_id else ""
    if report.skipped:
        return f"{head}{who}: skipped ({report.skipped_reason}). No serving change. :8000 {health}."
    if report.eval_error:
        scores = f"eval error ({report.eval_error})"
    else:
        scores = (f"benchmark base {f(report.benchmark_score_base)} vs adapter "
                  f"{f(report.benchmark_score_adapter)}; held-out base {f(report.heldout_score_base)} "
                  f"vs adapter {f(report.heldout_score_adapter)}")
    outcome = _OUTCOME_TEXT.get(report.outcome, "kept the base model")
    why = f" ({report.outcome_reason})" if report.outcome_reason else ""
    return f"{head}{who}: {scores}. Result: {outcome}{why}. :8000 {health}."


def _finish_run(job: Optional["LoRATrainingJob"], kb_root: Path, report: Optional[TrainingReport],
                mode: str, crash: str = "") -> None:
    """End every weekly / eval-only run: release a pause left by a dead owner, write the result
    to the LoRA report file and send exactly one check-in. Never raises."""
    try:
        lora_pause.TrainingPause().release_stale()
    except Exception as e:  # noqa: BLE001
        logger.warning("could not check the LoRA pause: %s", e)
    try:
        health = job.health_8000() if job is not None else "health unknown"
    except Exception as e:  # noqa: BLE001
        health = f"health unknown ({type(e).__name__})"
    msg = result_message(report, health, mode, crash)
    print(msg)
    try:
        date = report.date if report is not None else datetime.now(LA_TZ).strftime("%Y-%m-%d")
        path = kb_root / REPORTS_DIR / f"lora-{date}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"## Result\n\n{msg}\n\n")
    except OSError as e:
        logger.warning("could not write the LoRA result: %s", e)
    try:
        if not post_checkin(msg):
            logger.warning("LoRA check-in was not delivered")
    except Exception as e:  # noqa: BLE001
        logger.warning("LoRA check-in failed: %s", e)


def _run_and_finish(kb_root: Path, mode: str, body: Callable[["LoRATrainingJob"], TrainingReport],
                    ) -> Tuple[Optional[TrainingReport], bool]:
    """Run *body* with SIGTERM raising SystemExit (so every ``finally`` -- the pause release
    included -- runs), then ``_finish_run`` on every path. Returns (report, crashed)."""
    job: Optional[LoRATrainingJob] = None
    report: Optional[TrainingReport] = None
    crash = ""
    try:
        with _signals_raise():
            job = LoRATrainingJob(runner=_default_subprocess_runner)
            report = body(job)
    except BaseException as e:  # noqa: BLE001 -- report the crash, then exit non-zero
        crash = f"{type(e).__name__}: {e}"[:300]
        logger.error("LoRA %s crashed: %s", mode, crash)
    finally:
        _finish_run(job, kb_root, report, mode, crash)
    return report, bool(crash)


def main(argv: Optional[List[str]] = None) -> int:
    """CLI used by ops/tuning/lora-cron.sh.

    Subcommands:
      (none)              weekly run: health-guard any promoted adapter, then
                          train/eval/promote.  Exit 0 ran/skipped, 1 eval
                          error (an arm had no valid score; retry with
                          --eval-only), 2 busy.
      --dry-run           gates + endpoints + promotion state + GPU fit;
                          changes nothing; report to
                          $HERMES_HOME/handoffs/reports/.  Exit 0.
      --write-state-only  (alias record-base) write lora-serving-state.json:
                          the served base and the active adapter (or none).
                          No training.  Exit 0 written, 1 not written.
      fit-check           GPU fit only (:8000 footprint, ceiling, per-rung
                          estimate).  Exit 0 fit, 1 no fit / not measurable.
      guard [--health-only]
                          auto-rollback a promoted adapter that is unhealthy
                          or regressed.  Exit 0 ok/none, 3 rolled back,
                          1 rollback failed.
      gate-status         JSON: may factory-54 promote?  Exit 0.
      eval-ok <id>        exit 0 only if <id> has a recorded eval that beats
                          the baseline (used by promote-adapter.sh).
      fuse <id>           build the fused copy (promote-adapter.sh).
      --eval-only <id>    factory-100: evaluate an already-trained adapter
                          (fuse if needed, serve on the lora-candidate port,
                          eval vs current :8000, record, promote only under
                          the margin / recorded-win / standing-approval /
                          auto-rollback rules).  No training, no pair gate,
                          :8000 never stopped.  Exit 0 evaluated (promoted or
                          not), 1 invalid id / missing weights / flag off /
                          eval error, 2 factory busy (retry later).
    """
    logging.basicConfig(level=logging.INFO)
    args = list(sys.argv[1:] if argv is None else argv)
    from factory.tuning import promotion_gate as gate

    kb_root = Path(external_names.kb_root_from_env(str(DEFAULT_KB_ROOT))).resolve()
    if args[:1] == ["--dry-run"]:
        lines, verdict = LoRATrainingJob(runner=_default_subprocess_runner).dry_run()
        path = gate.write_handoff_report("qwen-lora-dry-run", lines)
        print("\n".join(lines))
        print(f"\nReport: {path or 'not written (reports dir unwritable)'}")
        return 0
    if args[:1] == ["fit-check"]:
        # factory-99: GPU fit only (read-only, no training). 0 fit, 1 no fit / unknown.
        try:
            lines, verdict, rung = LoRATrainingJob(runner=_default_subprocess_runner).fit_check()
        except LoraConfigError as e:
            print(f"LoRA config error: {e}")
            return 1
        print("\n".join(lines))
        return 0 if rung is not None else 1
    if args[:1] == ["config"]:
        # `config` -> JSON of the resolved settings; `config get <key>` -> one value (shell scripts).
        try:
            try:
                cfg = lora_config.load_config()
            except LoraConfigError as e:
                if not (len(args) == 3 and args[1] == "get" and args[2] != "base_model"):
                    raise
                # shell callers (promote/rollback) of a plain setting keep working on the defaults
                print(f"warning: {e}; using the built-in default for {args[2]}", file=sys.stderr)
                cfg = dict(lora_config.DEFAULTS)
            if len(args) == 3 and args[1] == "get":
                if args[2] == "base_model":
                    print(lora_config.resolve_base_model().id)
                elif args[2] == "trainer_python":
                    try:
                        print(lora_config.trainer_python(cfg))
                    except LoraConfigError as e:
                        print(f"Error: {e}", file=sys.stderr)
                        return 1
                elif args[2] == "serve_context_length":
                    try:
                        print(lora_config.serve_context_length(cfg))
                    except LoraConfigError as e:  # never hand a raw bad value to the plist rewrite
                        print(f"warning: {e}; using the built-in default", file=sys.stderr)
                        print(lora_config.DEFAULTS["serve_context_length"])
                elif args[2] in cfg:
                    print(cfg[args[2]] if cfg[args[2]] is not None else "")
                else:
                    print(f"unknown LoRA setting: {args[2]}", file=sys.stderr)
                    return 1
                return 0
            base = lora_config.resolve_base_model()
            out = dict(cfg)
            out.update(base_model=base.id, base_model_source=base.source, base_slug=lora_config.base_slug(base.id),
                       adapters_root=str(lora_config.adapters_root(ADAPTERS_DIR, base.id)), config_path=str(lora_config.config_path()))
            print(json.dumps(out, indent=2))
            return 0
        except LoraConfigError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
    if args[:1] == ["adapter-path"]:
        # ops/tuning/promote-adapter.sh: where an adapter lives (grouped by base model).
        if len(args) != 2 or not validate_adapter_id(args[1]):
            print("usage: python -m factory.tuning.job adapter-path <adapter-id>", file=sys.stderr)
            return 1
        try:
            live = lora_config.resolve_base_model().id
        except LoraConfigError:
            live = None
        found = lora_config.find_adapter_dir(ADAPTERS_DIR, args[1], live)
        if found is None:
            print(f"adapter directory not found under {ADAPTERS_DIR}", file=sys.stderr)
            return 1
        print(found)
        return 0
    if args[:1] == ["base-ok"]:
        # ops/tuning/promote-adapter.sh: exit 0 only if the adapter's recorded base is the live base.
        if len(args) != 2 or not validate_adapter_id(args[1]):
            print("usage: python -m factory.tuning.job base-ok <adapter-id>", file=sys.stderr)
            return 1
        try:
            live = lora_config.resolve_base_model().id
        except LoraConfigError as e:
            print(f"LoRA config error: {e}")
            return 1
        found = lora_config.find_adapter_dir(ADAPTERS_DIR, args[1], live)
        recorded = lora_config.adapter_recorded_base(found) if found else None
        if recorded is None:
            print(f"adapter {args[1]} records no base model; it cannot be shown to match {live}")
            return 1
        if not lora_config.bases_match(recorded, live):
            print(f"adapter {args[1]} was trained on {recorded}, but the live base model is {live}")
            return 1
        print(f"adapter {args[1]} base {recorded} matches the live base {live}")
        return 0
    if args[:1] in (["record-base"], ["--write-state-only"]):
        # Write lora-serving-state.json (base_model_id, active_adapter) and nothing else.
        try:
            base = lora_config.resolve_base_model()
        except LoraConfigError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        note = _record_base(LoRATrainingJob(runner=_default_subprocess_runner), kb_root)
        print(note)
        return 0 if note.startswith("serving base recorded") else 1
    if args[:1] == ["gate-status"]:
        print(json.dumps(gate.l4_gate_status(kb_root), indent=2))
        return 0
    if args[:1] == ["eval-ok"]:
        if len(args) != 2 or not validate_adapter_id(args[1]):
            print("usage: python -m factory.tuning.job eval-ok <adapter-id>", file=sys.stderr)
            return 1
        ok, why = gate.eval_beats_baseline(kb_root, args[1])
        print(why)
        return 0 if ok else 1
    if args[:1] == ["guard"]:
        res = gate.guard_serving(kb_root, health_only="--health-only" in args[1:],
                                 benchmark_path=LoRATrainingJob()._benchmark_path)
        print(res.summary())
        return {"rolled_back": 3, "rollback_failed": 1}.get(res.action, 0)
    if args[:1] in (["--eval-only"], ["eval-only"]):
        if len(args) != 2:
            print("usage: python -m factory.tuning.job --eval-only <adapter-id>", file=sys.stderr)
            return 1
        def eval_body(j: "LoRATrainingJob") -> TrainingReport:
            rep = j.eval_only(args[1])
            print(rep.summary())
            for d in rep.details:
                print(f"- {d}")
            return rep

        report, crashed = _run_and_finish(kb_root, "eval-only run", eval_body)
        if crashed or report is None:
            return 1
        if report.eval_error:
            return 1
        if not report.skipped:
            return 0
        return 2 if report.skipped_reason.startswith("factory is not idle") else 1
    if args[:1] == ["fuse"]:
        # ops/tuning/promote-adapter.sh: build the fused copy it will serve.
        if len(args) != 2 or not validate_adapter_id(args[1]):
            print("usage: python -m factory.tuning.job fuse <adapter-id>", file=sys.stderr)
            return 1
        try:
            print(fuse_adapter(args[1]))
        except (RuntimeError, ValueError, OSError) as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        return 0
    def weekly_body(j: "LoRATrainingJob") -> TrainingReport:
        print(_record_base(j, kb_root))  # keep lora-serving-state.json's base_model_id current
        # Before anything else: a promoted adapter that fails health is rolled back.
        g = j._guard(health_only=True)
        print(g.summary())
        rep = j.run()
        print(rep.summary())
        return rep

    report, crashed = _run_and_finish(kb_root, "weekly run", weekly_body)
    if crashed or report is None:
        return 1
    if report.eval_error:
        return 1
    if not report.skipped:
        return 0
    return 2 if report.skipped_reason.startswith("factory is not idle") else 0


if __name__ == "__main__":
    raise SystemExit(main())
