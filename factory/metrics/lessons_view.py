"""Lessons and delivery-impact section of the factory-metrics dashboard.

Read-only.  Builds the ``lessons`` block of the collector snapshot (and of each
time-window view) from local files only:

* ``<jobs>/<card>.r<N>.kb-recall.json``: the per-round KB recall artifacts
  written by :mod:`factory.memory.kb_recall` (mode, injected or not, recalled
  ids/types/names, dropped entries with a reason, truncated ids).
* ``$KB/reports/dreaming-<YYYY-MM-DD>.md``: the nightly dreaming reports; only
  the ``- Added: N`` count lines are read.
* the collector's own rounds and card table (engines, verdicts, merges, time
  to merge), so delivery figures are joined, not re-parsed from logs.

Never shown: recalled entry bodies, any field of an artifact entry other than
id / type / name / tokens, the text of a drop reason (only its category), and
any id or name that the class-P content guards match (those become
``withheld``).  No network, no KB or job writes.

Cohorts (per card, from all of its artifacts, whatever the time window):

* ``on``: at least one round had lessons injected into the coding prompt.
* ``shadow``: recall ran (shadow mode, or on mode with nothing injected) but no
  round was injected: the no-injection baseline.
* ``off``: no recall artifact at all (flag off, or history from before the flag).

Gap rule (factory-58): missing or unreadable sources go under ``gaps`` and
their figures stay ``None``; nothing is estimated or zero-filled.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from zoneinfo import ZoneInfo

from factory import external_names

TZ = ZoneInfo("America/Los_Angeles")
COHORTS = ("on", "shadow", "off")
ESCALATION_ENGINES = ("agy", "claude")
TOP_LESSONS = 20
MAX_ROUNDS = 100
DENIED_TYPES = ("preference", "episodic", "trace")
_ARTIFACT_RE = re.compile(r"^(?P<card>.+)\.r(?P<n>\d+)\.kb-recall\.json$")
_DREAM_RE = re.compile(r"^dreaming-(\d{4}-\d{2}-\d{2})\.md$")
_ADDED_RE = re.compile(r"^- Added: (\d+)\s*$", re.M)
# Drop reasons from kb_recall._filter_entries, reduced to a fixed category (never the raw text).
_DROP_CATEGORIES = (("denied_type", r"^type \S+ is denied"), ("not_allowlisted", r"is not allowlisted"),
                    ("denied_author", r"^author/source"), ("hermes_file", r"^filename starts"),
                    ("provenance", r"provenance"), ("class_p", r"class-P"))

Gap = Callable[[str, str], None]


def kb_root() -> str:
    return external_names.kb_root_from_env(external_names.DEFAULT_KB_ROOT)


def _fmt_ts(ts: Optional[float]) -> Optional[str]:
    return None if ts is None else datetime.fromtimestamp(ts, TZ).isoformat(timespec="seconds")


def _in_window(ts: Optional[float], window: Optional[tuple[Optional[float], Optional[float]]]) -> bool:
    if window is None:
        return True
    if ts is None:
        return False
    lo, hi = window
    return (lo is None or ts >= lo) and (hi is None or ts < hi)


def _day_in_window(day: str, window: Optional[tuple[Optional[float], Optional[float]]]) -> bool:
    """A dreaming day counts if any part of that PT day overlaps the window."""
    if window is None:
        return True
    start = datetime.fromisoformat(day).replace(tzinfo=TZ).timestamp()
    lo, hi = window
    return (hi is None or start < hi) and (lo is None or start + 86400 > lo)


def _rate(num: int, den: int) -> Optional[float]:
    return round(num / den, 3) if den else None


def _median(vals: Iterable[Optional[float]]) -> Optional[float]:
    v = [x for x in vals if x is not None]
    return round(statistics.median(v), 2) if v else None


def _mean(vals: Iterable[Optional[float]]) -> Optional[float]:
    v = [x for x in vals if x is not None]
    return round(statistics.mean(v), 2) if v else None


def drop_category(reason: str) -> str:
    for key, rx in _DROP_CATEGORIES:
        if re.search(rx, reason or ""):
            return key
    return "other"


# --------------------------------------------------------------------------- class-P guard

class _Guard:
    """The same class-P content guards the recall card uses (dreaming ``privacy_reason`` plus
    the KB's private terms).  A matching id or name is withheld, never shown."""

    def __init__(self, kb: str):
        from factory.memory.dreaming.job import _load_private_terms, privacy_reason
        self._reason = privacy_reason
        self._terms = _load_private_terms(Path(kb))

    def blocked(self, *texts: Any) -> bool:
        return any(isinstance(t, str) and t and self._reason(t, self._terms) for t in texts)


def _withheld_id(raw: str) -> str:
    return "withheld-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]


def _safe_entry(e: Any, guard: _Guard) -> Optional[dict[str, Any]]:
    """Only id / type / name / tokens survive; personal-class or guard-matching ones are withheld."""
    if not isinstance(e, dict):
        return None
    eid, name, typ = str(e.get("id") or ""), e.get("name"), e.get("type")
    tokens = e.get("tokens") if isinstance(e.get("tokens"), int) and not isinstance(e.get("tokens"), bool) else None
    name = name if isinstance(name, str) else None
    typ = typ if isinstance(typ, str) else None
    if typ in DENIED_TYPES or guard.blocked(eid, name):
        return {"id": _withheld_id(eid or str(name)), "type": typ, "name": None, "tokens": tokens,
                "withheld": True}
    return {"id": eid or None, "type": typ, "name": name, "tokens": tokens, "withheld": False}


# --------------------------------------------------------------------------- scans

def scan_recalls(jobs_dir: str, kb: str, gap: Gap) -> Optional[list[dict[str, Any]]]:
    """One row per recall artifact; ``None`` (a gap) when there are none."""
    guard = _Guard(kb)
    rows: list[dict[str, Any]] = []
    try:
        names = sorted(os.listdir(jobs_dir))
    except OSError:
        gap("kb_recall", "jobs dir not readable: lesson recall figures unknown")
        return None
    for name in names:
        m = _ARTIFACT_RE.match(name)
        if not m:
            continue
        path = os.path.join(jobs_dir, name)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            ts = os.path.getmtime(path)
        except (OSError, ValueError) as e:
            gap("kb_recall", f"{name} unreadable ({type(e).__name__}): left out")
            continue
        if not isinstance(data, dict):
            gap("kb_recall", f"{name} is not an object: left out")
            continue
        mode = data.get("mode") if data.get("mode") in ("on", "shadow", "off") else "unknown"
        recalled = [x for x in (_safe_entry(e, guard) for e in data.get("recalled") or []) if x]
        dropped = [e for e in data.get("dropped") or [] if isinstance(e, dict)]
        injected = bool(data.get("injection_happened")) and mode == "on"
        rows.append({
            "card": m.group("card"), "round": int(m.group("n")), "ts": ts, "mode": mode,
            "injected": injected,
            "considered": data.get("considered") if isinstance(data.get("considered"), int) else None,
            "recalled": recalled,
            "injected_count": len(recalled) if injected else 0,
            "shadow_count": 0 if injected else len(recalled),
            "dropped_count": len(dropped),
            "dropped_by": dict(Counter(drop_category(str(e.get("reason") or "")) for e in dropped)),
            "truncated_count": len(data.get("truncated") or []),
            "timeout": bool(data.get("timeout")),
            "error": bool(data.get("error")),
            "token_count": data.get("token_count") if isinstance(data.get("token_count"), int) else None,
        })
    if not rows:
        gap("kb_recall", "no <card>.rN.kb-recall.json artifacts yet: recalls, top lessons and the "
                         "on/shadow cohorts are unknown (recall flag off, or no round since it was turned on)")
        return None
    return rows


def scan_dreaming(kb: str, gap: Gap) -> Optional[list[dict[str, Any]]]:
    """Lessons added per PT day from ``reports/dreaming-<date>.md`` (``- Added: N`` lines only)."""
    files = sorted(glob.glob(os.path.join(kb, "reports", "dreaming-*.md")))
    days: list[dict[str, Any]] = []
    for path in files:
        m = _DREAM_RE.match(os.path.basename(path))
        if not m:
            continue
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            gap("dreaming", f"{os.path.basename(path)} unreadable: left out")
            continue
        counts = [int(x) for x in _ADDED_RE.findall(text)]
        if not counts:
            gap("dreaming", f"{os.path.basename(path)} has no Added count: left out")
            continue
        days.append({"date": m.group(1), "added": sum(counts), "runs": len(counts)})
    if not days:
        gap("dreaming", "no dreaming reports (reports/dreaming-<date>.md) in the KB: lessons added per day unknown")
        return None
    return days


# --------------------------------------------------------------------------- build

def card_cohorts(recalls: Optional[list[dict[str, Any]]]) -> dict[str, str]:
    """card -> ``on`` | ``shadow`` for cards with artifacts (all of them, not windowed)."""
    out: dict[str, str] = {}
    for r in recalls or []:
        if r["mode"] not in ("on", "shadow"):
            continue
        if r["injected"]:
            out[r["card"]] = "on"
        else:
            out.setdefault(r["card"], "shadow")
    return out


def _delivery(cards: list[dict[str, Any]], rounds_by_card: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    reviewed = approved = 0
    esc_cards = esc_rounds = 0
    merged_rows = [c for c in cards if c.get("merged_in_window", c.get("state") == "merged")]
    for c in cards:
        rs = rounds_by_card.get(c["card"], [])
        r1 = next((r for r in rs if r.get("round") == 1), None)
        if r1 and r1.get("verdict"):
            reviewed += 1
            approved += r1["verdict"] == "APPROVE"
        n = sum(1 for r in rs if str(r.get("engine") or "").lower() in ESCALATION_ENGINES)
        esc_rounds += n
        esc_cards += bool(n)
    ttm = [c.get("time_to_merge_h") for c in merged_rows]
    rtm = [c.get("rounds") or None for c in merged_rows]
    return {
        "cards": len(cards), "merged": len(merged_rows),
        "first_pass": {"reviewed": reviewed, "approved": approved, "rate": _rate(approved, reviewed)},
        "rounds_to_merge_mean": _mean(rtm), "rounds_to_merge_median": _median(rtm),
        "escalated_cards": esc_cards, "escalation_rounds": esc_rounds,
        "escalation_rate": _rate(esc_cards, len(cards)),
        "time_to_merge_h_median": _median(ttm),
    }


def build(recalls: Optional[list[dict[str, Any]]], dreaming: Optional[list[dict[str, Any]]],
          rounds: list[dict[str, Any]], table: list[dict[str, Any]], scan_gaps: list[dict[str, str]],
          window: Optional[tuple[Optional[float], Optional[float]]] = None) -> dict[str, Any]:
    """The ``lessons`` block.  ``table`` is the collector card table for the same window."""
    gaps = [dict(g) for g in scan_gaps]
    cohort_of = card_cohorts(recalls)
    w_recalls = None if recalls is None else [r for r in recalls if _in_window(r["ts"], window)]

    # --- recalls per card / round
    per_round = None
    totals = None
    if w_recalls is not None:
        per_round = [{"card": r["card"], "round": r["round"], "time": _fmt_ts(r["ts"]), "mode": r["mode"],
                      "injected": r["injected"], "considered": r["considered"],
                      "injected_count": r["injected_count"], "shadow_count": r["shadow_count"],
                      "dropped_count": r["dropped_count"], "dropped_by": r["dropped_by"],
                      "truncated_count": r["truncated_count"], "timeout": r["timeout"], "error": r["error"],
                      "token_count": r["token_count"]}
                     for r in sorted(w_recalls, key=lambda r: (r["ts"], r["card"], r["round"]), reverse=True)]
        dropped_by: Counter = Counter()
        for r in w_recalls:
            dropped_by.update(r["dropped_by"])
        totals = {"rounds": len(w_recalls), "injected_rounds": sum(r["injected"] for r in w_recalls),
                  "shadow_rounds": sum(not r["injected"] for r in w_recalls),
                  "injected": sum(r["injected_count"] for r in w_recalls),
                  "shadow": sum(r["shadow_count"] for r in w_recalls),
                  "dropped": sum(r["dropped_count"] for r in w_recalls), "dropped_by": dict(dropped_by),
                  "truncated": sum(r["truncated_count"] for r in w_recalls),
                  "timeouts": sum(r["timeout"] for r in w_recalls)}
        by_card: dict[str, dict[str, Any]] = {}
        for r in w_recalls:
            c = by_card.setdefault(r["card"], {"card": r["card"], "cohort": cohort_of.get(r["card"], "off"),
                                               "rounds": 0, "injected": 0, "shadow": 0, "dropped": 0})
            c["rounds"] += 1
            c["injected"] += r["injected_count"]
            c["shadow"] += r["shadow_count"]
            c["dropped"] += r["dropped_count"]
        totals["per_card"] = sorted(by_card.values(), key=lambda c: c["card"])
        if not w_recalls:
            gaps.append({"source": "kb_recall", "detail": "no recall artifacts in this time window"})

    # --- top lessons
    top = None
    if w_recalls is not None:
        uses: dict[str, dict[str, Any]] = {}
        for r in w_recalls:
            for e in r["recalled"]:
                key = e["id"] or f"name:{e['name']}"
                u = uses.setdefault(key, {"id": e["id"], "name": e["name"], "type": e["type"],
                                          "withheld": e["withheld"], "injected_uses": 0, "shadow_uses": 0,
                                          "cards": set()})
                u["injected_uses" if r["injected"] else "shadow_uses"] += 1
                u["cards"].add(r["card"])
        ranked = sorted(uses.values(), key=lambda u: (-(u["injected_uses"] + u["shadow_uses"]),
                                                      -u["injected_uses"], str(u["id"])))
        top = [{**{k: v for k, v in u.items() if k != "cards"}, "uses": u["injected_uses"] + u["shadow_uses"],
                "cards": len(u["cards"])} for u in ranked[:TOP_LESSONS]]

    # --- lessons added per day
    per_day = None if dreaming is None else [d for d in dreaming if _day_in_window(d["date"], window)]

    # --- delivery by cohort (cards in the table for this window)
    rounds_by_card: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rounds:
        rounds_by_card[r["card"]].append(r)
    groups: dict[str, list[dict[str, Any]]] = {c: [] for c in COHORTS}
    for row in table:
        if not rounds_by_card.get(row["card"]) and row["card"] not in cohort_of:
            continue  # a task file with no round and no recall says nothing about delivery
        groups[cohort_of.get(row["card"], "off")].append(row)
    cohorts = {c: _delivery(groups[c], rounds_by_card) for c in COHORTS}
    for c in ("on", "shadow"):
        if recalls is not None and not cohorts[c]["cards"]:
            gaps.append({"source": "kb_recall", "detail": f"no cards in the {c} cohort here: "
                                                          f"{c} vs off comparison not available"})
    return {
        "recall_totals": totals, "recalls": None if per_round is None else per_round[:MAX_ROUNDS],
        "top_lessons": top, "lessons_per_day": per_day,
        "lessons_added_total": None if per_day is None else sum(d["added"] for d in per_day),
        "cohorts": cohorts,
        "cohort_note": ("on = at least one round injected lessons; shadow = recall ran but nothing was "
                        "injected (the no-injection baseline); off = no recall artifact (flag off or before "
                        "the flag). Escalations count rounds built by agy or Claude."),
        "gaps": gaps,
    }


def collect(jobs_dir: str, kb: Optional[str] = None) -> dict[str, Any]:
    """The raw rows the collector stores in the events file: recalls, dreaming days, scan gaps."""
    kb = kb or kb_root()
    gaps: list[dict[str, str]] = []

    def gap(source: str, detail: str) -> None:
        gaps.append({"source": source, "detail": detail})

    recalls = scan_recalls(jobs_dir, kb, gap)
    dreaming = scan_dreaming(kb, gap)
    return {"recalls": recalls, "dreaming": dreaming, "gaps": gaps}


def from_events(ev: Optional[dict[str, Any]], rounds: list[dict[str, Any]], table: list[dict[str, Any]],
                window: Optional[tuple[Optional[float], Optional[float]]] = None) -> Optional[dict[str, Any]]:
    if not isinstance(ev, dict):
        return None
    return build(ev.get("recalls"), ev.get("dreaming"), rounds, table, ev.get("gaps") or [], window)
