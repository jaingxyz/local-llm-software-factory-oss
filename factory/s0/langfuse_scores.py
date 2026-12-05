"""Per-card Langfuse scores (plan v3 Step 0; flag langfuse_scores off|on).

Scores per card trace: ci_result, claude_verdict, fix_rounds, wall_time_s, tokens,
cost_usd, engine. Posted to self-hosted Langfuse (default http://localhost:3000) via the
public API POST /api/public/scores with basic auth from env LANGFUSE_PUBLIC_KEY /
LANGFUSE_SECRET_KEY (never logged). If the flag is off: no-op. If Langfuse is unreachable
or keys are missing: failed scores are appended to state/langfuse-spool.jsonl for later replay
(spool holds only these numeric/categorical scores with deterministic <trace_id>:r<round>:<metric> IDs, never card content).
"""
from __future__ import annotations
import base64, datetime, json, os, sys, time, urllib.parse, urllib.request, uuid
from dataclasses import dataclass, asdict, field
from factory.flags import get_flag, REPO_ROOT

DEFAULT_HOST = "http://localhost:3000"
SPOOL = os.path.join(REPO_ROOT, "state", "langfuse-spool.jsonl")
ENGINES = ("hermes", "strands", "grok", "antigravity", "claude", "agy")


@dataclass
class CardResult:
    card_id: str
    trace_id: str
    ci_result: str          # pass|fail|none
    claude_verdict: str     # APPROVE|CHANGES_REQUESTED|NONE
    fix_rounds: int
    wall_time_s: float
    tokens: int
    cost_usd: float
    engine: str
    # factory-128: coder_model, coder_model_version, reviewer_model, reviewer_model_version,
    # runtime_version (factory/model/round_record.py); empty when the caller had none.
    models: dict = field(default_factory=dict)


def _is_loopback(host: str) -> bool:
    h = host if "://" in host else f"http://{host}"
    try:
        parsed = urllib.parse.urlparse(h)
        hostname = (parsed.hostname or "").lower()
        return hostname in ("localhost", "127.0.0.1", "::1")
    except Exception:
        return False


def build_scores(r: CardResult) -> list[dict]:
    if r.ci_result not in ("pass", "fail", "none"):
        raise ValueError(f"ci_result {r.ci_result!r}")
    v = r.claude_verdict.upper().replace(" ", "_")
    if v not in ("APPROVE", "CHANGES_REQUESTED", "NONE"):
        raise ValueError(f"claude_verdict {r.claude_verdict!r}")
    if r.engine not in ENGINES:
        raise ValueError(f"unknown engine {r.engine!r}; allowed {ENGINES}")
    eng = "antigravity" if r.engine == "agy" else r.engine
    meta = {"metadata": dict(r.models)} if r.models else {}  # factory-128: per-round model record
    cat = lambda n, val: {"id": f"{r.trace_id}:r{r.fix_rounds}:{n}", "traceId": r.trace_id, "name": n, "value": val, "dataType": "CATEGORICAL", **meta}
    num = lambda n, val: {"id": f"{r.trace_id}:r{r.fix_rounds}:{n}", "traceId": r.trace_id, "name": n, "value": float(val), "dataType": "NUMERIC", **meta}
    return [
        cat("ci_result", r.ci_result), cat("claude_verdict", v),
        num("fix_rounds", r.fix_rounds), num("wall_time_s", r.wall_time_s),
        num("tokens", r.tokens), num("cost_usd", r.cost_usd), cat("engine", eng),
    ]


def trace_metadata(r: CardResult) -> dict:
    """Trace metadata: card id, plus (factory-128) round, engine and the round's model fields."""
    if not r.models:
        return {"card_id": r.card_id}
    return {"card_id": r.card_id, "round": r.fix_rounds, "engine": r.engine, **r.models}


def _create_trace(host, r: CardResult, auth: str, timeout: int = 5) -> bool:
    """Create a trace for the card in Langfuse so the card and scores appear in UI."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    body = {
        "batch": [{
            "id": str(uuid.uuid4()),
            "type": "trace-create",
            "timestamp": now,
            "body": {
                "id": r.trace_id,
                "name": r.card_id,
                "timestamp": now,
                "metadata": trace_metadata(r),
            },
        }]
    }
    try:
        req = urllib.request.Request(
            host.rstrip("/") + "/api/public/ingestion",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": auth},
            method="POST",
        )
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL comes from local config or env, not request input
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _post(host, score, auth, timeout):
    req = urllib.request.Request(host.rstrip("/") + "/api/public/scores", data=json.dumps(score).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": auth}, method="POST")
    # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL comes from local config or env, not request input
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return 200 <= resp.status < 300


def emit(r: CardResult, flags_path=None, host=None, env=None, spool=None, poster=_post, trace_poster=_create_trace, timeout=5) -> str:
    """Returns 'off' | 'sent' | 'spooled'."""
    if get_flag("langfuse_scores", "off", flags_path, ("off", "on")) != "on":
        return "off"
    env = os.environ if env is None else env
    scores = build_scores(r)
    host = host or env.get("LANGFUSE_HOST", DEFAULT_HOST)
    if not _is_loopback(host) and env.get("FACTORY_LANGFUSE_ALLOW_REMOTE") != "1":
        sys.stderr.write(f"warning: Langfuse host {host!r} is not loopback; set FACTORY_LANGFUSE_ALLOW_REMOTE=1 to allow remote host\n")
        failed_scores = list(scores)
    else:
        pk, sk = env.get("LANGFUSE_PUBLIC_KEY"), env.get("LANGFUSE_SECRET_KEY")
        failed_scores = []
        if pk and sk:
            auth = "Basic " + base64.b64encode(f"{pk}:{sk}".encode()).decode()
            if trace_poster is not None:
                try:
                    trace_poster(host, r, auth, timeout)
                except Exception:
                    pass
            for s in scores:
                try:
                    if not poster(host, s, auth, timeout):
                        failed_scores.append(s)
                except Exception:
                    failed_scores.append(s)
            if not failed_scores:
                return "sent"
        else:
            failed_scores = list(scores)

    spool_path = spool if spool is not None else SPOOL
    os.makedirs(os.path.dirname(spool_path), exist_ok=True)
    with open(spool_path, "a") as f:
        f.write(json.dumps({"ts": time.time(), "card_id": r.card_id, "scores": failed_scores}) + "\n")
    return "spooled"
