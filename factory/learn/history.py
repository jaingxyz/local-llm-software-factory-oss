"""Factory learning loop — card outcome history parser.

Parses handoffs/jobs/*.status, *.review.md, *.tests.log, and
state/learn/decisions.jsonl into per-card outcome records.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from factory.flags import REPO_ROOT

_STATUS_FILE_RE = re.compile(r"^(.+?)\.r(\d+)\.status$")
_REVIEW_FILE_RE = re.compile(r"^(.+?)\.r(\d+)\.review\.md$")
_TESTS_FILE_RE = re.compile(r"^(.+?)\.r(\d+)\.tests\.log$")

def default_jobs_dir() -> str:
    repo_jobs = os.path.join(REPO_ROOT, "handoffs", "jobs")
    if os.path.isdir(repo_jobs):
        return repo_jobs
    return os.path.join(os.path.expanduser("~/.hermes"), "handoffs", "jobs")

def default_tasks_dir() -> str:
    repo_tasks = os.path.join(REPO_ROOT, "handoffs", "tasks")
    if os.path.isdir(repo_tasks):
        return repo_tasks
    return os.path.join(os.path.expanduser("~/.hermes"), "handoffs", "tasks")

# Recurring blocker themes to detect and categorize
BLOCKER_THEMES = [
    ("tests writing into real state", [r"real state", r"tmp_path", r"temp dir", r"leak.*state", r"tests? writing into"]),
    ("wrong arg order", [r"arg.*order", r"argument.*order", r"param.*order", r"signature mismatch"]),
    ("malformed scripts", [r"malformed.*script", r"shebang", r"bash syntax", r"unquoted.*arg"]),
    ("syntax error", [r"syntaxerror", r"syntax error", r"indentationerror", r"import error"]),
    ("missing flag check", [r"flag.*off", r"flag-off", r"flag.*no-op", r"disabled.*flag"]),
    ("class-P violation", [r"class-p", r"class p", r"refuse class-p"]),
]


@dataclass
class CardOutcome:
    """Outcome record for a single factory card."""
    card: str
    data_class: str = "class-O"
    card_kind: str = "general"
    keywords: List[str] = field(default_factory=list)
    files_touched: List[str] = field(default_factory=list)
    engine_per_round: Dict[int, str] = field(default_factory=dict)
    rounds_to_merge: Optional[int] = None
    empty_rounds: int = 0
    stalls: int = 0
    test_counts: Dict[str, Any] = field(default_factory=dict)
    claude_verdict: str = "NONE"
    blocker_categories: List[str] = field(default_factory=list)
    # factory-110: per-round Claude verdicts and blocker themes (round -> value),
    # used to attribute post-injection failures to a lesson's theme.
    round_verdicts: Dict[int, str] = field(default_factory=dict)
    round_blockers: Dict[int, List[str]] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _classify_card_kind(card: str, files_touched: List[str], keywords: List[str]) -> str:
    """Classify the card kind by inspecting files touched and keywords."""
    file_str = " ".join(files_touched).lower()
    kw_str = (card + " " + " ".join(keywords)).lower()

    if "factory/runner/" in file_str or "runner" in kw_str:
        return "runner"
    if "factory/learn/" in file_str or "learn" in kw_str:
        return "learn"
    if "factory/breaker/" in file_str or "breaker" in kw_str:
        return "breaker"
    if "factory/kanban/" in file_str or "kanban" in kw_str:
        return "kanban"
    if "factory/engine/" in file_str or "engine" in kw_str:
        return "engine"
    if "factory/s0/" in file_str or "s0" in kw_str:
        return "s0"
    if "tests/" in file_str or "test" in kw_str:
        return "tests"
    if "docs/" in file_str or "docs" in kw_str:
        return "docs"
    return "general"


def theme_of_finding(finding: str) -> Optional[str]:
    """Return the first BLOCKER_THEMES category whose patterns match *finding*, else None."""
    finding_lower = finding.lower()
    for category, patterns in BLOCKER_THEMES:
        if any(re.search(pat, finding_lower) for pat in patterns):
            return category
    return None


_LIST_MARKER = r"(?:\d+[\.)]|[-*+])"
_SEV = r"(BLOCKING|MAJOR|MINOR)"
_EMPH = r"(?:\*{1,2}|_{1,2})"
# A finding line: optional list marker, optional bold/italic, the severity word, then anything
# (a location such as `path:line`, a comma label, closing emphasis, a colon/dash, the text).
_FINDING_HEAD_RE = re.compile(
    r"^[ \t]*(?:" + _LIST_MARKER + r"[ \t]+)?(?P<open>" + _EMPH + r")?[ \t]*" + r"(?P<sev>" + _SEV + r")\b(?P<rest>.*)$"
)
_LISTED_RE = re.compile(r"^[ \t]*" + _LIST_MARKER + r"[ \t]+")
_BOLD_BEFORE_RE = re.compile(r"^[ \t]*(?:" + _LIST_MARKER + r"[ \t]+)?" + _EMPH + r"[ \t]*" + _SEV)
_SEP_AFTER_RE = re.compile(r"^[ \t]*" + _EMPH + r"?[ \t]*[:\u2013\u2014-]")
_SEPS = " \t*_:,;\u2013\u2014-"
# Sections that list earlier rounds' findings with their status (fixed / superseded). Their lines are
# not new findings. A "findings" heading or bold label is a recap when it mentions an earlier round or a
# status ("## Previous review findings", "### Prior findings (round 1)", "**Round-1 findings:**");
# "Findings", "New findings", "Findings this round" and "Findings (round 2)" are the current round's list.
_RECAP_WORDS_RE = re.compile(
    r"\b(?:prior(?!it)|previous|earlier|round[- ]\d+|r\d+|status|rechecked|what happened)\b"
    r"|(?<!un)(?<!not )(?<!yet )(?<!to be )(?<!must be )(?<!should be )\b(?:fixed|addressed|handled)\b",
    re.I,
)
_SECTION_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*)$")
_SECTION_LABEL_RE = re.compile(r"^[ \t]*(?:\*{2}|_{2})\s*([^*_\n]+?)\s*(?:\*{2}|_{2})\s*:?\s*$")
# A finding whose own bold label ends in a status word ("2. **MAJOR, empty leak test: fixed.** ...")
# recaps an earlier finding that was resolved; it is not a new finding. Same when the status word
# follows a separator after the label ("1. MAJOR, empty leak test – **fixed.** ...").
_RESOLVED_LABEL_RE = re.compile(
    r"[\u2013\u2014:;,(-]\s*(?:now\s+)?(?:fixed|resolved|addressed|superseded)\b[.!]?\s*(?:\*{2}|_{2})",
    re.I,
)
# "- BLOCKING issues: none", "**MAJOR findings:** None." are summaries, not findings.
_NONE_SUMMARY_RE = re.compile(
    r"^(?:(?:issues?|findings?|items?)\s*[:\u2013\u2014-]?\s*)?(?:none|0|no\s+(?:new\s+)?(?:issues?|findings?))\b[.!]?$",
    re.I,
)
# A tail that is only locations and short parentheticals ("`a.py:3`, `b.py:1` (added in c1)"),
# with no sentence of its own: the problem is in the following `- **Problem:**` bullet.
_LOCATION_ONLY_RE = re.compile(
    r"^(?:`[^`\n]+`|\([^)\n]{0,60}\)|\b[\w.-]+(?:/[\w.-]+)*\.[A-Za-z0-9]{1,6}(?::[\d,-]+)?"
    r"|[,;/ ]|\band\b)+$"
)
_PROBLEM_BULLET_RE = re.compile(r"^[ \t]+[-*+][ \t]+(?:\*{1,2})?Problem:?(?:\*{1,2})?:?\s*(.*)$", re.I)


def _recap_kind(title: str) -> Optional[bool]:
    """True if *title* names a prior-round recap section, False if it names a current findings
    section, None if it is not a findings section."""
    t = title.strip().strip(":").strip()
    if not re.search(r"\bfindings?\b", t, re.I):
        return None
    if re.fullmatch(r"(?:new |open |this round's |current )?findings(?: this round)?", t, re.I):
        return False
    if re.fullmatch(r"findings\s*\(round[- ]\d+\)", t, re.I):
        return False
    return bool(_RECAP_WORDS_RE.search(t))


def _problem_bullet(lines: List[str], i: int) -> Optional[str]:
    """Text of an indented ``- **Problem:** ...`` bullet right under a heading-only finding line."""
    for nxt in lines[i + 1:i + 8]:
        if not nxt.strip():
            continue
        m = _PROBLEM_BULLET_RE.match(nxt)
        return m.group(1).strip() if m else None
    return None


_EDGE_EMPH_LEAD_RE = re.compile(r"^(?:\*\*|__)(?=\S)")
_EDGE_EMPH_TRAIL_RE = re.compile(r"(?<=\S)(?:\*\*|__)$")


def _strip_emphasis(t: str) -> str:
    """Drop bold markers that wrap *t*. Markers inside the text (``__init__``, ``a ** b``) stay."""
    t = t.strip()
    while True:
        u = _EDGE_EMPH_TRAIL_RE.sub("", _EDGE_EMPH_LEAD_RE.sub("", t)).strip()
        if u == t:
            return t
        t = u


def extract_blocker_findings(text: str) -> List[Tuple[str, str, Optional[str]]]:
    """Return (severity, finding text, theme or None) for each BLOCKING/MAJOR finding.

    MINOR findings are not blockers and are left out. Shared by the theme counter below and
    the factory-172 lesson capture, so there is one review-finding parser.

    Recognized finding lines (with or without a list marker, bold or italic):
    ``1. **BLOCKING:** text``, ``1. **BLOCKING `path:line`** - text``, ``1. **MAJOR** `path` - text``,
    ``- MAJOR - text``. A severity word must be a list item, bold, or followed by a colon/dash, so
    prose that starts with the word is not a finding. A heading-only finding (location only, the
    problem in the next ``- **Problem:**`` bullet) takes that bullet's text. Lines inside a
    prior-round recap section (``### Prior-round findings``, ``## Round 1 findings``,
    ``**Round-1 findings:**``) and findings whose bold label ends in a status word (``- **MAJOR -
    fixed.**``) are skipped.
    """
    out: List[Tuple[str, str, Optional[str]]] = []
    lines = (text or "").split("\n")
    in_recap = False
    recap_level = 0  # heading level that opened the recap; 99 = a bold label opened it
    in_fence = False
    for i, line in enumerate(lines):
        if re.match(r"^[ \t]*(?:```|~~~)", line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        h = _SECTION_HEADING_RE.match(line)
        if h:
            level = len(h.group(1))
            kind = _recap_kind(h.group(2))
            if kind:
                in_recap, recap_level = True, level
            elif kind is False or recap_level == 99 or (in_recap and level <= recap_level):
                in_recap = False
            continue
        lab = _SECTION_LABEL_RE.match(line)
        if lab:
            kind = _recap_kind(lab.group(1))
            if kind:
                in_recap, recap_level = True, 99
                continue
            if kind is False:
                in_recap = False
        # A bold-label recap ends at the next unindented, non-list line (a new paragraph).
        if in_recap and recap_level == 99 and line.strip() and not _LISTED_RE.match(line) \
                and not re.match(r"^[ \t]+", line):
            in_recap = False
        if in_recap:
            continue
        m = _FINDING_HEAD_RE.match(line)
        if not m:
            continue
        rest = m.group("rest")
        if not (_LISTED_RE.match(line) or _BOLD_BEFORE_RE.match(line) or _SEP_AFTER_RE.match(rest)):
            continue
        # ``**BLOCKING: title** (loc)``: the bold span holds severity + title, so title and tail are
        # one sentence and are joined with a space instead of ": ".
        bold_had_sep = bool(re.match(r"^[ \t]*[:\u2013\u2014-]", rest))
        # Only the emphasis that opened before the severity word can close the bold label. A `**`/`__`
        # later in the text (inline bold, `__init__`, `__main__`) is part of the finding.
        opener = m.group("open") or ""
        body = rest
        if not opener:
            lead = re.match(r"^" + _EMPH, rest)
            if lead:
                opener, body = lead.group(0), rest[lead.end():]
        close = re.search(re.escape(opener), body) if opener else None
        if close and _RESOLVED_LABEL_RE.search(body[:close.end()]):
            continue
        # "1. MAJOR, empty leak test – **fixed.** ...": a status word in bold right after the label,
        # when nothing before the severity opened bold.
        if not opener:
            st = re.search(_EMPH + r"\s*(?:now\s+)?(?:fixed|resolved|addressed|superseded)\b", body, re.I)
            if st and re.search(r"[\u2013\u2014:;,(-]\s*$", body[:st.start()]):
                continue
        if close and close.start() > 0:
            label = body[:close.start()].strip(_SEPS)
            tail = body[close.end():].lstrip(_SEPS)
        elif close:
            label, tail = "", body[close.end():].lstrip(_SEPS)
        else:
            # no closing emphasis: old form "**MAJOR: text**" or "MAJOR: text"
            if _SEP_AFTER_RE.match(rest) or not body.strip(_SEPS):
                label, tail = "", body.lstrip(_SEPS)
            else:
                label, tail = body.strip(_SEPS), ""
        label = _strip_emphasis(label).strip(_SEPS)
        tail = tail.strip()
        if not tail or _LOCATION_ONLY_RE.match(tail):
            pb = _problem_bullet(lines, i)
            if pb:
                pb = _strip_emphasis(pb)
                tail = f"{tail}: {pb}" if tail else pb
        joiner = " " if bold_had_sep else ": "
        finding = f"{label}{joiner}{tail}" if label and tail else (label or tail)
        sev = m.group("sev")
        if _NONE_SUMMARY_RE.match(finding.strip()):
            continue
        if sev in ("BLOCKING", "MAJOR") and finding:
            out.append((sev, finding.strip(), theme_of_finding(finding)))
    return out


def _extract_blocker_categories(text: str) -> List[str]:
    """Extract recognized blocker categories from review text."""
    categories: Set[str] = {theme for _, _, theme in extract_blocker_findings(text) if theme}
    return sorted(categories)


def _parse_tests_log(content: str) -> Dict[str, int]:
    """Parse pytest output line into passed, failed, skipped, and total counts."""
    counts = {"passed": 0, "failed": 0, "skipped": 0, "total": 0}
    m_pass = re.search(r"(\d+)\s+passed", content)
    m_fail = re.search(r"(\d+)\s+failed", content)
    m_skip = re.search(r"(\d+)\s+skipped", content)
    if m_pass:
        counts["passed"] = int(m_pass.group(1))
    if m_fail:
        counts["failed"] = int(m_fail.group(1))
    if m_skip:
        counts["skipped"] = int(m_skip.group(1))
    counts["total"] = counts["passed"] + counts["failed"] + counts["skipped"]
    return counts


def parse_history(
    jobs_dir: Optional[str] = None,
    decisions_path: Optional[str] = None,
    tasks_dir: Optional[str] = None,
    state_dir: Optional[str] = None,
) -> Dict[str, CardOutcome]:
    """Parse job artifacts and decisions log into a map of card -> CardOutcome."""
    jobs_dir = jobs_dir or default_jobs_dir()
    state_dir = state_dir or os.path.join(REPO_ROOT, "state", "learn")
    decisions_path = decisions_path or os.path.join(state_dir, "decisions.jsonl")
    tasks_dir = tasks_dir or default_tasks_dir()

    cards: Dict[str, CardOutcome] = {}

    # 1. Read decisions.jsonl if present
    decisions_by_card: Dict[str, List[Dict[str, Any]]] = {}
    if os.path.exists(decisions_path):
        try:
            with open(decisions_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                        c = row.get("card")
                        if c:
                            decisions_by_card.setdefault(c, []).append(row)
                    except Exception:
                        pass
        except Exception:
            pass

    # Initialize records from decisions
    for card, rows in decisions_by_card.items():
        outcome = CardOutcome(card=card)
        for row in rows:
            dc = row.get("data_class")
            if dc:
                outcome.data_class = "class-P" if "p" in dc.lower() else "class-O"
            if row.get("row_type") == "outcome":
                verdict = row.get("claude_verdict", "NONE")
                if verdict and verdict != "NONE":
                    outcome.claude_verdict = verdict
                rounds = row.get("rounds", 0)
                if verdict == "APPROVE" and rounds > 0:
                    outcome.rounds_to_merge = rounds
            elif row.get("row_type") == "routing_decision":
                eng = row.get("engine")
                if eng:
                    # Default round 1 if not known
                    outcome.engine_per_round[1] = eng
        cards[card] = outcome

    # 2. Scan jobs_dir if present
    if os.path.exists(jobs_dir):
        files_by_card: Dict[str, Dict[str, List[str]]] = {}
        for fname in os.listdir(jobs_dir):
            m_stat = _STATUS_FILE_RE.match(fname)
            m_rev = _REVIEW_FILE_RE.match(fname)
            m_test = _TESTS_FILE_RE.match(fname)
            for m, category in [(m_stat, "status"), (m_rev, "review"), (m_test, "tests")]:
                if m:
                    c, r = m.group(1), int(m.group(2))
                    files_by_card.setdefault(c, {}).setdefault(category, []).append((r, fname))

        for card, categories in files_by_card.items():
            if card not in cards:
                cards[card] = CardOutcome(card=card)
            outcome = cards[card]

            # Parse status files
            for r, fname in sorted(categories.get("status", []), key=lambda x: x[0]):
                path = os.path.join(jobs_dir, fname)
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        text = f.read()
                    # Engine extraction
                    m_eng = re.search(r"engine=(\w+)", text)
                    if m_eng:
                        outcome.engine_per_round[r] = m_eng.group(1)
                    # Empty round
                    if "empty round" in text:
                        outcome.empty_rounds += 1
                    # Stalls
                    if "stalled" in text or "watchdog-timeout" in text:
                        outcome.stalls += 1
                    # Verdict
                    m_v = re.search(r"(?<!\w)verdict=([A-Z_ ]+)", text)
                    if m_v:
                        v = m_v.group(1).strip()
                        outcome.claude_verdict = v
                        outcome.round_verdicts[r] = v
                        if v == "APPROVE":
                            outcome.rounds_to_merge = r
                except Exception:
                    pass

            # Parse review files
            for r, fname in sorted(categories.get("review", []), key=lambda x: x[0]):
                path = os.path.join(jobs_dir, fname)
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        content = f.read()
                    # Verdict in review
                    m_v = re.search(r"VERDICT:\s*([A-Za-z ]+)", content, re.IGNORECASE)
                    if m_v:
                        v = m_v.group(1).strip().upper()
                        if "APPROVE" in v:
                            outcome.claude_verdict = "APPROVE"
                            outcome.rounds_to_merge = r
                            outcome.round_verdicts[r] = "APPROVE"
                        elif "CHANGES REQUESTED" in v:
                            outcome.claude_verdict = "CHANGES REQUESTED"
                            outcome.round_verdicts[r] = "CHANGES REQUESTED"
                    # Blocker categories
                    cats = _extract_blocker_categories(content)
                    if cats:
                        outcome.round_blockers[r] = list(cats)
                    for cat in cats:
                        if cat not in outcome.blocker_categories:
                            outcome.blocker_categories.append(cat)
                except Exception:
                    pass

            # Parse tests log
            for r, fname in sorted(categories.get("tests", []), key=lambda x: x[0]):
                path = os.path.join(jobs_dir, fname)
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        counts = _parse_tests_log(f.read())
                    outcome.test_counts[f"r{r}"] = counts
                except Exception:
                    pass

    # 3. Enhance with task spec if available
    for card, outcome in cards.items():
        task_file = os.path.join(tasks_dir, f"{card}.md")
        files_touched: List[str] = []
        keywords: List[str] = []
        if os.path.exists(task_file):
            try:
                with open(task_file, "r", encoding="utf-8") as f:
                    task_text = f.read()
                # Files touched
                m_files = re.search(r"Files(?:\s*\(.*?\))?:\s*([^\n]+)", task_text)
                if m_files:
                    for part in m_files.group(1).split(","):
                        cand = part.strip().split()[0].rstrip(",)")
                        if "/" in cand or cand.endswith(".py") or cand.endswith(".md"):
                            files_touched.append(cand)
                # Class P in task file
                if re.search(r"Data class:\s*P\b", task_text, re.IGNORECASE):
                    outcome.data_class = "class-P"
                # Keywords
                for w in re.findall(r"[A-Za-z0-9_-]{3,}", task_text[:500]):
                    if w.lower() not in keywords:
                        keywords.append(w.lower())
            except Exception:
                pass
        outcome.files_touched = files_touched
        outcome.keywords = keywords
        outcome.card_kind = _classify_card_kind(card, files_touched, keywords)

    return cards
