"""Authorship-survival metric (factory-59), the 15 Nov 2026 method.

For each merged card PR:

1. **Attribute every PR commit to a round and an engine.**  Evidence, in
   order of preference (commit evidence beats job status, because status
   missed coder engines before, e.g. 46a r4 cloud and Claude on 32/34):

   * ``Co-Authored-By: Claude …`` trailer            -> claude
   * Cursor Agent author / ``cursoragent`` email      -> cloud
   * round ``rN`` in the subject + ``<card>.rN.status`` ``engine=`` -> that engine
   * no round in subject but the card had exactly one coder round -> that engine
   * otherwise                                          -> unknown (gap)

   Merge-from-main commits (more than one parent) are labelled
   ``merge_from_main`` and excluded from the denominator.

2. **Blame the merge result**, restricted to the PR's files (diff vs the
   first parent).  A line is *PR-introduced* when its blamed SHA is one of
   the PR's own non-merge commits.  Whitespace-only lines are a labelled gap
   and are left out of the shares.

3. **Report** shares by class (``local`` = strands + hermes, ``agy``,
   ``claude``, ``cloud``, ``unknown``); the share of cards with zero
   Claude/cloud coder rounds; first-round local approval; rounds-to-merge
   for local-only vs escalated cards; and survival of local insertions
   (lines whose exact inserting SHA is still blamed at merge / lines that
   SHA inserted).

Catch-up PR #15 is reported under ``excluded`` and kept out of the summary.

The core (``attribute_card`` / ``summarize_cards``) is pure and fed by
fixtures in tests; ``collect_card_pr`` gathers the same inputs from git
and the jobs dir; ``record_merge`` updates
``<state>/metrics/authorship-survival.json`` after each merge.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from factory.metrics.token_ledger import atomic_write_json, metrics_dir

SCHEMA_VERSION = 1
SUMMARY_FILENAME = "authorship-survival.json"
CLASSES = ("local", "agy", "claude", "cloud", "unknown")
EXCLUDED_PRS = frozenset({15})  # catch-up PR, reported separately
LOCAL_ENGINES = frozenset({"strands", "hermes", "qwen", "qwen_local"})
ESCALATED_CLASSES = frozenset({"claude", "cloud"})

_TRAILER_CLAUDE = re.compile(r"^co-authored-by:\s*.*\bclaude\b", re.I | re.M)
_CURSOR = re.compile(r"cursor\s*agent|cursoragent", re.I)
_SUBJECT_ROUND = re.compile(r"^(?P<id>[A-Za-z0-9][\w.-]*?)\s+r(?P<round>\d+)\b")
_STATUS_KV = re.compile(r"(\w+)=(\S+(?: REQUESTED)?)")
_MERGE_PR = re.compile(r"^Merge pull request #(?P<pr>\d+) from [^/\s]+/(?:card/)?(?P<branch>\S+)")


def engine_class(engine: str | None) -> str:
    e = (engine or "").lower()
    if e in LOCAL_ENGINES:
        return "local"
    if e in ("agy", "antigravity"):
        return "agy"
    if e == "claude":
        return "claude"
    if e == "cloud":
        return "cloud"
    return "unknown"


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

@dataclass
class Commit:
    sha: str
    subject: str
    body: str = ""
    author_name: str = ""
    author_email: str = ""
    parents: tuple[str, ...] = ()
    insertions: int = 0  # lines added in the PR's files by this commit


@dataclass
class RoundStatus:
    round: int
    state: str               # done | failed | aborted | ...
    engine: str | None = None
    verdict: str | None = None  # APPROVE | CHANGES REQUESTED | None


@dataclass
class BlameLine:
    sha: str
    content: str
    file: str = ""


@dataclass
class CardPR:
    card: str
    pr_number: int | None
    merge_sha: str
    commits: list[Commit]
    rounds: list[RoundStatus]
    blame: list[BlameLine]
    merged_at: str | None = None


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------

@dataclass
class CommitAttribution:
    sha: str
    round: int | None
    engine: str | None
    cls: str | None          # None for merge-from-main
    evidence: str            # trailer | author | job_status | single_round | none | merge
    gap: str | None = None   # unattributed_commit | merge_from_main | status_missed_engine


@dataclass
class CardResult:
    card: str
    pr_number: int | None
    merge_sha: str
    merged_at: str | None
    lines: dict[str, int]
    pr_lines: int
    rounds_to_merge: int
    coder_rounds: dict[int, str]         # round -> class (after commit evidence)
    escalated: bool
    first_round_class: str | None
    first_round_approved: bool
    local_inserted: int
    local_survived: int
    gaps: dict[str, int]
    commits: list[CommitAttribution] = field(default_factory=list)

    @property
    def local_survival(self) -> float | None:
        return self.local_survived / self.local_inserted if self.local_inserted else None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["coder_rounds"] = {str(k): v for k, v in sorted(self.coder_rounds.items())}
        d["local_survival"] = _r(self.local_survival)
        d["shares"] = {c: _r(self.lines[c] / self.pr_lines) if self.pr_lines else None for c in CLASSES}
        return d


def _r(x: float | None) -> float | None:
    return None if x is None else round(x, 4)


# ---------------------------------------------------------------------------
# Core (pure)
# ---------------------------------------------------------------------------

def _round_from_subject(subject: str, card: str) -> int | None:
    m = _SUBJECT_ROUND.match(subject.strip())
    if not m:
        return None
    ident = m.group("id")
    if card == ident or card.startswith(ident + "-") or ident.startswith(card):
        return int(m.group("round"))
    return None


def attribute_commit(c: Commit, card: str, rounds: dict[int, RoundStatus]) -> CommitAttribution:
    if len(c.parents) > 1:
        return CommitAttribution(c.sha, None, None, None, "merge", "merge_from_main")
    rnd = _round_from_subject(c.subject, card)
    status_engine = rounds[rnd].engine if rnd is not None and rnd in rounds else None

    engine, evidence = None, "none"
    if _TRAILER_CLAUDE.search(c.body or ""):
        engine, evidence = "claude", "trailer"
    elif _CURSOR.search(f"{c.author_name} {c.author_email}"):
        engine, evidence = "cloud", "author"
    elif status_engine:
        engine, evidence = status_engine, "job_status"
    elif rnd is None:
        coder = [r for r in rounds.values() if r.state == "done" and r.engine]
        if len(coder) == 1:
            engine, evidence, rnd = coder[0].engine, "single_round", coder[0].round

    cls = engine_class(engine) if engine else "unknown"
    gap = None
    if engine is None:
        gap = "unattributed_commit"
    elif evidence in ("trailer", "author") and status_engine and engine_class(status_engine) != cls:
        gap = "status_missed_engine"
    return CommitAttribution(c.sha, rnd, engine, cls, evidence, gap)


def attribute_card(pr: CardPR) -> CardResult:
    rounds = {r.round: r for r in pr.rounds}
    attrs = [attribute_commit(c, pr.card, rounds) for c in pr.commits]
    by_sha = {a.sha: a for a in attrs}
    commits = {c.sha: c for c in pr.commits}

    gaps: dict[str, int] = {"unattributed_commits": 0, "merge_from_main_commits": 0,
                            "status_missed_engine": 0, "whitespace_only_lines": 0,
                            "merge_commit_lines": 0}
    for a in attrs:
        if a.gap == "unattributed_commit":
            gaps["unattributed_commits"] += 1
        elif a.gap == "merge_from_main":
            gaps["merge_from_main_commits"] += 1
        elif a.gap == "status_missed_engine":
            gaps["status_missed_engine"] += 1

    lines = {c: 0 for c in CLASSES}
    blamed_per_sha: dict[str, int] = {}
    for bl in pr.blame:
        a = by_sha.get(bl.sha)
        if a is None:
            if bl.sha == pr.merge_sha:
                gaps["merge_commit_lines"] += 1
            continue  # pre-existing line, not PR-introduced
        if a.cls is None:
            gaps["merge_commit_lines"] += 1
            continue
        blamed_per_sha[bl.sha] = blamed_per_sha.get(bl.sha, 0) + 1
        if not bl.content.strip():
            gaps["whitespace_only_lines"] += 1
            continue
        lines[a.cls] += 1

    # Round -> class: commit evidence first, then job status for coder rounds.
    coder_rounds: dict[int, str] = {}
    for r in pr.rounds:
        if r.state == "done" and r.engine:
            coder_rounds[r.round] = engine_class(r.engine)
    for a in attrs:
        if a.round is not None and a.cls and a.evidence in ("trailer", "author"):
            coder_rounds[a.round] = a.cls
        elif a.round is not None and a.cls and a.round not in coder_rounds:
            coder_rounds[a.round] = a.cls
    escalated = any(v in ESCALATED_CLASSES for v in coder_rounds.values())
    rounds_to_merge = max([*coder_rounds.keys(), *(r.round for r in pr.rounds if r.state == "done")], default=0)
    first = rounds.get(1)
    first_cls = coder_rounds.get(1)
    first_approved = bool(first and first.verdict and first.verdict.upper().startswith("APPROVE"))

    local_inserted = sum(commits[a.sha].insertions for a in attrs if a.cls == "local")
    local_survived = sum(blamed_per_sha.get(a.sha, 0) for a in attrs if a.cls == "local")

    return CardResult(
        card=pr.card, pr_number=pr.pr_number, merge_sha=pr.merge_sha, merged_at=pr.merged_at,
        lines=lines, pr_lines=sum(lines.values()), rounds_to_merge=rounds_to_merge,
        coder_rounds=coder_rounds, escalated=escalated, first_round_class=first_cls,
        first_round_approved=first_approved, local_inserted=local_inserted,
        local_survived=min(local_survived, local_inserted) if local_inserted else local_survived,
        gaps=gaps, commits=attrs,
    )


def _mean(xs: list[int]) -> float | None:
    return round(sum(xs) / len(xs), 3) if xs else None


def _survival(cards: list[CardResult]) -> float | None:
    ins = sum(c.local_inserted for c in cards)
    return _r(sum(c.local_survived for c in cards) / ins) if ins else None


def summarize_cards(results: Iterable[CardResult]) -> dict[str, Any]:
    """Aggregate per-card results.  Excluded PRs are listed, not counted."""
    included, excluded = [], []
    for r in results:
        (excluded if r.pr_number in EXCLUDED_PRS else included).append(r)
    total = {c: sum(r.lines[c] for r in included) for c in CLASSES}
    denom = sum(total.values())
    local_first = [r for r in included if r.first_round_class == "local"]
    local_only = [r for r in included if not r.escalated]
    escalated = [r for r in included if r.escalated]
    gaps: dict[str, int] = {}
    for r in included:
        for k, v in r.gaps.items():
            gaps[k] = gaps.get(k, 0) + v
    return {
        "cards": len(included),
        "pr_lines": denom,
        "lines_by_class": total,
        "share_by_class": {c: _r(total[c] / denom) if denom else None for c in CLASSES},
        "cards_zero_claude_cloud_rounds": {
            "count": len(local_only),
            "share": _r(len(local_only) / len(included)) if included else None,
        },
        "first_round_local_approval": {
            "approved": sum(1 for r in local_first if r.first_round_approved),
            "local_first_rounds": len(local_first),
        },
        "rounds_to_merge_mean": {
            "local_only": _mean([r.rounds_to_merge for r in local_only]),
            "escalated": _mean([r.rounds_to_merge for r in escalated]),
        },
        "local_survival": {
            "overall": _survival(included),
            "local_only_cards": _survival(local_only),
            "escalated_cards": _survival(escalated),
        },
        "gaps": gaps,
        "excluded": [{"card": r.card, "pr_number": r.pr_number,
                      "reason": "catch-up PR reported separately",
                      "lines_by_class": r.lines} for r in excluded],
    }


# ---------------------------------------------------------------------------
# Persistence (per merge)
# ---------------------------------------------------------------------------

def default_summary_path() -> str:
    return os.path.join(metrics_dir(), SUMMARY_FILENAME)


def _load(path: str) -> dict[str, Any]:
    import json
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _result_from_dict(d: dict[str, Any]) -> CardResult:
    return CardResult(
        card=d["card"], pr_number=d.get("pr_number"), merge_sha=d.get("merge_sha", ""),
        merged_at=d.get("merged_at"), lines={c: int(d.get("lines", {}).get(c, 0)) for c in CLASSES},
        pr_lines=int(d.get("pr_lines", 0)), rounds_to_merge=int(d.get("rounds_to_merge", 0)),
        coder_rounds={int(k): v for k, v in (d.get("coder_rounds") or {}).items()},
        escalated=bool(d.get("escalated")), first_round_class=d.get("first_round_class"),
        first_round_approved=bool(d.get("first_round_approved")),
        local_inserted=int(d.get("local_inserted", 0)), local_survived=int(d.get("local_survived", 0)),
        gaps=dict(d.get("gaps") or {}),
    )


def write_results(results: list[CardResult], path: str | None = None,
                  latest: str | None = None) -> dict[str, Any]:
    path = path or default_summary_path()
    results = sorted(results, key=lambda r: (r.pr_number or 0, r.card))
    doc = {
        "schema": SCHEMA_VERSION,
        "kind": "factory.authorship_survival",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "method": "15 Nov 2026: commit evidence > job status; blame merge result on PR files vs first parent",
        "latest": latest or (results[-1].card if results else None),
        "summary": summarize_cards(results),
        "cards": [r.to_dict() for r in results],
    }
    atomic_write_json(path, doc)
    return doc


def record_merge(pr: CardPR, path: str | None = None) -> dict[str, Any]:
    """Add/replace one card's result and rewrite the summary file."""
    path = path or default_summary_path()
    prior = [_result_from_dict(c) for c in _load(path).get("cards", []) if c.get("card") != pr.card]
    new = attribute_card(pr)
    return write_results([*prior, new], path, latest=new.card)


