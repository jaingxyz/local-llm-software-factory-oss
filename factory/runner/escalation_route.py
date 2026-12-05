"""Engine escalation for the round runner (factory-50, docs/engine-escalation.md).

After N failed local (hermes/strands) rounds of a card, its next round is built
by Claude by default. Hermes stays the default builder and Claude stays the reviewer.
Flag escalation_engine: agy is an opt-in that sends those rounds to agy (headless
safe mode), with Claude as the final fallback coder if agy is unavailable
(headless probe fails, e.g. not signed in), is not in the card's engine allowlist,
or is refused by the class-P guard. N = factory.s0.escalation.local_rounds_before_escalation()
(flag escalate_after_one_round: off => 2, on => 1; default off).

A failed local round is a hermes/strands build round that either ended without
APPROVE + tests rc=0 (review asked for changes / tests failed) or failed outright
(stalled, watchdog timeout, empty round, aborted after the engine phase).
Rounds that never ran the engine (preflight refused / low headroom / infra
aborts before ENGINE START) do not count.

Guards, in order (any one keeps the card on its local engine):
- the current engine is local (hermes/strands); cloud rounds never re-route here;
- next round <= card round cap ("Round cap: N", default 4); over the cap the
  caller reports "round cap N reached" (=> round_cap_reached ping, as today);
- failed local rounds >= N;
- kill switch on => escalation refused (stay local);
- the first usable coder of [escalation target, claude] is picked; each is skipped when
  it is not in the card engine allowlist (if present), the class-P guard refuses it
  (auto_recovery.agy_allowed: class P needs the maintainer's override), agy fails its headless
  probe, or (claude only) the S1b circuit breaker is open/half-open. No usable coder
  => the card stays on its local engine.

Escalation never enables cloud_cell, never adds spend and never raises the cap.
Each considered escalation (failed >= N) is logged as row_type "engine_escalation".

CLI (called from ops/hermes/factory-job.sh when queueing a fix round):
  python -m factory.runner.escalation_route --card C --round N --engine E \
      [--status S] [--jobs-dir J] [--tasks-dir T] [--worktree WT] [--flags-path F]
      [--health-dir H] [--state-dir D]
Prints the engine for round N+1 on stdout. Exit 0 = queue it; 3 = round cap reached.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Callable, Optional

from factory.learn.decisions import DecisionStore
from factory.runner import agy_probe, auto_recovery, coder_fallback, oom_health
from factory.s0 import escalation, killswitch

_HEADER_RE = re.compile(r"^=== .*\bengine=(\S+)\s+round=(\d+)", re.MULTILINE)
_STATUS_ENGINE_RE = re.compile(r"\bengine=([a-z]+)")


@dataclass
class EscalationDecision:
    action: str  # escalate | stay | cap
    card: str
    prev_round: int
    from_engine: str
    to_engine: str
    reason: str = ""
    failed_local: int = 0
    threshold: int = 0

    @property
    def next_round(self) -> int:
        return self.prev_round + 1


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""


def round_engine(card: str, rnd: int, jobs_dir: str) -> str:
    """Coder engine of a past round: last factory-job.sh log header, else the status line."""
    heads = _HEADER_RE.findall(_read(os.path.join(jobs_dir, f"{card}.r{rnd}.log")))
    if heads:
        return heads[-1][0].lower()
    m = _STATUS_ENGINE_RE.search(_read(os.path.join(jobs_dir, f"{card}.r{rnd}.status")))
    return m.group(1) if m else ""


def round_failed(card: str, rnd: int, jobs_dir: str, status: Optional[str] = None) -> bool:
    """True if the round finished without APPROVE + tests rc=0, or the engine failed outright."""
    st = (status if status is not None else _read(os.path.join(jobs_dir, f"{card}.r{rnd}.status"))).strip()
    low = st.lower()
    if low.startswith("done"):
        tests = re.search(r"\btests=(\d+)", low)
        return not (re.search(r"\bverdict=approve\b", low) and tests and tests.group(1) == "0")
    failure = coder_fallback.classify_failure(st)
    # factory-91: an OOM-resumable round is a memory event, not a coder failure (never escalates).
    if not failure or low.startswith((coder_fallback.HEADROOM_STATUS, coder_fallback.OOM_RESUMABLE_STATUS)):
        return False
    if failure.startswith("failed") and not coder_fallback.engine_phase_ran(jobs_dir, card, rnd):
        return False  # infrastructure abort before the engine phase, not a coder failure
    return True


def count_failed_local_rounds(card: str, upto: int, jobs_dir: str,
                              current_engine: str = "", current_status: Optional[str] = None) -> int:
    """Failed hermes/strands rounds of the card in r1..r<upto> (r<upto> may use the given engine/status)."""
    n = 0
    for k in range(1, upto + 1):
        cur = k == upto
        eng = (current_engine if cur and current_engine else round_engine(card, k, jobs_dir))
        if oom_health.is_local(eng) and round_failed(card, k, jobs_dir, current_status if cur else None):
            n += 1
    return n


def _claude_breaker_open(health_dir: Optional[str]) -> bool:
    try:
        from factory.breaker.store import EngineHealthStore
        return EngineHealthStore(health_dir).get_engine_state("claude") in ("open", "half_open")
    except Exception:
        return True  # unreadable breaker state: fail safe, stay local


def _allowed(engine: str, allow) -> bool:
    return allow is None or engine in allow or (engine == "agy" and "antigravity" in allow)


def decide(card: str, round: int, engine: str, jobs_dir: str, tasks_dir: Optional[str],
           status: Optional[str] = None, worktree: Optional[str] = None,
           flags_path: Optional[str] = None, health_dir: Optional[str] = None,
           probe: Optional[Callable[[], "agy_probe.ProbeResult"]] = None) -> EscalationDecision:
    """Pick the coder for round+1. Reads files (and runs the cheap agy probe); queues nothing.

    probe: agy headless preflight (default agy_probe.probe); only called when agy is the
    candidate that passed every static guard.
    """
    d = EscalationDecision(action="stay", card=card, prev_round=round, from_engine=engine, to_engine=engine)
    cap = coder_fallback._round_cap(card, tasks_dir)
    if d.next_round > cap:
        d.action, d.reason = "cap", f"round cap {cap} reached"
        return d
    if not oom_health.is_local(engine):
        d.reason = f"engine {engine} is not a local coder"
        return d
    d.threshold = escalation.local_rounds_before_escalation(flags_path)
    d.failed_local = count_failed_local_rounds(card, round, jobs_dir, engine, status)
    if d.failed_local < d.threshold:
        d.reason = f"{d.failed_local}/{d.threshold} failed local rounds"
        return d
    if killswitch.is_killed():
        d.reason = "kill switch on (escalation refused)"
        return d
    allow = auto_recovery.read_card_policy(card, tasks_dir).allowlist
    ok, why = auto_recovery.agy_allowed(card, tasks_dir, worktree)
    target = escalation.escalation_target(flags_path)
    if target == "claude":
        order = ["claude"]  # escalation_engine: claude (rollback): agy is not tried
    elif auto_recovery.declared_coder_fallback(card, tasks_dir, engine) == "claude":
        order = ["claude", "agy"]  # an explicit `Engine: X (fallback: claude).` is honoured as written
    else:
        order = ["agy", "claude"]
    refused = []
    for cand in order:
        if not _allowed(cand, allow):
            refused.append(f"{cand} not in card engine allowlist")
        elif not ok:
            refused.append(f"{cand} refused: {why}")
        elif cand == "claude" and _claude_breaker_open(health_dir):
            refused.append("claude circuit breaker open")
        elif cand == "agy":
            res = (probe or agy_probe.probe)()
            if not getattr(res, "ok", False):
                refused.append(f"agy headless unavailable: {getattr(res, 'reason', '') or 'probe failed'}")
            else:
                d.action, d.to_engine = "escalate", cand
                break
        else:
            d.action, d.to_engine = "escalate", cand
            break
    if d.action != "escalate":
        d.reason = "; ".join(refused)
        return d
    skipped = f"; skipped {'; '.join(refused)}" if refused else ""
    d.reason = (f"{d.failed_local}/{d.threshold} failed local rounds -> {d.to_engine} "
                f"({why}; reviewer stays claude{skipped})")
    return d


def wants_escalation(card: str, round: int, engine: str, status: Optional[str], jobs_dir: str,
                     tasks_dir: Optional[str], flags_path: Optional[str] = None,
                     health_dir: Optional[str] = None) -> bool:
    """True if round+1 of a failed local round should be built by claude (orchestrator routing)."""
    if not oom_health.is_local(engine):
        return False
    try:
        # Routing question only (does this tick hand the round to coder_fallback?): no live agy
        # probe here; coder_fallback.decide runs the probe and falls back to claude if agy fails.
        return decide(card, round, engine, jobs_dir, tasks_dir, status=status, flags_path=flags_path,
                      health_dir=health_dir, probe=lambda: agy_probe.ProbeResult(True)).action == "escalate"
    except Exception:
        return False  # never let routing break the tick: keep today's local paths


def log_decision(d: EscalationDecision, state_dir: Optional[str] = None) -> None:
    """Append an engine_escalation row once the threshold is met (always on, like engine_fallback)."""
    if d.threshold and d.failed_local >= d.threshold:
        DecisionStore(state_dir=state_dir)._append({
            "row_type": "engine_escalation", "card": d.card, "round": d.prev_round,
            "next_round": d.next_round, "from_engine": d.from_engine, "to_engine": d.to_engine,
            "outcome": d.action, "reason": d.reason, "failed_local": d.failed_local,
            "threshold": d.threshold, "ts": time.time(),
        })


def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(description="pick the coder engine for the next fix round")
    p.add_argument("--card", required=True)
    p.add_argument("--round", type=int, required=True)
    p.add_argument("--engine", required=True)
    p.add_argument("--status", default=None)
    p.add_argument("--jobs-dir", dest="jobs_dir", default=None)
    p.add_argument("--tasks-dir", dest="tasks_dir", default=None)
    p.add_argument("--worktree", default=None)
    p.add_argument("--flags-path", dest="flags_path", default=None)
    p.add_argument("--health-dir", dest="health_dir", default=None)
    p.add_argument("--state-dir", dest="state_dir", default=os.environ.get("FACTORY_LEARN_STATE_DIR"))
    a = p.parse_args(argv)
    hh = os.path.expanduser("~/.hermes")
    jobs_dir = a.jobs_dir or os.path.join(hh, "handoffs", "jobs")
    tasks_dir = a.tasks_dir or os.path.join(hh, "handoffs", "tasks")
    d = decide(a.card, a.round, a.engine, jobs_dir, tasks_dir, status=a.status, worktree=a.worktree,
               flags_path=a.flags_path, health_dir=a.health_dir)
    try:
        log_decision(d, a.state_dir)
    except Exception as e:  # never block the round on the decision log, but make a broken log visible
        print(f"escalation: decision log write failed ({type(e).__name__}: {e})", file=sys.stderr)
    print(d.to_engine)
    print(f"escalation: {d.action} {a.card} r{d.next_round}: {d.reason}", file=sys.stderr)
    return 3 if d.action == "cap" else 0


if __name__ == "__main__":
    sys.exit(main())
