"""Stall detection rule (plan v3 Step 0; flag stall_detection off|shadow|on).

A run is STALLED when neither a new commit nor test progress has been seen for N minutes
(proposed N = 15), checked before the 45-minute cap. "Test progress" = the passed-test
count went up, or the failing count went down, compared with the best seen so far.
  off    => never reports a stall (today's behaviour: run until cap)
  shadow => reports a stall, action is 'log' only
  on     => action is 'escalate' (caller ends the run and hands to the escalation path)
"""
from __future__ import annotations
import os, subprocess, sys, time
from dataclasses import dataclass, field
from factory.flags import get_flag

# Repo default. The host overrides it with FACTORY_STALL_MINUTES (exported from
# ~/.hermes/config/factory-stall.env by factory-run-round.sh; host uses 50). factory-60.
STALL_MINUTES = 15
STALL_ENV = "FACTORY_STALL_MINUTES"


def env_stall_minutes(environ=None) -> float | None:
    """FACTORY_STALL_MINUTES from the environment, or None when unset/invalid/non-positive.

    Read at call time (not import time) so a running job's stall-check children and
    tests see the current value."""
    env = os.environ if environ is None else environ
    raw = (env.get(STALL_ENV) or "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        print(f"WARN: ignoring invalid {STALL_ENV}={raw!r}", file=sys.stderr)
        return None
    if val <= 0:
        print(f"WARN: ignoring non-positive {STALL_ENV}={raw!r}", file=sys.stderr)
        return None
    return int(val) if val.is_integer() else val


def configured_stall_minutes(environ=None) -> float:
    """The effective stall threshold: env override when set, else the repo default."""
    v = env_stall_minutes(environ)
    return STALL_MINUTES if v is None else v


@dataclass
class StallTracker:
    started: float
    stall_minutes: float = STALL_MINUTES
    last_progress: float = field(default=0.0)
    last_head: str | None = None
    best_passed: int = -1
    best_failed: int | None = None
    initial_head: str | None = None

    def __post_init__(self):
        self.last_progress = self.last_progress or self.started
        if self.initial_head and not self.last_head:
            self.last_head = self.initial_head

    def observe(self, now: float, head: str | None = None, passed: int | None = None, failed: int | None = None):
        progressed = False
        if head is not None and head != self.last_head:
            if self.last_head is not None:
                progressed = True
            self.last_head = head
        if passed is not None and passed > self.best_passed:
            progressed = progressed or self.best_passed >= 0
            self.best_passed = passed
        if failed is not None and (self.best_failed is None or failed < self.best_failed):
            progressed = progressed or self.best_failed is not None
            self.best_failed = failed
        if progressed:
            self.last_progress = now
        return progressed

    def stalled(self, now: float, paused_s: float = 0.0) -> bool:
        """``paused_s`` = seconds since ``last_progress`` the round was paused on purpose
        (factory-84 overlap round held while another card's fix round / merge runs); not idle time."""
        return (now - self.last_progress - max(0.0, paused_s or 0.0)) >= self.stall_minutes * 60


def decide(tracker: StallTracker, now: float | None = None, flags_path=None, paused_s: float = 0.0) -> str:
    """Returns 'none' | 'log' | 'escalate'. ``paused_s``: see StallTracker.stalled."""
    mode = get_flag("stall_detection", "off", flags_path, ("off", "shadow", "on"))
    now = time.time() if now is None else now
    if mode == "off" or not tracker.stalled(now, paused_s):
        return "none"
    return "log" if mode == "shadow" else "escalate"


def git_head(repo: str) -> str | None:
    try:
        return subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    except Exception:
        return None
