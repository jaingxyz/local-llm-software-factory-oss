"""Time-window views of the factory metrics snapshot (factory-89).

The collector (:mod:`factory.metrics.collector`) writes, next to the all-time
snapshot, ``<state>/metrics/factory-metrics-events.json``: the per-event rows the
snapshot was computed from (job rounds with start/end times, merge commits with
commit times, token ledger + backfilled rows with ``ts``, rerun request and
cap-raise times, and the sources that have no per-event times).  A window view
filters those rows and recomputes the snapshot with
``collector.compute(..., window=(from, to))``; nothing re-reads job logs.

Window parameters (also the dashboard API's query parameters):

* ``range=1h|6h|24h|7d|30d``: the last N, ending now (or ending at ``to``, or
  starting at ``from`` when exactly one of them is given).
* ``range=all`` or no parameters at all: no window, i.e. the unchanged all-time
  snapshot.  :func:`parse_window` returns ``None``.
* ``from=<ISO-8601>`` and/or ``to=<ISO-8601>``: a custom window.  A value without
  an offset (``2026-11-22T09:00``, what an HTML ``datetime-local`` input gives) is
  America/Los_Angeles time; ``Z`` / ``+00:00`` offsets are honoured.

Windows are half-open ``[from, to)``.  A round counts at its end (``.status``
mtime; start if it never ended), a merge at its commit time, a token row at its
``ts``.  Card states (in progress / held / queued) are "as of now".  Bad input
raises :class:`WindowError` (HTTP 400 in the API).

Board filter (factory-157): ``board=<slug>`` narrows every job-derived figure to the board's
cards (factory-216: by target repo, kanban membership only as fallback; see
:func:`factory.metrics.collector.attribute_board_cards`), and takes Kanban counts from that board alone.  No value
or ``board=all`` is All boards.  An unknown or archived slug raises :class:`WindowError`.
A board with no window gives the all-time view of that board (``window`` is ``None``).

CLI (what the dashboard plugin runs with the factory venv python)::

    python -m factory.metrics.window --events PATH [--range R] [--from T] [--to T] [--board SLUG]

prints the windowed snapshot JSON; exit 2 with ``{"error", "status": 400}`` on bad
parameters, exit 3 with ``status: 404`` when the events file is missing.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from factory.metrics import collector as col
from factory.metrics import token_ledger as _tl
from factory.metrics import tokens_view

PRESETS: dict[str, int] = {"1h": 3600, "6h": 6 * 3600, "24h": 24 * 3600, "7d": 7 * 86400, "30d": 30 * 86400}
RANGES = tuple(PRESETS) + ("all",)
MAX_PARAM_LEN = 64
MIN_TS = datetime(2000, 1, 1, tzinfo=timezone.utc).timestamp()
MAX_TS = datetime(2100, 1, 1, tzinfo=timezone.utc).timestamp()
HOUR_MAX_S = 2 * 86400      # windows up to 48 h are charted per hour
DAY_MAX_S = 400 * 86400     # up to ~13 months per day, longer per week
MAX_BUCKETS = 1000

NOT_WINDOWED = ("models (serve.log tok/s and TTFT, S0 bench, OOM counts), the factory-59 token summary and "
                "authorship survival, and kanban counts are all-time: their sources have no per-event times")


class WindowError(ValueError):
    """Invalid window parameters (HTTP 400)."""

    status = 400


@dataclass(frozen=True)
class Window:
    range: str                 # a preset key or "custom"
    lo: Optional[float]        # inclusive epoch seconds, None = open
    hi: Optional[float]        # exclusive epoch seconds, None = open

    @property
    def bounds(self) -> tuple[Optional[float], Optional[float]]:
        return self.lo, self.hi


def parse_time(value: str, name: str) -> float:
    s = value.strip()
    if not s or len(s) > MAX_PARAM_LEN:
        raise WindowError(f"invalid {name}: expected an ISO-8601 date-time")
    try:
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s[-1:] in ("Z", "z") else s)
    except ValueError:
        raise WindowError(f"invalid {name} {s!r}: expected ISO-8601, e.g. 2026-11-22T09:00 (PT) "
                          "or 2026-11-22T17:00:00Z") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=col.TZ)
    ts = dt.timestamp()
    if not MIN_TS <= ts < MAX_TS:
        raise WindowError(f"{name} out of range (2000-01-01 to 2100-01-01)")
    return ts


def parse_window(range_: Optional[str] = None, from_: Optional[str] = None, to: Optional[str] = None,
                 now: Optional[float] = None) -> Optional[Window]:
    """``None`` means no window (all time).  Raises :class:`WindowError` on bad input."""
    now = time.time() if now is None else now
    r = (range_ or "").strip().lower() or None
    from_ = from_ if from_ not in (None, "") else None
    to = to if to not in (None, "") else None
    if r is not None and r not in RANGES:
        raise WindowError(f"invalid range {range_[:MAX_PARAM_LEN]!r}: use one of {', '.join(RANGES)}")
    lo = parse_time(from_, "from") if from_ is not None else None
    hi = parse_time(to, "to") if to is not None else None
    if r == "all":
        if lo is not None or hi is not None:
            raise WindowError("range=all cannot be combined with from/to")
        return None
    if r is not None:
        span = PRESETS[r]
        if lo is not None and hi is not None:
            raise WindowError(f"range={r} takes at most one of from/to")
        if lo is not None:
            return Window(r, lo, lo + span)
        end = hi if hi is not None else now
        return Window(r, end - span, end)
    if lo is None and hi is None:
        return None
    if lo is not None and hi is not None and lo >= hi:
        raise WindowError("from must be before to")
    return Window("custom", lo, hi)


# --------------------------------------------------------------------------- labels and series

def _pt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, col.TZ)


def _human(ts: Optional[float], fallback: str) -> str:
    if ts is None:
        return fallback
    d = _pt(ts)
    return f"{d.strftime('%b')} {d.day}, {d.year} {d.strftime('%H:%M')} {d.tzname()}"


def granularity(span_s: float) -> str:
    return "hour" if span_s <= HOUR_MAX_S else "day" if span_s <= DAY_MAX_S else "week"


def _bucket(ts: float, gran: str) -> str:
    if gran == "hour":
        return _pt(math.floor(ts / 3600) * 3600).isoformat(timespec="minutes")
    d = _pt(ts).date()
    if gran == "week":
        d = d - timedelta(days=d.weekday())
    return d.isoformat()


def _bucket_keys(start: float, end: float, gran: str) -> list[str]:
    keys: list[str] = []
    if gran == "hour":
        t = math.floor(start / 3600) * 3600
        while t < end and len(keys) < MAX_BUCKETS:
            keys.append(_bucket(t, gran))
            t += 3600
        return keys
    d, last = _pt(start).date(), _pt(max(start, end - 1e-3)).date()
    step = 1
    if gran == "week":
        d, last, step = d - timedelta(days=d.weekday()), last - timedelta(days=last.weekday()), 7
    while d <= last and len(keys) < MAX_BUCKETS:
        keys.append(d.isoformat())
        d += timedelta(days=step)
    return keys


def series(w_rounds: list[dict[str, Any]], w_merges: list[dict[str, Any]], token_rows: list[tuple[float, int]],
           lo: Optional[float], hi: float) -> dict[str, Any]:
    """Activity per hour / day / week (chosen from the window length), PT buckets."""
    stamps = [col.round_ts(r) for r in w_rounds] + [m["ts"] for m in w_merges] + [t for t, _ in token_rows]
    stamps = [t for t in stamps if t is not None]
    start = lo
    if start is None or hi - start > DAY_MAX_S:  # long/open windows: buckets from the first event on
        start = max(lo or 0, min(stamps)) if stamps else hi
    gran = granularity(hi - (lo if lo is not None else start))
    keys = _bucket_keys(start, hi, gran)
    rows = {k: {"bucket": k, "rounds": 0, "merges": 0, "approvals": 0, "failed": 0, "tokens": 0} for k in keys}

    def add(ts: Optional[float], field: str, n: int = 1) -> None:
        if ts is None:
            return
        row = rows.get(_bucket(ts, gran))
        if row is not None:
            row[field] += n

    for r in w_rounds:
        t = col.round_ts(r)
        add(t, "rounds")
        if r.get("verdict") == "APPROVE":
            add(t, "approvals")
        if r.get("state") != "done":
            add(t, "failed")
    for m in w_merges:
        add(m["ts"], "merges")
    for t, n in token_rows:
        add(t, "tokens", n)
    return {"granularity": gran, "timezone": "America/Los_Angeles", "buckets": [rows[k] for k in keys]}


def describe(w: Window, now: float, gran: str) -> dict[str, Any]:
    hi = w.hi
    title = {"1h": "Last 1 hour", "6h": "Last 6 hours", "24h": "Last 24 hours", "7d": "Last 7 days",
             "30d": "Last 30 days"}.get(w.range, "Custom range")
    return {
        "range": w.range,
        "from": col._fmt_ts(w.lo), "to": col._fmt_ts(hi),
        "from_utc": datetime.fromtimestamp(w.lo, timezone.utc).isoformat() if w.lo is not None else None,
        "to_utc": datetime.fromtimestamp(hi, timezone.utc).isoformat() if hi is not None else None,
        "timezone": "America/Los_Angeles",
        "label": f"{title}: {_human(w.lo, 'first activity')} to {_human(hi, 'now')}",
        "granularity": gran, "half_open": True,
    }


# --------------------------------------------------------------------------- view

def load_events(path: str) -> Optional[dict[str, Any]]:
    d = col._read_json(path)
    return d if isinstance(d, dict) and d.get("kind") == col.EVENTS_KIND else None


def parse_board(value: Optional[str], events: dict[str, Any]) -> Optional[dict[str, Any]]:
    """factory-157: the selected board row from the events file, or ``None`` for All boards
    (no value, or ``all``).  Unknown and archived slugs raise :class:`WindowError` (400)."""
    s = (value or "").strip().lower()
    if s in ("", "all"):
        return None
    if len(s) > MAX_PARAM_LEN or not col.BOARD_SLUG_RE.fullmatch(s):
        raise WindowError("invalid board: use all or a board slug (lowercase letters, digits, - and _)")
    for b in events.get("boards") or []:
        if b.get("slug") == s:
            return b
    known = ", ".join(b["slug"] for b in events.get("boards") or []) or "none listed; run a collector refresh"
    raise WindowError(f"unknown or archived board {s!r}: use all or one of {known}")


def board_events(events: dict[str, Any], board: dict[str, Any]) -> dict[str, Any]:
    """The events file narrowed to the cards on ``board``: rounds, merges, task records,
    cap raises, token rows, recalls and pending-publish rows of member cards only; Kanban
    counts from that board's DB.  Rerun requests carry no card id, so they are unknown."""
    cards = set(board.get("cards") or [])
    ev = dict(events)
    ev["rounds"] = [r for r in events.get("rounds") or [] if r.get("card") in cards]
    if events.get("merges") is not None:
        ev["merges"] = [m for m in events["merges"] if m.get("card") in cards]
    tasks = dict(events.get("tasks") or {"cards": {}, "cap_raises": None})
    tasks["cards"] = {c: v for c, v in (tasks.get("cards") or {}).items() if c in cards}
    if tasks.get("cap_raises") is not None:
        if "cap_raise_cards" in tasks:
            keep = [t for t, c in zip(tasks.get("cap_raise_times") or [], tasks["cap_raise_cards"]) if c in cards]
            tasks["cap_raise_times"], tasks["cap_raises"] = keep, len(keep)
        else:
            tasks["cap_raise_times"], tasks["cap_raises"] = [], None
    ev["tasks"] = tasks
    ev["request_times"], ev["requests_undated"] = None, 0
    ev["kanban"] = {"counts": dict(board.get("counts") or {})}
    tok = events.get("tokens") or {}
    if "rows" in tok:
        ev["tokens"] = {**tok, "rows": [r for r in tok["rows"] if r.get("card") in cards], "serve_tokens": None}
    lessons = events.get("lessons")
    if isinstance(lessons, dict) and isinstance(lessons.get("recalls"), list):
        ev["lessons"] = {**lessons, "recalls": [r for r in lessons["recalls"] if r.get("card") in cards]}
    pub = events.get("publish")
    if isinstance(pub, dict):
        ev["publish"] = {**pub, "pending": [p for p in pub.get("pending") or [] if p.get("card") in cards]}
    ev["gaps"] = [dict(g) for g in events.get("gaps") or []] + [{"source": "board", "detail": NOT_PER_BOARD}]
    return ev


