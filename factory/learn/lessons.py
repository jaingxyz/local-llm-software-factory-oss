"""Factory learning loop — lessons aggregator.

Aggregates card history into state/learn/lessons.json:
- engine success rate and median rounds by card kind
- recurring Claude blocker themes as short do/don't lines with evidence counts and source cards
- each lesson has id, text, theme, evidence, status (proposed|approved|rejected|retired)
- only approved lessons are injected; new ones start proposed

factory-110: when ``auto_status`` is set (the ``record-outcome`` hook sets it when
``learning_loop`` and ``lesson_auto_approve`` are both on), lessons change status from
evidence with no human step:

- auto-approve: ``proposed`` -> ``approved`` when the lesson has >= 2 distinct source cards
  AND at least one card that received it (an ``advice`` row in decisions.jsonl lists it) merged
  at or after the injection round, OR at least one of its source cards merged
  (``rounds_to_merge`` set: the card got past the review that raised the blocker).
- auto-retire: ``approved`` -> ``retired`` when a card that received it had >= 2 consecutive
  failed rounds (verdict not APPROVE) at or after the injection round in which Claude raised
  the lesson's own blocker theme again.

``rejected`` and ``retired`` are sticky: they are never changed automatically and are preserved
across re-aggregation. Every status change is appended to ``lesson-status.log`` (JSON lines,
next to lessons.json) and lessons.json is backed up to a timestamped sibling before each write.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import statistics
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union

from factory.flags import REPO_ROOT, get_flag
from factory.learn.history import BLOCKER_THEMES, CardOutcome

_THEME_ADVICE_MAP: Dict[str, str] = {
    "tests writing into real state": "Do not write tests into real state; always use isolated temporary directories (tmp_path).",
    "wrong arg order": "Verify argument order and signature conventions before calling factory runner functions.",
    "malformed scripts": "Ensure shell scripts have proper shebangs, valid bash syntax, and safely quoted arguments.",
    "syntax error": "Verify clean Python syntax and test imports before committing code.",
    "missing flag check": "Ensure feature flag checks gate all execution and no-op cleanly when disabled.",
    "class-P violation": "Never route class-P repositories or paths to agy or external cloud models.",
}

STATUSES = ("proposed", "approved", "rejected", "retired")
AUTO_FLAG = "lesson_auto_approve"
AUTO_APPROVE_MIN_SOURCE_CARDS = 2
AUTO_RETIRE_CONSECUTIVE_FAILED_ROUNDS = 2
MAX_INJECTED_LESSONS = 8
BACKUP_KEEP = 20
AUDIT_LOG_NAME = "lesson-status.log"


def _slugify(text: str) -> str:
    """Convert text into an ID slug."""
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return s[:40] or "custom"


def _default_lessons_path() -> str:
    return os.path.join(REPO_ROOT, "state", "learn", "lessons.json")


def is_on_lesson_auto_approve(flags_path: Optional[str] = None) -> bool:
    """True only when ``lesson_auto_approve`` is explicitly on/true (a missing key is off)."""
    val = get_flag(AUTO_FLAG, "off", flags_path, allowed=("off", "on", "false", "true"))
    return val in ("on", "true")


def load_lessons(lessons_path: Optional[str] = None) -> Dict[str, Any]:
    """Load lessons.json if present; otherwise return an empty template."""
    path = lessons_path or _default_lessons_path()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"by_kind": {}, "lessons": []}


def _evidence_rank(lesson: Dict[str, Any]) -> Tuple[int, int]:
    ev = lesson.get("evidence") or {}
    try:
        count = int(ev.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    return count, len(ev.get("source_cards") or [])


def get_approved_lessons(lessons_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return approved lessons, highest evidence first (count, then distinct source cards).

    Ties keep file order (stable sort).
    """
    data = load_lessons(lessons_path)
    approved = [l for l in data.get("lessons", []) if l.get("status") == "approved"]
    return sorted(approved, key=_evidence_rank, reverse=True)


# ── factory-110 evidence rules ──────────────────────────────────────────

def _theme_of(lesson: Dict[str, Any]) -> Optional[str]:
    theme = lesson.get("theme")
    if theme:
        return str(theme)
    lid = lesson.get("id", "")
    for name, _ in BLOCKER_THEMES:
        if lid == f"lesson-{_slugify(name)}":
            return name
    return None


