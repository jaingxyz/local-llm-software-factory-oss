#!/usr/bin/env python3
"""CLI for the circuit breaker package.

Commands:
    factory-breaker check <engine>    - Check if engine breaker is open
    factory-breaker state <engine>    - Show current state of engine
    factory-breaker record <engine> <result>  - Record success/failure
    factory-breaker route <card> [card_class]  - Get routing decision
    factory-breaker events            - Show breaker event log
    factory-breaker outbox            - Show notification outbox
    factory-breaker queue             - Show review queue status
    factory-breaker drain [--max N] [--review-cmd CMD] [--dry-run]
                                      - Claude re-review drain of the queue (oldest first).
                                        CMD gets one entry as JSON on stdin and must print a
                                        final line VERDICT: PASS|APPROVE | CHANGES [REQUESTED] | SERIOUS.
                                        Without --review-cmd it is a dry run (lists only).
    factory-breaker clear <engine>    - Clear engine health (testing)

Usage when flag is off: returns today's fixed routing unchanged.
Usage when flag is shadow: computes + logs decisions only.
Usage when flag is on: full breaker-aware routing.
"""
import sys
import os
import json
from typing import Optional, List, Dict, Any

# Add the factory package to path
_FACTORIES_DIR = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)
)))
if _FACTORIES_DIR not in sys.path:
    sys.path.insert(0, _FACTORIES_DIR)

import re
import shlex
import subprocess

from factory.breaker.flags import get_circuit_breaker_mode, get_flag
from factory.breaker.breaker import CircuitBreaker, BreakerState
from factory.breaker.router import Router
from factory.breaker.notifications import NotificationOutbox
from factory.breaker.review import ReviewQueue
from factory.breaker.store import EngineHealthStore


def cmd_check(engine: str) -> None:
    """Check circuit breaker status for an engine. Flag off: always closed (fixed routing)."""
    mode = get_circuit_breaker_mode()
    if mode == "off":
        print(f"circuit_breaker:{engine}:closed")
        print("mode:off (fixed routing)")
        return
    breaker = CircuitBreaker()
    state = breaker.get_state(engine)
    print(f"circuit_breaker:{engine}:{state}")
    print(f"mode:{mode}" + (" (decision logged only)" if mode == "shadow" else ""))
    record = breaker.get_record(engine)
    if record:
        print(f"reason:{record.get('reason', '')}")
        print(f"opened_at:{record.get('opened_at', 'N/A')}")
        print(f"next_probe_at:{record.get('next_probe_at', 'N/A')}")
        print(f"consecutive_failures:{record.get('consecutive_failures', 0)}")


def cmd_state(engine: str) -> None:
    """Show current state of engine's breaker."""
    store = EngineHealthStore()
    rec = store.get_record(engine)
    if rec:
        print(json.dumps(rec, indent=2))
    else:
        print(f"no data for {engine}")


