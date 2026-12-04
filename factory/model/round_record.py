"""Coder / reviewer model ids + versions and the serving runtime version for one round (factory-128).

Every round record (the ``jobs/<card>.rN.status`` line, the Langfuse trace metadata and the
breaker ``round_outcome`` event) names the model behind the engine, so rounds can be split by
model rather than by timestamp. Fields (all plain tokens, never spaces)::

    coder_model coder_model_version reviewer_model reviewer_model_version runtime_version

Resolution:

* Local engines (hermes, strands, local-advisory reviewer; the :8000 Rapid-MLX server):
  ``factory.model.served.resolve_served_model`` for the id (``STRANDS_MODEL`` first for strands);
  version from the ``/v1/models`` entry when it reports one; runtime version from
  ``served.runtime_version``. Server unreachable => ``unknown`` (never the served.py default id,
  so no Qwen/Inkling id is fabricated).
* Cloud engines (claude, agy): the model the CLI itself reported for this card/round/role in
  the token ledger (factory-82 ``cloud_usage`` rows), else the configured ``ANTHROPIC_MODEL`` /
  ``AGY_MODEL``, else ``unknown``. Cloud CLIs report no separate version: ``unknown``.
* No review ran (``none``, quota wait): ``none``.

CLI (ops/hermes/factory-job.sh)::

    python -m factory.model.round_record status --card C --round N --engine E --reviewer R

prints the status tokens on one line; any error prints the all-``unknown`` line.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from typing import Callable, Dict, List, Optional

from factory.model import served

UNKNOWN = "unknown"
NONE = "none"
FIELDS = ("coder_model", "coder_model_version", "reviewer_model", "reviewer_model_version",
          "runtime_version")
LOCAL_ENGINES = ("hermes", "strands", "local", "qwen_local", "local-advisory")
CLOUD_ENV = {"claude": ("ANTHROPIC_MODEL", "CLAUDE_MODEL"), "agy": ("AGY_MODEL",),
             "antigravity": ("AGY_MODEL",)}
_UNSAFE = re.compile(r"[^A-Za-z0-9._:/@+~-]")
_TOKEN_RE = re.compile(r"(?<!\w)(" + "|".join(FIELDS) + r")=(\S+)")


def clean(value: Optional[str]) -> str:
    """A status-line-safe token: no spaces/quotes, <= 128 chars; empty => unknown."""
    v = _UNSAFE.sub("_", str(value or "").strip())[:128]
    return v or UNKNOWN


def _local(engine: str, base_url: str, env: dict,
           fetch: Optional[Callable[[str], List[served.Listed]]]) -> tuple:
    if engine == "strands" and (env.get("STRANDS_MODEL") or "").strip():
        return env["STRANDS_MODEL"].strip(), UNKNOWN
    seen: List[served.Listed] = []

    def _fetch(url: str) -> List[served.Listed]:
        got = (fetch or served.fetch_models)(url)
        seen.extend(got)
        return got
    try:
        sm = served.resolve_served_model(base_url, env=env, fetch=_fetch)
    except Exception:  # bad FACTORY_MODEL_ID etc.: record unknown, never fail the round
        return UNKNOWN, UNKNOWN
    if sm.source == "default":
        return UNKNOWN, UNKNOWN
    version = next((e.version for e in seen if e.model_id == sm.model_id and e.version), None)
    return sm.model_id, version or UNKNOWN


def _ledger_model(card: str, round_num: int, role: str, engine: str,
                  ledger_path: Optional[str]) -> Optional[str]:
    try:
        from factory.metrics.token_ledger import default_ledger_path, iter_rows
        model = None
        for e in iter_rows(ledger_path or default_ledger_path()):
            if (e.card == card and e.round == round_num and e.role == role
                    and e.engine == engine and e.model):
                model = e.model
        return model
    except Exception:
        return None


def _cloud(engine: str, card: str, round_num: int, role: str, env: dict,
           ledger_path: Optional[str]) -> tuple:
    eng = "agy" if engine == "antigravity" else engine
    model = _ledger_model(card, round_num, role, eng, ledger_path)
    if not model:
        model = next(((env.get(k) or "").strip() for k in CLOUD_ENV.get(engine, ())
                      if (env.get(k) or "").strip()), None)
    return model or UNKNOWN, UNKNOWN


def _one(engine: str, card: str, round_num: int, role: str, env: dict, base_url: str,
         fetch, ledger_path) -> tuple:
    engine = (engine or "").strip().lower()
    if not engine or engine == NONE:
        return NONE, NONE
    if engine in LOCAL_ENGINES:
        return _local(engine, base_url, env, fetch)
    return _cloud(engine, card, round_num, role, env, ledger_path)


def resolve(card: str, round_num: int, engine: str, reviewer: Optional[str],
            env: Optional[dict] = None, base_url: str = served.DIRECT_LOOPBACK_URL,
            fetch: Optional[Callable[[str], List[served.Listed]]] = None,
            runtime: Optional[Callable[[], str]] = None,
            ledger_path: Optional[str] = None) -> Dict[str, str]:
    """The five round fields (always all present, plain tokens). Never raises."""
    env = os.environ if env is None else env
    out = dict.fromkeys(FIELDS, UNKNOWN)
    try:
        out["coder_model"], out["coder_model_version"] = _one(
            engine, card, round_num, "builder", env, base_url, fetch, ledger_path)
        out["reviewer_model"], out["reviewer_model_version"] = _one(
            reviewer or NONE, card, round_num, "reviewer", env, base_url, fetch, ledger_path)
        uses_local = any((x or "").strip().lower() in LOCAL_ENGINES for x in (engine, reviewer))
        if uses_local:
            out["runtime_version"] = (runtime or (lambda: served.runtime_version(base_url, env=env)))()
        else:
            out["runtime_version"] = NONE
    except Exception:
        pass
    return {k: clean(v) for k, v in out.items()}


def status_tokens(models: Dict[str, str]) -> str:
    return " ".join(f"{k}={clean(models.get(k))}" for k in FIELDS)


def parse_tokens(text: Optional[str]) -> Dict[str, str]:
    """The model fields found in a status line / token string ({} when none)."""
    return {m.group(1): m.group(2) for m in _TOKEN_RE.finditer(text or "")}


def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(description="Round coder/reviewer model record (factory-128)")
    p.add_argument("cmd", choices=["status"])
    p.add_argument("--card", default="")
    p.add_argument("--round", type=int, default=0)
    p.add_argument("--engine", default="")
    p.add_argument("--reviewer", default=NONE)
    p.add_argument("--ledger", default=None)
    try:
        a = p.parse_args(argv)
        models = resolve(a.card, a.round, a.engine, a.reviewer, ledger_path=a.ledger)
    except BaseException:  # noqa: BLE001 - recording must never fail a round
        models = dict.fromkeys(FIELDS, UNKNOWN)
    print(status_tokens(models))
    return 0


if __name__ == "__main__":
    sys.exit(main())
