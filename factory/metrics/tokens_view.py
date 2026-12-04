"""Tokens view for the Factory metrics tab (factory-82).

Joins the token ledger (factory-59 proxy rows for local Qwen + factory-82
Claude/agy CLI rows) with the job rounds the collector already scanned, and
produces per-card / per-round token rows split by engine class (local Qwen
vs Claude vs agy) and by role (builder / reviewer / hermes …), plus
efficiency figures.

Backfill: rounds that ran before the ledger existed still have real counts in
job logs.  They are added here, at read time, marked ``backfilled: true``,
and never written to the JSONL:

* ``<card>.rN.log`` ``Session complete: {...}`` lines (Strands/Hermes local
  sessions: summed ``input_tokens`` / ``output_tokens``),
* ``<card>.rN.claude.json`` (scoped Claude builder JSON with ``usage``),
* factory-92: ``<card>.rN.agy.out`` (agy builder) and ``<card>.rN.review.md.agy`` /
  ``<card>.rN.agy.review.md`` (agy reviewer): the agy ``usage`` object when it printed
  one, else a ``missing`` row ("no usage data"),
* factory-92: Claude Code session transcripts of the card worktree
  (``~/.claude/projects/<encoded worktree>/*.jsonl``; see
  :mod:`factory.metrics.claude_transcripts`): real API usage per session,
  attributed to round and role by prompt (reviewer prompt / ``<card>.rN.prompt``),
* factory-92: participation markers.  A round log whose engine started
  (``ENGINE START``) but logged no usage, ``<card>.rN.claude-build.out`` and
  ``<card>.rN.review.md.claude`` (text-only Claude output) add a ``missing`` row
  for that engine class, so the round reads "unknown"/"partial" instead of a
  silent 0 when no other source has its counts.

Hermes cron outputs (``~/.hermes/cron/output``) were checked: factory rounds run
there as script jobs (``fj-*``) whose output holds no usage, so they are not a
source.  agy's own conversation store has no readable token counts.

A backfilled (card, round, class, role) is used only when the live ledger has
a row with usage for that key, so a round is never counted twice.

Coverage (factory-92): per job round, a class (local/claude/agy) is *known*
when it has a row with usage, *unknown* when it only has ``missing`` rows.  A
round is ``full`` (every class that ran is known), ``partial`` (some known,
some unknown) or ``unknown`` (no usage at all, including job rounds with no
row).  Unknown counts are shown as null ("unknown"), never 0, and only
``full`` rounds enter ratios (local share, tokens per merged card / approved
round).  Rounds whose engine never started (deferred, held, still running)
are ``not_run`` and left out of the counts.  serve.log has
token counts but no caller tags, so it cannot be split per card; that is
reported as a gap, never apportioned.

Token totals: ``total = input + output + cache_read + cache_creation``.
Local rows have no cache split (prompt tokens include any prefix reuse);
Claude reports cache reads separately, so they are added back to make the
two comparable.  Each part is also shown on its own.
"""

from __future__ import annotations

import ast
import json
import os
import re
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from factory.metrics import claude_transcripts as _ct
from factory.metrics import token_ledger as _tl
from factory.metrics.cloud_usage import agy_entry, claude_entry

CLASSES = ("local", "claude", "agy")
_ROLE_BY_ENGINE = {"strands": "builder", "hermes": "hermes", "chat": "chat", "reviewer": "reviewer"}
_LOG_RE = re.compile(r"^(?P<card>.+)\.r(?P<n>\d+)\.log$")
_CLAUDE_JSON_RE = re.compile(r"^(?P<card>.+)\.r(?P<n>\d+)\.claude\.json$")
# factory-92: agy outputs (usage or "no usage data") and text-only Claude outputs (participation only)
_ARTIFACT_RE = re.compile(r"^(?P<card>.+)\.r(?P<n>\d+)\.(?P<kind>agy\.out|review\.md\.agy|agy\.review\.md|"
                          r"claude-build\.out|review\.md\.claude)$")