# ---------------------------------------------------------------------------
# Collector (git + jobs dir) — not used by the unit tests on main
# ---------------------------------------------------------------------------

def parse_status_file(text: str) -> tuple[str, str | None, str | None]:
    """``done engine=strands tests=1 … verdict=CHANGES REQUESTED`` -> (state, engine, verdict)."""
    first = text.strip().splitlines()[0] if text.strip() else ""
    state = first.split(" ", 1)[0] if first else "unknown"
    kv = dict(_STATUS_KV.findall(first))
    engine = kv.get("engine")
    if engine in ("none", ""):
        engine = None
    return state, engine, kv.get("verdict")


def read_rounds(jobs_dir: str, card: str) -> list[RoundStatus]:
    out = []
    pat = re.compile(rf"^{re.escape(card)}\.r(\d+)\.status$")
    p = Path(jobs_dir)
    if not p.is_dir():
        return out
    for f in p.iterdir():
        m = pat.match(f.name)
        if m and f.is_file():
            state, engine, verdict = parse_status_file(f.read_text(errors="replace"))
            out.append(RoundStatus(int(m.group(1)), state, engine, verdict))
    return sorted(out, key=lambda r: r.round)


def _git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True,
                          text=True, errors="replace", timeout=120).stdout


def parse_blame_porcelain(text: str, file: str = "") -> list[BlameLine]:
    out: list[BlameLine] = []
    sha = None
    for line in text.splitlines():
        if line.startswith("\t"):
            if sha:
                out.append(BlameLine(sha, line[1:], file))
            continue
        m = re.match(r"^([0-9a-f]{40}) \d+ \d+", line)
        if m:
            sha = m.group(1)
    return out


