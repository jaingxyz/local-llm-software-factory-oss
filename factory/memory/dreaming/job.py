"""factory.memory.dreaming — nightly local "dreaming" job.

Consolidates the external personal KB + exports the review->fix dataset.
Opt-in and owned by the Hermes/personal-agent side; not a factory-job
dependency (factory build/ship runs with builtin memory, factory-56a).

Design:
  - Personal memory is class P: the only model call goes to the endpoint the
    model registry resolves for class P (``resolve_for_engine(data_class="P",
    loopback_only=True)``).  A non-loopback endpoint refuses the run; $0.
  - Idle gate = the orchestrator tick's own checks
    (``factory.kanban.orchestrator.is_local_agent_running`` +
    ``get_active_cron_names``) plus the round status files in
    ``$HERMES_HOME/handoffs/jobs``.  Fails closed; never kills anything.
  - Every KB write (episodic memories, policy/fact lessons, merges,
    supersedes, delete requests) goes through ``KBServer`` — the single
    writer — with provenance (source, card, round, model; timestamp and
    author are stamped by the server).  Deletes only ever go to the KB
    approval queue (``KBServer.request_delete``).
  - Reports and the dataset live under the KB root, never in this repo.

  - Review->fix pairs (factory-41): review round N + the fix of round N+1
    (``.pr.diff`` file, else git commits of ``card/<card>``, else the PR
    diff via read-only ``gh``), privacy-filtered, code cards of this repo
    only, deduped by a pair-id + content-hash ledger.

Public API:
    DreamingJob(kb_root, flags_path, jobs_dir, ...).run() -> DreamingReport
    DreamingJob(...).backfill() -> DreamingReport   (dataset only, all history)
    python -m factory.memory.dreaming.job [--backfill] [--no-gh]
"""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple
from zoneinfo import ZoneInfo

from factory import external_names
from factory.flags import REPO_ROOT
from factory.kb.skill_scan import CLASS_P_DATA_INDICATORS, IGNORE_LINE_RE

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_ROOT = external_names.DEFAULT_KB_ROOT  # external KB directory
LA_TZ = ZoneInfo("America/Los_Angeles")
REPORTS_DIR = "reports"
DATASETS_DIR = "datasets"
STATE_FILE = "dreaming-state.json"          # under reports/
MANIFEST_FILE = "manifest.json"             # under datasets/
LEDGER_FILE = "exported-pairs.txt"          # under datasets/
AUTHOR = "dreaming"
LESSON_TYPES = ("policy", "fact")
SIMILARITY_MERGE = 0.8                      # difflib ratio => merge
DEFAULT_WINDOW = timedelta(hours=24)
MAX_INPUT_CHARS = 12000

# <card>.r<N>.review.md, e.g. factory-37-memory-dreaming.r4.review.md
_REVIEW_RE = re.compile(r"^(?P<card>.+)\.r(?P<round>\d+)\.review\.md$")

