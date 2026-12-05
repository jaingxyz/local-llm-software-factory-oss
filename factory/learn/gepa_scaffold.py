"""L2 GEPA scaffold — plan v3 §12.7 / L2 (factory-48c).

Reflective prompt evolution in the GEPA style, run in shadow only: Claude
review findings ("reflections") from class-O cards are turned into candidate
versions of the SDE build instructions or of a skill file.  Candidates are
written under ``state/learn/prompt-candidates/`` for a human to read.  Nothing
live is ever changed.

Flag ``prompt_variant`` (config/factory-flags.yaml), ``off|shadow|on``,
default ``off``:

* ``off``    — complete no-op: only the flag is read.
* ``shadow`` — write candidates, unified diffs against the baseline and a
  ``meta.json`` (scores, Pareto front, provenance) under
  ``<learn dir>/prompt-candidates/<target>/<run id>/`` and append one row to
  ``<learn dir>/prompt-candidates/index.jsonl``.
* ``on``     — reserved and refused (``PromptVariantLiveRefused``): nothing is
  read or written.  Live prompt swaps need a later card and the maintainer's approval.

The mode comes only from the flag; there is no override argument.

Targets (baselines are files tracked in git, so rollback = the previous
version of that file in git; this module never writes them):

* ``sde``          — the SDE build instructions in ``ops/hermes/factory-job.sh``
  (the "You are working in the git worktree ..." and "This is fix round ..."
  lines appended to every build prompt).  The baseline is the raw shell
  ``echo`` template text (``$WT``, ``$card``, ``$PY`` unexpanded), so diffs are
  against the template, not the prompt an engine actually receives.
* ``skill:<path>`` — a repo-relative skill file, e.g.
  ``skill:skills/build.md``.

Reflections come from ``<jobs dir>/<card>.rN.review.md`` (finding-shaped
BLOCKING / MAJOR lines, i.e. items that open with the severity tag; "No
BLOCKING or MAJOR findings" summaries and "fixed" status lines are skipped;
``*.rN.agy.review.md`` and un-numbered ``<card>.review.md`` files are ignored)
or, for tests and offline runs, from a JSONL fixture
(``{"card", "round", "data_class", "severity", "text"}`` per line).  Only
class-O cards are used; a missing data class fails closed (skipped).
The text each candidate adds to its baseline is scanned for class-P markers
before anything is written; a hit drops that candidate (meta records only
line/marker indices).

Proposer.  The upstream ``gepa`` package needs a reflection LM, which costs
money or GPU time.  This scaffold uses a local, deterministic reflective
proposer (no model calls, $0): it clusters recurring findings into themes and
proposes the baseline plus the top-k themes as review lessons, for
k = 1..max_candidates.  Each candidate is scored per reflection (does it
address that finding's theme?) and by length, and the Pareto front over
(per-reflection coverage, brevity) is recorded, as GEPA does.  Whether the
``gepa`` package is importable is recorded in ``meta.json``; it is not used.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import importlib.util
import json
import re
import sys
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from factory.flags import REPO_ROOT, prompt_variant_mode
from factory.learn.bandit_shadow import learn_dir
from factory.learn.skills_promote import scan_class_p
from factory.runner.decider_shadow import task_data_class
from factory.selftune.tuner import is_class_o

FLAG_NAME = "prompt_variant"
CANDIDATES_DIR = "prompt-candidates"
INDEX_FILE = "index.jsonl"
SDE_SOURCE = "ops/hermes/factory-job.sh"
LESSONS_HEADER = "Lessons from recent Claude reviews (shadow candidate, not live):"
DEFAULT_MAX_CANDIDATES = 3
DEFAULT_MIN_SUPPORT = 2
THEME_WORDS = 4

_SDE_LINE_RES = (
    re.compile(r'echo "(You are working in the git worktree [^"]*)"'),
    re.compile(r'echo "(This is fix round [^"]*)"'),
)
_REVIEW_RE = re.compile(r"^(?P<card>.+?)\.r(?P<round>\d+)\.review\.md$")
_SEVERITY_RE = re.compile(r"\b(BLOCKING|MAJOR)\b")
# A finding-shaped line: optional quote/heading marks, then a numbered or
# bulleted item (or nothing), then the severity tag first, optionally wrapped
# in ** / [ ] / ( ).  E.g. "1. **MAJOR** —", "- **[MAJOR]**", "2. (MAJOR)",
# "**BLOCKING** –", "### 3. MAJOR: ...".
_FINDING_RE = re.compile(
    r"^\s*(?:>\s*)*(?:#+\s*)?(?:(?:\d+[.)]|[-*+])\s+)?"
    r"(?:\*\*|__|\[|\()*\s*(BLOCKING|MAJOR)\b\s*"
    r"(?:(?:\*\*|__|\]|\))+\s*[:—–-]?|[:—–-])"
)
# Summary / status lines that mention a severity without being a finding.
_NEGATION_RE = re.compile(r"\b(no|none|nothing|not|zero|without|neither|nor)\b", re.I)
_STATUS_RE = re.compile(r"\b(fixed|remain|remains|remaining|resolved|addressed|previous|prior)\b",
                        re.I)
_HOME_PATH_RE = re.compile(r"/(?:Users|home)/[^/\s]+/")
_FILE_REF_RE = re.compile(r"`?[\w./-]+\.\w+(?::\d+(?:-\d+)?)?`?")
_STOP = frozenset(
    "a an the and or of to in on for with is are be was were it this that not no "
    "at by as from into should must will can does do has have its".split()
)


class PromptVariantLiveRefused(ValueError):
    """``prompt_variant: on`` is reserved: prompts are never promoted live."""


# ── baselines ─────────────────────────────────────────────────────────

def git_blob_sha(text: str) -> str:
    """The git blob id of *text* (``git hash-object``), for rollback provenance."""
    data = text.encode("utf-8")
    # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1 -- non-security identifier, not used for integrity
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _repo_file(repo_root: Path, rel: str) -> Path:
    path = (repo_root / rel).resolve()
    root = repo_root.resolve()
    if path != root and root not in path.parents:
        raise ValueError(f"target outside the repo: {rel}")
    return path


def load_baseline(target: str, repo_root: Optional[Path] = None) -> Tuple[str, str, str]:
    """Return ``(baseline_text, source_rel_path, source_blob_sha)`` for *target*."""
    root = Path(repo_root or REPO_ROOT)
    if target == "sde":
        source = _repo_file(root, SDE_SOURCE).read_text(encoding="utf-8")
        parts = []
        for rx in _SDE_LINE_RES:
            m = rx.search(source)
            if not m:
                raise ValueError(f"SDE instruction line not found in {SDE_SOURCE}: {rx.pattern}")
            parts.append(m.group(1))
        return "\n\n".join(parts) + "\n", SDE_SOURCE, git_blob_sha(source)
    if target.startswith("skill:"):
        rel = target[len("skill:"):]
        text = _repo_file(root, rel).read_text(encoding="utf-8")
        return text, rel, git_blob_sha(text)
    raise ValueError(f"unknown target {target!r} (use 'sde' or 'skill:<path>')")


def target_slug(target: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", target).strip("-") or "target"


# ── reflections ───────────────────────────────────────────────────────

def _clean_finding(line: str) -> str:
    text = _HOME_PATH_RE.sub("~/", line)
    text = re.sub(r"^[\s>*#-]*(\d+[.)])?\s*", "", text)
    text = re.sub(r"[*_\[(]*\b(BLOCKING|MAJOR)\b[*_\])]*\s*[:—–-]?\s*", "", text)
    return text.strip(" *-—–:")


def parse_review(text: str) -> List[Dict[str, str]]:
    """BLOCKING / MAJOR finding lines of a review, cleaned.

    Only finding-shaped lines count: the severity tag must open the item
    (``1. **MAJOR** — ...``, ``- **[BLOCKING]** ...``).  Summary and status
    lines ("No BLOCKING or MAJOR findings.", "All MAJOR findings from r1 are
    fixed", fixed-table rows) are skipped.
    """
    out = []
    for line in text.splitlines():
        m = _FINDING_RE.match(line)
        if not m or line.lstrip().startswith("|"):
            continue
        # Skip the reviewer's boilerplate ("only BLOCKING/MAJOR => ...").
        if "BLOCKING/MAJOR" in line.upper():
            continue
        # The prefix up to and including the tag must not be negated, and the
        # line must not be a status report about earlier findings.
        if _NEGATION_RE.search(line[:m.end(1)]) or _STATUS_RE.search(line):
            continue
        cleaned = _clean_finding(line)
        # "- MAJOR: none found this round."
        if _NEGATION_RE.match(cleaned):
            continue
        if len(cleaned.split()) >= 3:
            out.append({"severity": m.group(1), "text": cleaned})
    return out


def _task_data_class(card: str, tasks_dir: Optional[Path]) -> Optional[str]:
    return task_data_class(card, str(tasks_dir) if tasks_dir else None)


def reflections_from_jobs(jobs_dir: Path, tasks_dir: Optional[Path]) -> List[Dict[str, Any]]:
    """Reflections from ``<card>.rN.review.md`` files (class-O cards only)."""
    rows: List[Dict[str, Any]] = []
    classes: Dict[str, Optional[str]] = {}
    for path in sorted(Path(jobs_dir).glob("*.review.md")):
        m = _REVIEW_RE.match(path.name)
        if not m:
            continue
        card = m.group("card")
        if card not in classes:
            classes[card] = _task_data_class(card, tasks_dir)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for f in parse_review(text):
            rows.append({"card": card, "round": int(m.group("round")),
                         "data_class": classes[card], **f})
    return rows


def reflections_from_file(path: Path) -> List[Dict[str, Any]]:
    """Reflections from a JSONL fixture; malformed lines are skipped."""
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("text"), str):
            rows.append(row)
    return rows


def class_o_only(rows: Iterable[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """Keep explicit class-O rows; return ``(kept, dropped_count)`` (fail closed)."""
    kept, dropped = [], 0
    for r in rows:
        if is_class_o(r.get("data_class")):
            kept.append(r)
        else:
            dropped += 1
    return kept, dropped


# ── themes + proposer ─────────────────────────────────────────────────

def theme_key(text: str) -> str:
    """A coarse theme key: first THEME_WORDS content words, file refs and numbers removed."""
    text = _FILE_REF_RE.sub(" ", text.lower())
    words = [w for w in re.findall(r"[a-z][a-z_-]+", text) if w not in _STOP]
    return " ".join(words[:THEME_WORDS])


def cluster_themes(rows: Sequence[Dict[str, Any]], min_support: int) -> List[Dict[str, Any]]:
    """Themes seen on at least *min_support* distinct cards, most supported first."""
    groups: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    for r in rows:
        key = theme_key(r["text"])
        if not key:
            continue
        g = groups.setdefault(key, {"key": key, "text": r["text"], "cards": [], "count": 0})
        g["count"] += 1
        if r.get("card") not in g["cards"]:
            g["cards"].append(r.get("card"))
    themes = [g for g in groups.values() if len(g["cards"]) >= min_support]
    themes.sort(key=lambda g: (-len(g["cards"]), -g["count"], g["key"]))
    return themes


def _lesson_line(theme: Dict[str, Any]) -> str:
    text = theme["text"].rstrip(".")
    return f"- Avoid: {text} (seen on {len(theme['cards'])} cards)."


class ReflectiveProposer:
    """Local, deterministic GEPA-style mutation: baseline + top-k lessons."""

    name = "local-reflective"

    def propose(self, baseline: str, themes: Sequence[Dict[str, Any]],
                max_candidates: int) -> List[Dict[str, Any]]:
        out = []
        for k in range(1, min(max_candidates, len(themes)) + 1):
            chosen = list(themes[:k])
            text = baseline.rstrip("\n") + "\n\n" + LESSONS_HEADER + "\n" + \
                "\n".join(_lesson_line(t) for t in chosen) + "\n"
            out.append({"text": text, "themes": [t["key"] for t in chosen]})
        return out


def score(candidate_themes: Sequence[str], reflections: Sequence[Dict[str, Any]]) -> List[int]:
    """Per-reflection coverage: 1 when the candidate addresses that finding's theme."""
    covered = set(candidate_themes)
    return [1 if theme_key(r["text"]) in covered else 0 for r in reflections]


def _dominates(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    va, vb = a["scores"] + [-a["chars"]], b["scores"] + [-b["chars"]]
    return all(x >= y for x, y in zip(va, vb)) and any(x > y for x, y in zip(va, vb))


def pareto_front(entries: Sequence[Dict[str, Any]]) -> List[str]:
    """IDs not dominated on (per-reflection coverage..., brevity)."""
    return [e["id"] for e in entries
            if not any(_dominates(o, e) for o in entries if o is not e)]


# ── run ───────────────────────────────────────────────────────────────

def gepa_available() -> bool:
    return importlib.util.find_spec("gepa") is not None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _diff(old: str, new: str, rel: str) -> str:
    return "".join(difflib.unified_diff(
        old.splitlines(keepends=True), new.splitlines(keepends=True),
        fromfile=f"a/{rel}", tofile=f"b/{rel} (candidate)"))


def _claim_run_dir(run_dir: Path) -> Path:
    """Create *run_dir* exclusively; on a same-second collision use ``<stamp>-2``, ``-3``, ..."""
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    for n in range(1, 1000):
        cand = run_dir if n == 1 else run_dir.with_name(f"{run_dir.name}-{n}")
        try:
            cand.mkdir()
            return cand
        except FileExistsError:
            continue
    raise RuntimeError(f"could not claim a run dir under {run_dir.parent}")


def run(
    target: str = "sde",
    *,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    jobs_dir: Optional[Path] = None,
    tasks_dir: Optional[Path] = None,
    reflections_path: Optional[Path] = None,
    repo_root: Optional[Path] = None,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    min_support: int = DEFAULT_MIN_SUPPORT,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """One shadow pass.  Returns a report; writes only under the learn dir."""
    mode = prompt_variant_mode(flags_path)
    report: Dict[str, Any] = {"mode": mode, "target": target, "status": "off",
                              "candidates": [], "live_changed": False}
    if mode == "off":
        return report
    if mode == "on":
        raise PromptVariantLiveRefused(
            "prompt_variant=on is reserved: prompts are never promoted live by this module")

    baseline, source, source_sha = load_baseline(target, repo_root)
    if reflections_path:
        raw = reflections_from_file(Path(reflections_path))
    elif jobs_dir:
        raw = reflections_from_jobs(Path(jobs_dir), Path(tasks_dir) if tasks_dir else None)
    else:
        raw = []
    reflections, dropped = class_o_only(raw)
    themes = cluster_themes(reflections, min_support)

    stamp = (now or _now()).strftime("%Y%m%dT%H%M%SZ")
    root = learn_dir(flags_path, state_dir) / CANDIDATES_DIR
    run_dir = root / target_slug(target) / stamp
    base_entry = {"id": "baseline", "themes": [], "scores": score([], reflections),
                  "chars": len(baseline)}
    entries = [base_entry]
    refused: List[Dict[str, Any]] = []
    proposer = ReflectiveProposer()
    for i, cand in enumerate(proposer.propose(baseline, themes, max_candidates), 1):
        cid = f"candidate-{i}"
        # Scan what the proposer added; the baseline is already reviewed in git.
        hits = scan_class_p(cand["text"][len(baseline.rstrip("\n")):])
        if hits:
            refused.append({"id": cid, "reason": "class-P markers in candidate", "hits": hits})
            continue
        entries.append({"id": cid, "themes": cand["themes"], "text": cand["text"],
                        "scores": score(cand["themes"], reflections),
                        "chars": len(cand["text"])})

    front = pareto_front(entries)
    on_front = [e for e in entries if e["id"] in front and e["id"] != "baseline"]
    best = max(on_front, key=lambda e: (sum(e["scores"]), -e["chars"]), default=None)

    report.update({
        "status": "candidates" if len(entries) > 1 else "no-candidates",
        "run_dir": str(run_dir) if len(entries) > 1 else None,
        "reflections": len(reflections), "dropped_non_class_o": dropped,
        "themes": [{"key": t["key"], "cards": len(t["cards"])} for t in themes],
        "candidates": [e["id"] for e in entries[1:]], "refused": refused,
        "pareto_front": front, "selected": best["id"] if best else None,
    })

    if len(entries) > 1:
        run_dir = _claim_run_dir(run_dir)
        report["run_dir"] = str(run_dir)
        (run_dir / "baseline.md").write_text(baseline, encoding="utf-8")
        for e in entries[1:]:
            (run_dir / f"{e['id']}.md").write_text(e["text"], encoding="utf-8")
            (run_dir / f"{e['id']}.diff").write_text(_diff(baseline, e["text"], source),
                                                     encoding="utf-8")
        meta = {
            "ts": stamp, "mode": mode, "target": target, "flag": FLAG_NAME,
            "baseline_source": source, "baseline_source_blob": source_sha,
            "rollback": f"live prompt unchanged; previous version = git history of {source}",
            "proposer": proposer.name, "gepa_package_available": gepa_available(),
            "max_candidates": max_candidates, "min_support": min_support,
            # IDs only: card + round, never the review text of the source.
            "reflection_sources": sorted({f"{r.get('card')}.r{r.get('round')}" for r in reflections}),
            "dropped_non_class_o": dropped,
            "themes": report["themes"],
            "entries": [{k: e[k] for k in ("id", "themes", "scores", "chars")} for e in entries],
            "refused": refused, "pareto_front": front, "selected": report["selected"],
            "live_changed": False,
        }
        (run_dir / "meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n",
                                           encoding="utf-8")

    root.mkdir(parents=True, exist_ok=True)
    row = {"ts": stamp, "mode": mode, "target": target, "status": report["status"],
           "run_dir": report["run_dir"], "reflections": len(reflections),
           "themes": len(themes), "candidates": report["candidates"],
           "selected": report["selected"], "live_changed": False}
    with open(root / INDEX_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")
    return report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m factory.learn.gepa_scaffold",
        description="L2 GEPA scaffold: write shadow prompt/skill candidates from Claude review "
                    "reflections (mode from the prompt_variant flag; never changes live prompts).")
    ap.add_argument("--target", default="sde", help="'sde' (default) or 'skill:<repo-relative path>'")
    ap.add_argument("--jobs-dir", help="read <card>.rN.review.md reflections from here")
    ap.add_argument("--tasks-dir", help="task specs (data class) for --jobs-dir reflections")
    ap.add_argument("--reflections", help="JSONL reflections fixture (overrides --jobs-dir)")
    ap.add_argument("--flags-path")
    ap.add_argument("--state-dir", help="learn dir (default $FACTORY_LEARN_STATE_DIR or state/learn)")
    ap.add_argument("--max-candidates", type=int, default=DEFAULT_MAX_CANDIDATES)
    ap.add_argument("--min-support", type=int, default=DEFAULT_MIN_SUPPORT)
    args = ap.parse_args(argv)
    try:
        report = run(
            args.target, flags_path=args.flags_path, state_dir=args.state_dir,
            jobs_dir=Path(args.jobs_dir) if args.jobs_dir else None,
            tasks_dir=Path(args.tasks_dir) if args.tasks_dir else None,
            reflections_path=Path(args.reflections) if args.reflections else None,
            max_candidates=args.max_candidates, min_support=args.min_support)
    except PromptVariantLiveRefused as e:
        print(f"PROMPT VARIANT REFUSED: {e}", file=sys.stderr)
        return 2
    except ValueError as e:
        print(f"PROMPT VARIANT ERROR: {e}", file=sys.stderr)
        return 1
    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
