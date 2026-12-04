"""Cloud CLI usage rows for the token ledger (factory-82).

The token-ledger proxy (factory-59) only sees local Qwen calls on :8000.
Claude CLI and agy calls go to the cloud, so the job runner records them
here instead, one ledger row per CLI call, in the same JSONL::

    {"engine": "claude", "model_host": "cloud", "card": "...", "round": 3,
     "role": "builder", "prompt_tokens": 812, "completion_tokens": 9031,
     "cache_read_tokens": 1203311, "cache_creation_tokens": 40211,
     "wall_s": 1840.2, "cost_usd": 3.12, "tokens_source": "claude_json",
     "model": "claude-opus-...", ...}

Sources (never estimated; ``tokens_source="missing"`` and null counts when
the CLI gave none):

* Claude: ``claude -p --output-format json`` prints one JSON object with
  ``usage`` (``input_tokens``, ``output_tokens``,
  ``cache_read_input_tokens``, ``cache_creation_input_tokens``),
  ``total_cost_usd``, ``duration_ms`` and ``modelUsage``.
* agy: ``--output-format json`` output is scanned for a ``usage`` /
  ``usageMetadata`` / ``stats`` object with token counts.  When there is
  none (the usual case today) the row is ``missing``.

No prompt or completion text is ever written to the ledger.  Every entry
point swallows its own errors: recording usage must never fail a round.

CLI (used by ops/hermes/factory-job.sh)::

    python -m factory.metrics.cloud_usage claude --json OUT.json [--stderr ERR]
        [--text-out OUT] --card C --round N --role reviewer [--wall-s S]
    python -m factory.metrics.cloud_usage agy --log OUT --card C --round N
        --role builder [--wall-s S]

``--text-out`` writes the human-readable result (the JSON ``result`` field,
or the raw stdout+stderr when the output was not JSON) so callers that grep
the text (e.g. for ``VERDICT:``) keep working.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Iterable

from factory.metrics.token_ledger import LedgerEntry, TokenLedger

ROLES = ("builder", "reviewer", "hermes", "chat")


def _int(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v) if v >= 0 else None
    return None


def parse_claude_json(raw: str) -> dict[str, Any] | None:
    """The result object of ``claude -p --output-format json``, or None.

    Tolerates log noise before/after the object and the stream-json/array
    form (the last ``{"type": "result"}`` element wins).
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    cands: list[Any] = []
    try:
        cands.append(json.loads(raw))
    except ValueError:
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    cands.append(json.loads(line))
                except ValueError:
                    continue
    flat: list[Any] = []
    for c in cands:
        flat.extend(c if isinstance(c, list) else [c])
    results = [c for c in flat if isinstance(c, dict) and ("usage" in c or c.get("type") == "result")]
    return results[-1] if results else None


def _claude_model(data: dict[str, Any]) -> str | None:
    mu = data.get("modelUsage")
    if isinstance(mu, dict) and mu:
        def out(k: str) -> int:
            v = mu.get(k)
            return _int(v.get("outputTokens")) or 0 if isinstance(v, dict) else 0
        return str(max(mu, key=out))[:96]
    m = data.get("model")
    return str(m)[:96] if isinstance(m, str) else None


def claude_entry(raw: str, card: str | None, round_num: int | None, role: str | None,
                 wall_s: float | None = None) -> LedgerEntry:
    data = parse_claude_json(raw)
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        usage = {}
    pin, pout = _int(usage.get("input_tokens")), _int(usage.get("output_tokens"))
    has = pin is not None or pout is not None
    if wall_s is None and isinstance(data, dict) and _int(data.get("duration_ms")) is not None:
        wall_s = _int(data.get("duration_ms")) / 1000.0
    cost = data.get("total_cost_usd") if isinstance(data, dict) else None
    return LedgerEntry(
        engine="claude", card=card, round=round_num, role=role, model_host="cloud",
        prompt_tokens=pin, completion_tokens=pout,
        cache_read_tokens=_int(usage.get("cache_read_input_tokens")),
        cache_creation_tokens=_int(usage.get("cache_creation_input_tokens")),
        wall_s=wall_s, cost_usd=cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
        model=_claude_model(data) if isinstance(data, dict) else None,
        tokens_source="claude_json" if has else "missing",
        status=1 if isinstance(data, dict) and data.get("is_error") else (0 if data else None),
    )


_AGY_USAGE_KEYS = ("usage", "usageMetadata", "usage_metadata", "token_usage", "stats")
_IN_KEYS = ("input_tokens", "prompt_tokens", "promptTokenCount", "inputTokens", "input")
_OUT_KEYS = ("output_tokens", "completion_tokens", "candidatesTokenCount", "outputTokens", "output")
_CACHE_KEYS = ("cache_read_input_tokens", "cachedContentTokenCount", "cached_tokens", "cacheReadTokens",
               "cache_read_tokens")


