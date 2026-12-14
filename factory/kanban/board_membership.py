"""Card -> board membership by target repo (factory-216), free of third-party imports.

Shared by the metrics collector (board filter) and the kanban mirror, which runs under whatever
python3 the host offers (possibly without PyYAML).
"""
from __future__ import annotations

import os
import re
from typing import Any, Optional

_CARD_ID_RE = re.compile(r"factory-[A-Za-z0-9-]+")
# Same parser as factory.learn.lesson_levels._REPO_LINE_RE (the job's Repo: line).
_REPO_LINE_RE = re.compile(r"^Repo:[ \t]+([A-Za-z0-9_./-]+)", re.M)
_PR_REPO_RE = re.compile(r"^PR=\s*https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/\d+", re.M)


def card_repo(card: str, tasks_dir: str, jobs_dir: str) -> Optional[str]:
    """factory-216: the card's target repo from durable records, or ``None``.

    The task file's first ``Repo:`` line (same parser as the job) wins; otherwise the ``PR=`` URL
    of ``jobs/<card>.merged`` (``owner/name``).  Card ids that are not ``factory-...`` are refused.
    """
    if not _CARD_ID_RE.fullmatch(card or ""):
        return None
    for path, rx in ((os.path.join(tasks_dir, f"{card}.md"), _REPO_LINE_RE),
                     (os.path.join(jobs_dir, f"{card}.merged"), _PR_REPO_RE)):
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                m = rx.search(f.read(65536))
        except OSError:
            continue
        if m:
            return m.group(1).rstrip(".")
    return None


def repo_board(repo: str, targets: dict[str, Any], default: Optional[str], slugs: set[str],
               factory_slug: Optional[str]) -> Optional[str]:
    """Board slug for a ``Repo:``/PR repo value: the default target's repo maps to the factory board
    (the board of the configured kanban DB); any other repo to the board whose slug is its name.  A
    listed target named under a different owner is not that target (``None``)."""
    owner, _, name = repo.strip().rstrip("/").rpartition("/")
    name = name[:-4] if name.endswith(".git") else name
    entry = targets.get(name)
    if owner and isinstance(entry, dict) and str(entry.get("gh", "")).lower() != f"{owner}/{name}".lower():
        return None
    if default and name == default:
        return factory_slug if factory_slug in slugs else None
    slug = name.lower()
    return slug if slug in slugs else None
