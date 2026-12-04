"""Factory learning loop — card outcome history parser.

Parses handoffs/jobs/*.status, *.review.md, *.tests.log, and
state/learn/decisions.jsonl into per-card outcome records.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Set

from factory.flags import REPO_ROOT

_FINDING_RE = re.compile(
    r'(?:^|\n)\s*(?:\d+[\.\)]|[-*+])?\s*(?:\*{1,2})?(BLOCKING|MAJOR|MINOR)(?:\*{1,2})?\s*[:\u2013\u2014-]+\s*([^\n]+)',
)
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


def _extract_blocker_categories(text: str) -> List[str]:
    """Extract recognized blocker categories from review text."""
    matches = _FINDING_RE.findall(text)
    if not matches:
        return []

    # Only BLOCKING and MAJOR findings count as blockers (MINOR findings are not blockers)
    blocker_findings = [m[1] for m in matches if m[0] in ("BLOCKING", "MAJOR")]
    if not blocker_findings:
        return []

    categories: Set[str] = set()
    for finding in blocker_findings:
        finding_lower = finding.lower()
        for category, patterns in BLOCKER_THEMES:
            if any(re.search(pat, finding_lower) for pat in patterns):
                categories.add(category)
                break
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
