"""Cheap headless preflight probe for the Antigravity CLI (agy).

Used by the coder fallback (factory/runner/coder_fallback.py) before routing a
round to agy. No prompt is sent (no tokens, $0):

1. the binary exists and is executable;
2. ``agy --help`` lists the headless flags the safe build path uses
   (``--print``, ``--mode``, ``--sandbox``, ``--settings``; factory-62). The job
   never passes a permission-skip flag, so the probe no longer requires one;
3. ``agy models`` runs non-interactively (stdin=/dev/null) and returns a model
   list — this proves the CLI is signed in and not blocked on a TTY or an
   approval prompt.

Total wall time is capped at ``timeout_s`` (<= 60s). Output is classified so
the needs-action message names the cause ("permission auto-denied",
"not signed in", ...). Never edits TCC/keychain/app settings.

CLI: ``python -m factory.runner.agy_probe [--agy PATH] [--timeout S]``
prints ``ok`` (rc 0) or ``unavailable: <reason>`` (rc 1).

``--classify-log FILE`` (factory-62, build path) prints the failure cause found
in an agy build output, e.g. ``permission auto-denied in headless mode`` when
the safe-mode allowlist denied a tool call, or nothing; always rc 0.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, List, Optional

MAX_PROBE_S = 60.0
DEFAULT_AGY = os.path.expanduser("~/.local/bin/agy")
REQUIRED_FLAGS = ("--print", "--mode", "--sandbox", "--settings")

# (pattern, reason) — first match wins.
_FAILURE_PATTERNS = [
    (re.compile(r"auto-denied|cannot prompt for", re.IGNORECASE),
     "permission auto-denied in headless mode"),
    (re.compile(r"not (?:logged|signed) in|please (?:log|sign) in|/login|unauthenticated|"
                r"authenticat\w* (?:failed|required)|invalid credentials", re.IGNORECASE),
     "not signed in"),
    (re.compile(r"\btty\b|not a terminal|inappropriate ioctl", re.IGNORECASE),
     "needs a TTY"),
    (re.compile(r"quota|resource[ _-]?exhausted|rate[ _-]?limit|\b429\b", re.IGNORECASE),
     "quota/rate limited"),
]


@dataclass
class ProbeResult:
    ok: bool
    reason: str = ""


def _resolve_bin(agy_bin: Optional[str]) -> Optional[str]:
    if agy_bin:
        return agy_bin
    if os.path.exists(DEFAULT_AGY):
        return DEFAULT_AGY
    return shutil.which("agy")


def _run(runner: Optional[Callable[..., Any]], cmd: List[str], timeout: float) -> tuple[int, str]:
    """Run cmd headless; return (rc, combined output). rc=124 on timeout."""
    if runner is not None:
        res = runner(cmd, timeout=timeout)
        return int(getattr(res, "returncode", 0)), (getattr(res, "stdout", "") or "") + (getattr(res, "stderr", "") or "")
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=timeout, check=False)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, ""


def _classify(out: str) -> str:
    for pat, reason in _FAILURE_PATTERNS:
        if pat.search(out):
            return reason
    return ""


def classify_build_output(text: str) -> str:
    """Cause of a failed safe-mode build turn ("" if none recognised)."""
    return _classify(text or "")


def _flag_listed(flag: str, help_out: str) -> bool:
    # "--print" must not match "--print-timeout" (or "--mode" a longer flag).
    return re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", help_out) is not None


def probe(
    agy_bin: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
    timeout_s: float = 45.0,
) -> ProbeResult:
    """Return ProbeResult(ok, reason). Never raises."""
    timeout_s = min(float(timeout_s), MAX_PROBE_S)
    try:
        path = _resolve_bin(agy_bin)
        if not path or (runner is None and not os.access(path, os.X_OK)):
            return ProbeResult(False, f"agy binary not found ({path or DEFAULT_AGY})")

        start = time.monotonic()
        rc, out = _run(runner, [path, "--help"], min(15.0, timeout_s))
        if rc == 124:
            return ProbeResult(False, "agy --help timed out")
        missing = [f for f in REQUIRED_FLAGS if not _flag_listed(f, out)]
        if missing:
            return ProbeResult(False, f"agy --help lacks headless flag(s) {', '.join(missing)} (rc={rc})")

        remaining = max(1.0, timeout_s - (time.monotonic() - start))
        rc, out = _run(runner, [path, "models"], remaining)
        if rc == 124:
            return ProbeResult(False, f"agy models timed out after {remaining:.0f}s")
        cause = _classify(out)
        if rc != 0:
            return ProbeResult(False, f"agy models rc={rc}" + (f": {cause}" if cause else ""))
        if cause:
            return ProbeResult(False, f"agy models: {cause}")
        if not out.strip():
            return ProbeResult(False, "agy models produced no output (non-TTY issue)")
        return ProbeResult(True, "")
    except Exception as e:  # fail closed: no agy route
        return ProbeResult(False, f"probe error: {type(e).__name__}: {e}")


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="agy headless preflight probe")
    p.add_argument("--agy", default=None)
    p.add_argument("--timeout", type=float, default=45.0)
    p.add_argument("--classify-log", default=None, help="classify an agy build output file and exit")
    a = p.parse_args(argv)
    if a.classify_log is not None:
        try:
            with open(a.classify_log, encoding="utf-8", errors="replace") as f:
                cause = classify_build_output(f.read()[-200_000:])
        except OSError:
            cause = ""
        if cause:
            print(cause)
        return 0
    res = probe(agy_bin=a.agy, timeout_s=a.timeout)
    print("ok" if res.ok else f"unavailable: {res.reason}")
    return 0 if res.ok else 1


if __name__ == "__main__":
    sys.exit(main())
