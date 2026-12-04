"""Live smoke gate before merge (factory-143).

Any change that touches the model, planning, or intake paths must pass one real, read-only
call to the model actually served on :8000, in addition to mocked tests. The call never
starts, stops or restarts the server. If :8000 is unreachable, the gate fails clearly; it
never skips, and never falls back to a hard-coded model id that is not being served.

Affected paths (relative to repo root):
  - model:    factory/model/
  - planning: factory/s0/card_intake_plan.py, factory/s0/intake_plan_apply.py
  - intake:   factory/inbox/

CLI::

    python -m factory.smoke_gate --changed-paths factory/model/served.py [...]
    python -m factory.smoke_gate --diff-file diff.txt
    python -m factory.smoke_gate --changed-paths ... --base-url URL

Exit 0 = gate passed (or no affected path touched). Exit 1 = gate failed (clear reason on
stderr). Exit 2 = usage error.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, List, Optional, Sequence

from factory.model import served
from factory.model.registry import DIRECT_LOOPBACK_URL, is_loopback_url

MODEL_PREFIXES = ("factory/model/",)
PLANNING_FILES = ("factory/s0/card_intake_plan.py", "factory/s0/intake_plan_apply.py")
INTAKE_PREFIXES = ("factory/inbox/",)
AFFECTED_PREFIXES = MODEL_PREFIXES + INTAKE_PREFIXES
AFFECTED_FILES = PLANNING_FILES

SMOKE_PROMPT = "Reply with the single word: OK"
MAX_TOKENS = 16
TIMEOUT_S = 60.0


def is_affected(path: str) -> bool:
    p = path.replace("\\", "/").lstrip("./")
    if p in AFFECTED_FILES:
        return True
    return any(p.startswith(prefix) for prefix in AFFECTED_PREFIXES)


def affected_paths(paths: Sequence[str]) -> List[str]:
    return [p for p in paths if is_affected(p)]


@dataclass(frozen=True)
class SmokeResult:
    ok: bool
    reason: str
    model_id: Optional[str] = None
    source: Optional[str] = None
    skipped: bool = False  # no affected path touched; nothing to smoke


def _smoke_body(model_id: str) -> dict:
    return {
        "model": model_id,
        "messages": [{"role": "user", "content": SMOKE_PROMPT}],
        "max_tokens": MAX_TOKENS,
        "temperature": 0,
    }


def run_smoke(base_url: str = DIRECT_LOOPBACK_URL,
              env: Optional[dict] = None,
              fetch: Optional[Callable[[str], List[served.Listed]]] = None,
              opener: Optional[Callable[..., Any]] = None,
              timeout: float = TIMEOUT_S,
              model_override: Optional[str] = None) -> SmokeResult:
    """One read-only chat completion against the served model. Never falls back to a
    hard-coded id: the model id comes from env/server resolution, and the gate fails if
    the server cannot be reached or answered."""
    if not is_loopback_url(base_url):
        return SmokeResult(False, f"refusing non-loopback endpoint {base_url!r}")
    try:
        resolved = served.resolve_served_model(base_url, env=env, fetch=fetch)
    except ValueError as e:
        return SmokeResult(False, f"model resolution failed: {e}")
    if resolved.source == "default":
        return SmokeResult(False, "server unreachable or unusable answer on :8000; "
                                  "refusing to fall back to the default model id")
    if resolved.source == "env":
        # Many MLX servers ignore the model field, so a pinned id that is not actually
        # served must not pass: confirm the id appears in the server's model list.
        listed = (fetch or served.fetch_models)(base_url)
        if not any(l.model_id == resolved.model_id for l in listed):
            return SmokeResult(False, f"env-pinned model {resolved.model_id!r} is not in the "
                                      "server's model list ({ids}); refusing".format(
                                          ids=", ".join(l.model_id for l in listed) or "none"))
    model_id = model_override or resolved.model_id
    if model_override and model_override != resolved.model_id:
        return SmokeResult(False, f"requested model {model_override!r} is not the served model "
                                  f"({resolved.model_id!r}); refusing")
    url = base_url.rstrip("/") + "/chat/completions"
    body = _smoke_body(model_id)
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "factory-smoke-gate"})
    try:
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return SmokeResult(False, f"smoke call failed ({type(e).__name__}: {e}); "
                                  "server on :8000 unreachable or refused the call",
                           model_id=model_id, source=resolved.source)
    try:
        content = data["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError):
        return SmokeResult(False, "unexpected completion response shape",
                           model_id=model_id, source=resolved.source)
    if not str(content).strip():
        return SmokeResult(False, "empty completion content", model_id=model_id, source=resolved.source)
    return SmokeResult(True, "ok", model_id=model_id, source=resolved.source)


def gate(paths: Sequence[str], base_url: str = DIRECT_LOOPBACK_URL,
         env: Optional[dict] = None,
         fetch: Optional[Callable[[str], List[served.Listed]]] = None,
         opener: Optional[Callable[..., Any]] = None,
         timeout: float = TIMEOUT_S,
         model_override: Optional[str] = None) -> SmokeResult:
    """The gate: no affected path -> skipped pass; else one real call to the served model."""
    hit = affected_paths(paths)
    if not hit:
        return SmokeResult(True, "no affected path touched", skipped=True)
    result = run_smoke(base_url, env=env, fetch=fetch, opener=opener, timeout=timeout,
                       model_override=model_override)
    if result.ok:
        return SmokeResult(True, f"smoke ok ({result.model_id})", model_id=result.model_id,
                           source=result.source)
    return SmokeResult(False, f"smoke gate failed: {result.reason} (affected: {', '.join(hit)})",
                       model_id=result.model_id, source=result.source)


def _read_paths(args: argparse.Namespace) -> List[str]:
    paths: List[str] = list(args.changed_paths or [])
    if args.diff_file:
        with open(args.diff_file, encoding="utf-8") as f:
            paths.extend(ln.strip() for ln in f if ln.strip())
    return paths


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Live smoke gate before merge (factory-143)")
    ap.add_argument("--changed-paths", nargs="*", default=[])
    ap.add_argument("--diff-file")
    ap.add_argument("--base-url", default=DIRECT_LOOPBACK_URL)
    ap.add_argument("--model-override")
    args = ap.parse_args(argv)
    paths = _read_paths(args)
    if not paths:
        print("no changed paths given (use --changed-paths or --diff-file)", file=sys.stderr)
        return 2
    result = gate(paths, base_url=args.base_url, model_override=args.model_override)
    if result.ok:
        print(f"smoke gate: PASS ({result.reason})")
        return 0
    print(f"smoke gate: FAIL ({result.reason})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
