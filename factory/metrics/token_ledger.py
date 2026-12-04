"""Per-engine / per-card token ledger (factory-59).

Raw rows: append-only JSONL at ``<state>/engine-token-ledger.jsonl``, one
row per model call, written by the token-ledger proxy (or by any engine via
``TokenLedger.append``).  Rows hold ids and numbers only, never prompt or
completion text::

    {"schema": 1, "id": "…", "ts": "2026-11-21T08:00:00Z",
     "engine": "strands", "engine_label": null,
     "card": "factory-59-…", "round": 2,
     "prompt_tokens": 1834, "completion_tokens": 211,
     "tokens_source": "usage",          # or "missing" (never estimated)
     "latency_s": 4.21, "status": 200, "model": "qwen3.6-35b-4bit",
     "path": "/v1/chat/completions", "stream": true}

factory-82 adds optional fields (additive; schema stays 1): ``role``
(builder/reviewer/hermes), ``cache_read_tokens`` / ``cache_creation_tokens``,
``wall_s`` (whole CLI call), ``cost_usd`` (as reported by the CLI, never
computed), ``model_host`` (``"cloud"`` for Claude/agy CLI rows written by
``factory.metrics.cloud_usage``; ``null`` = a proxy row, i.e. local Qwen) and
``backfilled`` (never set on rows in the JSONL; the dashboard marks rows it
rebuilt from job logs).

Aggregates: ``summarize()`` / ``rebuild_summary()`` replay the JSONL into
``<state>/metrics/token-summary.json`` (the file factory-58 reads; see
``factory.metrics.api`` and docs/token-ledger.md).

``<state>`` is ``$FACTORY_METRICS_STATE_DIR`` if set, else ``<repo>/state``.
Both the JSONL and ``state/metrics/`` are gitignored.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator

from factory.flags import REPO_ROOT
from factory.metrics.tagging import (
    EXPECTED_ENGINES,
    normalize_card,
    normalize_engine,
    normalize_round,
)

SCHEMA_VERSION = 1
LEDGER_FILENAME = "engine-token-ledger.jsonl"
SUMMARY_FILENAME = "token-summary.json"


def state_dir() -> str:
    """Factory state dir (resolved at call time so tests can isolate it)."""
    return os.environ.get("FACTORY_METRICS_STATE_DIR") or os.path.join(REPO_ROOT, "state")


def metrics_dir() -> str:
    return os.path.join(state_dir(), "metrics")


def default_ledger_path() -> str:
    return os.path.join(state_dir(), LEDGER_FILENAME)


def default_summary_path() -> str:
    return os.path.join(metrics_dir(), SUMMARY_FILENAME)


# Back-compat constant (import-time value; prefer default_ledger_path()).
DEFAULT_LEDGER_PATH = os.path.join(REPO_ROOT, "state", LEDGER_FILENAME)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def atomic_write_json(path: str, obj: Any) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp.", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------

@dataclass
class LedgerEntry:
    """One model call.  Token counts are ``None`` when the response had no usage."""

    engine: str
    card: str | None = None
    round: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    latency_s: float = 0.0
    status: int | None = None
    model: str | None = None
    path: str | None = None
    stream: bool | None = None
    engine_label: str | None = None
    tokens_source: str = ""
    # factory-82 (optional; absent on factory-59 proxy rows)
    role: str | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None
    wall_s: float | None = None
    cost_usd: float | None = None
    model_host: str | None = None
    backfilled: bool = False
    ts: str = ""
    id: str = ""
    schema: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        engine, label = normalize_engine(self.engine)
        self.engine = engine
        if label is not None and self.engine_label is None:
            self.engine_label = label
        self.card = normalize_card(self.card)
        self.round = normalize_round(self.round)
        for k in ("prompt_tokens", "completion_tokens", "cache_read_tokens", "cache_creation_tokens"):
            v = getattr(self, k)
            if v is not None:
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    v = None
                setattr(self, k, v if v is None or v >= 0 else None)
        if not self.tokens_source:
            self.tokens_source = (
                "usage" if self.prompt_tokens is not None or self.completion_tokens is not None
                else "missing"
            )
        self.latency_s = round(float(self.latency_s or 0.0), 4)
        for k in ("wall_s", "cost_usd"):
            v = getattr(self, k)
            try:
                setattr(self, k, None if v is None else round(float(v), 6))
            except (TypeError, ValueError):
                setattr(self, k, None)
        self.backfilled = bool(self.backfilled)
        self.ts = self.ts or _now()
        self.id = self.id or uuid.uuid4().hex

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "LedgerEntry":
        return cls(
            engine=row.get("engine_label") or row.get("engine") or "unknown",
            card=row.get("card"),
            round=row.get("round"),
            prompt_tokens=row.get("prompt_tokens"),
            completion_tokens=row.get("completion_tokens"),
            latency_s=row.get("latency_s") or 0.0,
            status=row.get("status"),
            model=row.get("model"),
            path=row.get("path"),
            stream=row.get("stream"),
            tokens_source=row.get("tokens_source") or "",
            ts=row.get("ts") or row.get("timestamp") or "",
            id=row.get("id") or "",
            role=row.get("role"),
            cache_read_tokens=row.get("cache_read_tokens"),
            cache_creation_tokens=row.get("cache_creation_tokens"),
            wall_s=row.get("wall_s"),
            cost_usd=row.get("cost_usd"),
            model_host=row.get("model_host"),
            backfilled=bool(row.get("backfilled")),
        )

    @property
    def is_local(self) -> bool:
        """Proxy rows (model_host unset) are local Qwen calls; CLI rows are cloud."""
        return self.model_host != "cloud"


class TokenLedger:
    """Thread-safe append-only JSONL writer."""

    _lock = threading.Lock()

    def __init__(self, path: str | None = None) -> None:
        self._path = path or default_ledger_path()

    @property
    def path(self) -> str:
        return self._path

    def append(self, entry: LedgerEntry) -> None:
        self.append_many([entry])

    def append_many(self, entries: Iterable[LedgerEntry]) -> None:
        lines = "".join(e.to_json() + "\n" for e in entries)
        if not lines:
            return
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        with self._lock, open(self._path, "a") as f:
            f.write(lines)


# ---------------------------------------------------------------------------
# Replay / aggregate
# ---------------------------------------------------------------------------

def iter_rows(path: str, stats: dict[str, int] | None = None) -> Iterator[LedgerEntry]:
    """Replay a ledger JSONL; malformed lines are counted, not fatal."""
    if not os.path.exists(path):
        return
    with open(path, errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("not an object")
                entry = LedgerEntry.from_row(row)
            except (ValueError, TypeError):
                if stats is not None:
                    stats["malformed_rows"] = stats.get("malformed_rows", 0) + 1
                continue
            yield entry


@dataclass
class Bucket:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_s: float = 0.0
    calls_missing_tokens: int = 0

    def add(self, e: LedgerEntry) -> None:
        self.calls += 1
        self.prompt_tokens += e.prompt_tokens or 0
        self.completion_tokens += e.completion_tokens or 0
        self.latency_s += e.latency_s
        if e.tokens_source == "missing":
            self.calls_missing_tokens += 1

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["latency_s"] = round(self.latency_s, 3)
        d["total_tokens"] = self.prompt_tokens + self.completion_tokens
        return d


@dataclass
class LedgerSummary:
    totals: Bucket = field(default_factory=Bucket)
    by_engine: dict[str, Bucket] = field(default_factory=dict)
    by_card: dict[str, Bucket] = field(default_factory=dict)
    by_engine_card_round: dict[tuple[str, str | None, int | None], Bucket] = field(default_factory=dict)
    unknown_engine_labels: dict[str, int] = field(default_factory=dict)
    malformed_rows: int = 0
    first_ts: str | None = None
    last_ts: str | None = None

    def add(self, e: LedgerEntry) -> None:
        self.totals.add(e)
        self.by_engine.setdefault(e.engine, Bucket()).add(e)
        if e.card is not None:
            self.by_card.setdefault(e.card, Bucket()).add(e)
        self.by_engine_card_round.setdefault((e.engine, e.card, e.round), Bucket()).add(e)
        if e.engine == "unknown":
            label = e.engine_label or "(untagged)"
            self.unknown_engine_labels[label] = self.unknown_engine_labels.get(label, 0) + 1
        if self.first_ts is None or e.ts < self.first_ts:
            self.first_ts = e.ts
        if self.last_ts is None or e.ts > self.last_ts:
            self.last_ts = e.ts

    def gaps(self) -> list[dict[str, Any]]:
        """Labelled gaps.  Missing engines are reported, never invented."""
        out: list[dict[str, Any]] = []
        for eng in EXPECTED_ENGINES:
            if eng not in self.by_engine:
                out.append({"kind": "engine_without_rows", "engine": eng,
                            "detail": f"no ledger rows tagged engine={eng}"})
        if self.unknown_engine_labels:
            out.append({"kind": "untagged_or_unknown_engine",
                        "calls": sum(self.unknown_engine_labels.values()),
                        "labels": dict(sorted(self.unknown_engine_labels.items()))})
        if self.totals.calls_missing_tokens:
            out.append({"kind": "calls_missing_usage", "calls": self.totals.calls_missing_tokens,
                        "detail": "responses without a usage block; tokens left null, not estimated"})
        untagged_card = sum(b.calls for (_, c, _), b in self.by_engine_card_round.items() if c is None)
        if untagged_card:
            out.append({"kind": "calls_without_card", "calls": untagged_card,
                        "detail": "chat/reviewer/agy or untagged calls; card/round recorded as null"})
        if self.malformed_rows:
            out.append({"kind": "malformed_rows", "rows": self.malformed_rows})
        return out

    def to_dict(self, ledger_path: str | None = None) -> dict[str, Any]:
        rows = []
        for (eng, card, rnd), b in sorted(
            self.by_engine_card_round.items(),
            key=lambda kv: (kv[0][0], kv[0][1] or "", -1 if kv[0][2] is None else kv[0][2]),
        ):
            rows.append({"engine": eng, "card": card, "round": rnd, **b.as_dict()})
        return {
            "schema": SCHEMA_VERSION,
            "kind": "factory.token_summary",
            "generated_at": _now(),
            "ledger_path": ledger_path,
            "window": {"first_ts": self.first_ts, "last_ts": self.last_ts},
            "totals": self.totals.as_dict(),
            "by_engine": {k: v.as_dict() for k, v in sorted(self.by_engine.items())},
            "by_card": {k: v.as_dict() for k, v in sorted(self.by_card.items())},
            "by_engine_card_round": rows,
            "gaps": self.gaps(),
        }


def summarize(rows: Iterable[LedgerEntry]) -> LedgerSummary:
    s = LedgerSummary()
    for e in rows:
        s.add(e)
    return s


def summarize_file(path: str | None = None) -> LedgerSummary:
    path = path or default_ledger_path()
    stats: dict[str, int] = {}
    s = summarize(iter_rows(path, stats))
    s.malformed_rows = stats.get("malformed_rows", 0)
    return s


def rebuild_summary(ledger_path: str | None = None, out_path: str | None = None) -> dict[str, Any]:
    """Replay the JSONL and (re)write the summary file 58 reads."""
    ledger_path = ledger_path or default_ledger_path()
    out_path = out_path or default_summary_path()
    data = summarize_file(ledger_path).to_dict(ledger_path=ledger_path)
    atomic_write_json(out_path, data)
    return data


def backfill(sources: Iterable[str], ledger_path: str | None = None) -> int:
    """Import rows from other ledger JSONL files (e.g. rotated or copied
    from another host), skipping ids already present.  Returns rows added."""
    ledger = TokenLedger(ledger_path)
    seen = {e.id for e in iter_rows(ledger.path)}
    new: list[LedgerEntry] = []
    for src in sources:
        for e in iter_rows(src):
            if e.id in seen:
                continue
            seen.add(e.id)
            new.append(e)
    ledger.append_many(new)
    return len(new)


# Back-compat reader used by r1 callers.
class LedgerReader:
    def __init__(self, path: str | None = None) -> None:
        self._path = path or default_ledger_path()

    def read(self) -> LedgerSummary:
        return summarize_file(self._path)

    def replay(self) -> Iterator[LedgerEntry]:
        return iter_rows(self._path)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m factory.metrics.token_ledger")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("summarize", help="replay the JSONL into token-summary.json")
    s.add_argument("--ledger", default=None)
    s.add_argument("--out", default=None)
    b = sub.add_parser("backfill", help="import rows from other ledger JSONL files")
    b.add_argument("sources", nargs="+")
    b.add_argument("--ledger", default=None)
    a = p.parse_args(argv)
    if a.cmd == "summarize":
        d = rebuild_summary(a.ledger, a.out)
        print(f"calls={d['totals']['calls']} engines={sorted(d['by_engine'])} gaps={len(d['gaps'])}")
    else:
        print(f"backfilled {backfill(a.sources, a.ledger)} row(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