_ARTIFACT = {"agy.out": ("agy", "builder"), "review.md.agy": ("agy", "reviewer"),
             "agy.review.md": ("agy", "reviewer"), "claude-build.out": ("claude", "builder"),
             "review.md.claude": ("claude", "reviewer")}
_PROMPT_RE = re.compile(r"^(?P<card>.+)\.r(?P<n>\d+)\.prompt$")
_ENGINE_START_RE = re.compile(r"^ENGINE START engine=(?P<engine>\S+)", re.M)
_HEADER_RE = re.compile(r"^=== .*?\bengine=(?P<engine>\S+) round=\d+ mode=(?P<mode>\S+)", re.M)
_SESSION_RE = re.compile(r"^Session complete: (\{.*\})\s*$", re.M)
LOCAL_LOG_ENGINES = ("strands", "hermes")
NOT_RUN_STATES = ("deferred", "held", "queued", "running")


def engine_class(e: _tl.LedgerEntry) -> str:
    if e.is_local:
        return "local"
    return e.engine if e.engine in ("claude", "agy") else "other_cloud"


def role_of(e: _tl.LedgerEntry) -> str:
    return e.role or _ROLE_BY_ENGINE.get(e.engine, e.engine)


def _parts(e: _tl.LedgerEntry) -> dict[str, int]:
    return {"input": e.prompt_tokens or 0, "output": e.completion_tokens or 0,
            "cache_read": e.cache_read_tokens or 0, "cache_creation": e.cache_creation_tokens or 0}


class Agg:
    __slots__ = ("calls", "input", "output", "cache_read", "cache_creation", "missing_calls", "wall_s",
                 "backfilled_calls")

    def __init__(self) -> None:
        self.calls = self.input = self.output = self.cache_read = self.cache_creation = 0
        self.missing_calls = self.backfilled_calls = 0
        self.wall_s = 0.0

    def add(self, e: _tl.LedgerEntry) -> None:
        self.calls += 1
        for k, v in _parts(e).items():
            setattr(self, k, getattr(self, k) + v)
        if e.tokens_source == "missing":
            self.missing_calls += 1
        if e.backfilled:
            self.backfilled_calls += 1
        self.wall_s += e.wall_s if e.wall_s is not None else (e.latency_s or 0.0)

    @property
    def total(self) -> int:
        return self.input + self.output + self.cache_read + self.cache_creation

    def as_dict(self) -> dict[str, Any]:
        return {"calls": self.calls, "input": self.input, "output": self.output,
                "cache_read": self.cache_read, "cache_creation": self.cache_creation,
                "total": self.total, "missing_calls": self.missing_calls,
                "backfilled_calls": self.backfilled_calls, "wall_s": round(self.wall_s, 1)}


# --------------------------------------------------------------------------- backfill

def _parse_session(text: str) -> Optional[dict[str, Any]]:
    try:
        d = json.loads(text)
    except ValueError:
        try:
            d = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            return None
    return d if isinstance(d, dict) else None


def parse_round_log(text: str) -> Optional[dict[str, Any]]:
    """``{"engine", "input", "output", "sessions"}`` from a local round log, or None."""
    m = _HEADER_RE.search(text)
    if not m or m.group("engine") not in LOCAL_LOG_ENGINES or m.group("mode") != "build":
        return None
    tin = tout = n = 0
    for sm in _SESSION_RE.finditer(text):
        d = _parse_session(sm.group(1))
        if not d:
            continue
        i, o = d.get("input_tokens"), d.get("output_tokens")
        if not isinstance(i, int) and not isinstance(o, int):
            continue
        tin += i if isinstance(i, int) and i >= 0 else 0
        tout += o if isinstance(o, int) and o >= 0 else 0
        n += 1
    if not n:
        return None
    return {"engine": m.group("engine"), "input": tin, "output": tout, "sessions": n}


def started_engine(text: str) -> Optional[str]:
    """Engine of a build-round log whose engine actually started (``ENGINE START``), else None."""
    m = _HEADER_RE.search(text)
    if not m or m.group("mode") != "build":
        return None
    s = _ENGINE_START_RE.search(text)
    return s.group("engine") if s else None


