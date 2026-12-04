"""factory.kb.skill_scan — Scan skills for class P content before sync.

When cloud engines (agy, cloud) sync skills, the skills may contain
class P (personal) data that should never leave the local environment.
This module scans skill files for class P indicators and reports
violations.

Design:
  - Personal memory is class P: local engines only (strands, hermes).
  - No personal data committed to this repo.
  - Feature flag: worker_kb (off by default). Rollback: flag off.

Usage:
    from factory.kb.skill_scan import scan_skills_for_class_p
    violations = scan_skills_for_class_p(skills_dir, kb_root)
    if violations:
        raise PermissionError(f"Class P content found in skills: {violations}")
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List

from factory import external_names
from factory.kb.client import _is_worker_kb_enabled
from factory.kb.server import _read_entry, _resolve_root

# Feature flag for skill scanning
SKILL_SCAN_FLAG = "worker_kb"

# Skills that are themselves about personal memory and are local-only.
# They are never synced to cloud engines, so they are not scanned (and do
# not cause every cloud preflight to be refused).  Use
# cloud_syncable_skills() to get the set of skills a cloud sync may ship.
LOCAL_ONLY_SKILLS = frozenset({external_names.PERSONAL_AGENT_SKILL})

# Class P indicators — patterns that suggest personal data.
# These are deliberately narrow: they match labelled personal data
# (``key: value`` with a value) and specific personal paths, not ordinary
# skill prose.  Unlabelled personal data is caught by the KB-vs-skills
# comparison in scan_skills_for_class_p.  YAML frontmatter (between the
# leading ``---`` lines) is skipped, and commit trailers such as
# ``Co-Authored-By:`` are ignored.
#
# CLASS_P_DATA_INDICATORS are the patterns that match personal *data*; they
# are shared with the dreaming dataset privacy filter
# (factory.memory.dreaming.job).  The location / prose markers below them
# only make sense for skill files.
CLASS_P_DATA_INDICATORS: List[str] = [
    # Labelled personal identifiers
    r"\b(email|phone|address|ssn|social[ ._]security|passport)\s*[:=]\s*\S",
    # Labelled financial data
    r"\b(credit[ ._]card|bank[ ._]account|salary|income)\s*[:=]\s*\S",
    # Labelled credentials
    r"\b(password|secret|api[ ._]key|private[ ._]key)\s*[:=]\s*\S",
    # Labelled KB preference content
    r"\bpreference\s*[:=]\s*\S",
    # Bare PII: email address, phone number with separators
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
    r"(?<![\w.-])(\(\d{3}\)\s?|\d{3}[-.])\d{3}[-.]\d{4}(?![\w.-])",
]
_CLASS_P_INDICATORS: List[str] = CLASS_P_DATA_INDICATORS + [
    # Personal KB location
    external_names.KB_LOCATION_PATTERN,
    # Personal content markers
    r"\b(my\s+preference|my\s+memory|personal\s+data)\b",
]

# Compiled regexes for faster matching
_CLASS_P_RE: List[re.Pattern] = [re.compile(p, re.IGNORECASE) for p in _CLASS_P_INDICATORS]

# Lines that are never personal data (commit trailers, noreply addresses).
IGNORE_LINE_RE = re.compile(
    r"^\s*(co-authored-by|signed-off-by)\s*:|noreply@", re.IGNORECASE
)
_IGNORE_LINE_RE = IGNORE_LINE_RE


def _is_class_p_content(text: str) -> bool:
    """Return True if *text* contains class P indicators."""
    if IGNORE_LINE_RE.search(text):
        return False
    for pattern in _CLASS_P_RE:
        if pattern.search(text):
            return True
    return False


def _body_lines(text: str) -> List[tuple[int, str]]:
    """Return (line_number, line) pairs, skipping leading YAML frontmatter."""
    lines = text.splitlines()
    start = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                start = i + 1
                break
    return [(n, line) for n, line in enumerate(lines, 1) if n > start]


def _is_local_only(rel: Path) -> bool:
    """True if *rel* (relative to the skills dir) belongs to a local-only skill."""
    return bool(rel.parts) and rel.parts[0] in LOCAL_ONLY_SKILLS


def cloud_syncable_skills(skills_dir: str | Path) -> List[str]:
    """Return the names of top-level skills a cloud sync may ship."""
    path = Path(skills_dir)
    if not path.is_dir():
        return []
    return sorted(
        p.name for p in path.iterdir() if p.name not in LOCAL_ONLY_SKILLS
    )


def scan_skills_for_class_p(
    skills_dir: str | Path,
    kb_root: str | None = None,
    flags_path: str | None = None,
) -> List[Dict[str, Any]]:
    """Scan skill files for class P content.

    Args:
        skills_dir: Path to the directory containing skill files.
        kb_root: Path to the KB repository root (for comparison).  When
            None, it is resolved like the KB client does
            (``KB_MEMORY_ROOT``, then ``DEFAULT_ROOT``).
        flags_path: Optional path to factory-flags.yaml.

    Returns:
        List of violation dicts with 'file', 'line', 'indicator'.
        Empty list means no violations found.

    Raises:
        RuntimeError: if worker_kb flag is off.
    """
    # Check feature flag
    if not _is_worker_kb_enabled(flags_path=flags_path):
        raise RuntimeError(
            f"worker_kb flag is off; skill scanning is disabled. "
            "Set worker_kb: on in factory-flags.yaml."
        )

    violations: List[Dict[str, Any]] = []
    # Treat empty or missing skills_dir as "nothing to scan".
    if not skills_dir:
        return violations
    skills_path = Path(skills_dir)
    if not skills_path.is_dir():
        return violations

    # Collect all KB content for cross-reference.  The root is always
    # resolved (env var, then DEFAULT_ROOT) so the comparison is not
    # silently skipped when the caller passes no root.
    kb_entries: List[str] = []
    kb_path = _resolve_root(kb_root)
    if kb_path.exists():
        for mtype in ("preference", "fact", "episodic", "trace", "policy"):
            type_dir = kb_path / mtype
            if not type_dir.exists():
                continue
            for filepath in sorted(type_dir.glob("*.md")):
                try:
                    entry = _read_entry(filepath)
                    content = entry.get("content", "")
                    if content:
                        kb_entries.append(content)
                except Exception:
                    continue

    # Read every cloud-syncable file once (local-only skills are skipped).
    skill_files: List[tuple[str, str]] = []
    for filepath in sorted(skills_path.rglob("*")):
        if not filepath.is_file():
            continue
        rel_path = filepath.relative_to(skills_path)
        if _is_local_only(rel_path):
            continue
        try:
            skill_files.append((str(rel_path), filepath.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            continue

    for rel, text in skill_files:
        for line_num, line in _body_lines(text):
            if _is_class_p_content(line):
                violations.append({
                    "file": rel,
                    "line": line_num,
                    "indicator": _get_matching_indicator(line),
                })

    # Cross-reference: check if any KB entry content appears in skill files.
    # This catches unlabelled personal data (emails, phone numbers, etc.)
    # that the regex patterns might miss.
    if kb_entries:
        for rel, skill_text in skill_files:
            for kb_content in kb_entries:
                # Check if any KB content (or meaningful substrings)
                # appears in the skill file.
                kb_lines = kb_content.splitlines()
                for kb_line in kb_lines:
                    kb_line = kb_line.strip()
                    if len(kb_line) < 10:
                        continue  # Skip very short lines (noise)
                    if kb_line in skill_text:
                        # Avoid duplicate violations for the same file
                        if not any(v["file"] == rel for v in violations):
                            violations.append({
                                "file": rel,
                                "line": 0,
                                "indicator": "kb_content",
                            })
                        break  # One match per skill file is enough

    return violations


def _get_matching_indicator(line: str) -> str:
    """Return the first matching class P indicator for a line."""
    for pattern in _CLASS_P_RE:
        m = pattern.search(line)
        if m:
            return m.group(0).strip()[:80]  # Truncate for readability
    return "unknown"


def scan_and_refuse_if_class_p(
    skills_dir: str | Path,
    kb_root: str | None = None,
    flags_path: str | None = None,
) -> None:
    """Scan skills and raise PermissionError if class P content is found.

    Args:
        skills_dir: Path to the directory containing skill files.
        kb_root: Path to the KB repository root.
        flags_path: Optional path to factory-flags.yaml.

    Raises:
        RuntimeError: if worker_kb flag is off.
        PermissionError: if class P content is found in skills.
    """
    violations = scan_skills_for_class_p(
        skills_dir=skills_dir,
        kb_root=kb_root,
        flags_path=flags_path,
    )
    if violations:
        raise PermissionError(
            f"Class P content found in skills — sync refused. "
            f"Violations: {len(violations)} file(s) with class P indicators. "
            f"Details: {violations}"
        )


def is_cloud_engine(engine: str) -> bool:
    """Return True if the engine is a cloud engine (not local).

    Cloud engines (agy, cloud) should never access the KB directly.
    """
    return engine not in ("hermes", "strands")


def check_engine_kb_access(engine: str) -> bool:
    """Check whether an engine is allowed to access the KB.

    Args:
        engine: The engine name.

    Returns:
        True if the engine is allowed to access the KB (local only).
        False if the engine is cloud and should be refused.
    """
    if is_cloud_engine(engine):
        return False
    return True
