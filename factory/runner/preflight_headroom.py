"""Preflight memory/context headroom check before local rounds (factory-43e).

Before any strands/hermes round on :8000, check whether there is sufficient
GPU/CPU headroom to start a new round without OOM.  If headroom is
insufficient the caller may wait (bounded, configurable) and re-check,
then route to the 43c fallback path.

Probes (all read-only, no sysctl writes):

- ``vm_stat`` wired pages  vs  ``sysctl iogpu.wired_limit_mb``
  (``0`` means ~75 % of RAM — the default cap).
- Server context length from ``/v1/models`` or config.
- Prompt-token estimate (rough char/4 heuristic).
- Whether :8001 is serving another model (port probe).

Returns a ``HeadroomResult`` dataclass.  ``check_with_retry`` re-checks
during a bounded wait; the CLI turns a still-insufficient result into exit 5.

CLI (ops/hermes/factory-job.sh runs it before a hermes/strands build round):
  python -m factory.runner.preflight_headroom --card C --engine E
      [--prompt-file P] [--wait-sec N] [--interval-sec N] [--flags-path F]
      [--state-dir D] [--port 8000] [--models-url URL] [--config-path PATH]
Exit 0 = proceed (headroom ok, or flag ``preflight_headroom`` off);
exit 5 = headroom still insufficient after the wait: the job does not start
the engine, marks the round ``aborted preflight-headroom`` and calls
``coder_fallback`` (43c path) to queue r+1 on the next usable engine.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from factory.flags import get_flag
from factory.learn.decisions import DecisionStore, is_on_learning_log

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class HeadroomResult:
    """Result of a single headroom probe."""
    ok: bool
    wired_mb: int = 0
    wired_limit_mb: int = 0
    context_length: int = 0
    prompt_tokens: int = 0
    port_8001_busy: bool = False
    reason: str = ""
    # Extra metadata for logging / 43f
    wired_pct: float = 0.0
    headroom_mb: int = 0
    headroom_tokens: int = 0
    skipped: List[str] = field(default_factory=list)

    @property
    def insufficient(self) -> bool:
        return not self.ok


# ---------------------------------------------------------------------------
# Thresholds (configurable via env vars)
# ---------------------------------------------------------------------------

_DEFAULT_WIRED_PCT_THRESHOLD = 85  # percent of wired_limit_mb
_DEFAULT_HEADROOM_MB = 512  # MB of wired memory below limit
_DEFAULT_HEADROOM_TOKENS = 8192  # tokens below context_length
_DEFAULT_WAIT_SEC = 120  # bounded wait before fallback (HEADROOM_WAIT_SEC)
_DEFAULT_INTERVAL_SEC = 10  # re-check interval during the wait (HEADROOM_INTERVAL_SEC)
_DEFAULT_PORT_PROBE_TIMEOUT = 0.5  # seconds for :8001 probe

# Flag name for enabling/disabling the preflight (default "off")
_PREFLIGHT_FLAG_NAME = "preflight_headroom"
EXIT_INSUFFICIENT = 5  # CLI: headroom still insufficient after the wait -> route to fallback


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (ValueError, TypeError):
        return default


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------

def _get_page_size() -> int:
    """Return the system page size (bytes).

    On Apple Silicon vm_stat reports 16384-byte pages; on Intel 4096.
    We read it from sysctl hw.pagesize (read-only).
    """
    try:
        out = subprocess.run(
            ["sysctl", "hw.pagesize"],
            capture_output=True, text=True, timeout=5
        ).stdout
        m = re.search(r"hw\.pagesize:\s*(\d+)", out)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return 4096  # fallback: Intel-era default


def _get_ram_mb() -> int:
    """Return total RAM in MB (read-only)."""
    try:
        out = subprocess.run(
            ["sysctl", "hw.memsize"],
            capture_output=True, text=True, timeout=5
        ).stdout
        m = re.search(r"hw\.memsize:\s*(\d+)", out)
        if m:
            return int(m.group(1)) // (1024 * 1024)
    except Exception:
        pass
    return 0


def _read_vm_stat_wired() -> Optional[int]:
    """Return wired pages in MB, or None when vm_stat cannot be read.

    vm_stat reports pages; the page size is read from sysctl hw.pagesize
    (16384 on Apple Silicon, 4096 on Intel).  None makes the check fail
    closed (an unreadable probe must not look like an idle machine).
    """
    try:
        page_size = _get_page_size()
        out = subprocess.run(
            ["vm_stat"], capture_output=True, text=True, timeout=5
        ).stdout
        for line in out.splitlines():
            if "Pages wired down" in line:
                # "Pages wired down:  12345"
                m = re.search(r"(\d+)", line.split(":")[-1])
                if m:
                    pages = int(m.group(1))
                    return pages * page_size // (1024 * 1024)
    except Exception:
        pass
    return None


def _read_iogpu_wired_limit_mb() -> int:
    """Return ``sysctl iogpu.wired_limit_mb`` (read-only).

    Returns 0 when the sysctl is 0 (meaning ~75 % of RAM) or on failure.
    """
    try:
        out = subprocess.run(
            ["sysctl", "iogpu.wired_limit_mb"],
            capture_output=True, text=True, timeout=5
        ).stdout
        m = re.search(r"iogpu\.wired_limit_mb:\s*(\d+)", out)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return 0


def _probe_server_context_length(
    port: int = 8000,
    models_url: Optional[str] = None,
    config_path: Optional[str] = None,
) -> int:
    """Return the server's context length.

    Tries ``/v1/models`` (OpenAI-compatible API) first, then falls back
    to a config file path.  Returns 0 on failure.
    """
    # Try /v1/models endpoint
    if models_url is None:
        models_url = f"http://localhost:{port}/v1/models"
    try:
        import urllib.request
        req = urllib.request.Request(models_url, method="GET")
        req.add_header("Accept", "application/json")
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL comes from local config or env, not request input
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode())
        # OpenAI-compatible: the first model entry's own fields (vLLM: max_model_len),
        # then its "info" dict, then top-level fields.  max_tokens is an output cap,
        # not the context length, so it is never read.
        models = data.get("data") or []
        entry = models[0] if models and isinstance(models[0], dict) else {}
        for src in (entry, entry.get("info") or {}, data):
            cl = _context_field(src)
            if cl:
                return cl
    except Exception:
        pass

    # Fallback: config file
    if config_path and os.path.isfile(config_path):
        try:
            import yaml
            with open(config_path) as f:
                cfg = yaml.safe_load(f)
            if isinstance(cfg, dict):
                cl = (cfg.get("model", {}).get("context_length")
                      or cfg.get("model", {}).get("max_model_len"))
                if cl is not None:
                    return int(cl)
        except Exception:
            pass

    return 0


_CONTEXT_KEYS = ("context_length", "max_model_len", "contextLength", "max_context_length")


def _context_field(src: Any) -> int:
    if not isinstance(src, dict):
        return 0
    for k in _CONTEXT_KEYS:
        try:
            v = int(src.get(k) or 0)
        except (TypeError, ValueError):
            continue
        if v > 0:
            return v
    return 0


def _estimate_prompt_tokens(text: str) -> int:
    """Rough token estimate: ~4 chars per token (English text).

    Returns 0 for empty / None text.
    """
    if not text:
        return 0
    return len(text) // 4


def _probe_port_8001(timeout: float = _DEFAULT_PORT_PROBE_TIMEOUT) -> bool:
    """Return True if :8001 is serving another model (accepts TCP).

    Uses Python socket.connect_ex directly (no shell).
    """
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        result = s.connect_ex(("localhost", 8001))
        s.close()
        return result == 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Pure headroom check (takes probe values as input)
# ---------------------------------------------------------------------------

def headroom_from_probes(
    wired_mb: Optional[int],
    wired_limit_mb: int,
    context_length: int,
    prompt_tokens: int,
    port_8001_busy: bool,
    ram_mb: int = 0,
    wired_pct_threshold: int = _DEFAULT_WIRED_PCT_THRESHOLD,
    headroom_mb: int = _DEFAULT_HEADROOM_MB,
    headroom_tokens: int = _DEFAULT_HEADROOM_TOKENS,
) -> HeadroomResult:
    """Pure headroom check from pre-fetched probe values.

    This is a **pure** function (no side effects, no subprocesses, no
    network).  Suitable for 43f's decider shadow.

    Args:
        wired_mb: current wired memory in MB (None = vm_stat unreadable -> insufficient).
        wired_limit_mb: sysctl iogpu.wired_limit_mb (0 means ~75% RAM).
        context_length: server context length (0 = unknown).
        prompt_tokens: estimated prompt tokens.
        port_8001_busy: whether :8001 is serving another model.
        ram_mb: total RAM in MB (hw.memsize); used only when wired_limit_mb is 0.
        wired_pct_threshold: wired memory % threshold (default 85).
        headroom_mb: MB of wired memory below limit (default 512).
        headroom_tokens: tokens below context_length (default 8192).

    Returns:
        HeadroomResult with ok=True when all checks pass.
    """
    # Effective limit: sysctl 0 means the macOS default cap, ~75% of RAM.
    # RAM unknown too -> limit 0, so the headroom check below fails (fail closed).
    if wired_limit_mb <= 0:
        wired_limit_mb = int(0.75 * ram_mb) if ram_mb > 0 else 0

    reasons: List[str] = []
    if wired_mb is None:
        reasons.append("wired memory unknown (vm_stat probe failed)")
        wired_mb = 0
    wired_pct = (wired_mb / wired_limit_mb * 100) if wired_limit_mb > 0 else 0.0
    headroom_mb_actual = wired_limit_mb - wired_mb

    if wired_limit_mb > 0 and wired_pct >= wired_pct_threshold:
        reasons.append(
            f"wired memory {wired_mb}MB / {wired_limit_mb}MB "
            f"({wired_pct:.0f}% >= {wired_pct_threshold}% threshold)"
        )
    if headroom_mb_actual < headroom_mb:
        reasons.append(
            f"headroom {headroom_mb_actual}MB < {headroom_mb}MB threshold"
        )
    if context_length > 0 and (context_length - prompt_tokens) < headroom_tokens:
        reasons.append(
            f"context {context_length} - prompt {prompt_tokens} = "
            f"{context_length - prompt_tokens} tokens < {headroom_tokens} token headroom"
        )
    if port_8001_busy:
        reasons.append(":8001 is serving another model")

    return HeadroomResult(
        ok=len(reasons) == 0,
        wired_mb=wired_mb,
        wired_limit_mb=wired_limit_mb,
        context_length=context_length,
        prompt_tokens=prompt_tokens,
        port_8001_busy=port_8001_busy,
        reason="; ".join(reasons),
        wired_pct=wired_pct,
        headroom_mb=headroom_mb_actual,
        headroom_tokens=(context_length - prompt_tokens) if context_length > 0 else 0,
        skipped=reasons,
    )


# ---------------------------------------------------------------------------
# Core headroom check (calls probes, delegates to headroom_from_probes)
# ---------------------------------------------------------------------------

def headroom(
    card: str = "",
    engine: str = "hermes",
    prompt_text: str = "",
    port: int = 8000,
    models_url: Optional[str] = None,
    config_path: Optional[str] = None,
    wired_pct_threshold: Optional[int] = None,
    headroom_mb: Optional[int] = None,
    headroom_tokens: Optional[int] = None,
) -> HeadroomResult:
    """Check whether there is sufficient headroom for a new local round.

    This runs all four probes and delegates to ``headroom_from_probes``.
    The ``card`` and ``engine`` parameters are accepted for API
    compatibility but are not used in the check itself (they are used
    by the CLI and logging).

    Args:
        card: card identifier (for logging).
        engine: coder engine ("hermes", "strands", "local").
        prompt_text: the prompt to be sent (for token estimation).
        port: the local server port (default 8000).
        models_url: OpenAI-compatible /v1/models URL (default ``:port/v1/models``).
        config_path: path to a config.yaml with context_length (fallback).
        wired_pct_threshold: wired memory % threshold (default 85).
        headroom_mb: MB of wired memory below limit (default 512).
        headroom_tokens: tokens below context_length (default 8192).

    Returns:
        HeadroomResult with ok=True when all checks pass.
    """
    if wired_pct_threshold is None:
        wired_pct_threshold = _env_int("HEADROOM_WIRED_PCT_THRESHOLD", _DEFAULT_WIRED_PCT_THRESHOLD)
    if headroom_mb is None:
        headroom_mb = _env_int("HEADROOM_MB", _DEFAULT_HEADROOM_MB)
    if headroom_tokens is None:
        headroom_tokens = _env_int("HEADROOM_TOKENS", _DEFAULT_HEADROOM_TOKENS)

    # Probe 1: wired pages vs limit
    wired_mb = _read_vm_stat_wired()
    wired_limit_mb = _read_iogpu_wired_limit_mb()
    ram_mb = _get_ram_mb() if wired_limit_mb == 0 else 0

    # Probe 2: context length
    context_length = _probe_server_context_length(
        port=port, models_url=models_url, config_path=config_path
    )

    # Probe 3: prompt token estimate
    prompt_tokens = _estimate_prompt_tokens(prompt_text)

    # Probe 4: is :8001 busy?
    port_8001_busy = _probe_port_8001()

    return headroom_from_probes(
        wired_mb=wired_mb,
        wired_limit_mb=wired_limit_mb,
        context_length=context_length,
        prompt_tokens=prompt_tokens,
        port_8001_busy=port_8001_busy,
        ram_mb=ram_mb,
        wired_pct_threshold=wired_pct_threshold,
        headroom_mb=headroom_mb,
        headroom_tokens=headroom_tokens,
    )


# ---------------------------------------------------------------------------
# Wait-and-retry helper
# ---------------------------------------------------------------------------

def check_with_retry(
    card: str = "",
    engine: str = "hermes",
    prompt_text: str = "",
    max_wait_sec: int = _DEFAULT_WAIT_SEC,
    check_interval_sec: float = _DEFAULT_INTERVAL_SEC,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    sleep=time.sleep,
    **kwargs,
) -> HeadroomResult:
    """Check headroom; while insufficient, sleep and re-check until ``max_wait_sec``.

    Always runs one check (even with ``max_wait_sec=0``) and sleeps before
    every re-check.  Returns the first ok result, or the last insufficient
    one once the wait is used up.  The outcome is logged once to the
    learning log (``timeout`` true when the wait expired), using
    ``flags_path``/``state_dir``.
    """
    deadline = time.monotonic() + max(0, max_wait_sec)
    result = headroom(card=card, engine=engine, prompt_text=prompt_text, **kwargs)
    checks = 1
    while not result.ok:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sleep(max(0.0, min(check_interval_sec, remaining)))
        result = headroom(card=card, engine=engine, prompt_text=prompt_text, **kwargs)
        checks += 1
    _log_preflight(card, engine, result, timeout=not result.ok,
                   flags_path=flags_path, state_dir=state_dir, checks=checks)
    return result


# ---------------------------------------------------------------------------
# Learning-log integration
# ---------------------------------------------------------------------------

def _log_preflight(
    card: str,
    engine: str,
    result: HeadroomResult,
    timeout: bool = False,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    checks: int = 1,
) -> None:
    """Append a preflight row to the learning log (no-op when flag off)."""
    if not is_on_learning_log(flags_path):
        return
    try:
        DecisionStore(flags_path=flags_path, state_dir=state_dir)._append({
            "row_type": "preflight_headroom",
            "card": card,
            "engine": engine,
            "ok": result.ok,
            "wired_mb": result.wired_mb,
            "wired_limit_mb": result.wired_limit_mb,
            "wired_pct": result.wired_pct,
            "context_length": result.context_length,
            "prompt_tokens": result.prompt_tokens,
            "headroom_mb": result.headroom_mb,
            "headroom_tokens": result.headroom_tokens,
            "port_8001_busy": result.port_8001_busy,
            "reason": result.reason,
            "timeout": timeout,
            "checks": checks,
            "ts": time.time(),
        })
    except Exception:
        pass  # never crash preflight on a log failure


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--card", default="", help="Card identifier")
    ap.add_argument("--engine", default="hermes", help="Coder engine")
    ap.add_argument("--prompt", default="", help="Prompt text (for token estimate)")
    ap.add_argument("--prompt-file", default=None, help="Prompt file (for token estimate)")
    ap.add_argument("--port", type=int, default=8000, help="Local server port")
    ap.add_argument("--models-url", default=None, help="/v1/models URL")
    ap.add_argument("--config-path", default=None, help="Config file path")
    ap.add_argument("--wait-sec", type=int, default=_env_int("HEADROOM_WAIT_SEC", _DEFAULT_WAIT_SEC),
                    help="Max wait seconds before fallback (env HEADROOM_WAIT_SEC, default %d)" % _DEFAULT_WAIT_SEC)
    ap.add_argument("--interval-sec", type=float,
                    default=_env_int("HEADROOM_INTERVAL_SEC", _DEFAULT_INTERVAL_SEC),
                    help="Re-check interval during the wait (env HEADROOM_INTERVAL_SEC, default %d)" % _DEFAULT_INTERVAL_SEC)
    ap.add_argument("--flags-path", default=None)
    ap.add_argument("--state-dir", default=os.environ.get("FACTORY_LEARN_STATE_DIR"))
    ap.add_argument("--preflight-flag", default=_PREFLIGHT_FLAG_NAME,
                    help="Flag name to enable preflight (default: %s)" % _PREFLIGHT_FLAG_NAME)
    a = ap.parse_args(argv if argv is not None else sys.argv[1:])

    # Flag off (the default): no probes, proceed.
    pflag = get_flag(a.preflight_flag, "off", a.flags_path, ("off", "on"))
    if pflag != "on":
        print("headroom skipped (preflight flag off)")
        return 0

    prompt = a.prompt
    if a.prompt_file:
        try:
            with open(a.prompt_file, encoding="utf-8", errors="ignore") as f:
                prompt = f.read()
        except OSError:
            pass

    result = check_with_retry(
        card=a.card,
        engine=a.engine,
        prompt_text=prompt,
        max_wait_sec=a.wait_sec,
        check_interval_sec=a.interval_sec,
        flags_path=a.flags_path,
        state_dir=a.state_dir,
        port=a.port,
        models_url=a.models_url,
        config_path=a.config_path,
    )

    print(f"headroom {'ok' if result.ok else 'insufficient'}"
          f" wired={result.wired_mb}/{result.wired_limit_mb}MB"
          f" ctx={result.context_length}"
          f" tokens={result.prompt_tokens}"
          f" 8001_busy={result.port_8001_busy}")
    if result.reason:
        print(f"  reason: {result.reason}")
    return 0 if result.ok else EXIT_INSUFFICIENT


if __name__ == "__main__":
    sys.exit(main())