def _parse_file(kind: str, text: str) -> Optional[dict[str, Any]]:
    """Cached parse result for one job file (only numbers / ids, never text)."""
    if kind == "log":
        p = parse_round_log(text)
        if p:
            return p
        eng = started_engine(text)
        return {"engine": eng, "missing": True} if eng in ("claude", "agy") + LOCAL_LOG_ENGINES else None
    if kind == "claude.json":
        e = claude_entry(text, None, None, "builder")
        return None if e.tokens_source == "missing" else {
            "input": e.prompt_tokens, "output": e.completion_tokens, "cache_read": e.cache_read_tokens,
            "cache_creation": e.cache_creation_tokens, "cost_usd": e.cost_usd, "model": e.model,
            "wall_s": e.wall_s}
    if kind == "prompt":
        return {"prompt_key": _ct.prompt_key(text)}
    engine, _role = _ARTIFACT[kind]
    if engine == "agy":
        e = agy_entry(text, None, None, None)
        if e.tokens_source != "missing":
            return {"input": e.prompt_tokens, "output": e.completion_tokens, "cache_read": e.cache_read_tokens}
    return {"missing": True}


def _scan_jobs_dir(jobs_dir: str, cache: dict[str, Any]) -> list[tuple[str, str, int, float, Optional[dict]]]:
    """``(name, kind, card, round, mtime, parsed)`` per relevant job file, parsed results cached by (mtime, size)."""
    files: dict[str, Any] = cache.setdefault("files", {})
    seen: set[str] = set()
    out = []
    try:
        names = sorted(os.listdir(jobs_dir))
    except OSError:
        return out
    for name in names:
        m = _LOG_RE.match(name)
        kind = "log"
        if not m:
            m, kind = _CLAUDE_JSON_RE.match(name), "claude.json"
        if not m:
            m, kind = _PROMPT_RE.match(name), "prompt"
        if not m:
            m = _ARTIFACT_RE.match(name)
            kind = m.group("kind") if m else ""
        if not m:
            continue
        path = os.path.join(jobs_dir, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        seen.add(name)
        ent = files.get(name)
        if not ent or ent.get("mtime") != st.st_mtime or ent.get("size") != st.st_size:
            try:
                with open(path, errors="replace") as f:
                    text = f.read()
            except OSError:
                continue
            ent = {"mtime": st.st_mtime, "size": st.st_size, "parsed": _parse_file(kind, text)}
            files[name] = ent
        out.append((name, kind, m.group("card"), int(m.group("n")), st.st_mtime, ent["parsed"]))
    for stale in set(files) - seen:
        files.pop(stale, None)
    return out


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def backfill_entries(jobs_dir: str, cache: Optional[dict[str, Any]] = None,
                     prompts: Optional[dict[tuple[str, int], str]] = None) -> list[_tl.LedgerEntry]:
    """Ledger-shaped rows rebuilt from job files (``backfilled=True``).  Parsed results are
    cached by (mtime, size) in *cache* so unchanged files are not re-read.  *prompts*, when
    given, is filled with ``(card, round) -> prompt_key`` for transcript attribution."""
    cache = cache if cache is not None else {}
    out: list[_tl.LedgerEntry] = []
    for name, kind, card, rnd, mtime, p in _scan_jobs_dir(jobs_dir, cache):
        if not p:
            continue
        ts, bid = _iso(mtime), f"backfill:{name}"
        if kind == "prompt":
            if prompts is not None:
                prompts[(card, rnd)] = p["prompt_key"]
        elif kind == "log" and p.get("missing"):
            # engine started, no usage logged: participation only ("unknown" unless another source has counts)
            out.append(_tl.LedgerEntry(engine=p["engine"], card=card, round=rnd, role="builder",
                                       model_host="cloud" if p["engine"] in ("claude", "agy") else None,
                                       tokens_source="missing", backfilled=True, ts=ts, id=bid))
        elif kind == "log":
            out.append(_tl.LedgerEntry(
                engine=p["engine"], card=card, round=rnd, role="builder",  # build-round logs only
                prompt_tokens=p["input"], completion_tokens=p["output"], tokens_source="strands_log"
                if p["engine"] == "strands" else "hermes_log", backfilled=True, ts=ts, id=bid))
        elif kind == "claude.json":
            out.append(_tl.LedgerEntry(
                engine="claude", card=card, round=rnd, role="builder", model_host="cloud",
                prompt_tokens=p["input"], completion_tokens=p["output"], cache_read_tokens=p["cache_read"],
                cache_creation_tokens=p["cache_creation"], cost_usd=p["cost_usd"], model=p["model"],
                wall_s=p["wall_s"], tokens_source="claude_json", backfilled=True, ts=ts, id=bid))
        else:
            engine, role = _ARTIFACT[kind]
            has = not p.get("missing")
            out.append(_tl.LedgerEntry(
                engine=engine, card=card, round=rnd, role=role, model_host="cloud",
                prompt_tokens=p.get("input"), completion_tokens=p.get("output"),
                cache_read_tokens=p.get("cache_read"),
                tokens_source=("agy_json" if has else "missing"), backfilled=True, ts=ts, id=bid))
    return out


def transcript_entries(projects_dir: Optional[str], rounds: list[dict[str, Any]],
                       prompts: dict[tuple[str, int], str],
                       cache: Optional[dict[str, Any]] = None) -> list[_tl.LedgerEntry]:
    """Claude session-transcript rows for the cards in *rounds* (see :mod:`claude_transcripts`)."""
    if not projects_dir:
        return []
    by_card: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rounds:
        by_card[r["card"]].append({"round": r["round"], "started": r.get("started"), "ended": r.get("ended"),
                                   "prompt_key": prompts.get((r["card"], r["round"]))})
    sessions = _ct.scan(projects_dir, by_card.keys(), cache)
    return _ct.entries(sessions, by_card)


# --------------------------------------------------------------------------- view

def _key(e: _tl.LedgerEntry) -> tuple[str, int, str, str]:
    cls, role = engine_class(e), role_of(e)
    if cls == "local" and role == "hermes":
        role = "builder"  # a card-tagged Hermes proxy row is the Hermes builder the log backfill also counts
    return (e.card or "", e.round if e.round is not None else -1, cls, role)


def merge_rows(live: Iterable[_tl.LedgerEntry], backfill: Iterable[_tl.LedgerEntry]) -> list[_tl.LedgerEntry]:
    """Live rows plus backfilled rows whose (card, round, class, role) has no live row with usage.

    A backfilled ``missing`` row (participation marker) is dropped when any row of the same
    (card, round, class) has usage, so it never shows as a "no usage" call next to real counts.
    """
    live = list(live)
    have = {_key(e) for e in live if e.card and e.tokens_source != "missing"}
    rows = live + [e for e in backfill if e.card and _key(e) not in have]
    known = {_key(e)[:3] for e in rows if e.card and e.tokens_source != "missing"}
    return [e for e in rows if not (e.backfilled and e.tokens_source == "missing" and _key(e)[:3] in known)]


def _share(num: float, den: float) -> Optional[float]:
    return round(num / den, 4) if den else None


def build(entries: Iterable[_tl.LedgerEntry], rounds: list[dict[str, Any]],
          cards: list[dict[str, Any]], serve_tokens: Optional[int] = None) -> dict[str, Any]:
    """The ``tokens.view`` block of the metrics snapshot."""
    entries = list(entries)
    by_class: dict[str, Agg] = defaultdict(Agg)
    by_role: dict[str, Agg] = defaultdict(Agg)
    detail: dict[tuple[str, int, str, str], Agg] = defaultdict(Agg)
    per_round: dict[tuple[str, int], dict[str, Agg]] = defaultdict(lambda: defaultdict(Agg))
    untagged = Agg()
    for e in entries:
        cls, role = engine_class(e), role_of(e)
        by_class[cls].add(e)
        by_role[role].add(e)
        if not e.card:
            untagged.add(e)
            continue
        rnd = e.round if e.round is not None else -1
        detail[(e.card, rnd, cls, role)].add(e)
        pr = per_round[(e.card, rnd)]
        pr["all"].add(e)
        pr["class:" + cls].add(e)
        pr["role:" + role].add(e)

    def known(aggs: dict[str, Agg], key: str) -> bool:
        return key in aggs and aggs[key].calls > aggs[key].missing_calls

    def cls_tokens(aggs: dict[str, Agg], c: str) -> Optional[int]:
        """Total for a class that has usage; None ("unknown") if it ran with no usage; 0 if it did not run."""
        k = "class:" + c
        if k not in aggs:
            return 0
        return aggs[k].total if known(aggs, k) else None

    job_rounds = {(r["card"], r["round"]): r for r in rounds if r.get("round") is not None}
    round_rows = []
    for key in sorted(set(per_round) | set(job_rounds), key=lambda k: (k[0], k[1])):
        card, rnd = key
        jr = job_rounds.get(key) or {}
        aggs = per_round.get(key) or {}
        a = aggs.get("all") or Agg()
        seen = [c for c in CLASSES + ("other_cloud",) if "class:" + c in aggs]
        known_cls = [c for c in seen if known(aggs, "class:" + c)]
        unknown_cls = [c for c in seen if c not in known_cls]
        if not known_cls:
            coverage = "not_run" if not aggs and (jr.get("state") in NOT_RUN_STATES) else "unknown"
        else:
            coverage = "partial" if unknown_cls else "full"
        has = coverage in ("full", "partial")
        round_rows.append({
            "card": card, "round": None if rnd < 0 else rnd,
            "builder_engine": jr.get("engine"), "verdict": jr.get("verdict"),
            "coverage": coverage, "unknown_classes": unknown_cls if has else [],
            **{f"{c}_tokens": cls_tokens(aggs, c) if has else None for c in CLASSES},
            "builder_tokens": (aggs["role:builder"].total if "role:builder" in aggs else 0) if has else None,
            "reviewer_tokens": (aggs["role:reviewer"].total if "role:reviewer" in aggs else 0) if has else None,
            "total": a.total if has else None, "input": a.input if has else None,
            "output": a.output if has else None, "cache_read": a.cache_read if has else None,
            "calls": a.calls, "missing_calls": a.missing_calls,
            "backfilled": a.backfilled_calls > 0,
            "local_share": _share(aggs["class:local"].total if "class:local" in aggs else 0, a.total)
            if coverage == "full" else None,
        })

    state = {c["card"]: c for c in cards}
    card_rows: dict[str, dict[str, Any]] = {}
    for rr in round_rows:
        if rr["coverage"] == "not_run":
            continue
        c = card_rows.setdefault(rr["card"], {
            "card": rr["card"], "state": (state.get(rr["card"]) or {}).get("state"),
            "time_to_merge_h": (state.get(rr["card"]) or {}).get("time_to_merge_h"),
            "rounds_with_tokens": 0, "partial_rounds": 0, "unknown_rounds": 0, "approved_rounds": 0,
            **{f"{k}_tokens": 0 for k in CLASSES}, "builder_tokens": 0, "reviewer_tokens": 0,
            "total": 0, "missing_calls": 0, "backfilled": False, "unknown_classes": [],
            "_full_local": 0, "_full_total": 0})
        c["missing_calls"] += rr["missing_calls"]
        c["backfilled"] = c["backfilled"] or rr["backfilled"]
        if rr["coverage"] == "unknown":
            if rr["round"] is not None:
                c["unknown_rounds"] += 1
            continue
        if rr["round"] is not None:
            c["rounds_with_tokens"] += 1
            c["partial_rounds"] += rr["coverage"] == "partial"
            c["approved_rounds"] += rr["verdict"] == "APPROVE"
        for k in [f"{x}_tokens" for x in CLASSES] + ["builder_tokens", "reviewer_tokens", "total"]:
            c[k] += rr[k] or 0
        for u in rr["unknown_classes"]:
            if u not in c["unknown_classes"]:
                c["unknown_classes"].append(u)
        if rr["coverage"] == "full" and rr["round"] is not None:
            c["_full_local"] += rr["local_tokens"] or 0
            c["_full_total"] += rr["total"] or 0
    full_local = full_total = 0
    for c in card_rows.values():
        c["complete"] = not c["unknown_rounds"] and not c["partial_rounds"] and c["rounds_with_tokens"] > 0
        c["local_share"] = _share(c["_full_local"], c["_full_total"])
        full_local += c.pop("_full_local")
        full_total += c.pop("_full_total")

    counted = [r for r in round_rows if r["round"] is not None and r["coverage"] != "not_run"]
    n_full = sum(1 for r in counted if r["coverage"] == "full")
    n_partial = sum(1 for r in counted if r["coverage"] == "partial")
    n_unknown = sum(1 for r in counted if r["coverage"] == "unknown")
    complete = [c for c in card_rows.values() if c["complete"]]
    merged = [c for c in complete if c["state"] == "merged" and c["total"]]
    merged_incomplete = sum(1 for c in card_rows.values() if c["state"] == "merged" and not c["complete"])
    approved_rounds = sum(c["approved_rounds"] for c in complete)
    reviewed = [r for r in rounds if r.get("verdict")]
    approvals = sum(1 for r in reviewed if r.get("verdict") == "APPROVE")
    ttm = [c.get("time_to_merge_h") for c in cards if c.get("state") == "merged" and c.get("time_to_merge_h") is not None]
    efficiency = {
        "tokens_per_merged_card": round(sum(c["total"] for c in merged) / len(merged)) if merged else None,
        "merged_cards_with_tokens": len(merged),
        "merged_cards_incomplete": merged_incomplete,
        "tokens_per_approved_round": round(sum(c["total"] for c in complete) / approved_rounds)
        if approved_rounds else None,
        "approved_rounds_with_tokens": approved_rounds,
        "approval_rate": _share(approvals, len(reviewed)),
        "reviewed_rounds": len(reviewed),
        "median_hours_to_merge": round(statistics.median(ttm), 1) if ttm else None,
        "local_share_of_tokens": _share(full_local, full_total),
        "local_share_rounds": n_full,
    }
    coverage = {"rounds": len(counted), "full": n_full, "partial": n_partial, "unknown": n_unknown,
                "with_data": n_full + n_partial,
                "not_run": sum(1 for r in round_rows if r["coverage"] == "not_run")}

    gaps = []
    for c in CLASSES:
        if c not in by_class:
            gaps.append({"source": "tokens", "detail": f"no {c} token rows yet (ledger or backfill)"})
    if untagged.calls:
        gaps.append({"source": "tokens", "detail": f"{untagged.calls} call(s) / {untagged.total} tokens without a card "
                                                   "tag (Hermes chat, untagged clients); counted in engine/role totals only"})
    missing = sum(a.missing_calls for a in by_class.values())
    if missing:
        gaps.append({"source": "tokens", "detail": f"{missing} call(s) reported no usage (tokens_source=missing); "
                                                   "shown as unknown, not estimated"})
    if n_unknown or n_partial:
        gaps.append({"source": "tokens", "detail": f"{n_unknown} job round(s) have no token data and {n_partial} "
                                                   "only partial data (an engine ran without usage); they show as "
                                                   "unknown and are excluded from local share and per-card/round "
                                                   "efficiency"})
    if serve_tokens:
        gaps.append({"source": "tokens", "detail": f"serve.log holds {serve_tokens} completion tokens with no caller "
                                                   "tags; not split per card (see Models)"})
    return {
        "definition": "total = input + output + cache_read + cache_creation; local = Qwen via the :18000 proxy "
                      "or Strands/Hermes logs; claude/agy = CLI usage rows and Claude session transcripts; "
                      "unknown = the engine ran but reported no usage (never counted as 0)",
        "by_class": {k: v.as_dict() for k, v in sorted(by_class.items())},
        "by_role": {k: v.as_dict() for k, v in sorted(by_role.items())},
        "detail": [{"card": k[0], "round": None if k[1] < 0 else k[1], "class": k[2], "role": k[3], **v.as_dict()}
                   for k, v in sorted(detail.items())],
        "rounds": round_rows,
        "cards": sorted(card_rows.values(), key=lambda c: c["card"]),
        "untagged": untagged.as_dict(),
        "efficiency": efficiency,
        "coverage": coverage,
        "backfilled_rows": sum(1 for e in entries if e.backfilled),
        "rounds_without_tokens": n_unknown,
        "gaps": gaps,
    }


def entry_ts(e: _tl.LedgerEntry) -> Optional[float]:
    """Epoch seconds of a ledger/backfill row's ``ts`` (ISO-8601, UTC ``Z``), or None (factory-89)."""
    if not e.ts:
        return None
    try:
        dt = datetime.fromisoformat(e.ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def collect_rows(ledger_path: str, jobs_dir: str, rounds: Optional[list[dict[str, Any]]] = None,
                 cache: Optional[dict[str, Any]] = None, claude_projects_dir: Optional[str] = None,
                 ) -> tuple[list[_tl.LedgerEntry], int, dict[str, int]]:
    """(live + backfilled + factory-92 Claude-transcript rows, live row count, read stats).

    ``stats["transcript_sessions"]`` carries the transcript row count for :func:`finish`.
    """
    cache = cache if cache is not None else {}
    stats: dict[str, int] = {}
    live = list(_tl.iter_rows(ledger_path, stats))
    prompts: dict[tuple[str, int], str] = {}
    backfill = backfill_entries(jobs_dir, cache, prompts)
    transcripts = transcript_entries(claude_projects_dir, rounds or [], prompts, cache.setdefault("transcripts", {}))
    stats["transcript_sessions"] = len(transcripts)
    return merge_rows(live, backfill + transcripts), len(live), stats


def finish(view: dict[str, Any], ledger_path: str, live_rows: int, stats: dict[str, int],
           jobs_dir: Optional[str] = None, claude_projects_dir: Optional[str] = None) -> dict[str, Any]:
    view["ledger_path"] = ledger_path
    view["ledger_rows"] = live_rows
    view["transcript_sessions"] = int(stats.get("transcript_sessions") or 0)
    view["sources"] = {
        "jobs_dir": jobs_dir,
        "claude_projects_dir": claude_projects_dir if claude_projects_dir and os.path.isdir(claude_projects_dir)
        else None,
    }
    if claude_projects_dir and not os.path.isdir(claude_projects_dir):
        view["gaps"].append({"source": "tokens", "detail": f"no Claude transcripts at {claude_projects_dir}; Claude "
                                                           "rounds without ledger rows show as unknown"})
    if stats.get("malformed_rows"):
        view["gaps"].append({"source": "tokens", "detail": f"{stats['malformed_rows']} malformed ledger line(s) skipped"})
    if not live_rows:
        view["gaps"].append({"source": "tokens", "detail": f"no live ledger rows at {ledger_path} (proxy not running "
                                                           "or no rounds since install); backfilled rows only"})
    return view


def collect(ledger_path: str, jobs_dir: str, rounds: list[dict[str, Any]], cards: list[dict[str, Any]],
            cache: Optional[dict[str, Any]] = None, serve_tokens: Optional[int] = None,
            claude_projects_dir: Optional[str] = None) -> dict[str, Any]:
    """Live ledger + job-file backfill + (factory-92) Claude transcripts from *claude_projects_dir*."""
    rows, live_rows, stats = collect_rows(ledger_path, jobs_dir, rounds, cache, claude_projects_dir)
    return finish(build(rows, rounds, cards, serve_tokens), ledger_path, live_rows, stats,
                  jobs_dir, claude_projects_dir)