# Privacy filter (class P).  A pair whose review or fix matches any of these
# is dropped, never written; only per-category counts are logged.
#
# The class-P data patterns (labelled identifiers / credentials / financial
# data, bare emails and phone numbers) are the factory's existing guards in
# factory.kb.skill_scan.  Lines that are commit trailers or noreply
# addresses (``Co-Authored-By: ... <noreply@...>``) are ignored, as there.
# The skill_scan *location* marker (any mention of the KB directory) is not
# reused: factory reviews routinely name the KB path; only paths into KB
# *content* count.
_PRIVACY_PATTERNS: List[Tuple[str, re.Pattern]] = (
    [("class_p", re.compile(p, re.IGNORECASE)) for p in CLASS_P_DATA_INDICATORS]
    + [
        ("address", re.compile(
            r"\b\d{1,5}\s+[A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)*\s+"
            r"(?:St|Street|Ave|Avenue|Blvd|Boulevard|Dr|Drive|Rd|Road|Ln|Lane|"
            r"Way|Circle|Court|Place|Pl|Ct)\b")),
        # Secrets: token values, not variable names.
        ("secret", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}")),
        ("secret", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}")),
        ("secret", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),        # sk-…, sk-proj-…, sk-ant-…
        ("secret", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
        ("secret", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
        ("secret", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
        ("secret", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
        # Personal dirs (absolute or ~) and paths into KB directory content.
        ("personal_path", re.compile(
            r"(?:/Users/[^/\s]+|~)/Library/(?:Mail|Messages|Keychains"
            r"|Application Support/(?:WhatsApp|AddressBook))\b")),
        ("personal_path", re.compile(r"(?:/Users/[^/\s]+|~)/(?:Contacts|WhatsApp)\b")),
        ("personal_path", re.compile(
            re.escape(external_names.KB_DIRNAME) + r"/(?:preference|episodic|fact|policy|trace|approval_queue)/[^\s/]+")),
    ]
)

# Labelled class-P patterns (``key: value``) and the bare email pattern get
# narrow code-aware exemptions (see _is_false_positive) so ordinary code
# diffs are not dropped; secrets, phones and paths have none.
_LABELLED_PATTERNS = frozenset(p for p in CLASS_P_DATA_INDICATORS if p.endswith(r"[:=]\s*\S"))
_EMAIL_PATTERN = next(p for p in CLASS_P_DATA_INDICATORS if "@" in p)
_CODE_VALUE_RE = re.compile(
    r"(?:(?:None|null|True|False|str|int|float|bool|bytes|dict|list|Any|Optional|Path)\b"
    r"(?!\s*[\w\"'])"
    r"|[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\s*(?:[(\[]|\.[A-Za-z_]))")
_RESERVED_EMAIL_RE = re.compile(
    r"@(?:[\w-]+\.)*(?:example\.(?:com|org|net)|example|test|invalid|localhost)$",
    re.IGNORECASE)

# Optional local list of private terms (contact / vault names), one per line.
# Lives with the KB (class P), never in this repo.
PRIVATE_TERMS_FILE = "privacy/private-terms.txt"   # under the KB root

# Card eligibility: only code cards of these repos feed the dataset.  The
# repo comes from the ``Repo:`` header of the card's round prompt.
DATASET_REPOS = ("local-llm-software-factory",)
_PROMPT_REPO_RE = re.compile(r"^Repo:\s*(?P<repo>[\w-]+(?:\.[\w-]+)*)", re.MULTILINE)
_VERDICT_RE = re.compile(r"VERDICT:\s*\**\s*(?P<verdict>[A-Z][A-Z ]+)")
_MERGE_RE = re.compile(r"^Merge pull request #\d+ from [^/\s]+/card/(?P<card>\S+)$")
_GH_SLUG_RE = re.compile(r"github\.com[:/](?P<slug>[^/\s]+/[^/\s]+?)(?:\.git)?/?$")

Runner = Callable[[List[str]], Any]
LLM = Callable[[List[Dict[str, str]]], str]


def hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"))


def default_jobs_dir() -> Path:
    return hermes_home() / "handoffs" / "jobs"


# ---------------------------------------------------------------------------
# Idle gate
# ---------------------------------------------------------------------------

def busy_reasons(
    runner: Optional[Runner] = None,
    jobs_dir: Optional[Path] = None,
) -> List[str]:
    """Return why the machine is busy (empty list == idle).

    Same checks the orchestrator tick makes before starting a round:
    a running factory-job.sh / strands_session.py / hermes chat / agy
    process, any scheduled ``fj-`` cron, plus a running round status file.
    Fails closed: a failing check counts as busy.
    """
    from factory.kanban.orchestrator import (
        get_active_cron_names,
        is_local_agent_running,
    )

    reasons: List[str] = []
    if is_local_agent_running(runner=runner):
        reasons.append("local agent process running")
    crons = get_active_cron_names(runner=runner)
    if crons is None:
        reasons.append("hermes cron list failed")
    else:
        fj = sorted(c for c in crons if c.startswith("fj-"))
        if fj:
            reasons.append(f"fj- cron scheduled: {', '.join(fj)}")
    jdir = jobs_dir if jobs_dir is not None else default_jobs_dir()
    if jdir.is_dir():
        for status_file in sorted(jdir.glob("*.status")):
            try:
                st = status_file.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if st.startswith(("running", "started", "failed engine=")):
                reasons.append(f"round lock: {status_file.name}")
    return reasons


def is_idle(runner: Optional[Runner] = None, jobs_dir: Optional[Path] = None) -> bool:
    return not busy_reasons(runner=runner, jobs_dir=jobs_dir)


# ---------------------------------------------------------------------------
# Local endpoint (class P)
# ---------------------------------------------------------------------------

def resolve_local_endpoint(
    flags_path: str | None = None,
    config_path: str | None = None,
):
    """Resolve the class-P endpoint; raises NonLocalEndpointError if not loopback."""
    from factory.model.registry import resolve_for_engine
    kwargs: Dict[str, Any] = {}
    if flags_path:
        kwargs["flags_path"] = flags_path
    if config_path:
        kwargs["config_path"] = config_path
    return resolve_for_engine(data_class="P", loopback_only=True, **kwargs)


def is_local_endpoint(flags_path: str | None = None, config_path: str | None = None) -> bool:
    """True only when the resolved endpoint's host is loopback (and marked local)."""
    try:
        resolve_local_endpoint(flags_path=flags_path, config_path=config_path)
    except Exception as exc:
        logger.warning("dreaming: endpoint refused: %s", exc)
        return False
    return True


def qwen_llm(endpoint, timeout: float = 600.0) -> LLM:
    """Return an LLM callable bound to the (already verified local) endpoint."""
    client = endpoint.client(timeout=timeout)

    def _call(messages: List[Dict[str, str]]) -> str:
        resp = client.chat(messages=messages, temperature=0.2)
        return resp["choices"][0]["message"]["content"] or ""

    return _call


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

@dataclass
class DreamingReport:
    date: str  # YYYY-MM-DD (America/Los_Angeles)
    added: int = 0
    merged: int = 0
    superseded: int = 0
    queued_deletes: int = 0
    deduped: int = 0
    skipped: bool = False
    skipped_reason: str = ""
    dataset_path: str = ""
    dataset_count: int = 0
    cumulative_new: int = 0
    privacy_dropped: int = 0
    ineligible: int = 0
    backfill: bool = False
    model: str = ""
    details: List[str] = field(default_factory=list)

    def summary(self) -> str:
        if self.skipped:
            return f"Dreaming {self.date}: SKIPPED — {self.skipped_reason}"
        parts = [
            f"Dreaming {self.date}: added={self.added} merged={self.merged} "
            f"superseded={self.superseded} queued_deletes={self.queued_deletes} "
            f"deduped={self.deduped}",
        ]
        if self.backfill:
            parts = [f"Dreaming backfill {self.date}:"]
        if self.dataset_path:
            parts.append(
                f"dataset={self.dataset_path} count={self.dataset_count} "
                f"cumulative_new={self.cumulative_new} "
                f"privacy_dropped={self.privacy_dropped} ineligible={self.ineligible}"
            )
        return " ".join(parts)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _content_hash(content: str) -> str:
    return hashlib.sha256(_normalize(content).encode("utf-8")).hexdigest()[:16]


def _normalize(text: str) -> str:
    return " ".join((text or "").lower().split())


def _slug(text: str, limit: int = 60) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    s = re.sub(r"_v\d+$", "", s[:limit].strip("-"))
    return s or "entry"


def _base_name(stem: str) -> str:
    m = re.match(r"^(.+)_v\d+$", stem)
    return m.group(1) if m else stem


def _similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, _normalize(a), _normalize(b)).ratio()


def _merge_text(old: str, new: str) -> str:
    """Union of lines, old first, without repeating a line already present."""
    seen = set()
    out: List[str] = []
    for line in (old.strip().splitlines() + new.strip().splitlines()):
        key = _normalize(line)
        if key and key in seen:
            continue
        seen.add(key)
        out.append(line)
    return "\n".join(out).strip()


def _dedupe_lessons(lessons: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """Drop exact (normalized) duplicates within one night's batch."""
    seen: Dict[Tuple[str, str], Dict[str, Any]] = {}
    dropped = 0
    for lesson in lessons:
        key = (lesson["type"], _content_hash(lesson["content"]))
        if key in seen:
            dropped += 1
            continue
        seen[key] = lesson
    return list(seen.values()), dropped


def _parse_llm_json(text: str) -> Dict[str, Any]:
    """Pull the first JSON object out of a model reply (tolerates ``` fences)."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in model reply")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("model reply is not a JSON object")
    return data


def _assert_outside_repo(path: Path) -> None:
    """Refuse any dataset/report path inside this factory repo."""
    repo = Path(REPO_ROOT).resolve()
    try:
        path.resolve().relative_to(repo)
    except ValueError:
        return
    raise ValueError(f"refusing to write {path} inside the factory repo {repo}")


_DISTILL_SYSTEM = (
    "You consolidate an engineering agent's memory. Read one code review of a "
    "factory card round (and the fix that followed, if any). Reply with ONLY a "
    "JSON object: {\"episode\": \"2-4 sentence summary of what happened on this "
    "card/round\", \"lessons\": [{\"type\": \"policy\"|\"fact\", \"name\": "
    "\"short-kebab-name\", \"content\": \"one reusable lesson\", "
    "\"supersedes\": \"name of an existing lesson this makes outdated, or empty\"}], "
    "\"obsolete\": [{\"type\": \"policy\"|\"fact\", \"name\": \"existing lesson "
    "that is now wrong\", \"reason\": \"why\"}]}. Lessons must be general, not "
    "card-specific trivia. Use at most 5 lessons."
)


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

@dataclass
class RoundInput:
    card: str
    round: int
    review_path: Path
    review: str
    fix: str = ""
    fix_source: str = ""
    notes: str = ""
    approved: bool = False   # review verdict is APPROVE
    repo: str = ""           # ``Repo:`` header of the card's round prompt

    @property
    def pair_id(self) -> str:
        return f"{self.card}.r{self.round}"


def _read_capped(path: Path, tail: bool = False) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if len(text) <= MAX_INPUT_CHARS:
        return text
    return text[-MAX_INPUT_CHARS:] if tail else text[:MAX_INPUT_CHARS]


def _run(cmd: List[str], runner: Optional[Runner], timeout: int = 60) -> Optional[str]:
    """stdout of *cmd* (via *runner* in tests), or None on any failure."""
    try:
        if runner is not None:
            res = runner(cmd)
        else:
            res = subprocess.run(cmd, capture_output=True, text=True, check=False,
                                 timeout=timeout)
    except Exception:
        return None
    if getattr(res, "returncode", 1) != 0:
        return None
    return getattr(res, "stdout", "") or ""


def _is_approval(review: str) -> bool:
    """True when the review's last ``VERDICT:`` line approves."""
    verdicts = _VERDICT_RE.findall(review or "")
    return bool(verdicts) and "APPROVE" in verdicts[-1] and "CHANGES" not in verdicts[-1]


def _card_repo(jobs_dir: Path, card: str, rnd: int) -> str:
    """Repo named by the card's round prompt (``Repo: <name>``), or ''."""
    prompts = [jobs_dir / f"{card}.r{rnd}.prompt"] + sorted(jobs_dir.glob(f"{card}.r*.prompt"))
    for p in prompts:
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                head = f.read(4096)
        except OSError:
            continue
        m = _PROMPT_REPO_RE.search(head)
        if m:
            return m.group("repo")
    return ""


@dataclass
class _Commit:
    sha: str
    parents: List[str]
    time: float
    subject: str


class _GitIndex:
    """Commit graph of *repo*, read once per run (``git log --all`` without
    patches + ``git for-each-ref``), so per-review lookups and window checks
    need no git calls.  Patches are fetched only for pairs that are kept."""

    def __init__(self, repo: Path, runner: Optional[Runner]) -> None:
        self.repo, self.runner = repo, runner
        self.commits: Dict[str, _Commit] = {}
        self.refs: Dict[str, str] = {}
        self._card_cache: Dict[str, List[_Commit]] = {}
        self._main_anc: Optional[set] = None
        out = _run(["git", "-C", str(repo), "log", "--all",
                    "--format=%H%x1f%P%x1f%ct%x1f%s"], runner)
        for line in (out or "").splitlines():
            parts = line.split("\x1f")
            if len(parts) != 4:
                continue
            try:
                self.commits[parts[0]] = _Commit(parts[0], parts[1].split(),
                                                 float(parts[2]), parts[3])
            except ValueError:
                continue
        out = _run(["git", "-C", str(repo), "for-each-ref",
                    "--format=%(refname)%09%(objectname)", "refs/heads/"], runner)
        for line in (out or "").splitlines():
            name, _, sha = line.partition("\t")
            if sha:
                self.refs[name] = sha.strip()

    def _ancestors(self, sha: str) -> set:
        seen: set = set()
        stack = [sha]
        while stack:
            s = stack.pop()
            if s in seen or s not in self.commits:
                continue
            seen.add(s)
            stack.extend(self.commits[s].parents)
        return seen

    def card_commits(self, card: str) -> List[_Commit]:
        """Non-merge commits of ``card/<card>``: each PR merge's ``M^1..M^2``,
        the local branch's commits not on main, and ``<card> rN:`` subjects."""
        if card in self._card_cache:
            return self._card_cache[card]
        shas: set = set()
        auto = re.compile(rf"^{re.escape(card)} r\d+:")
        for c in self.commits.values():
            m = _MERGE_RE.match(c.subject)
            if m and m.group("card") == card and len(c.parents) >= 2:
                shas |= self._ancestors(c.parents[1]) - self._ancestors(c.parents[0])
            elif auto.match(c.subject):
                shas.add(c.sha)
        tip = self.refs.get(f"refs/heads/card/{card}")
        main = self.refs.get("refs/heads/main")
        if tip and main:
            if self._main_anc is None:
                self._main_anc = self._ancestors(main)
            shas |= self._ancestors(tip) - self._main_anc
        out = sorted((self.commits[s] for s in shas if len(self.commits[s].parents) <= 1),
                     key=lambda c: c.time)
        self._card_cache[card] = out
        return out

    def fix_commits(self, card: str, fix_round: int, after: float, before: float) -> List[_Commit]:
        """Commits that fixed review ``fix_round - 1``: the ``<card> r<N+1>:``
        auto-commit plus card-branch commits made after that review and up to
        the next one (other rounds' auto-commits excluded)."""
        own = f"{card} r{fix_round}:"
        other = re.compile(rf"^{re.escape(card)} r\d+:")
        return [c for c in self.card_commits(card)
                if c.subject.startswith(own)
                or (after < c.time <= before and not other.match(c.subject))]

    def patch(self, commits: List[_Commit]) -> str:
        if not commits:
            return ""
        out = _run(["git", "-C", str(self.repo), "show", "--no-color",
                    "--format=commit %H%n%s"] + [c.sha for c in commits], self.runner)
        return (out or "")[:MAX_INPUT_CHARS]

    def github_slug(self) -> str:
        out = _run(["git", "-C", str(self.repo), "remote", "get-url", "origin"], self.runner)
        m = _GH_SLUG_RE.search((out or "").strip())
        return m.group("slug") if m else ""


class _GhIndex:
    """Read-only GitHub PR lookup: one ``gh pr list`` per run, matched on the
    ``card/<card>`` head branch; ``gh pr diff`` only for kept pairs."""

    def __init__(self, slug: str, runner: Optional[Runner]) -> None:
        self.slug, self.runner = slug, runner
        self.by_branch: Dict[str, Dict[str, Any]] = {}
        if not slug:
            return
        out = _run(["gh", "pr", "list", "--repo", slug, "--state", "all", "--limit", "500",
                    "--json", "number,headRefName,updatedAt,mergedAt"], runner)
        try:
            prs = json.loads(out or "[]")
        except ValueError:
            prs = []
        for pr in prs if isinstance(prs, list) else []:
            branch = str(pr.get("headRefName") or "")
            prev = self.by_branch.get(branch)
            if branch.startswith("card/") and (prev is None or pr.get("number", 0) > prev.get("number", 0)):
                self.by_branch[branch] = pr

    def pr_for(self, card: str) -> Optional[Dict[str, Any]]:
        return self.by_branch.get(f"card/{card}")

    @staticmethod
    def merged_time(pr: Dict[str, Any]) -> Optional[float]:
        """Merge time, or None for an open / closed-unmerged PR.  ``updatedAt``
        is never used: posting a review comment bumps it, and an unmerged PR's
        diff is the code under review, not a fix."""
        try:
            return datetime.fromisoformat(str(pr["mergedAt"]).replace("Z", "+00:00")).timestamp()
        except (KeyError, TypeError, ValueError):
            return None

    def diff(self, pr: Dict[str, Any]) -> str:
        out = _run(["gh", "pr", "diff", str(pr.get("number")), "--repo", self.slug], self.runner)
        return (out or "")[:MAX_INPUT_CHARS]


def collect_inputs(
    jobs_dir: Path,
    since: datetime,
    until: datetime,
    repo_dir: Optional[Path] = None,
    runner: Optional[Runner] = None,
    backfill: bool = False,
    use_gh: bool = True,
) -> List[RoundInput]:
    """Review rounds whose review or fix landed in [since, until).

    Review: ``<card>.r<N>.review.md`` (``.review.md.claude`` when the .md is
    missing).  Fix of round N+1, first found of:
      1. ``<card>.r<N+1>.pr.diff`` (or the legacy ``<card>.r<N+1>.diff``);
      2. git in *repo_dir*: the ``<card> r<N+1>:`` auto-commit plus the
         ``card/<card>`` branch / PR-merge commits made between review N and
         review N+1;
      3. the card's GitHub PR diff via ``gh`` (read-only; only for the
         card's latest unfixed round, since it covers the whole PR).
    Approvals get no git/gh lookup.  Notes: tail of ``<card>.r<N>.log``.

    The window is keyed on the newest of the review and fix times, and is
    checked from cheap sources (file mtimes, one git index, one gh list)
    before any patch or PR diff is read.  *backfill* ignores the window.
    Reviews without a fix are still returned (the memory distill uses
    them); the dataset export skips them.
    """
    if not jobs_dir.is_dir():
        return []
    lo, hi = since.timestamp(), until.timestamp()

    reviews: Dict[Tuple[str, int], Path] = {}
    for rp in sorted(jobs_dir.glob("*.review.md")) + sorted(jobs_dir.glob("*.review.md.claude")):
        m = _REVIEW_RE.match(rp.name.removesuffix(".claude"))
        if m:
            reviews.setdefault((m.group("card"), int(m.group("round"))), rp)

    def mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    git: Optional[_GitIndex] = None
    gh: Optional[_GhIndex] = None
    # (item, times, fix_file, commits, wants_gh)
    rows: List[Tuple[RoundInput, List[float], Optional[Path], List[_Commit], bool]] = []
    for (card, rnd), review_path in sorted(reviews.items()):
        review = _read_capped(review_path)
        if not review:
            continue
        item = RoundInput(
            card=card, round=rnd, review_path=review_path, review=review,
            notes=_read_capped(jobs_dir / f"{card}.r{rnd}.log", tail=True),
            approved=_is_approval(review), repo=_card_repo(jobs_dir, card, rnd),
        )
        t_review = mtime(review_path)
        times = [t_review]
        fix_file = next((p for p in (jobs_dir / f"{card}.r{rnd + 1}.pr.diff",
                                     jobs_dir / f"{card}.r{rnd + 1}.diff") if p.exists()), None)
        commits: List[_Commit] = []
        if fix_file is not None:
            times.append(mtime(fix_file))
            item.fix_source = str(fix_file)
        elif not item.approved and repo_dir is not None:
            if git is None:
                git = _GitIndex(repo_dir, runner)
            nxt = min((mtime(p) for (c, r), p in reviews.items() if c == card and r > rnd),
                      default=float("inf"))
            commits = git.fix_commits(card, rnd + 1, t_review, nxt)
            if commits:
                times.append(max(c.time for c in commits))
                item.fix_source = f"git:{card} r{rnd + 1}"
        wants_gh = (not item.fix_source and not item.approved
                    and repo_dir is not None and use_gh)
        rows.append((item, times, fix_file, commits, wants_gh))

    # gh: only the latest unfixed round per card (the PR diff is cumulative).
    latest_gh: Dict[str, int] = {}
    for item, _, _, _, wants_gh in rows:
        if wants_gh:
            latest_gh[item.card] = max(latest_gh.get(item.card, -1), item.round)
    prs: Dict[str, Dict[str, Any]] = {}
    if latest_gh:
        if git is None:
            git = _GitIndex(repo_dir, runner)
        gh = _GhIndex(git.github_slug(), runner)
        for item, times, _, _, wants_gh in rows:
            pr = gh.pr_for(item.card) if wants_gh and latest_gh[item.card] == item.round else None
            t = gh.merged_time(pr) if pr is not None else None
            # Only a PR merged after the review can hold its fix.
            if pr is not None and t is not None and t > times[0]:
                prs[item.pair_id] = pr
                times.append(t)
                item.fix_source = f"gh:{gh.slug}#{pr.get('number')}"

    out: List[RoundInput] = []
    for item, times, fix_file, commits, _ in rows:
        if not backfill and not (lo <= max(times) < hi):
            continue
        if fix_file is not None:
            item.fix = _read_capped(fix_file)
        elif commits and git is not None:
            item.fix = git.patch(commits)
        elif item.pair_id in prs and gh is not None:
            item.fix = gh.diff(prs[item.pair_id])
            # The PR diff equal to round N's own diff is the reviewed code.
            reviewed = _read_capped(jobs_dir / f"{item.card}.r{item.round}.pr.diff")
            if reviewed and _normalize(reviewed) == _normalize(item.fix):
                item.fix = ""
        if not item.fix:
            item.fix_source = ""
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# Dataset export
# ---------------------------------------------------------------------------

def _load_private_terms(kb_root: Path) -> List[re.Pattern]:
    try:
        lines = (Path(kb_root) / PRIVATE_TERMS_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [re.compile(rf"(?<!\w){re.escape(t.strip())}(?!\w)", re.IGNORECASE)
            for t in lines if t.strip() and not t.lstrip().startswith("#")]


def _is_false_positive(pat: re.Pattern, m: re.Match) -> bool:
    """Code, not data: a labelled key assigned an expression / type
    (``api_key = os.environ[...]``, ``address: str``), or an email at a
    reserved test domain (``alice@example.com``)."""
    if pat.pattern in _LABELLED_PATTERNS:
        rest = m.string[m.end() - 1:]
        return bool(_CODE_VALUE_RE.match(rest))
    if pat.pattern == _EMAIL_PATTERN:
        return bool(_RESERVED_EMAIL_RE.search(m.group(0)))
    return False


def privacy_reason(text: str, private_terms: List[re.Pattern] = ()) -> str:
    """Category of the first class-P match in *text* ('' when clean)."""
    for line in (text or "").splitlines():
        if IGNORE_LINE_RE.search(line):
            continue
        for category, pat in _PRIVACY_PATTERNS:
            if any(not _is_false_positive(pat, m) for m in pat.finditer(line)):
                return category
        if any(t.search(line) for t in private_terms):
            return "private_term"
    return ""


def _pair_hash(review: str, fix: str) -> str:
    data = _normalize(review) + "\n\x00\n" + _normalize(fix)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


class ExportResult(NamedTuple):
    path: Path
    written: int                  # new pairs written this run
    new_since_last_training: int  # manifest counter after this run
    privacy_dropped: int          # newly dropped by the privacy filter
    ineligible: int               # skipped: not a code card of DATASET_REPOS
    no_fix: int                   # skipped: approval / fix not landed yet


def export_review_fix_dataset(
    kb_root: Path,
    date: str,
    inputs: List[RoundInput],
    repos: Tuple[str, ...] = DATASET_REPOS,
) -> ExportResult:
    """Append new review->fix pairs to ``datasets/review-fix-<date>.jsonl``.

    ``exported-pairs.txt`` is the ledger: one ``<pair id>\\t<content hash>``
    line per pair ever decided (written, or dropped for privacy, tagged
    ``\\tprivacy``).  A pair whose id *or* (review, fix) hash is in the
    ledger is never written or counted again, so reruns, the backfill and
    the nightly pass never duplicate.  Only counts of dropped pairs are
    logged, never their content.  ``manifest.json`` keeps
    ``new_since_last_training`` for factory-38 (which resets it).
    """
    datasets_dir = Path(kb_root) / DATASETS_DIR
    _assert_outside_repo(datasets_dir)
    datasets_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = datasets_dir / f"review-fix-{date}.jsonl"
    ledger_path = datasets_dir / LEDGER_FILE
    manifest_path = datasets_dir / MANIFEST_FILE

    ids, hashes = set(), set()
    if ledger_path.exists():
        for ln in ledger_path.read_text().splitlines():
            parts = ln.strip().split("\t")
            if parts[0]:
                ids.add(parts[0])
            if len(parts) > 1 and parts[1]:
                hashes.add(parts[1])

    terms = _load_private_terms(kb_root)
    new_rows: List[Dict[str, Any]] = []
    ledger_lines: List[str] = []
    dropped: Dict[str, int] = {}
    ineligible = no_fix = 0
    for item in inputs:
        if not item.fix:
            no_fix += 1
            continue
        if item.repo not in repos:
            ineligible += 1
            continue
        digest = _pair_hash(item.review, item.fix)
        if item.pair_id in ids or digest in hashes:
            continue
        ids.add(item.pair_id)
        hashes.add(digest)
        reason = privacy_reason(item.review, terms) or privacy_reason(item.fix, terms)
        if reason:
            dropped[reason] = dropped.get(reason, 0) + 1
            ledger_lines.append(f"{item.pair_id}\t{digest}\tprivacy")
            continue
        new_rows.append({
            "id": item.pair_id,
            "card": item.card,
            "round": item.round,
            "review": item.review,
            "fix": item.fix,
            "review_source": str(item.review_path),
            "fix_source": item.fix_source,
            "hash": digest,
        })
        ledger_lines.append(f"{item.pair_id}\t{digest}")

    if new_rows:
        with open(jsonl_path, "a", encoding="utf-8") as f:
            for row in new_rows:
                f.write(json.dumps(row) + "\n")
    if ledger_lines:
        with open(ledger_path, "a", encoding="utf-8") as f:
            f.write("".join(ln + "\n" for ln in ledger_lines))

    manifest: Dict[str, Any] = {}
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text())
        except ValueError:
            manifest = {}
    files = dict(manifest.get("files") or {})
    if new_rows:
        files[jsonl_path.name] = int(files.get(jsonl_path.name, 0)) + len(new_rows)
    files = {k: v for k, v in files.items() if v or (datasets_dir / k).exists()}
    privacy_dropped = sum(dropped.values())
    manifest.update({
        "total_pairs": int(manifest.get("total_pairs", 0)) + len(new_rows),
        "new_since_last_training": int(manifest.get("new_since_last_training", 0)) + len(new_rows),
        "privacy_dropped": int(manifest.get("privacy_dropped", 0)) + privacy_dropped,
        "last_training_at": manifest.get("last_training_at"),
        "files": files,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })
    manifest_path.write_text(json.dumps(manifest, indent=2))
    logger.info("dreaming dataset %s: written=%d privacy_dropped=%d %s ineligible=%d no_fix=%d",
                date, len(new_rows), privacy_dropped, dict(sorted(dropped.items())),
                ineligible, no_fix)
    return ExportResult(jsonl_path, len(new_rows), manifest["new_since_last_training"],
                        privacy_dropped, ineligible, no_fix)


# ---------------------------------------------------------------------------
# Confirmation policy for unattended writes
# ---------------------------------------------------------------------------

_REQUIRED_PROVENANCE = ("source", "card", "round", "model")


def dreaming_confirm(proposal: Dict[str, Any]) -> bool:
    """Approve only dreaming's own episodic/policy/fact writes with full provenance.

    Never approves preference (user-owned) or trace writes.
    """
    prov = proposal.get("provenance") or {}
    if proposal.get("memory_type") not in ("episodic",) + LESSON_TYPES:
        return False
    if prov.get("author") != AUTHOR:
        return False
    return all(str(prov.get(k, "")).strip() for k in _REQUIRED_PROVENANCE)


# ---------------------------------------------------------------------------
# Main job
# ---------------------------------------------------------------------------

class DreamingJob:
    """Nightly dreaming job.

    Args:
        kb_root: KB root (default $KB_MEMORY_ROOT, else the external KB directory).
        flags_path: factory-flags.yaml override (tests).
        jobs_dir: handoffs jobs dir (default $HERMES_HOME/handoffs/jobs).
        repo_dir: git repo to read fix commits from (default this repo).
        llm: model callable override (tests); default = local Qwen via the registry.
        runner: subprocess runner override for the idle gate / git / gh (tests).
        use_gh: allow the read-only ``gh`` PR-diff fallback.
        endpoint_config_path: model-endpoints.yaml override (tests).
        now: clock override (tests).
    """

    def __init__(
        self,
        kb_root: str | None = None,
        flags_path: str | None = None,
        jobs_dir: str | None = None,
        repo_dir: str | None = None,
        llm: Optional[LLM] = None,
        runner: Optional[Runner] = None,
        endpoint_config_path: str | None = None,
        now: Optional[datetime] = None,
        use_gh: bool = True,
    ) -> None:
        self._kb_root = Path(
            kb_root or external_names.kb_root_from_env(DEFAULT_ROOT)
        ).resolve()
        self._flags_path = flags_path
        self._jobs_dir = Path(jobs_dir) if jobs_dir else default_jobs_dir()
        self._repo_dir = Path(repo_dir) if repo_dir else Path(REPO_ROOT)
        self._llm = llm
        self._runner = runner
        self._endpoint_config_path = endpoint_config_path
        self._now = now or datetime.now(timezone.utc)
        self._use_gh = use_gh
        self._date = self._now.astimezone(LA_TZ).strftime("%Y-%m-%d")

    # -- state ---------------------------------------------------------------

    def _state_path(self) -> Path:
        return self._kb_root / REPORTS_DIR / STATE_FILE

    def _window_start(self) -> datetime:
        try:
            state = json.loads(self._state_path().read_text())
            return datetime.fromisoformat(state["last_success"])
        except (OSError, ValueError, KeyError, TypeError):
            return self._now - DEFAULT_WINDOW

    def _save_state(self) -> None:
        path = self._state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"last_success": self._now.isoformat()}))

    # -- run -----------------------------------------------------------------

    def _skip(self, reason: str) -> DreamingReport:
        report = DreamingReport(date=self._date, skipped=True, skipped_reason=reason)
        if self._kb_root.exists():
            self._write_report(report)
        return report

    def backfill(self) -> DreamingReport:
        """One-shot dataset backfill over all review history.

        Ignores the time window, makes no model call and no KB memory
        write, and leaves the nightly ``last_success`` state alone.  The
        ledger makes it idempotent and safe next to the nightly pass.
        """
        reasons = busy_reasons(runner=self._runner, jobs_dir=self._jobs_dir)
        if reasons:
            return self._skip("busy: " + "; ".join(reasons))
        if not self._kb_root.is_dir():
            return DreamingReport(
                date=self._date, skipped=True,
                skipped_reason=f"KB root {self._kb_root} does not exist",
            )
        report = DreamingReport(date=self._date, backfill=True)
        inputs = collect_inputs(
            self._jobs_dir, self._now, self._now,
            repo_dir=self._repo_dir, runner=self._runner,
            backfill=True, use_gh=self._use_gh,
        )
        report.details.append(f"inputs: {len(inputs)} review rounds (backfill)")
        self._export(inputs, report)
        self._write_report(report)
        return report

    def _export(self, inputs: List[RoundInput], report: DreamingReport) -> None:
        try:
            res = export_review_fix_dataset(self._kb_root, self._date, inputs)
        except Exception as exc:
            report.details.append(f"dataset export failed: {exc}")
            return
        report.dataset_path, report.dataset_count = str(res.path), res.written
        report.cumulative_new = res.new_since_last_training
        report.privacy_dropped, report.ineligible = res.privacy_dropped, res.ineligible

    def run(self) -> DreamingReport:
        reasons = busy_reasons(runner=self._runner, jobs_dir=self._jobs_dir)
        if reasons:
            return self._skip("busy: " + "; ".join(reasons))

        try:
            endpoint = resolve_local_endpoint(
                flags_path=self._flags_path, config_path=self._endpoint_config_path,
            )
        except Exception as exc:
            return self._skip(f"endpoint is not local; refusing ({exc})")
        model = endpoint.model
        llm = self._llm or qwen_llm(endpoint)

        if not self._kb_root.is_dir():
            return DreamingReport(
                date=self._date, skipped=True,
                skipped_reason=f"KB root {self._kb_root} does not exist",
            )

        try:
            from factory.kb.server import KBServer
            server = KBServer(kb_root=str(self._kb_root), engine="hermes",
                              flags_path=self._flags_path)
        except (RuntimeError, PermissionError) as exc:
            return self._skip(f"KB single writer unavailable: {exc}")

        report = DreamingReport(date=self._date, model=model)
        inputs = collect_inputs(
            self._jobs_dir, self._window_start(), self._now,
            repo_dir=self._repo_dir, runner=self._runner, use_gh=self._use_gh,
        )
        report.details.append(f"inputs: {len(inputs)} review rounds")

        lessons: List[Dict[str, Any]] = []
        obsolete: List[Dict[str, Any]] = []
        for item in inputs:
            prov = {
                "card": item.card, "round": str(item.round), "model": model,
                "review_source": str(item.review_path),
            }
            try:
                distilled = self._distill(llm, item)
            except Exception as exc:
                report.details.append(f"{item.pair_id}: model distill failed ({exc})")
                continue
            episode = str(distilled.get("episode") or "").strip()
            if episode:
                self._write_episode(server, item, episode, prov, report)
            for raw in distilled.get("lessons") or []:
                lesson = self._clean_lesson(raw, item, prov)
                if lesson:
                    lessons.append(lesson)
            for raw in distilled.get("obsolete") or []:
                if isinstance(raw, dict) and raw.get("type") in LESSON_TYPES and raw.get("name"):
                    obsolete.append({**raw, "item": item, "prov": prov})

        lessons, dropped = _dedupe_lessons(lessons)
        report.deduped += dropped
        self._consolidate(server, lessons, report)
        for ob in obsolete:
            self._queue_obsolete(server, ob, report)

        self._export(inputs, report)

        self._save_state()
        self._write_report(report)
        return report

    # -- model ---------------------------------------------------------------

    def _distill(self, llm: LLM, item: RoundInput) -> Dict[str, Any]:
        user = (
            f"Card: {item.card}\nRound: {item.round}\n\n## Review\n{item.review}\n\n"
            f"## Fix that followed\n{item.fix or '(none yet)'}\n\n"
            f"## Round notes (log tail)\n{item.notes or '(none)'}\n"
        )
        reply = llm([
            {"role": "system", "content": _DISTILL_SYSTEM},
            {"role": "user", "content": user},
        ])
        return _parse_llm_json(reply)

    @staticmethod
    def _clean_lesson(raw: Any, item: RoundInput, prov: Dict[str, str]) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            return None
        ltype = str(raw.get("type", "")).strip().lower()
        content = str(raw.get("content", "")).strip()
        if ltype not in LESSON_TYPES or not content:
            return None
        return {
            "type": ltype,
            "name": _slug(str(raw.get("name") or content)),
            "content": content,
            "supersedes": _slug(str(raw["supersedes"])) if raw.get("supersedes") else "",
            "item": item,
            "prov": prov,
        }

    # -- writes (all through KBServer) ----------------------------------------

    def _write_episode(self, server, item: RoundInput, episode: str,
                       prov: Dict[str, str], report: DreamingReport) -> None:
        name = _slug(f"{item.card}-r{item.round}", limit=100)
        content = f"{item.card} round {item.round}: {episode}"
        existing = server.recall(memory_type="episodic", filename=name)
        try:
            if not existing:
                server.remember("episodic", name, content, provenance=prov,
                                author=AUTHOR, source=str(item.review_path),
                                confirm_callback=dreaming_confirm)
                report.added += 1
            elif _normalize(existing[0]["content"]) == _normalize(content):
                report.deduped += 1
            else:
                server.supersede("episodic", name, content, author=AUTHOR,
                                 source=str(item.review_path), provenance=prov,
                                 confirm_callback=dreaming_confirm)
                report.superseded += 1
        except Exception as exc:
            report.details.append(f"episode {name}: write failed ({exc})")

    def _consolidate(self, server, lessons: List[Dict[str, Any]], report: DreamingReport) -> None:
        """Dedupe / merge / supersede lessons against the KB's current entries."""
        current: Dict[str, List[Dict[str, Any]]] = {
            t: server.recall(memory_type=t) for t in LESSON_TYPES
        }
        for lesson in lessons:
            ltype, item, prov = lesson["type"], lesson["item"], lesson["prov"]
            source = str(item.review_path)
            pool = current[ltype]
            try:
                if any(_content_hash(e["content"]) == _content_hash(lesson["content"]) for e in pool):
                    report.deduped += 1
                    continue

                best, score = None, 0.0
                for e in pool:
                    s = _similarity(e["content"], lesson["content"])
                    if s > score:
                        best, score = e, s
                if best is not None and score >= SIMILARITY_MERGE:
                    base = _base_name(best["filename"])
                    merged = _merge_text(best["content"], lesson["content"])
                    server.supersede(
                        ltype, base, merged, author=AUTHOR, source=source,
                        provenance={**prov, "merged_from": best["provenance"].get("entry_id", base)},
                        confirm_callback=dreaming_confirm,
                    )
                    best["content"] = merged
                    report.merged += 1
                    continue

                name = self._free_name(pool, lesson["name"])
                res = server.remember(ltype, name, lesson["content"], provenance=prov,
                                      author=AUTHOR, source=source,
                                      confirm_callback=dreaming_confirm)
                new_id = res.get("provenance", {}).get("entry_id", "")
                pool.append({"filename": name, "content": lesson["content"],
                             "provenance": res.get("provenance", {})})
                report.added += 1

                old = lesson["supersedes"]
                target = next((e for e in pool if _base_name(e["filename"]) == old
                               and old != name), None) if old else None
                if target is not None:
                    stub = (f"Superseded by {ltype}/{name}: {lesson['content']}\n\n"
                            f"Previously: {target['content']}")
                    server.supersede(
                        ltype, old, stub, author=AUTHOR, source=source,
                        provenance={**prov, "superseded_by": new_id,
                                    "superseded_by_entry": f"{ltype}/{name}"},
                        confirm_callback=dreaming_confirm,
                    )
                    target["content"] = stub
                    report.superseded += 1
            except Exception as exc:
                report.details.append(f"lesson {ltype}/{lesson['name']}: write failed ({exc})")

    @staticmethod
    def _free_name(pool: List[Dict[str, Any]], name: str) -> str:
        taken = {_base_name(e["filename"]) for e in pool}
        if name not in taken:
            return name
        n = 2
        while f"{name}-{n}" in taken:
            n += 1
        return f"{name}-{n}"

    def _queue_obsolete(self, server, ob: Dict[str, Any], report: DreamingReport) -> None:
        name = _slug(str(ob["name"]))
        if not server.recall(memory_type=ob["type"], filename=name):
            return
        try:
            server.request_delete(
                ob["type"], name, str(ob.get("reason") or "obsolete per dreaming"),
                author=AUTHOR, source=str(ob["item"].review_path), provenance=ob["prov"],
            )
            report.queued_deletes += 1
        except Exception as exc:
            report.details.append(f"delete request {ob['type']}/{name} failed ({exc})")

    # -- report --------------------------------------------------------------

    def _write_report(self, report: DreamingReport) -> None:
        reports_dir = self._kb_root / REPORTS_DIR
        _assert_outside_repo(reports_dir)
        reports_dir.mkdir(parents=True, exist_ok=True)
        lines = [
            f"# Dreaming report — {report.date}",
            "",
            report.summary(),
            "",
            "## Counts",
            "",
            f"- Added: {report.added}",
            f"- Merged: {report.merged}",
            f"- Superseded: {report.superseded}",
            f"- Queued deletes: {report.queued_deletes}",
            f"- Deduped: {report.deduped}",
        ]
        if report.model:
            lines.append(f"- Model: {report.model}")
        if report.dataset_path:
            lines += [
                f"- Dataset: {report.dataset_path} ({report.dataset_count} new pairs)",
                f"- New since last training: {report.cumulative_new}",
                f"- Privacy-dropped pairs (count only): {report.privacy_dropped}",
                f"- Ineligible (not a factory code card): {report.ineligible}",
            ]
        if report.skipped:
            lines += ["", f"Skipped: {report.skipped_reason}"]
        if report.details:
            lines += ["", "## Details", ""] + [f"- {d}" for d in report.details]
        path = reports_dir / f"dreaming-{report.date}.md"
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n\n")


def main(argv: Optional[List[str]] = None) -> int:
    """CLI used by ops/memory/dreaming-cron.sh (nightly) and, with
    ``--backfill``, once by hand after factory-41 to harvest all history.

    Exit codes: 0 ran, 2 skipped busy (retry), 3 skipped other (no retry).
    """
    import argparse

    parser = argparse.ArgumentParser(prog="python -m factory.memory.dreaming.job")
    parser.add_argument("--backfill", action="store_true",
                        help="dataset only: scan all review history, ignore the window")
    parser.add_argument("--no-gh", action="store_true",
                        help="skip the read-only gh PR-diff fallback")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    job = DreamingJob(use_gh=not args.no_gh)
    report = job.backfill() if args.backfill else job.run()
    print(report.summary())
    if not report.skipped:
        if report.dataset_path:   # export ran: pair milestones + loop digest (factory-53b)
            from factory.learn.loop_progress import check_progress
            check_progress(job._kb_root, flags_path=job._flags_path)
        return 0
    return 2 if report.skipped_reason.startswith("busy") else 3


if __name__ == "__main__":
    raise SystemExit(main())
