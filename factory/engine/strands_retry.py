"""Transient inference retry for the Strands engine (factory-60).

A transient engine error (Strands EventLoopException "transient engine error",
a Rapid-MLX Metal command-buffer abort, a dropped :8000 connection, 502/503/429)
retries THAT model call, not the session: ``TransientRetryHook`` listens on
``AfterModelCallEvent`` and sets ``event.retry = True``. Strands then discards
the failed response (nothing is added to the conversation) and calls the model
again with the same messages, so tool calls and commits already made are never
repeated.

Policy (per model call):
  1. up to ``max_retries`` (3) retries with 2s / 4s / 8s backoff;
  2. still failing -> health-check ``http://127.0.0.1:8000/v1/models`` and, if it
     is down, ``launchctl kickstart -k gui/<uid>/<serve_launchagent_label>`` at most
     ONCE per session, then one more resume attempt;
  3. still failing -> the exception propagates (the round fails as before).
Non-transient errors are never retried. A successful call resets the counter.

Env knobs (same names as the host overlay ~/.hermes/python-overlays/factory_host_hooks.py):
  FACTORY_ENGINE_RETRY_MAX     retries per call (default 3, clamped 0..5)
  FACTORY_MLX_ALLOW_RESTART    0/false/no/off disables the LaunchAgent restart
  FACTORY_MLX_HEALTH_URL       default http://127.0.0.1:8000/v1/models (loopback only)
  FACTORY_MLX_LAUNCHAGENT      default: serve_launchagent_label in config/lora.yaml
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from typing import Any, Callable, Optional

DEFAULT_HEALTH_URL = "http://127.0.0.1:8000/v1/models"


def default_launchagent() -> str:
    """The LaunchAgent that serves :8000 (config/lora.yaml, else the Inkling agent)."""
    try:
        from factory.tuning import lora_config

        label = (lora_config.load_config().get("serve_launchagent_label") or "").strip()
        if label:
            return label
    except Exception:  # noqa: BLE001 -- config missing: the live host's agent
        pass
    return "com.example.rapidmlx-inkling"


def __getattr__(name: str):
    if name == "DEFAULT_LAUNCHAGENT":
        return default_launchagent()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


DEFAULT_MAX_RETRIES = 3

_TRANSIENT_MARKERS = (
    "transient engine error",
    "eventloopexception",
    "command buffer",
    "commandbuffer",
    "impacting interactivity",
    "inferenceabortederror",
    "inference aborted",
    "metal",
    "econnreset",
    "connection reset",
    "connection refused",
    "connection error",
    "remoteprotocolerror",
    "server disconnected",
    "temporarily unavailable",
    "service unavailable",
    "timed out",
    "status 502",
    "status 503",
    "status 429",
    "error code: 502",
    "error code: 503",
    "error code: 429",
    "modelthrottled",
)
# Never retried, even if a marker matches somewhere in the chain.
_NON_TRANSIENT_TYPES = (
    "MaxTokensReachedException",
    "ContextWindowOverflowException",
    "NonLocalEndpointError",
)


def is_transient(exc: BaseException | None) -> bool:
    """True when *exc* (or its cause/context chain) looks like a transient engine error."""
    if exc is None or type(exc).__name__ in _NON_TRANSIENT_TYPES:
        return False
    parts: list[str] = []
    cur: BaseException | None = exc
    for _ in range(6):
        if cur is None:
            break
        parts.append(type(cur).__name__)
        parts.append(str(cur))
        cur = cur.__cause__ or cur.__context__
    msg = " ".join(parts).lower()
    return any(m in msg for m in _TRANSIENT_MARKERS)


def backoff_seconds(attempt: int) -> float:
    """attempt 1, 2, 3 -> 2s, 4s, 8s."""
    return float(2 ** attempt)


def health_check(url: str = DEFAULT_HEALTH_URL, timeout: float = 5.0) -> bool:
    """GET the local /v1/models; True on 2xx. Never raises."""
    try:
        from urllib.request import urlopen
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL comes from local config or env, not request input
        with urlopen(url, timeout=timeout) as r:  # noqa: S310 - loopback URL only
            return 200 <= getattr(r, "status", 200) < 300
    except Exception:
        return False


def restart_launchagent(label: Optional[str] = None) -> int:
    """``launchctl kickstart -k gui/<uid>/<label>``. Returns the exit code (-1 on error)."""
    label = label or default_launchagent()
    try:
        return subprocess.call(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        print(f"Engine retry: launchctl failed: {e!r}", file=sys.stderr)
        return -1


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, str(default)))))
    except ValueError:
        return default


def _loopback_health_url() -> str:
    url = os.environ.get("FACTORY_MLX_HEALTH_URL") or DEFAULT_HEALTH_URL
    try:
        from factory.model.registry import is_loopback_url
        if not is_loopback_url(url):
            return DEFAULT_HEALTH_URL
    except Exception:
        return DEFAULT_HEALTH_URL
    return url


class TransientRetryHook:
    """Strands hook provider: per-model-call retry of transient engine errors.

    All side effects are injectable for tests (``sleep``, ``health``, ``restart``).
    """

    def __init__(
        self,
        max_retries: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
        health: Callable[[], bool] | None = None,
        restart: Callable[[], int] | None = None,
        allow_restart: bool | None = None,
        restart_wait_s: float = 90.0,
    ):
        self.max_retries = (_env_int("FACTORY_ENGINE_RETRY_MAX", DEFAULT_MAX_RETRIES, 0, 5)
                            if max_retries is None else max_retries)
        self.sleep = sleep
        url = _loopback_health_url()
        self.health = health or (lambda: health_check(url))
        label = os.environ.get("FACTORY_MLX_LAUNCHAGENT") or default_launchagent()
        self.restart = restart or (lambda: restart_launchagent(label))
        if allow_restart is None:
            allow_restart = os.environ.get("FACTORY_MLX_ALLOW_RESTART", "1").strip().lower() not in (
                "0", "false", "no", "off")
        self.allow_restart = allow_restart
        self.restart_wait_s = restart_wait_s
        self.attempts = 0          # retries used for the current model call
        self.resumed = False       # post-recovery resume used for the current model call
        self.restarts = 0          # LaunchAgent restarts this session (at most 1)

    def register_hooks(self, registry: Any, **kwargs: Any) -> None:
        from strands.hooks import AfterModelCallEvent
        registry.add_callback(AfterModelCallEvent, self.on_after_model_call)

    def _recover(self) -> None:
        healthy = self.health()
        print(f"Engine retry: :8000 health={'ok' if healthy else 'down'}", file=sys.stderr)
        if healthy:
            return
        if not self.allow_restart:
            print("Engine retry: restart skipped (FACTORY_MLX_ALLOW_RESTART=0)", file=sys.stderr)
            return
        if self.restarts >= 1:
            print("Engine retry: restart skipped (already restarted once this session)", file=sys.stderr)
            return
        self.restarts += 1
        rc = self.restart()
        print(f"Engine retry: restarted Rapid-MLX LaunchAgent rc={rc}; waiting for :8000", file=sys.stderr)
        waited = 0.0
        while waited < self.restart_wait_s:
            if self.health():
                print("Engine retry: :8000 healthy after restart", file=sys.stderr)
                return
            self.sleep(2.0)
            waited += 2.0

    def on_after_model_call(self, event: Any) -> None:
        exc = getattr(event, "exception", None)
        if exc is None:
            self.attempts = 0
            self.resumed = False
            return
        if not is_transient(exc):
            return
        if self.attempts < self.max_retries:
            self.attempts += 1
            delay = backoff_seconds(self.attempts)
            print(f"Engine retry: transient engine error, retry {self.attempts}/{self.max_retries} "
                  f"in {delay:.0f}s: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
            self.sleep(delay)
            event.retry = True
            return
        if not self.resumed:
            self.resumed = True
            print("Engine retry: retries exhausted; health-check / restart, then resume", file=sys.stderr)
            try:
                self._recover()
            except Exception as e:  # recovery plumbing never fails the card by itself
                print(f"Engine retry: recover error: {e!r}", file=sys.stderr)
            event.retry = True
            return
        # Retries and the one resume are spent: let the error propagate.
        self.attempts = 0
        self.resumed = False


def host_overlay_retry_active() -> bool:
    """True when the host overlay already patched OpenAIModel.stream with its own retry
    (~/.hermes/python-overlays/factory_host_hooks.py); then the repo hook is skipped so
    retries and Rapid-MLX restarts are not stacked."""
    try:
        from strands.models.openai import OpenAIModel
        return bool(getattr(OpenAIModel, "_factory_host_retry", False))
    except Exception:
        return False
