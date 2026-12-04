"""L1a skills auto-promotion — plan v3 §12.5 / L1a (factory-48a).

Turns merged factory cards that passed Claude review and the CI merge gate
into Hermes skill candidates.

Flag ``skills_autopromote`` (config/factory-flags.yaml), ``off|shadow|on``,
default ``off``:

* ``off``    — complete no-op: nothing is read or written.
* ``shadow`` — for each eligible card, write a candidate skill
  (``SKILL.md``), a unified diff against the Hermes skills dir
  (``skill.diff``) and ``meta.json`` under
  ``state/learn/skill-candidates/<card>/``.  The Hermes skills dir is never
  written.
* ``on``     — as shadow, and also write the skill into
  ``$HERMES_HOME/skills/factory-learned/<card>/SKILL.md``.  Flipping the flag
  to ``on`` needs the maintainer's approval; this module never changes the flag.

The mode always comes from the flag; there is no override argument, so live
promotion cannot be enabled without the flag.

Eligibility (all required, read from ``$HERMES_HOME/handoffs/jobs``):

1. ``<card>.merged`` exists (the PR was merged).
2. The last ``<card>.rN.status`` has ``verdict=APPROVE`` from a Claude review
   (``review_route`` is one of the merge-gate allowlist routes, or
   ``<card>.rN.review.md.claude`` exists with ``VERDICT: APPROVE``).
   Grok-only / provisional approvals do not count.
3. CI green: that status has ``tests=0`` and the newest
   ``<card>.merge-*.tests.log`` (the merge-gate full-suite run) reports
   passes and no failures or errors.

Class-P content never enters skills: a card whose task spec says
``Data class: P`` (with or without markdown bold) is refused, and every
candidate is scanned for class-P
markers (labelled/bare PII, credentials, personal KB paths, class-P data
declarations) before anything is written.  A refused card gets only a
``meta.json`` with the reason and the marker indices — never the content
and never the matched text.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from factory import external_names
from factory import flags as _flags
from factory.flags import REPO_ROOT
from factory.kb.skill_scan import CLASS_P_DATA_INDICATORS, IGNORE_LINE_RE

FLAG_NAME = "skills_autopromote"
MODES = ("off", "shadow", "on")
SKILL_CATEGORY = "factory-learned"

_CARD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_STATUS_RE = re.compile(r"^(?P<card>.+?)\.r(?P<round>\d+)\.status$")
_HOME_PATH_RE = re.compile(r"/(?:Users|home)/[^/\s]+/")

# Claude review routes accepted by the merge gate (factory-merge-pr.sh:37).
CLAUDE_ROUTES = frozenset((
    "hermes-cron-claude-native",
    "hermes-cron-claude-tokenfile-fallback",
))


# Class-P markers: the shared personal-data indicators from the KB skill
# scanner plus markers that only make sense for learned skills.
CLASS_P_MARKERS: List[str] = CLASS_P_DATA_INDICATORS + [
    # Personal KB / memory locations
    external_names.KB_LOCATION_PATTERN,
    # Personal content markers
    r"\b(my\s+preference|my\s+memory|personal\s+data)\b",
    # A class-P data declaration (task spec header, decision rows)
    r"\bdata[ _-]?class\s*[:=]\s*(class-)?P\b",
]
_MARKERS_RE: List[re.Pattern] = [re.compile(p, re.IGNORECASE) for p in CLASS_P_MARKERS]
# The task-spec header declaring a class-P card, handling markdown bold in
# both "Data" and "P" parts:  **Data class:** P / Data class: **P** / etc.
_TASK_CLASS_P_RE = re.compile(
    r"Data\s+class\s*:[\s*]*(?:class-)?P",
    re.IGNORECASE,
)


# ── flag + paths ──────────────────────────────────────────────────────

def skills_autopromote_mode(flags_path: Optional[str] = None) -> str:
    """Return the flag value (off | shadow | on); anything else => off."""
    return _flags.skills_autopromote_mode(flags_path)


def hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"))


def default_jobs_dir() -> Path:
    return hermes_home() / "handoffs" / "jobs"


def default_tasks_dir() -> Path:
    return hermes_home() / "handoffs" / "tasks"


def default_skills_dir() -> Path:
    return hermes_home() / "skills"


def default_candidates_dir() -> Path:
    return Path(REPO_ROOT) / "state" / "learn" / "skill-candidates"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


# ── eligibility ───────────────────────────────────────────────────────

_VERDICT_LINE_RE = re.compile(r"^\s*\**\s*VERDICT\s*:\s*\**\s*(.+?)\s*\**\s*$", re.M)


def _claude_file_verdict(path: Path) -> Optional[str]:
    """Return the last ``VERDICT:`` value in a ``.review.md.claude`` file, upper-cased.

    ``None`` when the file is missing or has no ``VERDICT:`` line.
    """
    text = _read(path)
    if not text:
        return None
    found = _VERDICT_LINE_RE.findall(text)
    return found[-1].strip().upper() if found else None


def _rounds(card: str, jobs_dir: Path) -> List[int]:
    out = []
    for p in jobs_dir.glob(f"{card}.r*.status"):
        m = _STATUS_RE.match(p.name)
        if m and m.group("card") == card:
            out.append(int(m.group("round")))
    return sorted(out)


def _merge_tests_green(card: str, jobs_dir: Path) -> Tuple[bool, str]:
    logs = sorted(jobs_dir.glob(f"{card}.merge-*.tests.log"))
    if not logs:
        return False, "no merge-gate test log"
    text = _read(logs[-1]) or ""
    # Judge only the final pytest summary line, not captured test output.
    summaries = [ln for ln in text.splitlines()
                 if re.search(r"\b\d+\s+(passed|failed|errors?)\b", ln)
                 and re.search(r"\bin\s+[\d.]+s\b", ln)]
    summary = summaries[-1] if summaries else ""
    if re.search(r"\b\d+\s+(failed|errors?)\b", summary):
        return False, f"merge-gate tests failed ({logs[-1].name})"
    if not re.search(r"\b\d+\s+passed\b", summary):
        return False, f"merge-gate test log has no pass summary ({logs[-1].name})"
    return True, logs[-1].name


def _parse_status_tokens(status: str) -> Dict[str, str]:
    """Parse key=value tokens from a status line, stopping at the next key.

    Unlike a simple split, this handles ``verdict=APPROVE agy_advisory=APPROVE``
    and similar where the factory-job appends additional tokens after the
    verdict.  Multi-word values (e.g. ``CHANGES REQUESTED``) are preserved.
    """
    result: Dict[str, str] = {}
    tokens = status.split()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if '=' in tok:
            key, _, val = tok.partition('=')
            parts = [val]
            i += 1
            # Collect subsequent bare tokens until the next key=value or EOL
            while i < len(tokens) and '=' not in tokens[i]:
                parts.append(tokens[i])
                i += 1
            value = ' '.join(parts)
            if key not in result:
                result[key] = value
        else:
            i += 1  # Skip non-key=value tokens (like "done")
    return result


def check_eligibility(card: str, jobs_dir: Path) -> Dict[str, Any]:
    """Return {"eligible": bool, "reason": str, ...} for one card."""
    if not _CARD_RE.match(card):
        return {"eligible": False, "reason": "invalid card id"}
    if not (jobs_dir / f"{card}.merged").exists():
        return {"eligible": False, "reason": "not merged"}
    rounds = _rounds(card, jobs_dir)
    if not rounds:
        return {"eligible": False, "reason": "no round status"}
    final = rounds[-1]
    status = _read(jobs_dir / f"{card}.r{final}.status") or ""
    tokens = _parse_status_tokens(status.strip())
    verdict = tokens.get("verdict", "NONE")
    if verdict != "APPROVE":
        return {"eligible": False, "reason": f"final verdict {verdict}", "final_round": final}
    review_route = tokens.get("review_route", "")
    # Finding #1: use the exact allowlist from the merge gate.
    claude = (review_route in CLAUDE_ROUTES) or (
        _claude_file_verdict(jobs_dir / f"{card}.r{final}.review.md.claude") == "APPROVE"
    )
    if not claude:
        return {"eligible": False, "reason": "approval not from Claude", "final_round": final}
    m_t = re.search(r"\btests=(\d+)", status)
    if not m_t or m_t.group(1) != "0":
        return {"eligible": False, "reason": "final round tests not green", "final_round": final}
    green, detail = _merge_tests_green(card, jobs_dir)
    if not green:
        return {"eligible": False, "reason": detail, "final_round": final}
    engines = []
    for r in rounds:
        m_e = re.search(r"engine=(\w+)", _read(jobs_dir / f"{card}.r{r}.status") or "")
        engines.append(m_e.group(1) if m_e else "unknown")
    return {
        "eligible": True,
        "reason": "merged, Claude APPROVE, CI green",
        "final_round": final,
        "engines": engines,
        "merge_tests_log": detail,
    }


def is_class_p_card(card: str, tasks_dir: Path) -> Tuple[bool, str]:
    """Return (refuse, reason).  A missing task spec is refused (unknown class)."""
    text = _read(tasks_dir / f"{card}.md")
    if text is None:
        return True, "no task spec (data class unknown)"
    if _TASK_CLASS_P_RE.search(text):
        return True, "card data class P"
    return False, ""


# ── class-P scan ──────────────────────────────────────────────────────

def scan_class_p(text: str) -> List[Dict[str, Any]]:
    """Scan every line (frontmatter included) for class-P markers.

    Returns [{"line": n, "marker": <pattern index>}]; the matched text is
    deliberately not returned so refusals never echo personal data.
    """
    hits: List[Dict[str, Any]] = []
    for n, line in enumerate(text.splitlines(), 1):
        if IGNORE_LINE_RE.search(line):
            continue
        for i, rx in enumerate(_MARKERS_RE):
            if rx.search(line):
                hits.append({"line": n, "marker": i})
                break
    return hits


# ── candidate build ───────────────────────────────────────────────────

def _section(text: str, heading: str) -> str:
    m = re.search(rf"^##\s+{re.escape(heading)}\s*$(.*?)(?=^##\s|\Z)", text, re.M | re.S)
    return m.group(1).strip() if m else ""


def _title(card: str, text: str) -> str:
    first = text.splitlines()[0] if text else ""
    m = re.match(rf"#\s*{re.escape(card)}\s*[—–-]+\s*(.+)", first)
    if m:
        return m.group(1).strip()
    return first.lstrip("# ").strip() or card


def _files_changed(card: str, jobs_dir: Path, final_round: int) -> List[str]:
    for r in range(final_round, 0, -1):
        diff = _read(jobs_dir / f"{card}.r{r}.pr.diff")
        if diff:
            files = re.findall(r"^diff --git a/(\S+) b/\S+", diff, re.M)
            return sorted(dict.fromkeys(files))
    return []


def _normalize(text: str) -> str:
    """Home-directory paths become ``~/`` (no usernames in skills)."""
    return _HOME_PATH_RE.sub("~/", text)


def build_candidate(card: str, info: Dict[str, Any], jobs_dir: Path, tasks_dir: Path) -> str:
    """Return the candidate SKILL.md text for an eligible card."""
    spec = _read(tasks_dir / f"{card}.md") or ""
    title = _title(card, spec)
    scope = _section(spec, "Scope") or "(no scope section in task spec)"
    out_of_scope = _section(spec, "Out of scope")
    files = _files_changed(card, jobs_dir, info["final_round"])
    engines = info.get("engines", [])
    desc = title.replace('"', "'")
    lines = [
        "---",
        f"name: factory-{card}",
        f'description: "Learned from merged factory card {card}: {desc}"',
        "version: 0.1.0",
        "author: factory skills_autopromote (L1a)",
        "metadata:",
        "  hermes:",
        f"    category: {SKILL_CATEGORY}",
        "    tags: [factory, learned]",
        "  factory:",
        f"    source_card: {card}",
        f"    rounds: {info['final_round']}",
        f"    engines: [{', '.join(engines)}]",
        "    evidence: merged + Claude APPROVE + merge-gate tests green",
        "---",
        "",
        f"# {title}",
        "",
        "## When to Use",
        "",
        f"A factory card with a similar goal to `{card}` ({title}).",
        f"This approach merged after {info['final_round']} round(s) "
        f"(engines: {', '.join(engines) or 'unknown'}) with Claude approval and a green merge gate.",
        "",
        "## Approach that passed review",
        "",
        scope,
        "",
    ]
    if out_of_scope:
        lines += ["## Kept out of scope", "", out_of_scope, ""]
    if files:
        lines += ["## Files touched", ""] + [f"- `{f}`" for f in files] + [""]
    return _normalize("\n".join(lines))


def _skill_rel(card: str) -> str:
    return f"{SKILL_CATEGORY}/{card}/SKILL.md"


def skill_diff(card: str, new_text: str, skills_dir: Path) -> str:
    rel = _skill_rel(card)
    old = _read(skills_dir / rel) or ""
    return "".join(difflib.unified_diff(
        old.splitlines(keepends=True),
        new_text.splitlines(keepends=True),
        fromfile=f"a/{rel}" if old else "/dev/null",
        tofile=f"b/{rel}",
    ))


# ── writes ────────────────────────────────────────────────────────────

def _write_meta(cand_dir: Path, meta: Dict[str, Any]) -> None:
    cand_dir.mkdir(parents=True, exist_ok=True)
    (cand_dir / "meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")


def _refuse(cand_dir: Path, meta: Dict[str, Any]) -> None:
    # Drop any earlier candidate content so a refused card holds no content.
    for name in ("SKILL.md", "skill.diff"):
        try:
            (cand_dir / name).unlink()
        except FileNotFoundError:
            pass
    _write_meta(cand_dir, meta)


def merged_cards(jobs_dir: Path) -> List[str]:
    return sorted(p.name[: -len(".merged")] for p in jobs_dir.glob("*.merged"))


def promote(
    cards: Optional[List[str]] = None,
    *,
    flags_path: Optional[str] = None,
    jobs_dir: Optional[Path] = None,
    tasks_dir: Optional[Path] = None,
    candidates_dir: Optional[Path] = None,
    skills_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run one promotion pass.  Mode comes only from the flag."""
    mode = skills_autopromote_mode(flags_path)
    report: Dict[str, Any] = {"mode": mode, "candidates": [], "promoted": [],
                              "refused": [], "skipped": []}
    if mode == "off":
        return report

    jobs_dir = Path(jobs_dir or default_jobs_dir())
    tasks_dir = Path(tasks_dir or default_tasks_dir())
    candidates_dir = Path(candidates_dir or default_candidates_dir())
    skills_dir = Path(skills_dir or default_skills_dir())

    for card in (cards if cards is not None else merged_cards(jobs_dir)):
        info = check_eligibility(card, jobs_dir)
        if not info["eligible"]:
            report["skipped"].append({"card": card, "reason": info["reason"]})
            continue
        cand_dir = candidates_dir / card
        meta = {"card": card, "mode": mode, "ts": _now_iso(),
                "final_round": info["final_round"], "engines": info["engines"],
                "merge_tests_log": info["merge_tests_log"]}

        refuse, why = is_class_p_card(card, tasks_dir)
        if refuse:
            _refuse(cand_dir, {**meta, "status": "refused", "reason": why})
            report["refused"].append({"card": card, "reason": why})
            continue

        text = build_candidate(card, info, jobs_dir, tasks_dir)
        hits = scan_class_p(text)
        if hits:
            why = "class-P markers in candidate"
            _refuse(cand_dir, {**meta, "status": "refused", "reason": why, "hits": hits})
            report["refused"].append({"card": card, "reason": why, "hits": hits})
            continue

        cand_dir.mkdir(parents=True, exist_ok=True)
        (cand_dir / "SKILL.md").write_text(text)
        (cand_dir / "skill.diff").write_text(skill_diff(card, text, skills_dir))
        status = "candidate"
        if mode == "on":
            target = skills_dir / _skill_rel(card)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
            status = "promoted"
            report["promoted"].append({"card": card, "path": str(target)})
        _write_meta(cand_dir, {**meta, "status": status})
        report["candidates"].append({"card": card, "dir": str(cand_dir)})
    return report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m factory.learn.skills_promote",
        description="Promote merged, Claude-approved, CI-green cards into skill candidates "
                    "(mode from the skills_autopromote flag).")
    ap.add_argument("--card", action="append", help="card id (repeatable); default: all merged cards")
    ap.add_argument("--jobs-dir")
    ap.add_argument("--tasks-dir")
    args = ap.parse_args(argv)
    report = promote(
        args.card,
        jobs_dir=Path(args.jobs_dir) if args.jobs_dir else None,
        tasks_dir=Path(args.tasks_dir) if args.tasks_dir else None,
    )
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
