"""Factory learning loop — two-level lessons (per target repo and global).

Sub-setting ``lesson_levels: off|on`` of ``learning_loop`` (a missing key reads as off; it is a
no-op while ``learning_loop`` is off). With it off, the learning loop behaves exactly as before:
global theme lessons only, injected under "Lessons from past cards".

With it on:

* **Store.** Global lessons stay in ``state/learn/lessons.json``. Project lessons for a target
  repo live in ``state/learn/projects/<target-id>/lessons.json``. The target id comes from the
  card's first ``Repo:`` line, resolved with :func:`factory.targets.resolve`; a card with no
  ``Repo:`` line uses the default target; an unlisted repo uses the repo name from its Repo: line.
* **Capture** (:func:`capture`, run by the ``record-outcome``, ``postflight`` and
  ``capture-lessons`` hooks). Sources: BLOCKING/MAJOR findings of a CHANGES_REQUESTED review
  (parsed by :func:`factory.learn.history.extract_blocker_findings`; findings on a known theme
  are already covered by the global theme lessons), the cause of an aborted or failed round
  (out of memory, stall, empty round, test failure), and explicit ``lesson:`` / ``Fix/rule:``
  lines on the card, in a report for the card, or in a processed inbox ``note:`` for the card.
  New lessons start ``proposed``; anything that looks like a secret or host path is dropped,
  and class-P cards capture nothing.
* **Level.** ``project`` when the text names a repo path, file or test tool and the card has a
  target; otherwise ``global`` (global when unsure).
* **Merge and prune.** Similar lessons at the same level (and target) merge into one line with
  combined sources. A proposed or approved lesson with no use and no new evidence for
  ``stale_days`` is retired. Each change is logged to ``lesson-status.log`` next to the store.
* **Inject** (:func:`select_for_prompt`). Approved project lessons first, then global, ranked by
  relevance to the card text, then evidence, then recency, under "Lessons for <target>" and
  "General lessons", within ``token_budget`` tokens (separate from the KB-recall budget).

Settings live in ``config/lesson-levels.yaml``. Docs: docs/learning-loop.md.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import yaml

from factory.flags import installed_checkout_root, get_flag
from factory.learn.history import CardOutcome, extract_blocker_findings
from factory.learn.lessons import AUDIT_LOG_NAME, _write_lessons, append_audit, apply_auto_status, load_lessons

FLAG = "lesson_levels"
# Lesson settings are factory settings: read them from the installed factory checkout, never from
# FACTORY_DATA_ROOT (factory-job.sh points that at the card worktree, e.g. a target repo with no config/).
CONFIG_PATH = os.path.join(installed_checkout_root(), "config", "lesson-levels.yaml")
DEFAULTS: Dict[str, int] = {"token_budget": 600, "stale_days": 60, "max_lessons": 8, "max_text_chars": 160}
_LIMITS: Dict[str, Tuple[int, int]] = {"token_budget": (50, 4000), "stale_days": (1, 3650),
                                      "max_lessons": (1, 20), "max_text_chars": (40, 400)}
MERGE_SIMILARITY = 0.6
MAX_READ_BYTES = 256 * 1024
LEVELS = ("global", "project")

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,120}$")
_REPO_LINE_RE = re.compile(r"^Repo:[ \t]+([A-Za-z0-9_./-]+)", re.M)
_NOTE_LINE_RE = re.compile(r"^\s*(?:[-*>]\s*)?(?:\*\*)?(lesson|fix\s*/\s*rule)(?:\*\*)?\s*:\s*(?:\*\*)?\s*(.+)$",
                           re.I | re.M)
_VERDICT_RE = re.compile(r"VERDICT:\s*\**\s*([A-Za-z_ ]+)", re.I)
_SECRET_RE = re.compile(
    r"(?i)\b(?:token|api[_-]?key|password|passwd|secret|authorization)\s*[:=]\s*\S+"
    r"|(?i:\bbearer\s+)\S+"
    r"|\b(?:gh[pousr]_|github_pat_|sk-|xox[abp]-)[A-Za-z0-9_\-]{8,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY"
    r"|\b[A-Fa-f0-9]{32,}\b"
)
_HOST_PATH_RE = re.compile(r"/Users/|/home/|/private/|/var/folders/|~/|\$HOME|\.hermes|\.env\b", re.I)
_PROJECT_HINT_RE = re.compile(
    r"\b[\w.-]+/[\w.-]+/"                       # a repo path with a directory
    r"|\b[\w.-]+/[\w-]+\.[A-Za-z]{1,5}\b"       # dir/file.ext
    r"|\b[\w-]+\.(?:py|ts|tsx|js|jsx|sh|ya?ml|json|toml|rs|go|md)\b"
    r"|\b(?:pytest|vitest|jest|npm|npx|cargo|tox|conftest|package\.json|test command)\b",
    re.I,
)
_STOPWORDS = frozenset(
    "the a an and or but for with without into onto from that this these those then than when "
    "always never not no is are be was were been it its of on in at to as by do does did should "
    "must can will use using make sure ensure each every all any".split())

# Abort / failure causes read from <card>.rN.status, with the lesson each one teaches.
CAUSE_LESSONS: Dict[str, str] = {
    "oom": "Keep rounds within memory: make small, incremental edits and avoid loading very large "
           "files or outputs at once.",
    "stall": "Keep making visible progress: commit small steps often so a stalled round does not "
             "lose its work.",
    "empty_round": "Every round must leave a commit or a worktree diff; a round with no change "
                   "counts as failed.",
    "test_failure": "Run the card's tests and read the result before finishing a round; a red suite "
                    "fails the round.",
}


def _cause_of_status(text: str) -> Optional[str]:
    t = text.strip().lower()
    if t.startswith("aborted oom") or t.startswith("aborted preflight-headroom"):
        return "oom"
    if t.startswith("aborted stalled") or t.startswith("aborted watchdog-timeout"):
        return "stall"
    if t.startswith("failed empty round"):
        return "empty_round"
    m = re.search(r"(?<!\w)tests=(\d+)", t)
    if t.startswith("done") and m and m.group(1) != "0":
        return "test_failure"
    return None


# ── flag and settings ───────────────────────────────────────────────────

def is_on(flags_path: Optional[str] = None) -> bool:
    """True only when ``learning_loop`` and ``lesson_levels`` are both on (missing key = off)."""
    if get_flag("learning_loop", "off", flags_path, allowed=("off", "on", "false", "true")) not in ("on", "true"):
        return False
    return get_flag(FLAG, "off", flags_path, allowed=("off", "on", "false", "true")) in ("on", "true")


def load_config(path: Optional[str] = None) -> Dict[str, int]:
    """Settings from config/lesson-levels.yaml; bad or missing values fall back to DEFAULTS."""
    cfg = dict(DEFAULTS)
    try:
        with open(path or CONFIG_PATH, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        data = {}
    if isinstance(data, dict):
        for key, (lo, hi) in _LIMITS.items():
            val = data.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and lo <= val <= hi:
                cfg[key] = val
    return cfg


# ── helpers ─────────────────────────────────────────────────────────────

def _now(now: Optional[datetime]) -> datetime:
    return now or datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def estimate_tokens(text: str) -> int:
    """Same heuristic as the KB-recall budget: max(words * 1.3, chars / 4)."""
    if not text.strip():
        return 0
    return max(1, int(round(max(len(text.split()) * 1.3, len(text) / 4))))


def _read_text(path: str) -> str:
    try:
        if os.path.islink(path) or not os.path.isfile(path) or os.path.getsize(path) > MAX_READ_BYTES:
            return ""
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def valid_id(value: Optional[str]) -> bool:
    return bool(value) and bool(_ID_RE.match(value or "")) and ".." not in (value or "")


def tokens_of(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) >= 3 and w not in _STOPWORDS}


def is_unsafe(text: str) -> bool:
    """True when *text* looks like it carries a secret or a host path."""
    return bool(_SECRET_RE.search(text) or _HOST_PATH_RE.search(text))


def clean_text(text: str, max_chars: int = DEFAULTS["max_text_chars"]) -> Optional[str]:
    """One short line from *text*, or None when it is empty, too short, or unsafe."""
    if not text or is_unsafe(text):
        return None
    t = re.sub(r"[*`#>]+", "", text)
    t = re.sub(r"\s+", " ", t).strip(" -:;")
    m = re.match(r"(.+?[.!?])(?:\s|$)", t)
    if m and len(m.group(1)) >= 20:
        t = m.group(1)
    if len(t) > max_chars:
        t = t[:max_chars].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return t if len(t) >= 12 else None


def classify_level(text: str, target: Optional[str]) -> str:
    """``project`` when the text is about that repo (paths, files, test tools), else ``global``."""
    return "project" if target and _PROJECT_HINT_RE.search(text) else "global"


def is_class_p(card: str, tasks_dir: Optional[str]) -> bool:
    if not tasks_dir or not valid_id(card):
        return False
    text = _read_text(os.path.join(tasks_dir, f"{card}.md"))
    return bool(re.search(r"\bdata\s+class\s*:\s*(?:class-)?p\b", text, re.I))


# ── target resolution ───────────────────────────────────────────────────

def resolve_target_id(card: str, tasks_dir: Optional[str],
                      targets_config: Optional[str] = None) -> Optional[str]:
    """Target id for *card*: its first ``Repo:`` line resolved against config/targets.yaml.

    No task file or no ``Repo:`` line -> the default target. An unlisted repo -> the repo name from
    its ``Repo:`` line (``owner/name`` -> ``name``), so project lessons need no targets.yaml entry.
    A listed target under a different owner -> None (global only).
    """
    from factory import targets as _targets
    targets_config = targets_config or os.environ.get("FACTORY_TARGETS_CONFIG")  # as factory-job.sh
    cfg = Path(targets_config) if targets_config else _targets.CONFIG_PATH
    text = _read_text(os.path.join(tasks_dir, f"{card}.md")) if tasks_dir and valid_id(card) else ""
    m = _REPO_LINE_RE.search(text)
    try:
        data = _targets._load(cfg)
    except (OSError, ValueError, yaml.YAMLError):
        data = None
    if not m:
        if data is None:
            return None
        default = data.get("default")
        return str(default) if valid_id(str(default or "")) and default in data["targets"] else None
    try:
        name = _targets.resolve(m.group(1).rstrip("."), card=card, config_path=cfg).name
    except (_targets.UnknownTargetError, KeyError, OSError, ValueError, yaml.YAMLError):
        # A listed target named under a different owner is not that target: global only (never mixed into
        # the listed target's store). An unlisted repo is keyed by the repo name in its Repo: line, so a new
        # target repo gets its own store with no setup.
        value = m.group(1).rstrip(".").strip()
        owner, _, name = value.rpartition("/")
        listed = (data or {}).get("targets") or {}
        if name in listed:
            return None
    return name if valid_id(name) else None


# ── store ───────────────────────────────────────────────────────────────

def global_path(state_dir: str) -> str:
    return os.path.join(state_dir, "lessons.json")


def project_path(state_dir: str, target: str) -> str:
    if not valid_id(target):
        raise ValueError(f"bad target id: {target!r}")
    return os.path.join(state_dir, "projects", target, "lessons.json")


def level_of(lesson: Dict[str, Any]) -> str:
    return "project" if lesson.get("level") == "project" else "global"


def _lesson_id(level: str, target: Optional[str], text: str) -> str:
    key = f"{level}|{target or ''}|{' '.join(sorted(tokens_of(text)))}"
    # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1 -- non-security identifier, not used for integrity
    return ("lp-" if level == "project" else "lg-") + hashlib.sha1(key.encode(), usedforsecurity=False).hexdigest()[:10]


@dataclass
class Candidate:
    """One lesson found by capture, before level classification and merge."""
    text: str
    source_kind: str  # review | abort | fix_note | human_note
    card: str
    round: int
    cause: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def source(self) -> str:
        return f"{self.card} r{self.round}"


def _similar(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    if a.get("theme") and b.get("theme"):
        return a["theme"] == b["theme"]
    if a.get("cause") or b.get("cause"):
        return a.get("cause") == b.get("cause")
    if a.get("theme") or b.get("theme"):
        return False
    ta, tb = tokens_of(a.get("text", "")), tokens_of(b.get("text", ""))
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= MERGE_SIMILARITY


def _same_bucket(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    return level_of(a) == level_of(b) and a.get("target") == b.get("target")


def _set_evidence(lesson: Dict[str, Any]) -> None:
    sources = lesson.get("sources") or []
    cards = sorted({s.rsplit(" r", 1)[0] for s in sources})
    lesson["evidence"] = {"count": len(sources), "source_cards": cards}


def add_candidate(lessons: List[Dict[str, Any]], cand: Candidate, level: str, target: Optional[str],
                  text: str, now: datetime) -> Optional[Dict[str, Any]]:
    """Merge *cand* into a similar lesson of the same level/target, or append a new one.

    Returns the change made ({"lesson_id", "change": "added"|"merged"}) or None (already known).
    """
    probe = {"text": text, "level": level, "target": target if level == "project" else None,
             "cause": cand.cause}
    for lesson in lessons:
        if lesson.get("status") == "rejected" or not _same_bucket(lesson, probe):
            continue
        if lesson.get("text") == text or _similar(lesson, probe):
            sources = lesson.get("sources") or []
            if cand.source in sources:
                return None
            if cand.source_kind in ("fix_note", "human_note") and any(
                    s.rsplit(" r", 1)[0] == cand.card for s in sources):
                return None  # the same note re-read in a later round is not new evidence
            lesson.setdefault("sources", []).append(cand.source)
            if len(text) < len(lesson.get("text") or ""):
                lesson["text"] = text
            _set_evidence(lesson)
            lesson["updated"] = _iso(now)
            return {"lesson_id": lesson.get("id"), "change": "merged", "source": cand.source}
    lid = _lesson_id(level, target, text)
    if any(l.get("id") == lid for l in lessons):
        return None  # same text as a rejected lesson: stays rejected
    lesson = {
        "id": lid,
        "text": text,
        "level": level,
        **({"target": target} if level == "project" else {}),
        "source_kind": cand.source_kind,
        "source": cand.source,
        "sources": [cand.source],
        "status": "proposed",
        "created": _iso(now),
        "updated": _iso(now),
        "last_used": None,
        **({"cause": cand.cause} if cand.cause else {}),
    }
    _set_evidence(lesson)
    lessons.append(lesson)
    return {"lesson_id": lesson["id"], "change": "added", "level": level, "source": cand.source}


_STATUS_RANK = {"approved": 2, "proposed": 1}


def merge_similar(lessons: List[Dict[str, Any]], now: datetime) -> List[Dict[str, Any]]:
    """Merge similar proposed/approved lessons in place; return one audit change per merge."""
    changes: List[Dict[str, Any]] = []
    i = 0
    while i < len(lessons):
        a = lessons[i]
        j = i + 1
        while j < len(lessons):
            b = lessons[j]
            if (a.get("status") in _STATUS_RANK and b.get("status") in _STATUS_RANK
                    and _same_bucket(a, b) and _similar(a, b)
                    and not (a.get("theme") and b.get("theme"))):
                for s in b.get("sources") or []:
                    if s not in a.setdefault("sources", []):
                        a["sources"].append(s)
                if len(b.get("text") or "") < len(a.get("text") or "") and not a.get("theme"):
                    a["text"] = b["text"]
                old = a.get("status")
                if _STATUS_RANK[b["status"]] > _STATUS_RANK[old]:
                    a["status"] = b["status"]
                a.setdefault("merged_ids", []).append(b.get("id"))
                if a.get("sources"):
                    _set_evidence(a)
                a["updated"] = _iso(now)
                changes.append({"lesson_id": a.get("id"), "old_status": old, "new_status": a["status"],
                                "reason": f"merged similar lesson {b.get('id')}"})
                del lessons[j]
            else:
                j += 1
        i += 1
    return changes


def prune_stale(lessons: List[Dict[str, Any]], now: datetime, stale_days: int) -> List[Dict[str, Any]]:
    """Retire proposed/approved lessons with no use and no new evidence for *stale_days*.

    A lesson with no timestamp at all (written before two-level lessons) is stamped ``updated``
    now, so its window starts today instead of retiring it at once.
    """
    changes: List[Dict[str, Any]] = []
    limit = now - timedelta(days=stale_days)
    for lesson in lessons:
        if lesson.get("status") not in ("proposed", "approved"):
            continue
        stamps = [t for t in (_parse_ts(lesson.get(k)) for k in ("updated", "last_used", "created")) if t]
        if not stamps:
            lesson["updated"] = _iso(now)
            continue
        if max(stamps) < limit:
            old = lesson["status"]
            lesson["status"] = "retired"
            changes.append({"lesson_id": lesson.get("id"), "old_status": old, "new_status": "retired",
                            "reason": f"stale: no use and no new evidence for {stale_days} days"})
    return changes


# ── capture sources ─────────────────────────────────────────────────────

def _round_files(jobs_dir: str, card: str, suffix: str) -> List[Tuple[int, str]]:
    out = []
    pattern = os.path.join(glob.escape(jobs_dir), f"{glob.escape(card)}.r*.{suffix}")
    rx = re.compile(rf"^{re.escape(card)}\.r(\d+)\.{re.escape(suffix)}$")
    for path in glob.glob(pattern):
        m = rx.match(os.path.basename(path))
        if m:
            out.append((int(m.group(1)), path))
    return sorted(out)


def review_candidates(card: str, jobs_dir: str) -> List[Candidate]:
    """BLOCKING/MAJOR findings of CHANGES_REQUESTED reviews that are not on a known theme."""
    out: List[Candidate] = []
    for rnd, path in _round_files(jobs_dir, card, "review.md"):
        text = _read_text(path)
        m = _VERDICT_RE.search(text)
        if not m or "CHANGES" not in m.group(1).upper().replace("_", " "):
            continue
        for _sev, finding, theme in extract_blocker_findings(text):
            if theme is None:
                out.append(Candidate(finding, "review", card, rnd))
    return out


def status_candidates(card: str, jobs_dir: str) -> List[Candidate]:
    """One candidate per aborted/failed round with a known cause."""
    out: List[Candidate] = []
    for rnd, path in _round_files(jobs_dir, card, "status"):
        cause = _cause_of_status(_read_text(path))
        if cause:
            out.append(Candidate(CAUSE_LESSONS[cause], "abort", card, rnd, cause=cause))
    return out


def note_lines(text: str) -> List[Tuple[str, str]]:
    """(source kind, text) for each explicit ``lesson:`` / ``Fix/rule:`` line in *text*."""
    out = []
    for m in _NOTE_LINE_RE.finditer(text or ""):
        kind = "human_note" if m.group(1).lower() == "lesson" else "fix_note"
        out.append((kind, m.group(2).strip()))
    return out


def note_candidates(card: str, rnd: int, tasks_dir: Optional[str], reports_dir: Optional[str],
                    inbox_dir: Optional[str]) -> List[Candidate]:
    """Explicit lesson / fix-rule notes on the card, in its reports, and in its inbox notes."""
    texts: List[str] = []
    if tasks_dir:
        texts.append(_read_text(os.path.join(tasks_dir, f"{card}.md")))
    if reports_dir and os.path.isdir(reports_dir):
        for path in sorted(glob.glob(os.path.join(glob.escape(reports_dir), f"*{glob.escape(card)}*"))):
            name = os.path.basename(path)
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(card)}(?![A-Za-z0-9])", name):
                texts.append(_read_text(path))
    processed = os.path.join(inbox_dir, "processed") if inbox_dir else None
    if processed and os.path.isdir(processed) and tasks_dir:
        from factory.inbox.schema import InboxError, load_decision
        for path in sorted(glob.glob(os.path.join(glob.escape(processed), "*"))):
            try:
                dec = load_decision(path, tasks_dir)
            except (InboxError, OSError, ValueError, yaml.YAMLError):
                continue
            note = dec.info.get("note", "")
            if card in set(dec.release) | set(dec.hold) | set(dec.priority) or card in note:
                texts.append(note)
    out: List[Candidate] = []
    for text in texts:
        for kind, line in note_lines(text):
            out.append(Candidate(line, kind, card, rnd))
    return out


# ── capture entry point ─────────────────────────────────────────────────

def _handoffs_dir(jobs_dir: str) -> str:
    return os.path.dirname(os.path.abspath(jobs_dir))


def _save_if_changed(path: str, data: Dict[str, Any], before: str) -> bool:
    if json.dumps(data, sort_keys=True) == before:
        return False
    _write_lessons(path, data)
    return True


def capture(card: str, rnd: int, jobs_dir: str, tasks_dir: Optional[str], state_dir: str,
            outcomes: Optional[Iterable[CardOutcome]] = None, auto_status: bool = False,
            reports_dir: Optional[str] = None, inbox_dir: Optional[str] = None,
            targets_config: Optional[str] = None, config_path: Optional[str] = None,
            now: Optional[datetime] = None) -> Dict[str, Any]:
    """Capture lessons for *card*, merge, prune, and (project store) auto-approve/retire.

    The caller checks the flag. Global auto-status stays with ``aggregate_lessons``, which the
    record-outcome hook runs right after this. Returns a summary (ids and counts only).
    """
    now = _now(now)
    if not valid_id(card):
        return {"skipped": "bad card id"}
    if is_class_p(card, tasks_dir):
        return {"skipped": "class-P card: nothing captured"}
    cfg = load_config(config_path)
    target = resolve_target_id(card, tasks_dir, targets_config)
    handoffs = _handoffs_dir(jobs_dir)
    reports_dir = reports_dir or os.path.join(handoffs, "reports")
    inbox_dir = inbox_dir or os.path.join(handoffs, "inbox")
    cands = (review_candidates(card, jobs_dir) + status_candidates(card, jobs_dir)
             + note_candidates(card, rnd, tasks_dir, reports_dir, inbox_dir))

    gpath = global_path(state_dir)
    gdata = load_lessons(gpath)
    gdata.setdefault("lessons", [])
    gbefore = json.dumps(gdata, sort_keys=True)
    ppath = project_path(state_dir, target) if target else None
    pdata = load_lessons(ppath) if ppath else {"lessons": []}
    pdata.pop("by_kind", None)
    pdata.setdefault("lessons", [])
    pdata["target"] = target
    pbefore = json.dumps(pdata, sort_keys=True) if ppath and os.path.exists(ppath) else ""

    captured: List[Dict[str, Any]] = []
    dropped = 0
    for cand in cands:
        text = clean_text(cand.text, cfg["max_text_chars"])
        if not text:
            dropped += 1
            continue
        level = "global" if cand.cause else classify_level(text, target)
        store = pdata["lessons"] if level == "project" else gdata["lessons"]
        change = add_candidate(store, cand, level, target, text, now)
        if change:
            captured.append(change)

    gaudit = merge_similar(gdata["lessons"], now) + prune_stale(gdata["lessons"], now, cfg["stale_days"])
    paudit = merge_similar(pdata["lessons"], now) + prune_stale(pdata["lessons"], now, cfg["stale_days"])
    if auto_status and ppath:
        paudit += apply_auto_status(pdata["lessons"], list(outcomes or []),
                                    os.path.join(state_dir, "decisions.jsonl"))

    _save_if_changed(gpath, gdata, gbefore)
    append_audit(os.path.join(state_dir, AUDIT_LOG_NAME), gaudit)
    if ppath and (pdata["lessons"] or pbefore):
        _save_if_changed(ppath, pdata, pbefore)
        append_audit(os.path.join(os.path.dirname(ppath), AUDIT_LOG_NAME), paudit)
    return {"card": card, "target": target, "captured": captured, "dropped_unsafe": dropped,
            "status_changes": len(gaudit) + len(paudit)}


# ── injection ───────────────────────────────────────────────────────────

@dataclass
class Selection:
    target: Optional[str]
    lessons: List[Dict[str, Any]]  # {"id", "level", "text", "tokens"}
    prompt: str
    token_count: int
    budget: int


def _rank_key(lesson: Dict[str, Any], card_tokens: set) -> Tuple[int, int, int, float]:
    ev = lesson.get("evidence") or {}
    try:
        count = int(ev.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    recent = max([t.timestamp() for t in (_parse_ts(lesson.get(k)) for k in ("updated", "created")) if t]
                 or [0.0])
    return (len(card_tokens & tokens_of(lesson.get("text", ""))), count,
            len(ev.get("source_cards") or []), recent)


def _approved(lessons: Iterable[Dict[str, Any]], level: str) -> List[Dict[str, Any]]:
    return [l for l in lessons if l.get("status") == "approved" and l.get("text")
            and level_of(l) == level and not is_unsafe(str(l["text"]))]


def format_prompt(target: Optional[str], project: List[str], general: List[str]) -> str:
    parts: List[str] = []
    if project:
        parts.append(f"## Lessons for {target}")
        parts.extend(f"- {t}" for t in project)
    if general:
        if parts:
            parts.append("")
        parts.append("## General lessons")
        parts.extend(f"- {t}" for t in general)
    return "\n".join(parts)


def select_for_prompt(card: str, state_dir: str, tasks_dir: Optional[str],
                      targets_config: Optional[str] = None, config_path: Optional[str] = None,
                      budget: Optional[int] = None) -> Selection:
    """Pick approved project lessons for the card's target, then global, within the budget."""
    cfg = load_config(config_path)
    budget = budget if budget is not None else cfg["token_budget"]
    target = resolve_target_id(card, tasks_dir, targets_config)
    card_text = _read_text(os.path.join(tasks_dir, f"{card}.md"))[:4000] if tasks_dir and valid_id(card) else ""
    card_tokens = tokens_of(card_text)
    project = _approved(load_lessons(project_path(state_dir, target)).get("lessons", []), "project") if target else []
    general = _approved(load_lessons(global_path(state_dir)).get("lessons", []), "global")
    project.sort(key=lambda l: _rank_key(l, card_tokens), reverse=True)
    general.sort(key=lambda l: _rank_key(l, card_tokens), reverse=True)

    chosen: Dict[str, List[Dict[str, Any]]] = {"project": [], "global": []}
    for level, pool in (("project", project), ("global", general)):
        for lesson in pool:
            if len(chosen["project"]) + len(chosen["global"]) >= cfg["max_lessons"]:
                break
            chosen[level].append(lesson)
            prompt = format_prompt(target, [l["text"] for l in chosen["project"]],
                                   [l["text"] for l in chosen["global"]])
            if estimate_tokens(prompt) > budget:
                chosen[level].pop()
    prompt = format_prompt(target, [l["text"] for l in chosen["project"]], [l["text"] for l in chosen["global"]])
    used = [{"id": str(l.get("id", "")), "level": level, "text": l["text"], "tokens": estimate_tokens(l["text"])}
            for level in ("project", "global") for l in chosen[level]]
    return Selection(target=target, lessons=used, prompt=prompt, token_count=estimate_tokens(prompt), budget=budget)


