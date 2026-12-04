"""S5 decider shadow: wire decider into the runner with headroom() input.

The decider flag may be ``shadow`` (allowed) or ``off`` (default).
``on`` is always refused — shadow mode never changes routing.

In shadow mode:
  - headroom() probes memory/context headroom on the local server (43e).
  - decide() is called with the card metadata (data class read from the task
    file) and the headroom result as an input: ok=False excludes the local
    coders from the shadow pick.
  - A shadow decision is recorded (logged) to state/shadow-decisions.jsonl.
  - The applied engine is **never** changed; routing is identical to off mode.

ops/hermes/factory-job.sh calls the CLI (``python -m factory.runner.decider_shadow``)
once per build round, after the S0 preflight and before the 43e headroom
preflight, so the recorded probes are the ones at routing time. Off (default):
no probes, no row. See docs/oom-guard.md ("Decider shadow (43f)").

Public API:
  - ``run_decider_shadow(card, engine, flags_path=None, **kwargs)``
    Returns the Decision object (or None when decider is off/shadow is not set).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from factory.decider import model as decider_model
from factory.decider.decider import Decision, decide, is_decider_shadow, should_use_decider
from factory.flags import REPO_ROOT
from factory.runner import preflight_headroom
from factory.runner.preflight_headroom import HeadroomResult, headroom_from_probes


# ---------------------------------------------------------------------------
# Shadow decision logging
# ---------------------------------------------------------------------------

def _log_shadow_decision(
    card: str,
    engine: str,
    decision: Decision,
    headroom_result: Any,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """Append a shadow decision row to state/shadow-decisions.jsonl.

    ``shadow_engine`` is the final shadow pick (d3 model when it answered, else
    the heuristic); ``extra`` adds the factory-52 model fields.
    """
    try:
        if state_dir is None:
            if flags_path:
                p = Path(flags_path).resolve()
                base = p.parent.parent if p.parent.name == "config" else p.parent
                state_dir = str(base / "state")
            else:
                state_dir = os.path.join(REPO_ROOT, "state")
        shadow_path = os.path.join(state_dir, "shadow-decisions.jsonl")
        row = {
            "ts": time.time(),
            "card": card,
            "applied_engine": engine,
            "shadow_engine": decision.engine,
            "shadow_reason": decision.reason,
            "shadow_confidence": decision.confidence,
            "shadow_alternatives": list(decision.alternatives),
            "headroom_ok": getattr(headroom_result, "ok", None),
            "headroom_wired_mb": getattr(headroom_result, "wired_mb", None),
            "headroom_wired_limit_mb": getattr(headroom_result, "wired_limit_mb", None),
            "headroom_context_length": getattr(headroom_result, "context_length", None),
            "headroom_prompt_tokens": getattr(headroom_result, "prompt_tokens", None),
            "headroom_headroom_mb": getattr(headroom_result, "headroom_mb", None),
            "headroom_headroom_tokens": getattr(headroom_result, "headroom_tokens", None),
            "headroom_port_8001_busy": getattr(headroom_result, "port_8001_busy", None),
            "headroom_reason": getattr(headroom_result, "reason", ""),
            "mode": "shadow",
        }
        if extra:
            row.update(extra)
        os.makedirs(os.path.dirname(shadow_path), exist_ok=True)
        with open(shadow_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except (OSError, TypeError):
        pass  # never crash the runner on a log failure


# ---------------------------------------------------------------------------
# Shared core: flag loading, decider check, decider call, logging
# ---------------------------------------------------------------------------

def _load_flags_silently(flags_path: Optional[str]) -> Dict[str, Any]:
    """Load flags from a file; on any error print one stderr line and return {} (off)."""
    if not flags_path:
        return {}
    try:
        import yaml  # factory.flags.load_flags hides parse errors; we want them on stderr
        with open(flags_path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        print(f"decider shadow: cannot load flags {flags_path} ({exc}); treating decider as off",
              file=sys.stderr)
        return {}


def _check_on_refused(fl: Dict[str, Any]) -> None:
    """Raise ValueError when decider flag is 'on'.

    Shadow mode never changes routing, so 'on' is always refused.
    """
    decider_val = fl.get("decider") if isinstance(fl, dict) else None
    if decider_val is not None:
        if isinstance(decider_val, bool) and decider_val:
            raise ValueError(
                "decider flag 'on' is refused in 43f: shadow mode only"
            )
        if isinstance(decider_val, str) and decider_val.strip().lower() == "on":
            raise ValueError(
                "decider flag 'on' is refused in 43f: shadow mode only"
            )


_DATA_CLASS_RE = re.compile(r"Data class:\s*([OP])\b", re.IGNORECASE)


def task_data_class(card_id: str, tasks_dir: Optional[str]) -> Optional[str]:
    """Data class ("O"/"P") from the task file header, or None if not stated/readable."""
    if not tasks_dir or not card_id:
        return None
    try:
        with open(os.path.join(tasks_dir, f"{card_id}.md"), encoding="utf-8", errors="ignore") as f:
            head = "".join(f.readlines()[:30])
    except OSError:
        return None
    m = _DATA_CLASS_RE.search(head)
    return m.group(1).upper() if m else None


_task_data_class = task_data_class  # back-compat alias; new code uses task_data_class


def _extract_card_meta(card: Any, tasks_dir: Optional[str] = None) -> Dict[str, Any]:
    """Extract card metadata for the decider.

    A string card is an ID: its data class is read from ``$tasks_dir/<card>.md``.
    With no readable task file / Data class line the meta has no data_class and
    the decider fails closed (class-P => hermes).
    """
    if isinstance(card, dict):
        card_meta = dict(card)
    elif isinstance(card, str):
        card_meta = {"id": card, "data_class": task_data_class(card, tasks_dir)}
    else:
        card_meta = {
            "id": getattr(card, "id", None),
            "data_class": getattr(card, "data_class", None),
        }
    # Clean None values
    return {k: v for k, v in card_meta.items() if v is not None}


def _card_id(card: Any) -> str:
    if isinstance(card, dict):
        return str(card.get("id", ""))
    return str(getattr(card, "id", card))


def _decider_mode(flags_path: Optional[str]) -> Dict[str, Any]:
    """Load flags; raise ValueError on 'on'. Returns the flags dict."""
    fl = _load_flags_silently(flags_path)
    _check_on_refused(fl)
    return fl


def _run_decider_core(
    card: Any,
    engine: str,
    *,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    headroom_result: HeadroomResult,
    breaker_states: Optional[Dict[str, str]] = None,
    history: Optional[List[Any]] = None,
    tasks_dir: Optional[str] = None,
    decider_config: Optional[str] = None,
) -> Optional[Decision]:
    """Core logic shared by both entry points.

    Loads flags, checks the decider flag, calls the decider with headroom
    as input, and logs the shadow decision.

    Args:
        card: Card object, dict, or card ID.
        engine: The engine actually used for this round (applied engine).
        flags_path: Optional path to factory-flags.yaml.
        state_dir: Optional state directory for shadow-decisions.jsonl.
        headroom_result: HeadroomResult from headroom() or headroom_from_probes().
        breaker_states: Optional breaker states for the decider.
        history: Optional history for the decider.

    Returns:
        Decision object when decider is shadow, None when off.
        Raises ValueError when decider flag is 'on'.
    """
    fl = _decider_mode(flags_path)  # 'on' is always refused

    # Off (default): no decider, no logging
    if not is_decider_shadow(fl):
        return None

    card_meta = _extract_card_meta(card, tasks_dir)

    # Build flags for the decider (include decider=shadow)
    decider_flags = {**fl, "decider": "shadow"}

    # Headroom is a decider input: ok=False excludes the local coders (rule 7).
    decision = decide(
        card_meta,
        breaker_states=breaker_states,
        flags=decider_flags,
        history=history,
        headroom=headroom_result,
    )

    # factory-52: optional d3 decision model (config/decider.yaml) picks among the
    # heuristic's eligible options; any failure falls back to the heuristic.
    heuristic = decision
    extra: Dict[str, Any] = {"heuristic_engine": heuristic.engine}
    try:
        cfg = decider_model.load_decider_config(decider_config, flags_path=flags_path)
        ms = decider_model.model_shadow(
            cfg, heuristic, card_meta=card_meta, applied_engine=engine,
            headroom=headroom_result, breaker_states=breaker_states,
        )
        decision = ms.decision
        extra.update(ms.row_fields())
    except Exception as exc:  # never crash the round
        extra.update({"decider_source": "heuristic", "decider_notes": [f"model layer error: {exc}"]})

    # Log the shadow decision
    _log_shadow_decision(
        card=_card_id(card),
        engine=engine,
        decision=decision,
        headroom_result=headroom_result,
        flags_path=flags_path,
        state_dir=state_dir,
        extra=extra,
    )

    return decision


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def run_decider_shadow(
    card: Any,
    engine: str,
    *,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    prompt_text: str = "",
    tasks_dir: Optional[str] = None,
    decider_config: Optional[str] = None,
    **headroom_kwargs: Any,
) -> Optional[Decision]:
    """Run the decider in shadow mode alongside the primary engine.

    This is the entry point wired into the runner.  It:
      1. Checks the decider flag (must be 'shadow' or 'off'); off returns
         before any probe runs.
      2. Refuses 'on' — shadow mode never changes routing.
      3. Runs headroom() to get probe values.
      4. Calls decide() with the headroom result as input.
      5. Logs the shadow decision to state/shadow-decisions.jsonl.
      6. Returns the Decision (routing is unchanged).

    Args:
        card: Card object, dict, or card ID.
        engine: The engine actually used for this round (applied engine).
        flags_path: Optional path to factory-flags.yaml.
        state_dir: Optional state directory for shadow-decisions.jsonl.
        prompt_text: Prompt text for token estimation (passed to headroom).
        tasks_dir: Task-file dir; a string card's data class is read from it.
        **headroom_kwargs: Extra kwargs forwarded to headroom_from_probes
          (when headroom() probes are not needed, callers can pass
          wired_mb, wired_limit_mb, context_length, prompt_tokens,
          ram_mb, port_8001_busy directly).

    Returns:
        Decision object when decider is shadow, None when off.
        Raises ValueError when decider flag is 'on'.
    """
    # Extract breaker_states and history for the decider (not for headroom)
    breaker_states = headroom_kwargs.pop("breaker_states", None)
    history = headroom_kwargs.pop("history", None)

    # Off: no probes at all. 'on' raises here.
    if not is_decider_shadow(_decider_mode(flags_path)):
        return None

    # Run headroom() to get probe values
    try:
        hr = preflight_headroom.headroom(
            card=_card_id(card),
            engine=engine,
            prompt_text=prompt_text,
            **headroom_kwargs,
        )
    except Exception as exc:
        # A probe failure is unknown headroom, not insufficient: ok=None keeps
        # rule 7 out of the shadow pick.
        print(f"decider shadow: headroom probe failed ({exc})", file=sys.stderr)
        hr = HeadroomResult(ok=None, reason="headroom probe failed")  # type: ignore[arg-type]

    return _run_decider_core(
        card=card,
        engine=engine,
        flags_path=flags_path,
        state_dir=state_dir,
        headroom_result=hr,
        breaker_states=breaker_states,
        history=history,
        tasks_dir=tasks_dir,
        decider_config=decider_config,
    )


def run_decider_shadow_from_probes(
    card: Any,
    engine: str,
    *,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    wired_mb: Optional[int] = None,
    wired_limit_mb: int = 0,
    context_length: int = 0,
    prompt_tokens: int = 0,
    port_8001_busy: bool = False,
    ram_mb: int = 0,
    tasks_dir: Optional[str] = None,
    decider_config: Optional[str] = None,
    **extra: Any,
) -> Optional[Decision]:
    """Run the decider in shadow mode using pre-fetched probe values.

    This is a pure-function variant that skips the headroom() probes and
    accepts probe values directly.  Suitable for testing.

    Args:
        card: Card object, dict, or card ID.
        engine: The engine actually used for this round (applied engine).
        flags_path: Optional path to factory-flags.yaml.
        state_dir: Optional state directory for shadow-decisions.jsonl.
        wired_mb: Current wired memory in MB (from vm_stat probe).
        wired_limit_mb: sysctl iogpu.wired_limit_mb (0 means ~75% RAM).
        context_length: Server context length (0 = unknown).
        prompt_tokens: Estimated prompt tokens.
        port_8001_busy: Whether :8001 is serving another model.
        ram_mb: Total RAM in MB (hw.memsize); used when wired_limit_mb is 0.
        **extra: Additional kwargs forwarded to decide() (breaker_states, history).

    Returns:
        Decision object when decider is shadow, None when off.
        Raises ValueError when decider flag is 'on'.
    """
    # Extract breaker_states and history for the decider (not for headroom)
    breaker_states = extra.pop("breaker_states", None)
    history = extra.pop("history", None)

    # Build a HeadroomResult from the probe values
    hr = headroom_from_probes(
        wired_mb=wired_mb,
        wired_limit_mb=wired_limit_mb,
        context_length=context_length,
        prompt_tokens=prompt_tokens,
        port_8001_busy=port_8001_busy,
        ram_mb=ram_mb,
    )

    return _run_decider_core(
        card=card,
        engine=engine,
        flags_path=flags_path,
        state_dir=state_dir,
        headroom_result=hr,
        breaker_states=breaker_states,
        history=history,
        tasks_dir=tasks_dir,
        decider_config=decider_config,
    )


# ---------------------------------------------------------------------------
# CLI (called by ops/hermes/factory-job.sh)
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    """Record one shadow decision. Exit 0 always except 2 = decider 'on' refused.

    The exit code never changes routing: the job only logs it.
    """
    ap = argparse.ArgumentParser(description="43f decider shadow: record a routing decision")
    ap.add_argument("--card", required=True)
    ap.add_argument("--engine", required=True, help="engine the job will actually run")
    ap.add_argument("--flags-path", default=None)
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--tasks-dir", default=None, help="dir holding <card>.md (data class)")
    ap.add_argument("--prompt-file", default=None, help="prompt file (token estimate)")
    ap.add_argument("--decider-config", default=None,
                    help="factory-52 decider model config (default: decider.yaml next to --flags-path)")
    ap.add_argument("--learn-state-dir", default=None,
                    help="factory-48b bandit shadow learn dir (default $FACTORY_LEARN_STATE_DIR, "
                         "else <flags root>/state/learn)")
    a = ap.parse_args(argv)
    prompt_text = ""
    if a.prompt_file:
        try:
            with open(a.prompt_file, encoding="utf-8", errors="ignore") as f:
                prompt_text = f.read()
        except OSError as exc:
            print(f"decider shadow: cannot read prompt file ({exc})", file=sys.stderr)
    rc = 0
    try:
        d = run_decider_shadow(a.card, a.engine, flags_path=a.flags_path, state_dir=a.state_dir,
                               prompt_text=prompt_text, tasks_dir=a.tasks_dir,
                               decider_config=a.decider_config)
    except ValueError as exc:
        print(f"DECIDER SHADOW REFUSED: {exc}; routing unchanged (engine={a.engine})")
        rc = 2
    else:
        if d is not None:
            print(f"DECIDER SHADOW applied={a.engine} shadow={d.engine} ({d.reason}); routing unchanged")
    _bandit_hook(a.card, a.engine, a.flags_path, a.tasks_dir, a.learn_state_dir)
    return rc


def _bandit_hook(card: str, engine: str, flags_path: Optional[str], tasks_dir: Optional[str],
                 learn_state_dir: Optional[str] = None) -> None:
    """factory-48b: optional L1b bandit shadow (flag ``bandit``, default off).

    Independent of the decider flag; never changes routing or this CLI's rc.
    """
    try:
        from factory.learn import bandit_shadow
        try:
            row = bandit_shadow.run_bandit_shadow(card, engine, flags_path=flags_path,
                                                  state_dir=learn_state_dir, tasks_dir=tasks_dir)
        except bandit_shadow.BanditLiveRefused as exc:
            print(f"BANDIT SHADOW REFUSED: {exc}; routing unchanged (engine={engine})")
            return
        line = bandit_shadow.summary(row, engine)
        if line:
            print(line)
    except Exception as exc:  # the shadow hook must never break the round
        print(f"bandit shadow: skipped ({exc})", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