def collect_card_pr(repo: str, merge_sha: str, jobs_dir: str, card: str | None = None,
                    pr_number: int | None = None) -> CardPR:
    merge_sha = _git(repo, "rev-parse", merge_sha).strip()
    parents = _git(repo, "rev-list", "--parents", "-n1", merge_sha).split()[1:]
    if len(parents) < 2:
        raise ValueError(f"{merge_sha} is not a merge commit")
    p1, p2 = parents[0], parents[1]
    subject = _git(repo, "log", "-1", "--format=%s", merge_sha).strip()
    m = _MERGE_PR.match(subject)
    if m:
        pr_number = pr_number if pr_number is not None else int(m.group("pr"))
        card = card or m.group("branch")
    if not card:
        raise ValueError(f"cannot infer card from merge subject {subject!r}")
    files = [f for f in _git(repo, "diff", "--name-only", "--diff-filter=AMR", p1, merge_sha).splitlines() if f]
    log = _git(repo, "log", "--format=%H%x1f%P%x1f%an%x1f%ae%x1f%s%x1f%b%x1e", f"{p1}..{p2}")
    commits: list[Commit] = []
    for rec in log.split("\x1e"):
        rec = rec.strip("\n")
        if not rec:
            continue
        sha, par, an, ae, subj, body = (rec.split("\x1f") + [""] * 6)[:6]
        ins = 0
        if len(par.split()) <= 1 and files:
            for row in _git(repo, "show", "--numstat", "--format=", sha, "--", *files).splitlines():
                n = row.split("\t", 1)[0]
                ins += int(n) if n.isdigit() else 0
        commits.append(Commit(sha, subj, body, an, ae, tuple(par.split()), ins))
    blame: list[BlameLine] = []
    for f in files:
        try:
            blame += parse_blame_porcelain(_git(repo, "blame", "--line-porcelain", merge_sha, "--", f), f)
        except subprocess.CalledProcessError:
            continue  # binary/deleted
    merged_at = _git(repo, "log", "-1", "--format=%cI", merge_sha).strip()
    return CardPR(card, pr_number, merge_sha, commits, read_rounds(jobs_dir, card), blame, merged_at)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m factory.metrics.authorship")
    p.add_argument("--repo", default=".")
    p.add_argument("--jobs-dir", default=os.path.expanduser("~/.hermes/handoffs/jobs"))
    p.add_argument("--out", default=None)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--merge", help="merge commit to record (per-merge update)")
    g.add_argument("--all", metavar="REF", help="recompute every card PR merge on REF's first-parent history")
    a = p.parse_args(argv)
    if a.merge:
        doc = record_merge(collect_card_pr(a.repo, a.merge, a.jobs_dir), a.out)
    else:
        results = []
        for line in _git(a.repo, "log", "--merges", "--first-parent", "--format=%H %s", a.all).splitlines():
            sha, _, subj = line.partition(" ")
            if _MERGE_PR.match(subj):
                results.append(attribute_card(collect_card_pr(a.repo, sha, a.jobs_dir)))
        doc = write_results(results, a.out)
    s = doc["summary"]
    print(f"cards={s['cards']} pr_lines={s['pr_lines']} shares={s['share_by_class']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
