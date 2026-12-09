"""Self-hosted Langfuse check (factory-59).  Loopback only; read-only GETs.

Answers four questions and writes ``<state>/metrics/langfuse-check.json``:

1. Is the local Langfuse (default http://127.0.0.1:3000) up?
2. Is ``langfuse_scores`` emit() actually called, and with what tokens?
3. Does the server hold per-request token counts tagged engine/card/round?
4. Is the install self-hosted with telemetry off?

Finding on 21 Nov 2026 (see docs/token-ledger.md): up (health 200) and
running Langfuse v4 in ``events_only`` mode, so the legacy traces, scores,
and observations list APIs return "not available".  ``v2/observations`` is
empty.  postflight calls emit() every round (job logs show
``langfuse=sent``), but ``tokens`` is hard-coded to 0, so the flag posts
per-card scores and is *not* a token ledger.  ``TELEMETRY_ENABLED=false``
in ~/langfuse/.env and ~/langfuse-local/.env, and ports are bound to
127.0.0.1.  The JSONL ledger is the source of truth; Langfuse is optional.

Never contacts a non-loopback host (refused before any request); never
prints or stores keys.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from factory.flags import REPO_ROOT
from factory.metrics.token_ledger import atomic_write_json, metrics_dir

DEFAULT_URL = "http://127.0.0.1:3000"
REPORT_FILENAME = "langfuse-check.json"
COMPOSE_DIRS = ("~/langfuse", "~/langfuse-local")
_LOOPBACK = ("127.0.0.1", "localhost", "::1")

Fetch = Callable[[str, dict[str, str]], tuple[int, bytes]]


def _is_loopback(url: str) -> bool:
    u = urllib.parse.urlsplit(url)
    return u.scheme in ("http", "https") and (u.hostname or "").lower() in _LOOPBACK


def _default_fetch(url: str, headers: dict[str, str]) -> tuple[int, bytes]:
    # Empty ProxyHandler: never route loopback checks through an env proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, resp.read(2_000_000)
    except urllib.error.HTTPError as e:
        return e.code, e.read(200_000)


@dataclass
class LangfuseCheckResult:
    url: str = DEFAULT_URL
    running: bool = False
    health_status: int | None = None
    events_only_mode: bool = False
    has_traces: bool = False
    has_token_counts: bool = False
    has_engine_card_round: bool = False
    observations_checked: int = 0
    emit_called_in_postflight: bool | None = None
    emit_tokens_hardcoded_zero: bool | None = None
    flag_langfuse_scores: str | None = None
    telemetry: dict[str, str | None] = field(default_factory=dict)
    self_hosted_loopback: bool = True
    finding: str = ""

    @property
    def is_usable_as_token_ledger(self) -> bool:
        return self.running and self.has_token_counts and self.has_engine_card_round

    def summary(self) -> str:
        return self.finding

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["is_usable_as_token_ledger"] = self.is_usable_as_token_ledger
        d["source_of_truth"] = "langfuse+jsonl" if self.is_usable_as_token_ledger else "jsonl"
        return d


# ---------------------------------------------------------------------------
# Static checks (no network)
# ---------------------------------------------------------------------------

def inspect_postflight(repo_root: str = REPO_ROOT) -> tuple[bool | None, bool | None]:
    """(emit() called from postflight?, tokens hard-coded to 0?)."""
    path = os.path.join(repo_root, "factory", "runner", "postflight.py")
    try:
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
    except OSError:
        return None, None
    called = "langfuse_scores.emit(" in src
    zero = re.search(r"\btokens\s*=\s*0\b", src) is not None
    return called, zero


def inspect_telemetry(dirs: tuple[str, ...] = COMPOSE_DIRS) -> dict[str, str | None]:
    """TELEMETRY_ENABLED from each self-hosted compose tree's .env (None = unset/absent).

    Upstream compose defaults it to ``true`` when unset, so None is a warning.
    """
    out: dict[str, str | None] = {}
    for d in dirs:
        p = os.path.join(os.path.expanduser(d), ".env")
        if not os.path.isfile(p):
            continue
        val = None
        with open(p, errors="replace") as fh:
            for line in fh:
                m = re.match(r"^\s*TELEMETRY_ENABLED\s*=\s*([^\s#]+)", line)
                if m:
                    val = m.group(1).strip("'\"").lower()
        out[d] = val
    return out


# ---------------------------------------------------------------------------
# Live check (loopback GETs only)
# ---------------------------------------------------------------------------

def _auth_header() -> dict[str, str]:
    pk, sk = os.environ.get("LANGFUSE_PUBLIC_KEY", ""), os.environ.get("LANGFUSE_SECRET_KEY", "")
    if not (pk and sk):
        return {}
    return {"Authorization": "Basic " + base64.b64encode(f"{pk}:{sk}".encode()).decode()}


def _json(body: bytes) -> Any:
    try:
        return json.loads(body)
    except ValueError:
        return None


def _usage_of(obs: dict[str, Any]) -> bool:
    for k in ("usageDetails", "usage"):
        u = obs.get(k)
        if isinstance(u, dict) and any(isinstance(v, (int, float)) and v > 0 for v in u.values()):
            return True
    return any(isinstance(obs.get(k), int) and obs[k] > 0 for k in ("promptTokens", "inputTokens"))


def _has_ecr(obj: dict[str, Any]) -> bool:
    meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
    keys = {str(k).lower() for k in meta}
    return any("engine" in k for k in keys) and any("card" in k for k in keys) and any("round" in k for k in keys)


def check_langfuse(url: str | None = None, fetch: Fetch | None = None,
                   repo_root: str = REPO_ROOT,
                   compose_dirs: tuple[str, ...] = COMPOSE_DIRS) -> LangfuseCheckResult:
    url = (url or os.environ.get("LANGFUSE_HOST") or DEFAULT_URL).rstrip("/")
    fetch = fetch or _default_fetch
    r = LangfuseCheckResult(url=url)
    r.emit_called_in_postflight, r.emit_tokens_hardcoded_zero = inspect_postflight(repo_root)
    r.telemetry = inspect_telemetry(compose_dirs)
    try:
        from factory.flags import get_flag
        r.flag_langfuse_scores = get_flag("langfuse_scores", "off")
    except Exception:
        r.flag_langfuse_scores = None

    if not _is_loopback(url):
        r.self_hosted_loopback = False
        r.finding = f"Refused: {url} is not loopback. Only self-hosted Langfuse on 127.0.0.1 is checked; the JSONL ledger is the source of truth."
        return r

    try:
        status, _ = fetch(f"{url}/api/public/health", {})
    except Exception:
        status = None
    r.health_status = status
    if status != 200:
        what = f"HTTP {status}" if status else "not reachable"
        r.finding = f"Langfuse at {url}: {what}. The JSONL ledger is the source of truth."
        return r
    r.running = True

    auth = _auth_header()
    observations: list[dict[str, Any]] = []
    for path in ("/api/public/v2/observations?limit=50", "/api/public/observations?limit=50&type=GENERATION",
                 "/api/public/traces?limit=50"):
        try:
            st, body = fetch(url + path, auth)
        except Exception:
            continue
        data = _json(body)
        if isinstance(data, dict) and "events_only" in str(data.get("message", "")):
            r.events_only_mode = True
            continue
        if st == 200 and isinstance(data, dict) and isinstance(data.get("data"), list):
            observations.extend(x for x in data["data"] if isinstance(x, dict))
    r.observations_checked = len(observations)
    r.has_traces = bool(observations)
    r.has_token_counts = any(_usage_of(o) for o in observations)
    r.has_engine_card_round = any(_has_ecr(o) for o in observations)

    parts = [f"Langfuse at {url} is up (health 200)"]
    if r.events_only_mode:
        parts.append("v4 events_only mode (legacy traces/scores/observations list APIs disabled)")
    if not auth:
        parts.append("no API keys in env, so data endpoints were not readable")
    parts.append(f"{len(observations)} observation(s)/trace(s) readable")
    if r.emit_called_in_postflight:
        parts.append("postflight calls langfuse_scores.emit()" +
                     (" with tokens hard-coded to 0: per-card scores, not a token ledger"
                      if r.emit_tokens_hardcoded_zero else ""))
    if r.is_usable_as_token_ledger:
        parts.append("per-request tokens tagged engine/card/round present; usable as a secondary source")
    else:
        lacks = [n for n, ok in (("per-request token counts", r.has_token_counts),
                                  ("engine/card/round metadata", r.has_engine_card_round)) if not ok]
        parts.append("lacks " + " and ".join(lacks) + "; the JSONL ledger is the source of truth")
    bad = [d for d, v in r.telemetry.items() if v != "false"]
    if bad:
        parts.append("WARNING telemetry not explicitly disabled in " + ", ".join(bad))
    elif r.telemetry:
        parts.append("TELEMETRY_ENABLED=false in " + ", ".join(r.telemetry))
    r.finding = ". ".join(parts) + "."
    return r


def check_and_report(out_path: str | None = None, **kw: Any) -> LangfuseCheckResult:
    r = check_langfuse(**kw)
    atomic_write_json(out_path or os.path.join(metrics_dir(), REPORT_FILENAME), r.to_dict())
    return r


if __name__ == "__main__":
    res = check_and_report()
    print(res.finding)
    sys.exit(0)
