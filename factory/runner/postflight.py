"""Factory runner postflight reporting.

Builds Langfuse scores and reports circuit breaker outcomes after a card run.
"""
from __future__ import annotations

import argparse
import inspect
import sys
from typing import Any, Callable, Optional

from factory.flags import get_flag
from factory.s0 import langfuse_scores


def _invoke_emit(emit: Callable[..., Any], card_result: Any, flags_path: Optional[str]) -> Any:
    """Invoke emit callable using inspect.signature rather than TypeError guessing."""
    takes_flags_path = True
    try:
        sig = inspect.signature(emit)
        params = sig.parameters
        takes_flags_path = "flags_path" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (ValueError, TypeError):
        pass

    if takes_flags_path:
        return emit(card_result, flags_path=flags_path)
    return emit(card_result)


def _invoke_router(router: Any, card: str, engine: str, outcome: str) -> None:
    """Invoke router outcome recording without retrying on inner TypeError."""
    if callable(router):
        calling_mode = "kwargs"
        try:
            sig = inspect.signature(router)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values())
            if has_var_kw or {"card", "engine", "outcome"}.issubset(params.keys()):
                calling_mode = "kwargs"
            elif {"engine", "outcome"}.issubset(params.keys()):
                calling_mode = "engine_outcome"
            elif len(params) == 1:
                calling_mode = "outcome_only"
            elif len(params) == 3 or has_var_pos:
                calling_mode = "pos3"
        except (ValueError, TypeError):
            pass

        if calling_mode == "kwargs":
            router(card=card, engine=engine, outcome=outcome)
        elif calling_mode == "engine_outcome":
            router(engine=engine, outcome=outcome)
        elif calling_mode == "outcome_only":
            router(outcome)
        elif calling_mode == "pos3":
            router(card, engine, outcome)
        else:
            router(card=card, engine=engine, outcome=outcome)
    elif hasattr(router, "record_outcome"):
        router.record_outcome(card=card, engine=engine, outcome=outcome)
    elif hasattr(router, "record"):
        router.record(card=card, engine=engine, outcome=outcome)
    elif hasattr(router, "get_breaker"):
        b = router.get_breaker()
        if outcome == "success":
            b.record_success(engine, card)
        else:
            b.record_failure(engine, card, kind="card")


def log_round_event(store: Any, card: str, engine: str, round_num: int, outcome: str,
                    models: dict) -> None:
    """factory-128: one ``round_outcome`` row in breaker-events.jsonl naming the round's models.
    from_state == to_state (the engine's current state): a record, never a transition."""
    from factory.breaker.store import BreakerEvent
    rec = store.get_record(engine) or {}
    state = rec.get("state", "closed") if isinstance(rec, dict) else "closed"
    store.log_event(BreakerEvent(engine, "round_outcome", state, state, reason=outcome,
                                 card=card, round=round_num, **dict(models)))


