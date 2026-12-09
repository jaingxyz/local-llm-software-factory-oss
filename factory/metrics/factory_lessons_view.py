"""Factory-lessons block of the factory-metrics dashboard (two-level learning loop).

Read-only. Separate from the KB-recall ``lessons`` block (:mod:`factory.metrics.lessons_view`).
Sources, all local:

* ``state/learn/lessons.json`` and ``state/learn/projects/<target>/lessons.json``: the global and
  per-target lesson stores (``created``, ``level``, ``status``, ``theme`` / ``cause``).
* ``<jobs>/<card>.r<N>.lessons.json``: which lessons were injected into each coding round.
* ``<jobs>/<card>.r<N>.review.md`` and ``.status``: later BLOCKING/MAJOR findings and abort causes.

Figures:

* **added**: lessons added per day (Pacific time, from ``created``), split global / project.
  Lessons written before two-level lessons have no ``created`` and count as ``undated``.
* **used**: rounds with lessons injected, total lesson uses, uses by level, top lessons by use.
* **repeat mistakes**: a round counts as evaluated when it had lessons injected and has a review
  or status file. It is a repeat when one of its BLOCKING/MAJOR findings or its abort cause
  matches a lesson already injected on that card (this round or earlier) or, for a project
  lesson, on an earlier round of the same target. Rate = repeat rounds / evaluated rounds.

Only ids, levels, targets and counts are shown, never lesson text. Missing sources are gaps and
their figures stay None. No writes.
"""
from __future__ import annotations

import glob
import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from factory.learn import lesson_levels as ll
from factory.learn.history import extract_blocker_findings

TZ = ZoneInfo("America/Los_Angeles")
TOP = 20
MAX_EXAMPLES = 20
_ARTIFACT_RE = re.compile(r"^(?P<card>.+)\.r(?P<n>\d+)\.lessons\.json$")