def _walk(obj: Any) -> Iterable[dict[str, Any]]:
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def _first(d: dict[str, Any], keys: Iterable[str]) -> int | None:
    for k in keys:
        if k in d and _int(d[k]) is not None:
            return _int(d[k])
    return None


def parse_agy_usage(raw: str) -> dict[str, int | None] | None:
    """Summed token counts from any usage objects agy printed, or None."""
    objs: list[Any] = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if line.startswith(("{", "[")):
            try:
                objs.append(json.loads(line))
            except ValueError:
                continue
    if not objs:
        try:
            objs.append(json.loads(raw))
        except (ValueError, TypeError):
            return None
    tot = {"in": None, "out": None, "cache": None}
    for o in objs:
        for d in _walk(o):
            for uk in _AGY_USAGE_KEYS:
                u = d.get(uk)
                if not isinstance(u, dict):
                    continue
                vals = {"in": _first(u, _IN_KEYS), "out": _first(u, _OUT_KEYS), "cache": _first(u, _CACHE_KEYS)}
                if vals["in"] is None and vals["out"] is None:
                    continue
                for k, v in vals.items():
                    if v is not None:
                        tot[k] = (tot[k] or 0) + v
    if tot["in"] is None and tot["out"] is None:
        return None
    return tot


def parse_agy_model(raw: str) -> str | None:
    """factory-128: the model id agy reported (``modelVersion`` / ``model``), or None."""
    objs: list[Any] = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if line.startswith(("{", "[")):
            try:
                objs.append(json.loads(line))
            except ValueError:
                continue
    if not objs:
        try:
            objs.append(json.loads(raw))
        except (ValueError, TypeError):
            return None
    for obj in objs:
        for d in _walk(obj):
            for k in ("modelVersion", "model_version", "model"):
                if isinstance(d.get(k), str) and d[k].strip():
                    return d[k].strip()[:96]
    return None


def agy_entry(raw: str, card: str | None, round_num: int | None, role: str | None,
              wall_s: float | None = None) -> LedgerEntry:
    u = parse_agy_usage(raw)
    return LedgerEntry(
        engine="agy", card=card, round=round_num, role=role, model_host="cloud", wall_s=wall_s,
        model=parse_agy_model(raw),
        prompt_tokens=u["in"] if u else None, completion_tokens=u["out"] if u else None,
        cache_read_tokens=u["cache"] if u else None,
        tokens_source="agy_json" if u else "missing",
    )


def record(entry: LedgerEntry, ledger_path: str | None = None) -> bool:
    """Append *entry*; False (never an exception) on any write error."""
    try:
        TokenLedger(ledger_path).append(entry)
        return True
    except Exception as e:  # noqa: BLE001 - ledger trouble must never fail a round
        print(f"cloud_usage: ledger append failed: {type(e).__name__}: {e}", file=sys.stderr)
        return False


def _read(path: str | None) -> str:
    if not path:
        return ""
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def claude_text(raw: str, err: str = "") -> str:
    """Readable text for callers that grep the CLI output."""
    data = parse_claude_json(raw)
    if isinstance(data, dict) and isinstance(data.get("result"), str):
        text = data["result"]
        return text if text.endswith("\n") else text + "\n"
    return raw + (("\n" if raw and not raw.endswith("\n") else "") + err if err else "")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m factory.metrics.cloud_usage")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("claude", "agy"):
        s = sub.add_parser(name)
        s.add_argument("--json" if name == "claude" else "--log", dest="src", required=True)
        if name == "claude":
            s.add_argument("--stderr", default=None)
            s.add_argument("--text-out", default=None)
        s.add_argument("--card", default=None)
        s.add_argument("--round", default=None)
        s.add_argument("--role", default=None)
        s.add_argument("--wall-s", type=float, default=None)
        s.add_argument("--ledger", default=None)
    a = p.parse_args(argv)
    raw = _read(a.src)
    rnd = a.round
    try:
        if a.cmd == "claude":
            if a.text_out:
                with open(a.text_out, "w") as f:
                    f.write(claude_text(raw, _read(a.stderr)))
            entry = claude_entry(raw, a.card, rnd, a.role, a.wall_s)
        else:
            entry = agy_entry(raw, a.card, rnd, a.role, a.wall_s)
    except OSError as e:
        print(f"cloud_usage: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001
        print(f"cloud_usage: parse failed: {type(e).__name__}: {e}", file=sys.stderr)
        entry = LedgerEntry(engine=a.cmd, card=a.card, round=rnd, role=a.role, model_host="cloud",
                            wall_s=a.wall_s, tokens_source="missing")
    record(entry, a.ledger)
    print(f"TOKENS engine={entry.engine} role={entry.role} in={entry.prompt_tokens} out={entry.completion_tokens} "
          f"cache_read={entry.cache_read_tokens} source={entry.tokens_source}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