def run_postflight(
    card: str,
    engine: str,
    round: int,
    tests_rc: int,
    verdict: str,
    wall_s: float,
    flags_path: Optional[str] = None,
    emit: Optional[Callable[..., str]] = None,
    router: Optional[Any] = None,
    models: Optional[dict] = None,
    events_store: Optional[Any] = None,
) -> int:
    """Build CardResult, emit Langfuse scores, and record circuit breaker outcome.

    factory-128: *models* (coder/reviewer model ids + versions, runtime version; see
    factory/model/round_record.py) goes into the Langfuse trace/score metadata and, when the
    breaker is on/shadow, into one ``round_outcome`` event in breaker-events.jsonl (no state
    change). *events_store* (an EngineHealthStore) is where that event goes; default: the
    breaker's own store, and none when a custom *router* is injected without one.

    Prints 'postflight langfuse=<emit result> breaker=<recorded|noop>'.
    Never raises: catches all exceptions, logs to stderr, and returns 0.
    """
    try:
        # 1. Build CardResult
        ci_result = "pass" if tests_rc == 0 else "fail"
        v = (verdict or "NONE").upper().replace(" ", "_")
        if v not in ("APPROVE", "CHANGES_REQUESTED", "NONE"):
            sys.stderr.write(f"postflight unknown verdict '{verdict}', defaulting to NONE\n")
            v = "NONE"

        trace_id = card if str(card).startswith("card-") else f"card-{card}"

        card_result = langfuse_scores.CardResult(
            card_id=str(card),
            trace_id=trace_id,
            ci_result=ci_result,
            claude_verdict=v,
            fix_rounds=int(round or 0),
            wall_time_s=float(wall_s or 0.0),
            tokens=0,
            cost_usd=0.0,
            engine=str(engine),
            models=dict(models or {}),
        )

        # 2. Emit Langfuse scores
        emit_result = "off"
        try:
            if emit is not None:
                res = _invoke_emit(emit, card_result, flags_path=flags_path)
            else:
                res = langfuse_scores.emit(
                    card_result, flags_path=flags_path, poster=langfuse_scores._post
                )
            emit_result = str(res) if res is not None else "off"
        except Exception as e:
            sys.stderr.write(f"postflight langfuse emit error: {e}\n")
            emit_result = "error"

        # 3. Breaker outcome
        breaker_status = "noop"
        cb_mode = get_flag("circuit_breaker", "off", path=flags_path, allowed=("off", "shadow", "on"))
        if cb_mode != "off":
            outcome = "success" if tests_rc == 0 and v == "APPROVE" else "failure"
            try:
                if router is not None:
                    _invoke_router(router, card=str(card), engine=str(engine), outcome=outcome)
                else:
                    from factory.breaker.router import Router
                    r = Router()
                    b = r.get_breaker()
                    if outcome == "success":
                        b.record_success(str(engine), str(card))
                    else:
                        b.record_failure(str(engine), str(card), kind="card")
                    if events_store is None:
                        events_store = b.get_store()
                breaker_status = "recorded"
            except Exception as e:
                sys.stderr.write(f"postflight breaker error: {e}\n")
            if models and events_store is not None:
                try:
                    log_round_event(events_store, str(card), str(engine), int(round or 0),
                                    outcome, models)
                except Exception as e:
                    sys.stderr.write(f"postflight breaker round event error: {e}\n")

        print(f"postflight langfuse={emit_result} breaker={breaker_status}")
        return 0

    except Exception as e:
        sys.stderr.write(f"postflight unexpected error: {e}\n")
        return 0


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Factory runner postflight reporting")
    p.add_argument("--card", required=True, help="Card ID")
    p.add_argument("--engine", default="hermes", help="Engine name")
    p.add_argument("--round", type=int, default=0, help="Fix round")
    p.add_argument("--tests-rc", type=int, default=0, help="Tests return code")
    p.add_argument("--verdict", default="NONE", help="Review verdict")
    p.add_argument("--wall-s", type=float, default=0.0, help="Wall time in seconds")
    p.add_argument("--flags-path", default=None, help="Path to factory-flags.yaml")
    p.add_argument("--round-models", default="", dest="round_models",
                   help="factory-128 model tokens (coder_model=... runtime_version=...)")
    return p


def models_arg(text: Optional[str]) -> dict:
    """The factory-128 model fields from a --round-models token string ({} on any error)."""
    try:
        from factory.model.round_record import parse_tokens
        return parse_tokens(text)
    except Exception:
        return {}


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 0
    models = models_arg(args.round_models)
    return run_postflight(
        card=args.card,
        engine=args.engine,
        round=args.round,
        tests_rc=args.tests_rc,
        verdict=args.verdict,
        wall_s=args.wall_s,
        flags_path=args.flags_path,
        **({"models": models} if models else {}),
    )


if __name__ == "__main__":
    sys.exit(main())
