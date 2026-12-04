"""Factory learning loop — per-card memory across rounds.

Builds running card history from GitHub PR review comments (the source of truth),
falling back to jobs/<card>.rN.review.md when offline.
Regenerates state/learn/cards/<card>.md as a local cache.
Formats compact running memory capped at ~4k chars with open findings first.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from factory.flags import REPO_ROOT
from factory.learn.history import default_jobs_dir

_FINDING_LINE_RE = re.compile(
    r'(?:^|\n)\s*(?:\d+[\.\)]|[-*+])?\s*(?:\*{1,2})?(BLOCKING|MAJOR|MINOR)(?:\*{1,2})?\s*[:\u2013\u2014-]+\s*(?:`?([a-zA-Z0-9_\-\./]+:\d+)`?[:\s\u2013\u2014-]*)?([^\n]+)',
)
_PR_HEADER_RE = re.compile(
    r'\*\*(\w+)\s+review\s*\(factory\s+r(\d+),\s*engine=(\w+),\s*tests\s+rc=(\d+)\)\s*—\s*verdict:\s*([A-Za-z ]+)\*\*',
    re.IGNORECASE,
)
MAX_SUMMARY_CHARS = 4000


@dataclass
class Finding:
    """A finding tracked across rounds."""
    id: str
    round: int
    severity: str
    location: str
    description: str
    status: str = "open"  # open, fixed, disputed
    fixed_in_round: Optional[int] = None
    dispute_note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class RoundRecord:
    """Record of a single round's outcome."""
    round: int
    engine: str = "hermes"
    reviewer: str = "claude"
    verdict: str = "NONE"
    tests_summary: str = ""
    findings: List[Finding] = field(default_factory=list)


def _default_gh_runner(args: List[str]) -> str:
    """Execute gh command via subprocess."""
    res = subprocess.run(args, capture_output=True, text=True, timeout=15)
    if res.returncode != 0:
        raise RuntimeError(f"gh command failed rc={res.returncode}: {res.stderr}")
    return res.stdout