def _read_advice_rows(decisions_path: Optional[str]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not decisions_path or not os.path.exists(decisions_path):
        return rows
    try:
        with open(decisions_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("row_type") == "advice" and row.get("card"):
                    rows.append(row)
    except OSError:
        pass
    return rows


def _injections(lesson: Dict[str, Any], advice_rows: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """card -> first round the lesson was injected (advice row lists its id or text)."""
    lid, text = lesson.get("id"), lesson.get("text")
    out: Dict[str, int] = {}
    for row in advice_rows:
        ids = row.get("lesson_ids") or []
        texts = row.get("lessons") or []
        if not ((lid and lid in ids) or (text and text in texts)):
            continue
        try:
            rnd = int(row.get("round") or 1)
        except (TypeError, ValueError):
            rnd = 1
        card = str(row["card"])
        out[card] = min(out.get(card, rnd), rnd)
    return out


def _approve_reason(lesson: Dict[str, Any], by_card: Dict[str, CardOutcome],
                    injected: Dict[str, int]) -> Optional[str]:
    sources = sorted(set((lesson.get("evidence") or {}).get("source_cards") or []))
    if len(sources) < AUTO_APPROVE_MIN_SOURCE_CARDS:
        return None
    for card in sorted(injected):
        oc = by_card.get(card)
        if oc and oc.rounds_to_merge and oc.rounds_to_merge >= injected[card]:
            return (f"auto-approve: {len(sources)} source cards; received by {card} "
                    f"at r{injected[card]} and merged at r{oc.rounds_to_merge}")
    for card in sources:
        oc = by_card.get(card)
        if oc and oc.rounds_to_merge:
            return (f"auto-approve: {len(sources)} source cards; source card {card} "
                    f"merged at r{oc.rounds_to_merge}")
    return None


def _retire_reason(lesson: Dict[str, Any], by_card: Dict[str, CardOutcome],
                   injected: Dict[str, int]) -> Optional[str]:
    theme = _theme_of(lesson)
    if not theme:
        return None
    for card in sorted(injected):
        oc = by_card.get(card)
        if not oc:
            continue
        start = injected[card]
        rounds = sorted(set(oc.round_verdicts) | set(oc.round_blockers))
        streak, prev, first = 0, None, None
        for r in rounds:
            if r < start:
                continue
            failed = (oc.round_verdicts.get(r) != "APPROVE"
                      and theme in (oc.round_blockers.get(r) or []))
            if failed and prev is not None and r == prev + 1 and streak > 0:
                streak += 1
            elif failed:
                streak, first = 1, r
            else:
                streak = 0
            prev = r
            if streak >= AUTO_RETIRE_CONSECUTIVE_FAILED_ROUNDS:
                return (f"auto-retire: {card} received it at r{start}, then {streak} consecutive "
                        f"failed rounds r{first}-r{r} with blocker '{theme}'")
    return None


def apply_auto_status(lessons: List[Dict[str, Any]], outcomes: Iterable[CardOutcome],
                      decisions_path: Optional[str]) -> List[Dict[str, Any]]:
    """Apply auto-approve / auto-retire in place; return the status changes made."""
    by_card = {oc.card: oc for oc in outcomes}
    advice_rows = _read_advice_rows(decisions_path)
    changes: List[Dict[str, Any]] = []
    for lesson in lessons:
        status = lesson.get("status", "proposed")
        injected = _injections(lesson, advice_rows)
        new, reason = None, None
        if status == "proposed":
            reason = _approve_reason(lesson, by_card, injected)
            new = "approved" if reason else None
        elif status == "approved":
            reason = _retire_reason(lesson, by_card, injected)
            new = "retired" if reason else None
        if new:
            lesson["status"] = new
            changes.append({"lesson_id": lesson.get("id"), "old_status": status,
                            "new_status": new, "reason": reason})
    return changes


# ── writes: backup, atomic replace, audit log ──────────────────────────

def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def backup_lessons(path: str, keep: int = BACKUP_KEEP) -> Optional[str]:
    """Copy *path* to ``<path>.bak-<UTC stamp>`` (keeping the newest *keep*); None if absent."""
    if not os.path.exists(path):
        return None
    dest = f"{path}.bak-{_stamp()}"
    n = 1
    while os.path.exists(dest):
        n += 1
        dest = f"{path}.bak-{_stamp()}-{n}"
    shutil.copy2(path, dest)
    olds = sorted(glob.glob(glob.escape(path) + ".bak-*"))
    for old in olds[:-keep] if keep > 0 else []:
        try:
            os.remove(old)
        except OSError:
            pass
    return dest


def _write_lessons(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    backup_lessons(path)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def append_audit(audit_path: str, changes: List[Dict[str, Any]]) -> None:
    """Append one JSON line per status change (ts, lesson_id, old/new status, reason)."""
    if not changes:
        return
    os.makedirs(os.path.dirname(os.path.abspath(audit_path)), exist_ok=True)
    ts = datetime.now(timezone.utc).isoformat()
    with open(audit_path, "a", encoding="utf-8") as f:
        for c in changes:
            f.write(json.dumps({"ts": ts, **c}) + "\n")


def aggregate_lessons(
    history: Union[Dict[str, CardOutcome], List[CardOutcome]],
    lessons_path: Optional[str] = None,
    auto_status: bool = False,
    decisions_path: Optional[str] = None,
    audit_log_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Aggregate card outcomes into by-kind stats and recurring blocker lessons.

    With ``auto_status`` (factory-110), apply the auto-approve / auto-retire rules using
    *history* and the ``advice`` rows in *decisions_path* (default: decisions.jsonl next to
    lessons.json) and log each change to *audit_log_path* (default: lesson-status.log there).
    """
    path = lessons_path or _default_lessons_path()
    state_dir = os.path.dirname(os.path.abspath(path))
    existing_data = load_lessons(path)

    # Index existing lessons by id to preserve approval status
    existing_lessons: Dict[str, Dict[str, Any]] = {}
    for item in existing_data.get("lessons", []):
        lid = item.get("id")
        if lid:
            existing_lessons[lid] = item

    outcomes = list(history.values()) if isinstance(history, dict) else list(history)

    # 1. Engine success rate & median rounds by card kind
    kind_engine_data: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for oc in outcomes:
        kind = oc.card_kind or "general"
        # Determine engine: look at engine_per_round
        engines_used = set(oc.engine_per_round.values())
        if not engines_used:
            continue
        merged = (oc.rounds_to_merge is not None and oc.rounds_to_merge > 0) or (
            oc.claude_verdict == "APPROVE"
        )
        rounds = oc.rounds_to_merge or max(oc.engine_per_round.keys(), default=1)

        for eng in engines_used:
            stats = kind_engine_data.setdefault(kind, {}).setdefault(
                eng, {"total": 0, "merged": 0, "rounds_list": []}
            )
            stats["total"] += 1
            if merged:
                stats["merged"] += 1
                stats["rounds_list"].append(rounds)

    by_kind: Dict[str, Dict[str, Any]] = {}
    for kind, eng_map in kind_engine_data.items():
        by_kind[kind] = {}
        for eng, s in eng_map.items():
            total = s["total"]
            merged = s["merged"]
            rate = round(merged / total, 3) if total > 0 else 0.0
            med_rounds = float(statistics.median(s["rounds_list"])) if s["rounds_list"] else None
            by_kind[kind][eng] = {
                "total": total,
                "merged": merged,
                "success_rate": rate,
                "median_rounds": med_rounds,
            }

    # 2. Recurring Claude blocker themes
    theme_sources: Dict[str, Set[str]] = {}
    for oc in outcomes:
        for cat in oc.blocker_categories:
            theme_sources.setdefault(cat, set()).add(oc.card)

    updated_lessons: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()

    for theme, cards in sorted(theme_sources.items(), key=lambda x: len(x[1]), reverse=True):
        lid = f"lesson-{_slugify(theme)}"
        text = _THEME_ADVICE_MAP.get(theme, f"Do/Don't: address recurring blocker — {theme}")
        evidence = {
            "count": len(cards),
            "source_cards": sorted(list(cards)),
        }

        if lid in existing_lessons:
            # Preserve the existing status (proposed/approved/rejected/retired), whether a
            # human or the factory-110 auto rules set it.
            prior = existing_lessons[lid]
            status = prior.get("status", "proposed")
            # factory-172: keep any extra fields (level, created/updated, last_used, ...) that
            # the two-level store added; a store without them is rewritten exactly as before.
            lesson = {
                **prior,
                "id": lid,
                "text": prior.get("text", text),
                "theme": theme,
                "evidence": evidence,
                "status": status,
            }
            if "updated" in prior and prior.get("evidence") != evidence:
                lesson["updated"] = datetime.now(timezone.utc).isoformat()
        else:
            # New ones start proposed
            lesson = {
                "id": lid,
                "text": text,
                "theme": theme,
                "evidence": evidence,
                "status": "proposed",
            }
        updated_lessons.append(lesson)
        seen_ids.add(lid)

    # Retain any prior lessons not observed in this batch
    for lid, prior in existing_lessons.items():
        if lid not in seen_ids:
            updated_lessons.append(prior)

    changes: List[Dict[str, Any]] = []
    if auto_status:
        changes = apply_auto_status(
            updated_lessons, outcomes,
            decisions_path or os.path.join(state_dir, "decisions.jsonl"),
        )

    result = {
        "by_kind": by_kind,
        "lessons": updated_lessons,
    }

    # Back up the previous file, then replace it atomically.
    _write_lessons(path, result)
    append_audit(audit_log_path or os.path.join(state_dir, AUDIT_LOG_NAME), changes)

    return result