def _load_json(path: str) -> Optional[Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _stores(learn_dir: str) -> List[Dict[str, Any]]:
    """Every lesson from the global and per-target stores, with its level and target set."""
    out: List[Dict[str, Any]] = []
    data = _load_json(os.path.join(learn_dir, "lessons.json"))
    for l in (data or {}).get("lessons", []) if isinstance(data, dict) else []:
        if isinstance(l, dict):
            out.append({**l, "level": ll.level_of(l)})
    for path in sorted(glob.glob(os.path.join(glob.escape(learn_dir), "projects", "*", "lessons.json"))):
        target = os.path.basename(os.path.dirname(path))
        data = _load_json(path)
        for l in (data or {}).get("lessons", []) if isinstance(data, dict) else []:
            if isinstance(l, dict):
                out.append({**l, "level": "project", "target": l.get("target") or target})
    return out


def _artifacts(jobs_dir: str) -> List[Dict[str, Any]]:
    rows = []
    for path in glob.glob(os.path.join(glob.escape(jobs_dir), "*.lessons.json")):
        m = _ARTIFACT_RE.match(os.path.basename(path))
        data = _load_json(path)
        if not m or not isinstance(data, dict) or data.get("kind") != "factory-lessons":
            continue
        ts = ll._parse_ts(data.get("ts"))
        rows.append({"card": m.group("card"), "round": int(m.group("n")), "target": data.get("target"),
                     "ts": ts.timestamp() if ts else os.path.getmtime(path),
                     "ids": [(str(x.get("id")), x.get("level")) for x in data.get("lessons") or []
                             if isinstance(x, dict) and x.get("id")]})
    return sorted(rows, key=lambda r: (r["ts"], r["card"], r["round"]))


def _round_outcome(jobs_dir: str, card: str, rnd: int) -> Optional[Dict[str, Any]]:
    """BLOCKING/MAJOR findings (text, theme) and abort cause of one round; None if no file."""
    rev = os.path.join(jobs_dir, f"{card}.r{rnd}.review.md")
    st = os.path.join(jobs_dir, f"{card}.r{rnd}.status")
    if not (os.path.exists(rev) or os.path.exists(st)):
        return None
    findings = [(text, theme) for _s, text, theme in extract_blocker_findings(ll._read_text(rev))]
    return {"findings": findings, "cause": ll._cause_of_status(ll._read_text(st))}


def _matches(lesson: Dict[str, Any], outcome: Dict[str, Any]) -> bool:
    if lesson.get("cause"):
        return lesson["cause"] == outcome["cause"]
    for text, theme in outcome["findings"]:
        if lesson.get("theme"):
            if theme == lesson["theme"]:
                return True
        elif ll._similar(lesson, {"text": text}):
            return True
    return False


def build(learn_dir: str, jobs_dir: str) -> Dict[str, Any]:
    gaps: List[Dict[str, str]] = []
    block: Dict[str, Any] = {"added_by_day": None, "added_total": None, "used": None,
                             "top_used": None, "repeat_mistakes": None, "gaps": gaps}
    lessons = _stores(learn_dir) if os.path.isdir(learn_dir) else []
    if not lessons:
        gaps.append({"source": "factory_lessons", "detail": "no lesson store (state/learn) found: added is a gap"})
    else:
        by_day: Dict[str, Counter] = defaultdict(Counter)
        totals: Counter = Counter()
        for l in lessons:
            totals[l["level"]] += 1
            created = ll._parse_ts(l.get("created"))
            if created is None:
                totals["undated"] += 1
                continue
            by_day[created.astimezone(TZ).date().isoformat()][l["level"]] += 1
        block["added_by_day"] = [{"date": d, "global": c["global"], "project": c["project"]}
                                 for d, c in sorted(by_day.items())]
        block["added_total"] = {"global": totals["global"], "project": totals["project"],
                                "undated": totals["undated"],
                                "by_status": dict(Counter(str(l.get("status", "proposed")) for l in lessons))}

    arts = _artifacts(jobs_dir) if os.path.isdir(jobs_dir) else []
    if not arts:
        gaps.append({"source": "factory_lessons", "detail": "no <card>.rN.lessons.json artifacts: "
                     "used and repeat-mistake rate are gaps (lesson_levels off or no round since)"})
        return block

    uses: Counter = Counter()
    level_uses: Counter = Counter()
    for a in arts:
        for lid, level in a["ids"]:
            uses[(lid, level)] += 1
            level_uses[level or "global"] += 1
    block["used"] = {"rounds": len(arts), "rounds_with_lessons": sum(1 for a in arts if a["ids"]),
                     "lesson_uses": sum(uses.values()), "global": level_uses["global"],
                     "project": level_uses["project"]}
    block["top_used"] = [{"id": lid, "level": level, "uses": n}
                         for (lid, level), n in uses.most_common(TOP)]

    by_id = {str(l.get("id")): l for l in lessons if l.get("id")}
    evaluated = repeats = 0
    examples: List[Dict[str, Any]] = []
    for a in arts:
        if not a["ids"]:
            continue
        outcome = _round_outcome(jobs_dir, a["card"], a["round"])
        if outcome is None:
            continue
        evaluated += 1
        seen: Set[str] = set()
        for b in arts:
            if b["card"] == a["card"] and b["round"] <= a["round"]:
                seen.update(lid for lid, _ in b["ids"])
            elif a["target"] and b["target"] == a["target"] and b["ts"] < a["ts"]:
                seen.update(lid for lid, level in b["ids"] if level == "project")
        hit = next((lid for lid in sorted(seen) if lid in by_id and _matches(by_id[lid], outcome)), None)
        if hit:
            repeats += 1
            if len(examples) < MAX_EXAMPLES:
                examples.append({"card": a["card"], "round": a["round"], "lesson_id": hit,
                                 "level": by_id[hit]["level"],
                                 "time": datetime.fromtimestamp(a["ts"], TZ).isoformat(timespec="seconds")})
    block["repeat_mistakes"] = {"evaluated_rounds": evaluated, "repeat_rounds": repeats,
                                "rate": round(repeats / evaluated, 3) if evaluated else None,
                                "examples": examples}
    if not evaluated:
        gaps.append({"source": "factory_lessons", "detail": "no injected round has a review or status yet: "
                     "repeat-mistake rate is a gap"})
    return block