def mark_used(selection: Selection, state_dir: str, now: Optional[datetime] = None) -> None:
    """Set ``last_used`` on the injected lessons (so they do not age out while in use)."""
    stamp = _iso(_now(now))
    for level, path in (("global", global_path(state_dir)),
                        ("project", project_path(state_dir, selection.target) if selection.target else None)):
        ids = {l["id"] for l in selection.lessons if l["level"] == level}
        if not ids or not path:
            continue
        data = load_lessons(path)
        for lesson in data.get("lessons", []):
            if lesson.get("id") in ids:
                lesson["last_used"] = stamp
        _write_lessons(path, data)


def write_artifact(jobs_dir: str, card: str, rnd: int, selection: Selection,
                   now: Optional[datetime] = None) -> Optional[str]:
    """Write ``<jobs>/<card>.r<N>.lessons.json`` (mode, target, ids, levels, token count; no text)."""
    if not valid_id(card) or rnd < 1:
        return None
    path = os.path.join(jobs_dir, f"{card}.r{int(rnd)}.lessons.json")
    body = {
        "kind": "factory-lessons",
        "card": card,
        "round": int(rnd),
        "mode": "two-level",
        "target": selection.target,
        "ts": _iso(_now(now)),
        "budget_tokens": selection.budget,
        "token_count": selection.token_count,
        "lessons": [{"id": l["id"], "level": l["level"], "tokens": l["tokens"]} for l in selection.lessons],
    }
    os.makedirs(jobs_dir, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(body, f, indent=1)
    os.replace(tmp, path)
    return path