def cmd_record(engine: str, result: str, card: str = "", error_text: str = "",
               http_status: int = 0, kind: str = "infra", exit_code: Optional[int] = None) -> None:
    """Record success / failure / card-failure. Flag off: no state change.

    The breaker writes pause/resume notifications to state/notify-outbox.jsonl
    itself (local file only; nothing is sent).
    """
    mode = get_circuit_breaker_mode()
    if mode == "off":
        print("flag:off (recording disabled)")
        print(json.dumps({"note": "flag is off, no state change"}))
        return
    breaker = CircuitBreaker(shadow=(mode == "shadow"))
    if exit_code is not None and error_text == "":
        error_text = f"exit {exit_code}"
    if result == "success":
        resp = breaker.record_success(engine, card)
    elif result in ("failure", "card-failure"):
        # error_text is INFRA text only (engine stderr / exit status), never review/card output.
        resp = breaker.record_failure(engine, card, error_text, http_status,
                                      kind="card" if result == "card-failure" else kind)
    else:
        print(f"unknown result: {result}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(resp, indent=2))


def cmd_route(card: str, card_class: str = "", kind: str = "review") -> None:
    """Routing decision. Flag off: today's fixed routing. Shadow: fixed applied, computed logged."""
    mode = get_circuit_breaker_mode()
    if mode == "off":
        # Today: coding on local Qwen; review by Claude. Class-P: coding local,
        # review by Claude via the local CLI (the maintainer decision 2026-10-24 17:43 PDT).
        engine = "qwen_local" if kind == "coding" else "claude"
        print(f"route:{engine}:off")
        print("reason:fixed routing (flag off)")
        return
    router = Router()
    result = router.route_coding(card, card_class, mode=mode) if kind == "coding" \
        else router.route(card, card_class, mode)
    applied = result.get("applied_engine") or "WAIT"
    print(f"route:{applied}:{mode}")
    print(f"reason:{result.get('reason', '')}")
    if mode == "shadow":
        print(f"shadow_computed:{result.get('engine') or 'WAIT'}")
    print(f"engine_states:{json.dumps(router.get_all_states())}")


def cmd_events() -> None:
    """Show breaker event log."""
    store = EngineHealthStore()
    events = store.read_events()
    if events:
        for event in events:
            print(json.dumps(event))
    else:
        print("no events")


def cmd_outbox() -> None:
    """Show notification outbox."""
    outbox = NotificationOutbox()
    entries = outbox.read_all()
    if entries:
        for entry in entries:
            print(json.dumps(entry))
    else:
        print("no notifications")


def cmd_queue() -> None:
    """Show review queue status."""
    queue = ReviewQueue()
    pending = queue.count_pending()
    entries = queue.read_all()
    print(f"pending:{pending}")
    for entry in entries:
        print(json.dumps(entry))


_VERDICT_RE = re.compile(r"^\W*VERDICT\W*:?\W*(PASS|APPROVE|CHANGES(?: REQUESTED)?|SERIOUS)\b", re.IGNORECASE | re.MULTILINE)


def _run_review_cmd(cmd: str, entry: Dict[str, Any], timeout: int) -> Dict[str, Any]:
    try:
        p = subprocess.run(shlex.split(cmd), input=json.dumps(entry), capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"verdict": "unknown", "error": "timeout"}
    m = _VERDICT_RE.findall(p.stdout or "")
    if p.returncode != 0 or not m:
        return {"verdict": "unknown", "error": f"rc={p.returncode}, no verdict"}
    v = m[-1].lower()                                  # last VERDICT line wins
    if v in ("pass", "approve"):
        return {"verdict": "pass"}
    if v.startswith("changes"):
        return {"verdict": "changes", "fix_card": f"fix-{entry.get('card')}"}
    return {"verdict": "serious", "revert_pr": f"revert-{entry.get('pr')}"}


def cmd_drain(max_items: Optional[int] = None, review_cmd: str = "", dry_run: bool = False,
              timeout: int = 1800, queue: Optional[ReviewQueue] = None) -> List[Dict[str, Any]]:
    """Drain the Claude re-review queue (works with circuit_breaker off: rollback path).

    Honors the claude_rereview_queue flag. With the breaker flag off the Claude
    breaker state is not consulted (it is not maintained when off).
    """
    if get_flag("claude_rereview_queue") != "on":
        print("claude_rereview_queue:off (drain disabled)")
        return []
    queue = queue or ReviewQueue()
    pending = [e for e in queue.read_all() if e.get("status") == "pending"]
    if max_items is not None:
        pending = pending[:max_items]
    if dry_run or not review_cmd:
        print(f"dry-run: would drain {len(pending)} entr{'y' if len(pending) == 1 else 'ies'}")
        for e in pending:
            print(json.dumps(e))
        return []
    mode = get_circuit_breaker_mode()
    out = queue.drain(lambda e: _run_review_cmd(review_cmd, e, timeout),
                      max_items=max_items, require_claude_closed=(mode != "off"))
    print(f"drained:{len(out)}")
    for e in out:
        print(json.dumps(e))
    return out


def cmd_clear(engine: str) -> None:
    """Clear engine health (testing only)."""
    store = EngineHealthStore()
    store.clear_engine(engine)
    print(f"cleared {engine}")


def _split_opts(args: List[str], valued, flags=frozenset()):
    opts: Dict[str, str] = {}
    pos: List[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in flags:
            opts[a] = "1"
        elif a in valued and i + 1 < len(args):
            opts[a] = args[i + 1]
            i += 1
        else:
            pos.append(a)
        i += 1
    return opts, pos


def main(argv: Optional[List[str]] = None) -> None:
    """CLI entry point.

    factory-breaker check <engine>
    factory-breaker record <engine> success|failure|card-failure [card] [error_text] [http_status]
    factory-breaker route <card> [card_class] [review|coding]
    factory-breaker state <engine> | events | outbox | queue | clear <engine>
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(__doc__, file=sys.stderr)
        sys.exit(1)
    cmd, rest = args[0], args[1:]
    mode = get_circuit_breaker_mode()
    if cmd == "check":
        cmd_check(rest[0] if rest else "claude")
    elif cmd == "route":
        cmd_route(rest[0] if rest else "", rest[1] if len(rest) > 1 else "",
                  rest[2] if len(rest) > 2 else "review")
    elif cmd == "record":
        opts, pos = _split_opts(rest, {"--stderr-file", "--exit-code", "--kind"})
        if len(pos) < 2:
            print("usage: factory-breaker record <engine> <result> [card] [error_text] [http_status] "
                  "[--stderr-file F] [--exit-code N] [--kind infra|card]", file=sys.stderr)
            sys.exit(1)
        status = 0
        if len(pos) > 4:
            try:
                status = int(pos[4])
            except ValueError:
                status = 0
        err = pos[3] if len(pos) > 3 else ""
        if "--stderr-file" in opts:
            try:
                with open(opts["--stderr-file"], errors="replace") as f:
                    err = (err + "\n" + f.read()[-4000:]).strip()
            except OSError:
                pass
        ec = int(opts["--exit-code"]) if opts.get("--exit-code", "").lstrip("-").isdigit() else None
        cmd_record(pos[0], pos[1], pos[2] if len(pos) > 2 else "", err, status,
                   kind=opts.get("--kind", "infra"), exit_code=ec)
    elif cmd == "drain":
        opts, _ = _split_opts(rest, {"--max", "--review-cmd", "--timeout"}, flags={"--dry-run"})
        mx = int(opts["--max"]) if opts.get("--max", "").isdigit() else None
        cmd_drain(mx, opts.get("--review-cmd", ""), "--dry-run" in opts,
                  int(opts.get("--timeout", "1800")))
    elif cmd == "state":
        cmd_state(rest[0]) if rest else print("usage: factory-breaker state <engine>", file=sys.stderr)
    elif cmd == "events":
        cmd_events()
    elif cmd == "outbox":
        cmd_outbox()
    elif cmd == "queue":
        cmd_queue()   # the re-review queue is visible/drained even with the flag off
    elif cmd == "clear":
        if mode == "off":
            print("flag:off (no state to clear)")
        elif rest:
            cmd_clear(rest[0])
    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
