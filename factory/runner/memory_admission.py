"""Memory admission control for local MLX requests (factory-91, docs/oom-guard.md).

Rapid-MLX on :8000 answers "The model ran out of memory during generation" when a long prompt
arrives while the host is short of memory (VMs, swap, a concurrent chat). This module decides,
before a request is sent, whether it fits:

* probe: ``vm_stat`` (free + inactive + speculative + purgeable pages), ``memory_pressure`` free
  percentage, ``sysctl vm.swapusage`` and the Metal working-set headroom
  (``iogpu.wired_limit_mb`` - wired pages; limit 0 = ~75 % of RAM). All read-only.
* estimate: (prompt tokens + max new tokens) x ``kv_bytes_per_token`` for the model, plus
  ``margin_mb`` (config/memory-admission.yaml). Prompt tokens are ~chars/4 of the request body.
* admission: a request that fits (headroom minus what in-flight requests reserved) is sent; one
  that does not fit waits (re-probing every ``poll_interval_s``) up to ``queue_timeout_s`` and is
  then refused (the proxy answers 503 "busy: low memory"); one larger than the Metal ceiling is
  refused at once. Nothing here ever stops the MLX server or a VM.
* single-flight: requests of ``big_request_tokens`` or more run one at a time, first come first
  served; small requests pass whenever they fit.

Flag ``memory_admission`` (config/factory-flags.yaml, installed checkout): ``on`` (default) =
enforce; ``shadow`` = decide and log only, never wait or refuse; ``off`` = no probes. A probe that
cannot be read fails open (the request is sent and a ``probe-failed`` event is logged): a broken
probe must never block the maintainer's chat.

Events go to ``<state>/memory-events.jsonl`` (one row per queue / refuse / admit-after-wait /
OOM / degrade / pause / resume) and the current view to ``<state>/memory-admission.json``;
``<state>`` = ``$FACTORY_METRICS_STATE_DIR`` or ``<repo>/state``. The factory-metrics tab shows
both (factory/metrics/collector.py ``memory_view``).

CLI: ``python -m factory.runner.memory_admission probe`` prints the current snapshot as JSON;
``check [--need-mb N | --prompt-file P] [--wait-s S]`` runs the same fits() decision once more
outside the proxy (rc 0 admit, 7 refused after the wait); factory-job.sh calls it before a local round.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_NAME = os.path.join("config", "memory-admission.yaml")
EVENTS_FILENAME = "memory-events.jsonl"
STATE_FILENAME = "memory-admission.json"
EVENTS_MAX_BYTES = 4 * 1024 * 1024  # rotated to .1 beyond this
FLAG = "memory_admission"
MODES = ("off", "shadow", "on")
MiB = 1024 * 1024

DEFAULTS: Dict[str, Any] = {
    "kv_bytes_per_token": 32768,
    "margin_mb": 1536,
    "default_max_tokens": 4096,
    "models": {},
    "big_request_tokens": 8192,
    "queue_timeout_s": 300,
    "poll_interval_s": 2.0,
    "reservation_settle_s": 30,
    "min_free_pct": 5,
    "max_swap_mb": 16384,
    # Swap above max_swap_mb refuses only under real pressure (admission_swap_mode pressure); see fits().
    "admission_swap_mode": "pressure",   # pressure | legacy (legacy = any swap above max_swap_mb refuses)
    "swap_guard_mb": 8192,
    "swap_out_pages_per_s_max": 200,
    "swap_rate_window_s": 60,
    # scope.run_hermes: stop a session after this many proxy refusals with 0 admitted and 0 tool calls.
    "admission_starved_after": 2,
    "pause_after_s": 600,
    "event_window_s": 900,
    "resume_headroom_mb": 8192,
    "gate_wait_s": 300,
    "gate_interval_s": 30,
    "max_degrades": 2,
    "headroom_wait_s": 600,
}

Runner = Callable[..., Any]


# --- config / flag -------------------------------------------------------------------------

def load_config(path: Optional[str] = None) -> Dict[str, Any]:
    """config/memory-admission.yaml over DEFAULTS (installed checkout unless *path*)."""
    cfg = dict(DEFAULTS)
    try:
        import yaml
        with open(path or os.path.join(REPO_ROOT, CONFIG_NAME), encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except Exception:
        data = None
    if isinstance(data, dict):
        for k, v in data.items():
            if k in DEFAULTS and v is not None:
                cfg[k] = v
    return cfg


def mode(flags_path: Optional[str] = None) -> str:
    """Flag memory_admission (installed checkout): off | shadow | on; default on (card factory-91)."""
    from factory.flags import get_flag, installed_flags_path
    return get_flag(FLAG, default="on", path=flags_path or installed_flags_path(), allowed=MODES)


def state_dir() -> str:
    return os.environ.get("FACTORY_METRICS_STATE_DIR") or os.path.join(REPO_ROOT, "state")


# --- probes --------------------------------------------------------------------------------

@dataclass
class MemorySnapshot:
    """Host memory as seen by the probes (MB; None = probe unavailable)."""
    available_mb: Optional[int] = None      # free + inactive + speculative + purgeable
    free_pct: Optional[int] = None          # memory_pressure "System-wide memory free percentage"
    swap_used_mb: Optional[int] = None
    wired_mb: Optional[int] = None
    wired_limit_mb: Optional[int] = None    # Metal working-set ceiling
    ts: float = 0.0
    swap_out_rate: Optional[float] = None   # vm_stat Swapouts pages/s over swap_rate_window_s (None = unknown)

    @property
    def metal_headroom_mb(self) -> Optional[int]:
        if self.wired_mb is None or not self.wired_limit_mb:
            return None
        return self.wired_limit_mb - self.wired_mb

    @property
    def headroom_mb(self) -> Optional[int]:
        """The tighter of RAM availability and Metal working-set headroom (None if neither known)."""
        vals = [v for v in (self.available_mb, self.metal_headroom_mb) if v is not None]
        return min(vals) if vals else None

    def as_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["metal_headroom_mb"] = self.metal_headroom_mb
        d["headroom_mb"] = self.headroom_mb
        return d


_VM_PAGE_RE = re.compile(r"page size of (\d+) bytes")
_VM_LINE_RE = re.compile(r"^(Pages [^:]+|\"[^\"]+\"):\s+(\d+)\.?\s*$")


def parse_vm_stat(text: str) -> Tuple[Optional[int], Optional[int]]:
    """vm_stat text -> (available_mb, wired_mb)."""
    m = _VM_PAGE_RE.search(text or "")
    if not m:
        return None, None
    page = int(m.group(1))
    pages: Dict[str, int] = {}
    for line in (text or "").splitlines():
        lm = _VM_LINE_RE.match(line.strip())
        if lm:
            pages[lm.group(1).strip('"').lower()] = int(lm.group(2))
    avail_keys = ("pages free", "pages inactive", "pages speculative", "pages purgeable")
    if not any(k in pages for k in avail_keys):
        return None, None
    avail = sum(pages.get(k, 0) for k in avail_keys) * page // MiB
    wired = pages.get("pages wired down")
    return avail, (wired * page // MiB if wired is not None else None)


_SWAPOUTS_RE = re.compile(r"^\s*Swapouts:\s+(\d+)\.?\s*$", re.MULTILINE)


def parse_swapouts(text: str) -> Optional[int]:
    """vm_stat cumulative ``Swapouts`` pages (None when absent)."""
    m = _SWAPOUTS_RE.search(text or "")
    return int(m.group(1)) if m else None


# (ts, cumulative swap-out pages) samples taken by this process, for the swap-out rate.
_SWAPOUT_HISTORY: Deque[Tuple[float, int]] = deque(maxlen=512)


def swap_out_rate(history: Deque[Tuple[float, int]], ts: float, pages: Optional[int],
                  window_s: float) -> Optional[float]:
    """Record a sample; return swap-out pages/s over about *window_s* (None without an earlier
    sample at least 1 s old). The base is the newest sample at least *window_s* old, else the
    oldest one inside the window."""
    if pages is None:
        return None
    while history and history[0][0] < ts - 2 * window_s:
        history.popleft()
    base = None
    for t, n in history:
        if base is None or t <= ts - window_s:
            base = (t, n)
        else:
            break
    history.append((ts, pages))
    if base is None or ts - base[0] < 1.0:
        return None
    return max(0, pages - base[1]) / (ts - base[0])


def parse_memory_pressure(text: str) -> Optional[int]:
    m = re.search(r"free percentage:\s*(\d+)%", text or "")
    return int(m.group(1)) if m else None


def parse_swapusage(text: str) -> Optional[int]:
    m = re.search(r"used\s*=\s*([\d.]+)([MG])", text or "")
    if not m:
        return None
    v = float(m.group(1))
    return int(v * 1024) if m.group(2) == "G" else int(v)


def parse_sysctl_int(text: str, key: str) -> Optional[int]:
    m = re.search(re.escape(key) + r":\s*(\d+)", text or "")
    return int(m.group(1)) if m else None


def _out(runner: Runner, argv: List[str]) -> str:
    try:
        cp = runner(argv, capture_output=True, text=True, timeout=5)
        return cp.stdout or ""
    except Exception:
        return ""


def probe(runner: Runner = subprocess.run, now: Callable[[], float] = time.time,
          rate_window_s: float = DEFAULTS["swap_rate_window_s"],
          history: Optional[Deque[Tuple[float, int]]] = None) -> MemorySnapshot:
    """Read-only host memory probe (vm_stat, memory_pressure, sysctl). Never raises.

    The swap-out rate needs an earlier sample taken by this process (*history*); without one it is
    None, which fits() treats as "no pressure"."""
    vm = _out(runner, ["vm_stat"])
    avail, wired = parse_vm_stat(vm)
    ts = now()
    rate = swap_out_rate(_SWAPOUT_HISTORY if history is None else history, ts, parse_swapouts(vm),
                         float(rate_window_s))
    free_pct = parse_memory_pressure(_out(runner, ["memory_pressure"]))
    sysctl = _out(runner, ["sysctl", "vm.swapusage", "iogpu.wired_limit_mb", "hw.memsize"])
    swap = parse_swapusage(sysctl)
    limit = parse_sysctl_int(sysctl, "iogpu.wired_limit_mb") or 0
    if limit <= 0:
        ram = parse_sysctl_int(sysctl, "hw.memsize")
        limit = int(0.75 * ram / MiB) if ram else 0
    return MemorySnapshot(available_mb=avail, free_pct=free_pct, swap_used_mb=swap, wired_mb=wired,
                          wired_limit_mb=limit or None, ts=ts, swap_out_rate=rate)


# --- estimate ------------------------------------------------------------------------------

@dataclass
class Estimate:
    prompt_tokens: int
    max_tokens: int
    need_mb: int
    model: Optional[str] = None

    @property
    def tokens(self) -> int:
        return self.prompt_tokens + self.max_tokens


def _text_len(obj: Any) -> int:
    if obj is None:
        return 0
    if isinstance(obj, str):
        return len(obj)
    try:
        return len(json.dumps(obj, ensure_ascii=False))
    except (TypeError, ValueError):
        return len(str(obj))



def _model_kv_keys(model: Optional[str]) -> list:
    """Lookup keys for config/memory-admission.yaml ``models:`` (id, basename, configured aliases)."""
    keys: list = []
    if model:
        keys.append(model)
        if "/" in model:
            keys.append(model.rsplit("/", 1)[-1])
    try:
        from factory.model.served import default_model
        from factory.tuning import lora_config

        for extra in (default_model(), (lora_config.load_config().get("serve_model") or "")):
            if extra and extra not in keys:
                keys.append(extra)
                if "/" in extra:
                    keys.append(extra.rsplit("/", 1)[-1])
    except Exception:  # noqa: BLE001 -- admission must still work if LoRA config is absent
        pass
    return keys


def _kv_bytes_per_token(cfg: Dict[str, Any], model: Optional[str]) -> int:
    models = cfg.get("models") or {}
    if isinstance(models, dict):
        for k in _model_kv_keys(model):
            entry = models.get(k) or models.get(k.lower() if isinstance(k, str) else k)
            if isinstance(entry, dict) and entry.get("kv_bytes_per_token") is not None:
                return int(entry["kv_bytes_per_token"])
    return int(cfg["kv_bytes_per_token"])


def estimate(body: Optional[Dict[str, Any]], cfg: Dict[str, Any]) -> Estimate:
    """Token/memory estimate for an OpenAI-style request body (~4 chars per token)."""
    body = body if isinstance(body, dict) else {}
    chars = 0
    for key in ("messages", "prompt", "input", "tools"):
        chars += _text_len(body.get(key))
    prompt_tokens = chars // 4
    mt = body.get("max_tokens", body.get("max_completion_tokens"))
    max_tokens = mt if isinstance(mt, int) and mt > 0 else int(cfg["default_max_tokens"])
    model = body.get("model") if isinstance(body.get("model"), str) else None
    per_tok = _kv_bytes_per_token(cfg, model)
    need = int(math.ceil((prompt_tokens + max_tokens) * per_tok / MiB))
    return Estimate(prompt_tokens, max_tokens, need, model)


# --- decision ------------------------------------------------------------------------------

@dataclass
class Decision:
    fits: bool
    reason: str
    headroom_mb: Optional[int]
    never: bool = False   # can never fit (refuse at once, do not queue)
    probe_failed: bool = False
    note: Optional[str] = None   # "stale-swap": admitted although swap is above max_swap_mb


def fits(est: Estimate, snap: MemorySnapshot, cfg: Dict[str, Any], reserved_mb: int = 0) -> Decision:
    """Pure: does *est* fit in *snap* given *reserved_mb* already promised to in-flight requests?

    Swap above ``max_swap_mb`` (admission_swap_mode ``pressure``, the default) refuses only when
    the host is under real pressure: headroom left < need + ``swap_guard_mb``, or the swap-out rate
    is above ``swap_out_pages_per_s_max`` (an unknown rate counts as no pressure); free% below
    ``min_free_pct`` refuses as before. Otherwise swap that stayed allocated after the pressure
    ended is advisory: admitted with ``note="stale-swap"``. ``legacy`` keeps the old rule."""
    head = snap.headroom_mb
    if head is None:
        return Decision(True, "probe unavailable (fail open)", None, probe_failed=True)
    need = est.need_mb + int(cfg["margin_mb"])
    if snap.wired_limit_mb and need > snap.wired_limit_mb:
        return Decision(False, f"request needs ~{need}MB > Metal ceiling {snap.wired_limit_mb}MB", head, never=True)
    if snap.free_pct is not None and snap.free_pct < int(cfg["min_free_pct"]):
        return Decision(False, f"memory free {snap.free_pct}% < {cfg['min_free_pct']}%", head)
    left = head - reserved_mb
    note = None
    max_swap = int(cfg["max_swap_mb"] or 0)
    if max_swap and snap.swap_used_mb is not None and snap.swap_used_mb > max_swap:
        swap = f"swap used {snap.swap_used_mb}MB > {max_swap}MB"
        if str(cfg.get("admission_swap_mode") or "pressure").strip().lower() == "legacy":
            return Decision(False, swap, head)
        guard = int(cfg.get("swap_guard_mb", DEFAULTS["swap_guard_mb"]))
        if left < need + guard:
            return Decision(False, f"{swap} and headroom {left}MB < need {need}MB + swap guard {guard}MB", head)
        rate_max = float(cfg.get("swap_out_pages_per_s_max", DEFAULTS["swap_out_pages_per_s_max"]))
        if snap.swap_out_rate is not None and snap.swap_out_rate > rate_max:
            return Decision(False, f"{swap} and swap-out {snap.swap_out_rate:.0f} pages/s > {rate_max:.0f}", head)
        note = "stale-swap"
    if left < need:
        return Decision(False, f"headroom {left}MB (probe {head}MB - reserved {reserved_mb}MB) < need {need}MB", head)
    return Decision(True, f"headroom {left}MB >= need {need}MB" + (" (stale swap, no pressure)" if note else ""),
                    head, note=note)


def check(need_mb: int, cfg: Dict[str, Any], probe_fn: Callable[[], MemorySnapshot]) -> Tuple[Decision, MemorySnapshot]:
    """The one admission predicate outside the proxy: fits() for a request of *need_mb* (plus
    margin_mb) on a fresh probe, nothing reserved. factory-job.sh (``check`` CLI) and
    memory_degrade.wait_for_headroom both use it, so a round never starts when the proxy would
    refuse its requests, even while the running proxy still has older code loaded."""
    snap = probe_fn()
    return fits(Estimate(0, 0, max(0, int(need_mb))), snap, cfg), snap


# --- events --------------------------------------------------------------------------------

class EventLog:
    """Append-only JSONL of admission/degrade events (no prompt text, numbers and tags only)."""

    def __init__(self, directory: Optional[str] = None):
        self.dir = directory or state_dir()
        self.path = os.path.join(self.dir, EVENTS_FILENAME)
        self._lock = threading.Lock()

    def append(self, kind: str, **fields: Any) -> Dict[str, Any]:
        row = {"ts": time.time(), "kind": kind}
        row.update({k: v for k, v in fields.items() if v is not None})
        try:
            with self._lock:
                os.makedirs(self.dir, exist_ok=True)
                try:
                    if os.path.getsize(self.path) > EVENTS_MAX_BYTES:
                        os.replace(self.path, self.path + ".1")
                except OSError:
                    pass
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, sort_keys=True) + "\n")
        except OSError as exc:
            sys.stderr.write(f"memory-admission: event write failed: {exc}\n")
        return row

    def read(self, since: Optional[float] = None) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for p in (self.path + ".1", self.path):
            try:
                with open(p, encoding="utf-8") as fh:
                    for line in fh:
                        try:
                            r = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(r, dict) and (since is None or float(r.get("ts", 0)) >= since):
                            rows.append(r)
            except OSError:
                continue
        return rows


def write_state(directory: Optional[str], data: Dict[str, Any]) -> None:
    d = directory or state_dir()
    path = os.path.join(d, STATE_FILENAME)
    try:
        os.makedirs(d, exist_ok=True)
        tmp = path + f".tmp{os.getpid()}.{threading.get_ident()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        pass


def read_state(directory: Optional[str] = None) -> Optional[Dict[str, Any]]:
    try:
        with open(os.path.join(directory or state_dir(), STATE_FILENAME), encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


# --- controller ----------------------------------------------------------------------------

@dataclass
class Ticket:
    id: int
    est: Estimate
    big: bool
    reserved_mb: int
    waited_s: float
    decision: Decision
    tags: Dict[str, Any] = field(default_factory=dict)
    released: bool = False
    admitted_at: float = 0.0   # controller clock
    output_mb: int = 0         # share of reserved_mb for the max_tokens still to be generated


class Refused(Exception):
    """The request was not admitted. ``retry_after`` is a hint in seconds for the 503."""

    def __init__(self, reason: str, retry_after: int, waited_s: float, est: Estimate):
        super().__init__(reason)
        self.reason, self.retry_after, self.waited_s, self.est = reason, retry_after, waited_s, est


class AdmissionController:
    """Thread-safe admission + single-flight FIFO for big requests.

    *probe_fn* returns a MemorySnapshot (cached for poll_interval_s/2); *clock* is monotonic time;
    waiting uses a Condition, so a release wakes queued requests at once.
    """

    def __init__(self, cfg: Optional[Dict[str, Any]] = None,
                 probe_fn: Callable[[], MemorySnapshot] = probe,
                 events: Optional[EventLog] = None, mode_fn: Callable[[], str] = mode,
                 clock: Callable[[], float] = time.monotonic,
                 state_directory: Optional[str] = None):
        self.cfg = cfg or load_config()
        if probe_fn is probe:
            window = float(self.cfg.get("swap_rate_window_s", DEFAULTS["swap_rate_window_s"]))
            probe_fn = lambda: probe(rate_window_s=window)  # noqa: E731
        self.probe_fn, self.events, self.mode_fn, self.clock = probe_fn, events, mode_fn, clock
        self.state_directory = state_directory
        self._cv = threading.Condition()
        self._next_id = 0
        self._big_fifo: Deque[int] = deque()
        self._big_in_flight: Optional[int] = None
        self._in_flight: Dict[int, Ticket] = {}
        self._waiting = 0
        self._snap: Optional[MemorySnapshot] = None
        self._snap_at = -1e9
        # Probes (three subprocesses, up to ~15 s) never run under _cv: release() and other callers
        # must not wait on a slow memory_pressure. _probe_lock only keeps probes from piling up.
        self._probe_lock = threading.Lock()
        self.counters = {"admitted": 0, "queued": 0, "refused": 0, "oom": 0}

    # -- probe cache
    def snapshot(self, fresh: bool = False) -> MemorySnapshot:
        """Cached probe. Call WITHOUT holding _cv. While another thread is probing, a caller that
        has a cached snapshot gets that one instead of waiting."""
        now = self.clock()
        if not fresh and self._snap is not None and now - self._snap_at < float(self.cfg["poll_interval_s"]) / 2:
            return self._snap
        if not self._probe_lock.acquire(blocking=self._snap is None):
            return self._snap  # a probe is running: use the last view
        try:
            try:
                snap = self.probe_fn()
            except Exception:
                snap = MemorySnapshot()
            self._snap, self._snap_at = snap, self.clock()
            return snap
        finally:
            self._probe_lock.release()

    def _snapshot_unlocked(self, fresh: bool = False) -> MemorySnapshot:
        """snapshot() from code that holds _cv: the lock is dropped while probing."""
        self._cv.release()
        try:
            return self.snapshot(fresh)
        finally:
            self._cv.acquire()

    def retry_after(self) -> int:
        """Retry-After hint for a refusal: the queue bound, 1..60 s."""
        return max(1, min(60, int(math.ceil(float(self.cfg["queue_timeout_s"])))))

    def fits_now(self, est: Estimate, include_reserved: bool = True) -> Decision:
        """Would *est* fit right now (no waiting, no reservation)? ``include_reserved=False`` asks
        whether host memory itself can hold it, ignoring requests in flight (which only mean a wait)."""
        snap = self.snapshot()
        with self._cv:
            return fits(est, snap, self.cfg, self.reserved_mb() if include_reserved else 0)

    def reserved_mb(self) -> int:
        """Memory promised to requests in flight that the probe cannot see yet. A request's full
        reservation counts until ``reservation_settle_s`` after admission (its prefill KV may not be
        allocated yet); after that the probe already reflects the prompt's KV, so only the output
        share (tokens still to be generated) is counted, not the whole estimate a second time."""
        now = self.clock()
        settle = float(self.cfg.get("reservation_settle_s", DEFAULTS["reservation_settle_s"]))
        return sum(t.reserved_mb if now - t.admitted_at < settle else t.output_mb
                   for t in self._in_flight.values())

    def _publish(self, current_mode: str) -> None:
        snap = self._snap or MemorySnapshot()
        write_state(self.state_directory, {
            "ts": time.time(), "mode": current_mode, "memory": snap.as_dict(),
            "in_flight": len(self._in_flight), "big_in_flight": self._big_in_flight is not None,
            "queued": self._waiting, "big_queued": len(self._big_fifo),
            "reserved_mb": self.reserved_mb(), "counters": dict(self.counters),
            "swap_mode": str(self.cfg.get("admission_swap_mode") or "pressure"),
        })

    def _event(self, kind: str, est: Estimate, tags: Dict[str, Any], **kw: Any) -> None:
        if self.events is not None:
            self.events.append(kind, engine=tags.get("engine"), card=tags.get("card"), round=tags.get("round"),
                               prompt_tokens=est.prompt_tokens, need_mb=est.need_mb, **kw)

    def admit(self, est: Estimate, tags: Optional[Dict[str, Any]] = None,
              timeout_s: Optional[float] = None, alive: Optional[Callable[[], bool]] = None) -> Ticket:
        """Block until *est* may be sent (returns a Ticket; call release()) or raise Refused.

        *alive* (optional) is checked while queued: a caller that went away (client closed the
        connection) is dropped instead of being sent later and holding the single-flight slot."""
        tags = tags or {}
        current = self.mode_fn()
        big = est.tokens >= int(self.cfg["big_request_tokens"])
        timeout = float(self.cfg["queue_timeout_s"] if timeout_s is None else timeout_s)
        snap = self.snapshot() if current != "off" else None  # probe outside _cv
        with self._cv:
            self._next_id += 1
            tid = self._next_id
            if current == "off" or snap is None:
                t = Ticket(tid, est, False, 0, 0.0, Decision(True, "admission off", None), tags)
                return t
            dec = fits(est, snap, self.cfg, self.reserved_mb())
            if dec.probe_failed:
                self._event("probe-failed", est, tags, reason=dec.reason)
            if current == "shadow":
                single = big and self._big_in_flight is not None
                if not dec.fits or single:
                    self._event("shadow-" + ("refuse" if dec.never else "queue"), est, tags,
                                reason=dec.reason if not dec.fits else "single-flight: a big request is running",
                                headroom_mb=dec.headroom_mb)
                t = Ticket(tid, est, False, 0, 0.0, dec, tags)
                self.counters["admitted"] += 1
                return t
            if dec.never:
                self.counters["refused"] += 1
                self._event("refused", est, tags, reason=dec.reason, headroom_mb=dec.headroom_mb, waited_s=0)
                self._publish(current)
                raise Refused(dec.reason, self.retry_after(), 0.0, est)
            start = self.clock()
            deadline = start + timeout
            if big:
                self._big_fifo.append(tid)
            queued = False
            try:
                while True:
                    turn = (not big) or (self._big_fifo and self._big_fifo[0] == tid and self._big_in_flight is None)
                    if turn:
                        # Probing drops _cv; our turn cannot be taken meanwhile (only the FIFO head
                        # takes the big slot), and reserved_mb() is read after it is re-acquired.
                        snap = self._snapshot_unlocked(fresh=queued) if queued else snap
                        dec = fits(est, snap, self.cfg, self.reserved_mb())
                        if dec.fits:
                            break
                        why = dec.reason
                    else:
                        why = "single-flight: waiting for the running big request"
                    now = self.clock()
                    if now >= deadline:
                        self.counters["refused"] += 1
                        self._event("refused", est, tags, reason=why, headroom_mb=dec.headroom_mb,
                                    waited_s=round(now - start, 1))
                        raise Refused(f"busy: low memory ({why})", self.retry_after(),
                                      now - start, est)
                    if queued and alive is not None and not alive():
                        self._event("abandoned", est, tags, reason="caller disconnected while queued",
                                    waited_s=round(now - start, 1))
                        raise Refused("caller disconnected while queued", self.retry_after(), now - start, est)
                    if not queued:
                        queued = True
                        self._waiting += 1
                        self.counters["queued"] += 1
                        self._event("queued", est, tags, reason=why, headroom_mb=dec.headroom_mb, big=big)
                        self._publish(current)
                    self._cv.wait(timeout=max(0.01, min(float(self.cfg["poll_interval_s"]), deadline - now)))
            finally:
                if queued:
                    self._waiting -= 1
                if big:
                    try:
                        self._big_fifo.remove(tid)
                    except ValueError:
                        pass
                    self._cv.notify_all()
            waited = self.clock() - start
            reserve = est.need_mb + int(self.cfg["margin_mb"])
            output_mb = int(math.ceil(est.need_mb * est.max_tokens / est.tokens)) if est.tokens else 0
            t = Ticket(tid, est, big, reserve, waited, dec, tags, admitted_at=self.clock(), output_mb=output_mb)
            self._in_flight[tid] = t
            if big:
                self._big_in_flight = tid
            self.counters["admitted"] += 1
            if queued or dec.note:
                self._event("admitted", est, tags, waited_s=round(waited, 1), headroom_mb=dec.headroom_mb, big=big,
                            note=dec.note)
            self._publish(current)
            return t

    def release(self, ticket: Ticket) -> None:
        with self._cv:
            if ticket.released:
                return
            ticket.released = True
            self._in_flight.pop(ticket.id, None)
            if self._big_in_flight == ticket.id:
                self._big_in_flight = None
            self._cv.notify_all()
            self._publish(self.mode_fn())

    def record_oom(self, est: Estimate, tags: Dict[str, Any], status: Optional[int], retried: bool) -> None:
        with self._cv:
            self.counters["oom"] += 1
        self._event("oom", est, tags, status=status, retried=retried)
        # A fresh probe after an OOM: the next decision must not use the pre-OOM view.
        with self._cv:
            self._snap_at = -1e9


# --- request compaction (factory builder calls only) ----------------------------------------

ELIDE_NOTE = "[factory-91 memory admission: {n} chars of old tool output elided to fit memory; re-run the tool if needed]"
OOM_TEXT_RE = re.compile(rb"ran out of memory|kIOGPUCommandBufferCallbackErrorOutOfMemory|\bout of memory\b",
                         re.IGNORECASE)


def _elide(text: str, keep_chars: int) -> Optional[str]:
    if len(text) <= 2 * keep_chars + 200:
        return None
    n = len(text) - 2 * keep_chars
    return text[:keep_chars] + "\n" + ELIDE_NOTE.format(n=n) + "\n" + text[-keep_chars:]


def compact_body(body: Dict[str, Any], keep_last: int = 6,
                 keep_chars: int = 600) -> Optional[Tuple[Dict[str, Any], int]]:
    """Drop old tool output from a chat request: every ``role: tool`` message before the last
    *keep_last* messages keeps only its first/last *keep_chars* characters. System, user and
    assistant messages and the recent turns are untouched. Returns (new body, chars removed) or
    None when nothing could be removed."""
    msgs = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(msgs, list):
        return None
    cut = len(msgs) - keep_last
    removed = 0
    out: List[Any] = []
    for i, m in enumerate(msgs):
        if i < cut and isinstance(m, dict) and m.get("role") == "tool":
            c = m.get("content")
            if isinstance(c, str):
                new = _elide(c, keep_chars)
                if new is not None:
                    removed += len(c) - len(new)
                    m = dict(m, content=new)
            elif isinstance(c, list):
                parts = []
                for p in c:
                    if isinstance(p, dict) and isinstance(p.get("text"), str):
                        new = _elide(p["text"], keep_chars)
                        if new is not None:
                            removed += len(p["text"]) - len(new)
                            p = dict(p, text=new)
                    parts.append(p)
                m = dict(m, content=parts)
        out.append(m)
    if removed <= 0:
        return None
    return dict(body, messages=out), removed


CHECK_REFUSED_RC = 7
PROXY_RELOAD_LINE = ("Needs manual install: :18000 proxy reload (the maintainer's OK) to load the pressure-aware swap "
                     "rule; until then the pre-round admission check and the in-round fail-fast cover it.")


def proxy_reload_line(state: Optional[Dict[str, Any]]) -> str:
    """factory-status: the running proxy publishes ``swap_mode`` since the pressure-aware swap
    rule; a state file without it was written by older code still loaded in the :18000 process.
    Never restarts anything; empty when nothing is needed (or no state yet)."""
    if not state or "swap_mode" in state:
        return ""
    return PROXY_RELOAD_LINE


def check_cli(need_mb: Optional[int], prompt_file: Optional[str], wait_s: Optional[float],
              cfg: Optional[Dict[str, Any]] = None, probe_fn: Optional[Callable[[], MemorySnapshot]] = None,
              sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
              current_mode: Optional[str] = None, out=None) -> int:
    """``check``: 0 = a request of this size would be admitted now (or within *wait_s*, default
    gate_wait_s), CHECK_REFUSED_RC = still refused. Mode off / shadow and probe failures say 0.
    The size is *need_mb*, else the estimate of *prompt_file* as one request, else an empty one."""
    cfg = cfg or load_config()
    out = out or sys.stdout
    current_mode = current_mode or mode()
    if need_mb is None:
        text = ""
        if prompt_file:
            try:
                with open(prompt_file, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                text = ""
        need_mb = estimate({"prompt": text}, cfg).need_mb
    if current_mode == "off":
        print(f"admission-check: fits=1 mode=off need_mb={need_mb}", file=out)
        return 0
    if probe_fn is None:
        window = float(cfg["swap_rate_window_s"])
        probe_fn = lambda: probe(rate_window_s=window)  # noqa: E731
        probe_fn()          # a first sample, so the swap-out rate is known on the first decision
        sleep(2.0)
    deadline = clock() + max(0.0, float(cfg["gate_wait_s"] if wait_s is None else wait_s))
    while True:
        dec, snap = check(need_mb, cfg, probe_fn)
        line = (f"admission-check: fits={int(dec.fits)} mode={current_mode} need_mb={need_mb} "
                f"headroom_mb={snap.headroom_mb} free_pct={snap.free_pct} swap_used_mb={snap.swap_used_mb} "
                f"swap_out_rate={'-' if snap.swap_out_rate is None else round(snap.swap_out_rate, 1)} "
                f"swap_mode={cfg.get('admission_swap_mode')} reason={dec.reason}"
                + (f" note={dec.note}" if dec.note else ""))
        left = deadline - clock()
        if dec.fits or current_mode == "shadow" or left <= 0:
            print(line, file=out)
            return 0 if dec.fits or current_mode == "shadow" else CHECK_REFUSED_RC
        print(line + f" (waiting, {int(left)}s left)", file=out)
        out.flush()
        sleep(min(float(cfg["gate_interval_s"]), left))


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="factory-91 memory admission probe")
    ap.add_argument("cmd", choices=("probe", "state", "check", "status-line"))
    ap.add_argument("--need-mb", type=int, default=None, help="check: request size in MB (before margin_mb)")
    ap.add_argument("--prompt-file", default=None, help="check: estimate the request size from this prompt")
    ap.add_argument("--wait-s", type=float, default=None, help="check: wait this long (default gate_wait_s)")
    a = ap.parse_args(argv)
    if a.need_mb is not None and a.need_mb < 0:
        ap.error("--need-mb must be >= 0")
    if a.cmd == "check":
        return check_cli(a.need_mb, a.prompt_file, a.wait_s)
    if a.cmd == "status-line":
        line = proxy_reload_line(read_state())
        if line:
            print(line)
        return 0
    if a.cmd == "probe":
        cfg = load_config()
        snap = probe()
        print(json.dumps({"mode": mode(), "memory": snap.as_dict(),
                          "resume_headroom_mb": cfg["resume_headroom_mb"]}, sort_keys=True))
    else:
        print(json.dumps(read_state() or {}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