NOT_PER_BOARD = ("board filter: human-requested reruns have no card id (shown as unknown); models, memory, LoRA, "
                 "GitHub status, lessons added per day, the factory lessons block and the factory-59 token summary "
                 "are factory-wide")


def window_view(events: dict[str, Any], w: Optional[Window], now: Optional[float] = None,
                board: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """The snapshot for window ``w`` (``None`` = all time) and board (``None`` = All boards),
    from the collector's events file."""
    now = time.time() if now is None else now
    all_events = events
    if board is not None:
        events = board_events(events, board)
    bounds = w.bounds if w is not None else None
    rounds = events.get("rounds") or []
    merges = events.get("merges")
    tasks = dict(events.get("tasks") or {"cards": {}, "cap_raises": None})
    if tasks.get("cap_raises") is not None:
        tasks["cap_raises"] = sum(1 for t in tasks.get("cap_raise_times") or [] if col.in_window(t, bounds))
    req_times = events.get("request_times")
    requests = None if req_times is None else sum(1 for t in req_times if col.in_window(t, bounds))
    gh_list = events.get("gh_prs")
    gh_prs = {int(p["number"]): p for p in gh_list if "number" in p} if isinstance(gh_list, list) else None
    gaps = [dict(g) for g in events.get("gaps") or []]
    if w is not None:
        gaps.append({"source": "window", "detail": NOT_WINDOWED})
    if events.get("requests_undated"):
        gaps.append({"source": "window", "detail": f"{events['requests_undated']} rerun request(s) without a file "
                                                   "time are left out of windowed counts"})
    live = events.get("live") or {}
    queue = live.get("queue")
    held = live.get("held")
    snap = col.compute(rounds, tasks, events.get("kanban"), merges, events.get("serve"), events.get("bench"),
                       events.get("health") or {}, requests, gh_prs, events.get("token"), events.get("authorship"),
                       events.get("repo_url"), gaps, float(events.get("generated_ts") or now), window=bounds,
                       running=set(live.get("running") or []),
                       queue=queue,
                       live_holds=set(held) if held is not None else None,
                       superseded=set(live.get("superseded") or []))

    w_rounds = [r for r in rounds if col.in_window(col.round_ts(r), bounds)]
    w_merges = [m for m in (merges or []) if col.in_window(m["ts"], bounds)]
    tok = events.get("tokens") or {}
    token_points: list[tuple[float, int]] = []
    if "rows" in tok:
        entries = []
        for row in tok["rows"]:
            e = _tl.LedgerEntry.from_row(row)
            ts = tokens_view.entry_ts(e)
            if col.in_window(ts, bounds):
                entries.append(e)
                token_points.append((ts, sum(tokens_view._parts(e).values())))
        view = tokens_view.finish(tokens_view.build(entries, w_rounds, snap["cards"]["table"], None),
                                  tok.get("ledger_path") or "", int(tok.get("live_rows") or 0), tok.get("stats") or {},
                                  tok.get("jobs_dir"), tok.get("claude_projects_dir"))
        if tok.get("serve_tokens"):
            view["gaps"].append({"source": "tokens", "detail": "serve.log completion tokens have no per-call time "
                                                               "or caller tag; not part of windowed token figures"})
        snap["tokens"]["view"] = view
        snap["gaps"].extend(view["gaps"])
    else:
        snap["tokens"]["view"] = None
        snap["gaps"].append({"source": "tokens", "detail": f"tokens view unavailable: {tok.get('error', 'no rows')}"})
    snap["sources"] = events.get("sources")
    # factory-94 publish/GitHub status is "as of now", not windowed.
    snap["publish"] = events.get("publish")
    # factory-91 memory headroom / admission / degrade view: as of now (last 24 h counts), not windowed.
    snap["memory"] = events.get("memory")
    # factory-98 LoRA view (serving, pair gate, cron, runs, evals, history): as of now, not windowed.
    snap["lora"] = events.get("lora")
    snap["gaps"].extend(dict(g) for g in events.get("lora_gaps") or [])
    # Lessons and delivery impact: recalls, top lessons, lessons/day and cohorts for this window.
    from factory.metrics import lessons_view
    snap["lessons"] = lessons_view.from_events(events.get("lessons"), rounds, snap["cards"]["table"], bounds)
    if snap["lessons"] is None:
        snap["gaps"].append({"source": "lessons", "detail": "events file has no lesson rows: run a collector refresh"})
    else:
        snap["gaps"].extend(snap["lessons"]["gaps"])
    # factory-172 factory lessons (added/used/repeat-mistake rate): factory-wide as of the refresh, not windowed.
    snap["factory_lessons"] = events.get("factory_lessons")
    if w is not None:
        snap["series"] = series(w_rounds, w_merges, token_points, w.lo, w.hi if w.hi is not None else now)
        snap["window"] = describe(w, now, snap["series"]["granularity"])
        snap["window"]["data_as_of"] = col._fmt_ts(events.get("generated_ts"))
    else:
        snap["window"] = None
    boards = all_events.get("boards")
    snap["boards"], snap["board"], snap["cards"]["kanban_by_board"] = col.board_summary(boards, board)
    return snap


# --------------------------------------------------------------------------- CLI

def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m factory.metrics.window")
    p.add_argument("--events", help="events JSON (default: <state>/metrics/" + col.EVENTS_FILENAME + ")")
    p.add_argument("--state-dir")
    p.add_argument("--range", dest="range_")
    p.add_argument("--from", dest="from_")
    p.add_argument("--to")
    p.add_argument("--board", help="board slug (factory-157); omit or 'all' for All boards")
    args = p.parse_args(argv)
    try:
        w = parse_window(args.range_, args.from_, args.to)
    except WindowError as e:
        json.dump({"error": str(e), "status": 400}, sys.stdout)
        return 2
    path = args.events or col.Sources(state_dir=args.state_dir).events_path()
    events = load_events(path)
    if events is None:
        json.dump({"error": f"no events file at {path}: run `python -m factory.metrics.collector refresh`",
                   "status": 404}, sys.stdout)
        return 3
    try:
        board = parse_board(args.board, events)
    except WindowError as e:
        json.dump({"error": str(e), "status": 400}, sys.stdout)
        return 2
    if w is None and board is None:  # range=all / nothing: the caller should serve the all-time snapshot
        json.dump({"window": None}, sys.stdout)
        return 0
    json.dump(window_view(events, w, board=board), sys.stdout, sort_keys=True)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
