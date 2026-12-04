"""L1b contextual-bandit shadow hook (factory-48b, plan v3 §12.6).

Flag ``bandit`` (config/factory-flags.yaml), default ``off``:

  - ``off``    no-op: no reads beyond the flag, no row, no output.
  - ``shadow`` ask ``BanditPolicy.choose()`` which engine it would pick for this
               round and append one row to ``state/learn/bandit-shadow.jsonl``.
               The applied engine is never changed.
  - ``live``   refused (``BanditLiveRefused``): no row, routing unchanged.

Called from the decider path (``python -m factory.runner.decider_shadow``, once
per build round in ops/hermes/factory-job.sh) after the S5 decider shadow, and
runnable on its own as ``python -m factory.learn.bandit_shadow``.

Inputs (each may be injected; otherwise read here, read-only):
  - data class   task-file header ``Data class: O|P`` (fail-closed: missing => P)
  - breakers     ``state/engine_health.json``
  - kill switch  ``factory.s0.killswitch.is_killed`` (fails safe => killed)
  - budget       ``config/cost-caps.yaml`` per_card.max_paid_usd, only when
                 paid_paths.antigravity_ai_credits_overage is on (else $0)
  - history      labeled L0 rows from ``state/learn/decisions.jsonl``

Learn dir (shadow rows + history): ``--state-dir`` > ``$FACTORY_LEARN_STATE_DIR``
> ``<flags root>/state/learn``.  Breakers come from the flags root's ``state/``.

Class-P rows record IDs only (card, data class, applied engine, filter), like L0.

Row schema (one JSON object per line)::

    {"ts": <float>, "card": "<id>", "mode": "shadow", "data_class": "O",
     "applied_engine": "hermes", "bandit_engine": "strands" | null,
     "explored": false, "epsilon": 0.1, "filtered": null | "class-P" | "empty-pool",
     "pool": [...], "excluded": {"agy": "budget $0"}, "reason": "...",
     "arms": {"hermes": {"n": 3, "successes": 2, "mean": 0.6}},
     "killed": false, "paid_budget_usd": 0.0, "routing_changed": false}
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from factory.flags import REPO_ROOT, bandit_mode, get_flag
from factory.selftune.tuner import BanditContext, BanditPolicy, is_class_o

SHADOW_FILE = "bandit-shadow.jsonl"
DEFAULT_EPSILON = 0.10


class BanditLiveRefused(ValueError):
    """``bandit: live`` is reserved and never routes."""


def _state_root(flags_path: Optional[str]) -> Path:
    """``<data root>/state``: derived from flags_path like decider_shadow does."""
    if flags_path:
        p = Path(flags_path).resolve()
        base = p.parent.parent if p.parent.name == "config" else p.parent
        return base / "state"
    return Path(REPO_ROOT) / "state"


def learn_dir(flags_path: Optional[str], state_dir: Optional[str]) -> Path:
    """Learn dir: ``state_dir`` > ``$FACTORY_LEARN_STATE_DIR`` > ``<state root>/learn``.

    factory-job.sh passes ``--learn-state-dir $R/state/learn`` to the decider shadow
    call so rows and history live in the main checkout, not the card worktree.
    """
    d = state_dir or os.environ.get("FACTORY_LEARN_STATE_DIR")
    return Path(d) if d else _state_root(flags_path) / "learn"


_learn_dir = learn_dir  # back-compat alias; new code uses learn_dir


def shadow_path(flags_path: Optional[str] = None, state_dir: Optional[str] = None) -> Path:
    """``state/learn/bandit-shadow.jsonl`` (``state_dir`` is the learn dir)."""
    return _learn_dir(flags_path, state_dir) / SHADOW_FILE


def _read_breaker_states(state_root: Path) -> Dict[str, str]:
    try:
        with open(state_root / "engine_health.json", encoding="utf-8") as f:
            records = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(records, dict):
        return {}
    out: Dict[str, str] = {}
    for engine, rec in records.items():
        if isinstance(rec, dict) and isinstance(rec.get("state", "closed"), str):
            out[engine] = rec.get("state", "closed")
    return out


def _paid_budget_usd(caps_path: Path) -> float:
    """Per-card paid budget; $0 unless the Antigravity overage path is on."""
    try:
        with open(caps_path, encoding="utf-8") as f:
            caps = yaml.safe_load(f) or {}
        paths = caps.get("paid_paths") or {}
        if paths.get("antigravity_ai_credits_overage") not in (True, "on"):
            return 0.0
        return max(0.0, float(((caps.get("caps") or {}).get("per_card") or {}).get("max_paid_usd") or 0))
    except Exception:
        return 0.0  # unreadable caps fail safe => no paid budget


def _read_history(learn_dir: Path) -> List[Dict[str, Any]]:
    from factory.learn.decisions import join_to_labeled

    rows: List[Dict[str, Any]] = []
    try:
        with open(learn_dir / "decisions.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    rows.append(r)
    except OSError:
        return []
    try:
        return join_to_labeled(rows)
    except (KeyError, TypeError):
        return []


def run_bandit_shadow(
    card: str,
    engine: str,
    *,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    tasks_dir: Optional[str] = None,
    data_class: Optional[str] = None,
    breaker_states: Optional[Dict[str, str]] = None,
    killed: Optional[bool] = None,
    paid_budget_usd: Optional[float] = None,
    headroom_ok: Optional[bool] = None,
    history: Optional[List[Dict[str, Any]]] = None,
    epsilon: float = DEFAULT_EPSILON,
    rng: Optional[random.Random] = None,
) -> Optional[Dict[str, Any]]:
    """Record one shadow bandit pick.  Returns the row, or None when off.

    Never changes ``engine``.  Raises ``BanditLiveRefused`` on ``bandit: live``.
    """
    mode = bandit_mode(flags_path)
    if mode == "off":
        return None
    if mode == "live":
        raise BanditLiveRefused("bandit flag 'live' is refused in factory-48b: shadow only")

    state_root = _state_root(flags_path)
    learn_dir = _learn_dir(flags_path, state_dir)
    config_dir = Path(flags_path).resolve().parent if flags_path else Path(REPO_ROOT) / "config"

    if data_class is None:
        from factory.runner.decider_shadow import task_data_class
        data_class = task_data_class(card, tasks_dir)
    if not is_class_o(data_class):
        # Class-P (fail-closed): IDs only, no context reads.
        row: Dict[str, Any] = {
            "ts": time.time(), "card": card, "mode": "shadow",
            "data_class": data_class or "", "applied_engine": engine,
            "bandit_engine": None, "filtered": "class-P", "routing_changed": False,
        }
        _append(learn_dir / SHADOW_FILE, row)
        return row

    if breaker_states is None:
        breaker_states = _read_breaker_states(state_root)
    if killed is None:
        from factory.s0.killswitch import is_killed
        killed = is_killed(flags_path=flags_path, caps_path=str(config_dir / "cost-caps.yaml"))
    if paid_budget_usd is None:
        paid_budget_usd = _paid_budget_usd(config_dir / "cost-caps.yaml")
    if history is None:
        history = _read_history(learn_dir)
    agy_on = get_flag("antigravity", "off", flags_path, ("off", "trial", "on")) in ("trial", "on")

    policy = BanditPolicy(epsilon=epsilon)
    ctx = BanditContext(
        data_class=data_class, breaker_states=dict(breaker_states), killed=bool(killed),
        paid_budget_usd=float(paid_budget_usd), antigravity_enabled=agy_on,
        headroom_ok=headroom_ok,
    )
    choice = policy.choose(history, ctx, rng=rng)
    stats = policy.stats(history)
    row = {
        "ts": time.time(), "card": card, "mode": "shadow", "data_class": data_class,
        "applied_engine": engine, "bandit_engine": choice.engine,
        "explored": choice.explored, "epsilon": policy.epsilon,
        "filtered": choice.filtered, "pool": list(choice.pool),
        "excluded": choice.excluded, "reason": choice.reason,
        "arms": {a: {"n": s.n, "successes": s.successes, "mean": round(s.mean, 4)}
                 for a, s in stats.items()},
        "breakers": dict(breaker_states), "killed": bool(killed),
        "paid_budget_usd": float(paid_budget_usd), "headroom_ok": headroom_ok,
        "routing_changed": False,
    }
    _append(learn_dir / SHADOW_FILE, row)
    return row


def _append(path: Path, row: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except (OSError, TypeError, ValueError):
        pass  # a log failure never affects the round


def summary(row: Optional[Dict[str, Any]], engine: str) -> Optional[str]:
    """One log line for factory-job.sh, or None when off."""
    if row is None:
        return None
    pick = row.get("bandit_engine") or f"none ({row.get('filtered')})"
    return f"BANDIT SHADOW applied={engine} bandit={pick}; routing unchanged"


def main(argv: Optional[List[str]] = None) -> int:
    """Exit 0 always except 2 = ``bandit: live`` refused.  Never changes routing."""
    ap = argparse.ArgumentParser(description="48b bandit shadow: record a shadow engine pick")
    ap.add_argument("--card", required=True)
    ap.add_argument("--engine", required=True, help="engine the job will actually run")
    ap.add_argument("--flags-path", default=None)
    ap.add_argument("--state-dir", default=None, help="learn dir (default $FACTORY_LEARN_STATE_DIR, else <root>/state/learn)")
    ap.add_argument("--tasks-dir", default=None, help="dir holding <card>.md (data class)")
    a = ap.parse_args(argv)
    try:
        row = run_bandit_shadow(a.card, a.engine, flags_path=a.flags_path,
                                state_dir=a.state_dir, tasks_dir=a.tasks_dir)
    except BanditLiveRefused as exc:
        print(f"BANDIT SHADOW REFUSED: {exc}; routing unchanged (engine={a.engine})")
        return 2
    line = summary(row, a.engine)
    if line:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
