"""Fail-closed leak check on commit messages, PR text and the OSS export tree.

Flags recalled lesson-memory text (``factory.memory.kb_recall``) and class-P /
personal-class KB content if it appears in:
  - commit messages (``check_commit_messages`` / ``check_branch_commits``),
  - the visible PR title or body (``check_pr_text``),
  - a given export tree (``check_export_tree``).
Any hit makes the check fail. The hidden ``<!-- factory-card: ... -->`` comment
and the ids in the recall job artifact do not count as hits.

PR text and commit messages get only the recalled-text, personal-term and
class-P (``privacy_reason``) checks. The OSS export forbid-list is applied only
by ``check_export_tree``, which calls the existing export scan
(``factory.export_pipeline._scan_tree``) and adds the checks above on top. The
later export card calls ``check_export_tree(path)``.

``load_context(card)`` loads the round's recalled texts with a temporary jobs dir
(no job artifact is rewritten). Flag ``factory_kb_recall`` off or shadow means no
recalled text and no KB read. With the flag on, a recall timeout or error is a
problem (fail closed).
"""
from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, List, NamedTuple, Optional, Sequence, Tuple

from factory.external_names import kb_root_from_env
from factory.flags import factory_kb_recall_mode
from factory.memory.dreaming.job import _load_private_terms, privacy_reason
from factory.memory.kb_recall import recall_kb
from factory.pr_description import visible_text

MIN_FRAGMENT_CHARS = 24
# Git trailers carry the commit's co-author identity (name <email>); they are git
# metadata, not leaked content, so the class-P email pattern must not reject them.
_TRAILER_RE = re.compile(r"^\s*(?:Co-authored-by|Signed-off-by)\s*:\s*[^<\n]*<[^>\n]+>\s*$",
                         re.IGNORECASE | re.MULTILINE)
_FRAGMENT_SPLIT_RE = re.compile(r"\n+|(?<=[.!?;])\s+")

Run = Callable[[List[str]], Tuple[int, str]]


class LeakContext(NamedTuple):
    recalled_texts: List[str]
    kb_root: Optional[str]   # KB root for private terms (None = recall off, no KB read)
    problems: List[str]      # load failures; non-empty means fail closed


def load_context(card: str, *, flags_path: Optional[str] = None,
                 kb_root: Optional[str] = None) -> LeakContext:
    """The round's recalled texts for ``card`` (empty unless the recall flag is on)."""
    mode = factory_kb_recall_mode(flags_path) if flags_path else factory_kb_recall_mode()
    if mode != "on":
        return LeakContext([], str(kb_root) if kb_root else None, [])
    with tempfile.TemporaryDirectory(prefix="leak-check-recall-") as jobs_dir:
        try:
            result = recall_kb(card, 0, jobs_dir, flags_path=flags_path, kb_root=kb_root)
        except Exception as e:  # fail closed: the check cannot run without the texts
            return LeakContext([], kb_root, [f"leak check: cannot load recalled KB text ({type(e).__name__})"])
    root = str(kb_root) if kb_root else kb_root_from_env()
    if result.get("timeout"):
        return LeakContext([], root, ["leak check: KB recall timed out; cannot verify text"])
    if result.get("error"):
        return LeakContext([], root, ["leak check: KB recall failed; cannot verify text"])
    return LeakContext(list(result.get("entry_texts") or []), root, [])


def _norm(text: str) -> str:
    """Whitespace collapsed and case folded, so a re-wrapped or re-cased copy still matches."""
    return re.sub(r"\s+", " ", text or "").strip().casefold()


def _fragments(entry: str) -> List[str]:
    """The whole entry plus its lines and sentences of at least MIN_FRAGMENT_CHARS."""
    whole = _norm(entry)
    frags = [whole] if whole else []
    for part in _FRAGMENT_SPLIT_RE.split(entry or ""):
        part = _norm(part)
        if len(part) >= MIN_FRAGMENT_CHARS and part not in frags:
            frags.append(part)
    return frags