def _read_file_safe(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""


def _parse_findings_from_text(text: str, round_num: int) -> List[Finding]:
    """Extract findings from review markdown."""
    findings: List[Finding] = []
    matches = _FINDING_LINE_RE.findall(text)
    for idx, (sev, loc, desc) in enumerate(matches, start=1):
        fid = f"r{round_num}-f{idx}"
        loc_str = loc.strip() if loc else "general"
        desc_str = re.sub(r"[*_`]", "", desc.strip())
        findings.append(Finding(
            id=fid, round=round_num, severity=sev.upper(),
            location=loc_str, description=desc_str, status="open"
        ))
    return findings


def _evaluate_finding_in_review(fid: str, review_text: str) -> Optional[Tuple[str, str]]:
    """Check if review text explicitly resolves or disputes fid."""
    for raw_line in review_text.splitlines():
        line = raw_line.strip()
        line_lower = line.lower()
        if not re.search(rf"\b{re.escape(fid.lower())}\b", line_lower):
            continue
        m_disp = re.search(r"\b(?:dispute[ds]?|disagree[ds]?|won'?t\s*fix)\b[:\s-]*(.*)", line, re.IGNORECASE)
        if m_disp:
            return "disputed", m_disp.group(1).strip() or "disputed by reviewer"
        if re.search(r"\b(?:not\s+(?:fixed|resolved|addressed)|un-?fixed|still\s+(?:not\s+fixed|open)|open)\b", line_lower):
            return "open", ""
        if re.search(r"\b(?:fixed|addressed|resolved)\b", line_lower):
            return "fixed", ""
    return None


def _update_finding_resolutions(
    rounds: Dict[int, RoundRecord],
    findings_map: Dict[str, Finding],
    review_texts_by_round: Dict[int, str],
) -> None:
    """Analyze subsequent review text or approvals to mark findings fixed or disputed."""
    for fid, finding in findings_map.items():
        for r_num in sorted(rounds.keys()):
            if r_num <= finding.round:
                continue
            rev_text = review_texts_by_round.get(r_num, "")
            res = _evaluate_finding_in_review(fid, rev_text)
            if res:
                new_status, note = res
                finding.status = new_status
                if new_status == "disputed":
                    finding.dispute_note = note
                elif new_status == "fixed":
                    finding.fixed_in_round = r_num
            elif rounds[r_num].verdict == "APPROVE" and finding.status == "open":
                repeated = any(
                    f.location == finding.location and f.severity == finding.severity
                    for f in rounds[r_num].findings
                )
                if not repeated:
                    finding.status = "fixed"
                    finding.fixed_in_round = r_num


def _parse_pr_comments(comments_data: Any) -> Tuple[List[RoundRecord], List[Finding]]:
    """Parse round records and findings from GitHub PR comments JSON."""
    comments = comments_data if isinstance(comments_data, list) else comments_data.get("comments", [])
    rounds: Dict[int, RoundRecord] = {}
    all_findings: Dict[str, Finding] = {}
    review_texts: Dict[int, str] = {}

    for c in comments:
        body = c.get("body", "") if isinstance(c, dict) else str(c)
        m = _PR_HEADER_RE.search(body)
        if not m:
            continue
        reviewer = m.group(1).lower()
        r_num, engine, tests_rc = int(m.group(2)), m.group(3), int(m.group(4))
        verdict = m.group(5).strip().upper()
        findings = _parse_findings_from_text(body, r_num)

        rounds[r_num] = RoundRecord(
            round=r_num, engine=engine, reviewer=reviewer, verdict=verdict,
            tests_summary=f"rc={tests_rc}", findings=findings
        )
        review_texts[r_num] = body
        for f in findings:
            all_findings[f.id] = f

    _update_finding_resolutions(rounds, all_findings, review_texts)
    sorted_rounds = [rounds[r] for r in sorted(rounds.keys())]
    return sorted_rounds, list(all_findings.values())


def _parse_offline_jobs(jobs_dir: str, card: str) -> Tuple[List[RoundRecord], List[Finding]]:
    """Offline fallback: parse review, status, and test logs from jobs directory."""
    rounds: Dict[int, RoundRecord] = {}
    all_findings: Dict[str, Finding] = {}
    review_texts: Dict[int, str] = {}

    if not os.path.exists(jobs_dir):
        return [], []

    round_nums: Set[int] = {
        int(m.group(1))
        for fname in os.listdir(jobs_dir)
        for m in [re.match(rf"^{re.escape(card)}\.r(\d+)\.", fname)] if m
    }

    for r_num in sorted(round_nums):
        st = _read_file_safe(os.path.join(jobs_dir, f"{card}.r{r_num}.status"))
        t_text = _read_file_safe(os.path.join(jobs_dir, f"{card}.r{r_num}.tests.log"))
        rev_text = _read_file_safe(os.path.join(jobs_dir, f"{card}.r{r_num}.review.md"))

        m_eng = re.search(r"engine=(\w+)", st)
        m_v = re.search(r"(?<!\w)verdict=([A-Z_ ]+)", st)
        engine = m_eng.group(1) if m_eng else "hermes"
        verdict = m_v.group(1).strip() if m_v else "NONE"
        reviewer = "agy" if "agy review" in rev_text.lower() else "claude"
        if "review_route=local-advisory" in st:  # factory-121: advisory only, never a round verdict
            reviewer = "local-advisory"

        m_rev_v = re.search(r"VERDICT:\s*([A-Za-z ]+)", rev_text, re.IGNORECASE)
        if m_rev_v:
            verdict = m_rev_v.group(1).strip().upper()

        m_pass = re.search(r"(\d+)\s+passed", t_text)
        m_fail = re.search(r"(\d+)\s+failed", t_text)
        tests_sum = f"{m_pass.group(1) if m_pass else '0'} passed, {m_fail.group(1) if m_fail else '0'} failed" if t_text else ""

        findings = _parse_findings_from_text(rev_text, r_num) if rev_text else []
        if rev_text:
            review_texts[r_num] = rev_text

        rounds[r_num] = RoundRecord(
            round=r_num, engine=engine, reviewer=reviewer, verdict=verdict,
            tests_summary=tests_sum, findings=findings
        )
        for f in findings:
            all_findings[f.id] = f

    _update_finding_resolutions(rounds, all_findings, review_texts)
    sorted_rounds = [rounds[r] for r in sorted(rounds.keys())]
    return sorted_rounds, list(all_findings.values())


def format_card_memory(card: str, rounds: List[RoundRecord], findings: List[Finding]) -> str:
    """Format compact running card memory with open findings first, capped at ~4k chars."""
    open_findings = [f for f in findings if f.status in ("open", "disputed")]
    fixed_findings = [f for f in findings if f.status == "fixed"]

    lines: List[str] = [f"# Card Memory: {card}", "", "## Open / Actionable Findings"]
    if open_findings:
        for f in open_findings:
            disp = f" ({f.dispute_note})" if f.dispute_note else ""
            lines.append(f"- [{f.status}] [{f.id}] {f.severity} {f.location} — {f.description}{disp}")
        lines.append("")
        lines.append("> Reviewers: For each open finding above, explicitly confirm whether it is fixed or explain why not (e.g. `<id> fixed`, `<id> open: <reason>`, or `<id> disputed: <reason>`).")
    else:
        lines.append("None")
    lines.append("")

    lines.append("## Fixed Findings")
    if fixed_findings:
        for f in fixed_findings:
            f_round = f" (fixed in r{f.fixed_in_round})" if f.fixed_in_round else ""
            lines.append(f"- [fixed] [{f.id}] {f.severity} {f.location} — {f.description}{f_round}")
    else:
        lines.append("None")
    lines.append("")

    lines.append("## Round History")
    if rounds:
        for r in rounds:
            lines.append(
                f"- Round {r.round} | engine: {r.engine} | reviewer: {r.reviewer} | verdict: {r.verdict} | tests: {r.tests_summary or 'n/a'}"
            )
    else:
        lines.append("No rounds recorded.")

    full_text = "\n".join(lines)
    if len(full_text) <= MAX_SUMMARY_CHARS:
        return full_text

    idx_fixed = lines.index("## Fixed Findings")
    header_part = "\n".join(lines[:idx_fixed]) + "\n\n"
    remaining = MAX_SUMMARY_CHARS - len(header_part) - 100
    if remaining <= 0:
        return header_part[:MAX_SUMMARY_CHARS]

    fixed_and_hist = "\n".join(lines[idx_fixed:])
    return header_part + fixed_and_hist[:remaining] + "\n... [truncated to 4k cap]"


def format_pr_checklist(card: str, findings: List[Finding]) -> str:
    """Format checklist markdown for posting to GitHub PR."""
    lines = [f"### Card Memory Findings Checklist ({card})"]
    if not findings:
        lines.append("No findings recorded yet.")
        return "\n".join(lines)

    for f in findings:
        check = "x" if f.status == "fixed" else " "
        disp = f" (disputed: {f.dispute_note})" if f.dispute_note else f" ({f.status})"
        lines.append(f"- [{check}] `{f.id}` {f.severity} `{f.location}` — {f.description}{disp}")
    return "\n".join(lines)


def get_card_memory(
    card: str,
    jobs_dir: Optional[str] = None,
    state_dir: Optional[str] = None,
    gh_runner: Optional[Callable[[List[str]], str]] = None,
) -> str:
    """Build card memory from PR comments (or offline fallback) and update cache."""
    jobs_dir = jobs_dir or default_jobs_dir()
    state_dir = state_dir or os.path.join(REPO_ROOT, "state", "learn")
    cache_path = os.path.join(state_dir, "cards", f"{card}.md")

    runner = gh_runner or _default_gh_runner
    rounds: List[RoundRecord] = []
    findings: List[Finding] = []
    used_gh = False

    try:
        raw_json = runner(["gh", "pr", "view", f"card/{card}", "--json", "comments"])
        if raw_json and raw_json.strip():
            data = json.loads(raw_json)
            rounds, findings = _parse_pr_comments(data)
            if rounds:
                used_gh = True
    except Exception:
        used_gh = False

    if not used_gh or not rounds:
        rounds, findings = _parse_offline_jobs(jobs_dir, card)

    summary = format_card_memory(card, rounds, findings)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(cache_path)), exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as f:
            f.write(summary)
    except Exception:
        pass

    return summary


def post_pr_checklist(
    card: str,
    jobs_dir: Optional[str] = None,
    state_dir: Optional[str] = None,
    gh_runner: Optional[Callable[[List[str]], str]] = None,
    pr_url: Optional[str] = None,
) -> bool:
    """Post updated open/fixed findings checklist as a PR comment."""
    runner = gh_runner or _default_gh_runner
    jobs_dir = jobs_dir or default_jobs_dir()

    rounds: List[RoundRecord] = []
    findings: List[Finding] = []
    try:
        raw_json = runner(["gh", "pr", "view", pr_url or f"card/{card}", "--json", "comments"])
        if raw_json and raw_json.strip():
            data = json.loads(raw_json)
            rounds, findings = _parse_pr_comments(data)
    except Exception:
        rounds, findings = [], []

    if not rounds:
        rounds, findings = _parse_offline_jobs(jobs_dir, card)

    checklist_body = format_pr_checklist(card, findings)
    target = pr_url or f"card/{card}"
    try:
        runner(["gh", "pr", "comment", target, "--body", checklist_body])
        return True
    except Exception:
        return False
