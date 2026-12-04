"""OOM crash classifier for factory rounds (factory-43b, docs/oom-guard.md).

Reads the engine part of a round log (<card>.rN.log, after the last
"ENGINE START"; the marker is required for that cut) and classifies its last
CRASH_WINDOW lines. On an out-of-memory crash line (APIError/EventLoopException
repr or HTTP 5xx body with `ran out of memory`, libc++abi/[METAL]
`kIOGPUCommandBufferCallbackErrorOutOfMemory`, `EventLoopException('…OOM…')`)
it records an infra failure on the circuit
breaker, which opens the engine at once and writes it to engine_health.json as
unhealthy with a cooldown (FACTORY_OOM_COOLDOWN_MIN / --cooldown-min, default 30).

Only local coders (hermes, strands) are classified: they share one model
server and are recorded under the breaker engine "qwen_local" (the same
mapping preflight uses). A remote engine (claude, agy) cannot run out of local
memory; its output only ever quotes an OOM, so it is never classified.
Only OOM is recorded here: quota lines in a round log are left to the existing
paths. circuit_breaker=off => classify and print only, nothing written.

CLI (called from ops/hermes/factory-job.sh on a failed/aborted round):
  python -m factory.runner.oom_health --card C --engine E --log C.rN.log
      [--cooldown-min N] [--settle SECS] [--flags-path F] [--state-dir D]
--settle: if no OOM is found, re-read the log once a second for up to SECS (the
watchdog-stall path: the orphaned engine flushes its error after the kill).
Prints `oom_health class=<oom|none> engine=<breaker engine> breaker=<recorded|noop|off|error|skip|degrade>`.
factory-91: with flag memory_degrade on (default) an OOM is recorded as a memory event
(state/memory-events.jsonl) and does NOT trip the breaker (breaker=degrade): OOM is resumable with
a smaller context and must never route coding to a cloud / paid engine by itself.
Always exits 0 (never fails the job).
"""
from __future__ import annotations

import argparse
import sys
import time
from typing import List, Optional

from factory.breaker.matchers import classify_error, matches_oom_error
from factory.flags import get_flag

LOCAL_CODERS = ("hermes", "strands", "local")
ENGINE_START = "ENGINE START"
# factory-91: scope.run_hermes starts a fresh, smaller session inside the same engine section after
# an OOM. Only the latest session's output decides how the round ended, so this marker starts a new
# section too (an OOM in session 1 must not mark a round that recovered in session 2 as OOM-ended).
FRESH_SESSION = "DEGRADE fresh-session"
SECTION_STARTS = (ENGINE_START, FRESH_SESSION)
TAIL_LINES = 200
CRASH_WINDOW = 30  # a crash is terminal: the OOM line must be among the engine's last lines


def breaker_engine(engine: str) -> str:
    """Breaker/health key for a coder engine (local coders share qwen_local)."""
    return "qwen_local" if engine in LOCAL_CODERS else engine


def engine_section(log_text: str, tail: int = TAIL_LINES) -> str:
    """Engine output only: text after the last ENGINE START (or DEGRADE fresh-session) line, last
    `tail` lines.

    Without such a marker the whole tail is used.
    """
    lines = (log_text or "").splitlines()
    starts = [i for i, l in enumerate(lines) if l.startswith(SECTION_STARTS)]
    if starts:
        lines = lines[starts[-1] + 1:]
    return "\n".join(lines[-tail:])


def is_local(engine: str) -> bool:
    return engine in LOCAL_CODERS


def oom_lines(text: str) -> List[str]:
    """The crash-shaped OOM lines (what gets passed to the breaker)."""
    return [l for l in (text or "").splitlines() if matches_oom_error(l)]


def crash_lines(log_text: str) -> List[str]:
    """OOM lines within the last CRASH_WINDOW lines of the engine section."""
    return oom_lines(engine_section(log_text, tail=CRASH_WINDOW))


def classify_round_log(log_text: str) -> Optional[str]:
    """'oom' if the engine output of a round log ends in an OOM crash, else None."""
    return "oom" if classify_error("\n".join(crash_lines(log_text))) == "oom" else None


def record(card: str, engine: str, log_text: str, cooldown_minutes: Optional[int] = None,
           flags_path: Optional[str] = None, state_dir: Optional[str] = None) -> dict:
    """Classify a local coder's round log and, on OOM, record it on the breaker. Never raises."""
    beng = breaker_engine(engine)
    if not is_local(engine):
        return {"class": "none", "engine": beng, "breaker": "skip"}
    cls = classify_round_log(log_text)
    out = {"class": cls or "none", "engine": beng, "breaker": "noop"}
    if cls != "oom":
        return out
    # factory-91 (memory_degrade on, docs/oom-guard.md): a local OOM is a resumable memory event,
    # not an engine fault. Tripping qwen_local would route coding to the next (cloud / paid) engine
    # only because of OOM; the memory pause (factory/runner/memory_degrade.py) handles it instead.
    try:
        from factory.runner import memory_degrade
        if memory_degrade.enabled():
            from factory.runner import memory_admission
            memory_admission.EventLog().append("oom", engine=engine, card=card, source="round-log")
            out["breaker"] = "degrade"
            return out
    except Exception as e:  # never fail the job; fall through to the breaker
        sys.stderr.write(f"oom_health degrade check error: {e}\n")
    mode = get_flag("circuit_breaker", "off", path=flags_path, allowed=("off", "shadow", "on"))
    if mode == "off":
        out["breaker"] = "off"
        return out
    try:
        from factory.breaker.breaker import CircuitBreaker
        from factory.breaker.store import EngineHealthStore
        b = CircuitBreaker(store=EngineHealthStore(state_dir) if state_dir else None,
                           shadow=(mode == "shadow"))
        text = "\n".join(crash_lines(log_text))
        res = b.record_failure(beng, card, error_text=text, cooldown_minutes=cooldown_minutes)
        out["breaker"] = "recorded"
        out["to_state"] = res.get("to_state")
    except Exception as e:  # never fail the job on a health write
        sys.stderr.write(f"oom_health breaker error: {e}\n")
        out["breaker"] = "error"
    return out


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""


def read_settled(path: str, settle: float = 0.0, step: float = 1.0) -> str:
    """Read the log; while it shows no OOM crash, re-read every `step`s for up to `settle`s.

    Best effort for the stall path: after the watchdog's pkill the orphaned engine may
    write its `Session error: …` line a moment later.
    """
    text = _read(path)
    deadline = time.monotonic() + max(0.0, settle)
    while classify_round_log(text) is None and time.monotonic() < deadline:
        time.sleep(step)
        text = _read(path)
    return text


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--card", required=True)
    ap.add_argument("--engine", required=True)
    ap.add_argument("--log", required=True)
    ap.add_argument("--cooldown-min", type=int, default=None)
    ap.add_argument("--settle", type=float, default=0.0)
    ap.add_argument("--flags-path", default=None)
    ap.add_argument("--state-dir", default=None)
    a = ap.parse_args(argv)
    text = read_settled(a.log, a.settle) if is_local(a.engine) else ""
    res = record(a.card, a.engine, text, cooldown_minutes=a.cooldown_min,
                 flags_path=a.flags_path, state_dir=a.state_dir)
    print(f"oom_health class={res['class']} engine={res['engine']} breaker={res['breaker']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