def _recalled_hit(text: str, recalled_texts: Optional[Sequence[str]]) -> bool:
    hay = _norm(text)
    return bool(hay) and any(f in hay for t in (recalled_texts or []) for f in _fragments(t))


def check_text(text: str, recalled_texts: Optional[Sequence[str]] = None,
               personal_terms: Optional[Sequence[str]] = None,
               kb_root: str | Path | None = None) -> List[str]:
    """Problems in ``text`` (empty = clean): recalled text, personal terms, class-P content."""
    problems: List[str] = []
    if not text:
        return problems
    if _recalled_hit(text, recalled_texts):
        problems.append("recalled KB text appears in text")
    if any(term and term in text for term in (personal_terms or [])):
        problems.append("personal-class KB content appears in text")
    try:
        private = _load_private_terms(Path(kb_root)) if kb_root else []
    except Exception as e:  # fail closed
        problems.append(f"could not load private terms ({type(e).__name__})")
        private = []
    reason = privacy_reason(text, private)
    if reason:
        problems.append(f"class-P content appears in text ({reason})")
    return problems


def check_commit_messages(messages: Sequence[str], recalled_texts: Optional[Sequence[str]] = None,
                          personal_terms: Optional[Sequence[str]] = None,
                          kb_root: str | Path | None = None) -> List[str]:
    problems: List[str] = []
    for i, msg in enumerate(messages):
        for p in check_text(_TRAILER_RE.sub("", msg or ""), recalled_texts, personal_terms, kb_root):
            problems.append(f"commit {i}: {p}")
    return problems


def _default_run(cmd: List[str]) -> Tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
        return p.returncode, p.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return 127, ""


def check_branch_commits(repo: str, rev_range: str, recalled_texts: Optional[Sequence[str]] = None,
                         personal_terms: Optional[Sequence[str]] = None,
                         kb_root: str | Path | None = None, run: Optional[Run] = None) -> List[str]:
    """Check every commit message in ``git log <rev_range>``. Fails closed if git fails."""
    rc, out = (run or _default_run)(["git", "-C", repo, "log", "--format=%B%x00", rev_range])
    if rc != 0:
        return [f"leak check: cannot read commit messages for {rev_range} (git rc={rc})"]
    messages = [m.strip() for m in out.split("\x00") if m.strip()]
    return check_commit_messages(messages, recalled_texts, personal_terms, kb_root)


def check_pr_text(title: str, body: str, recalled_texts: Optional[Sequence[str]] = None,
                  personal_terms: Optional[Sequence[str]] = None,
                  kb_root: str | Path | None = None) -> List[str]:
    """Check the PR title and the *visible* body (hidden card comment stripped)."""
    problems = [f"title: {p}" for p in check_text(title or "", recalled_texts, personal_terms, kb_root)]
    for p in check_text(visible_text(body or ""), recalled_texts, personal_terms, kb_root):
        problems.append(f"body: {p}")
    return problems


def check_export_tree(path: str | Path, recalled_texts: Optional[Sequence[str]] = None,
                      personal_terms: Optional[Sequence[str]] = None,
                      kb_root: str | Path | None = None) -> List[str]:
    """Check an export tree: the existing export forbid-list scan plus ``check_text`` per file."""
    from factory.export_pipeline import _scan_tree
    root = Path(path)
    if not root.is_dir():
        return [f"export tree does not exist: {root}"]
    problems = [f"{hit['file']}: forbid-list hit ({hit['kind']})" for hit in _scan_tree(root)]
    for p in sorted(root.rglob("*")):
        if p.is_dir() or p.is_symlink():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError as e:  # fail closed: an unreadable file cannot be verified
            problems.append(f"{p.relative_to(root)}: unreadable ({type(e).__name__})")
            continue
        for prob in check_text(text, recalled_texts, personal_terms, kb_root):
            problems.append(f"{p.relative_to(root)}: {prob}")
    return problems
