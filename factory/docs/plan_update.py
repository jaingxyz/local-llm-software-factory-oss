"""Helper to update the living Current plan in the consolidated design doc.

The living work plan lives in ``docs/design/factory-design-consolidated.md``,
under the ``### Current plan`` heading in section 5. Builders should update
that section in the same PR as the finished work. This helper adds a Done
bullet; it never runs as part of ``factory-merge-pr.sh`` (the design-impact
gate only *checks* that the section changed, or that a Plan-update exemption
is present).

Usage:
    python -m factory.docs.cli plan-update --item "<plain summary>" [--pr N]
        [--date YYYY-MM-DD] [--file PATH] [--dry-run]
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import date
from pathlib import Path

PLAN_DOC = "docs/design/factory-design-consolidated.md"
CURRENT_PLAN_HEADING = "### Current plan"
DONE_HEADING_RE = re.compile(r"^\*\*Done\b", re.IGNORECASE)
NEXT_HEADING_RE = re.compile(r"^\*\*Next\b", re.IGNORECASE)
# A bold section heading at the start of a line ends the Done block.
BOLD_HEADING_RE = re.compile(r"^\*\*[A-Za-z].*\*\*\.?\s*$")


def current_plan_span(text: str) -> tuple[int, int] | None:
    """Return the 0-based [start, end) line range of the Current plan section.

    The section starts at the ``### Current plan`` heading and ends at the
    next ``##`` or ``###`` heading (so ``####`` subheadings stay inside).
    """
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines)
                  if line.startswith(CURRENT_PLAN_HEADING)), None)
    if start is None:
        return None
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("## ") or lines[i].startswith("### "):
            end = i
            break
    return start, end


def _done_block(lines: list[str], start: int, end: int) -> tuple[int, int] | None:
    """Return the 0-based [heading, after-last-bullet) range of the Done block."""
    done_at = next((i for i in range(start, end) if DONE_HEADING_RE.match(lines[i].lstrip())), None)
    if done_at is None:
        return None
    block_end = end
    for i in range(done_at + 1, end):
        stripped = lines[i].lstrip()
        if NEXT_HEADING_RE.match(stripped) or (
            BOLD_HEADING_RE.match(stripped) and not stripped.lower().startswith("**done")
        ):
            block_end = i
            break
        if stripped.startswith("### ") or stripped.startswith("## "):
            block_end = i
            break
    return done_at, block_end


def format_done_item(item: str, pr: str | None = None, as_of: str | None = None) -> str:
    """Format one Done bullet. ``item`` is plain language; no trailing period is added
    if it already has end punctuation."""
    text = " ".join(item.split()).strip()
    if not text:
        raise ValueError("Done item is empty")
    if pr:
        pr = str(pr).lstrip("#")
        if re.fullmatch(r"\d+", pr):
            suffix = f" (PR #{pr})"
            if suffix not in text and f"PR #{pr}" not in text and f"PR {pr}" not in text:
                text = text.rstrip(".") + suffix
    return f"- {text}"


def append_done(text: str, item: str, pr: str | None = None,
                as_of: str | None = None) -> str:
    """Return ``text`` with ``item`` inserted at the end of the Current plan Done block.

    Raises ValueError if the Current plan or Done heading is missing. Idempotent:
    if the same bullet (ignoring whitespace) is already in the Done block, the
    text is returned unchanged.
    """
    span = current_plan_span(text)
    if span is None:
        raise ValueError(f"no '{CURRENT_PLAN_HEADING}' section in the plan doc")
    lines = text.splitlines()
    newline = "\n" if text.endswith("\n") else ""
    block = _done_block(lines, span[0], span[1])
    if block is None:
        raise ValueError("Current plan section has no **Done** heading")
    _, block_end = block
    bullet = format_done_item(item, pr=pr, as_of=as_of)
    existing = [re.sub(r"\s+", " ", ln.strip()) for ln in lines[block[0]:block_end]]
    if re.sub(r"\s+", " ", bullet) in existing:
        return text
    # Insert before trailing blank lines in the Done block so the next heading
    # keeps its spacing.
    insert_at = block_end
    while insert_at > block[0] + 1 and lines[insert_at - 1].strip() == "":
        insert_at -= 1
    lines.insert(insert_at, bullet)
    return "\n".join(lines) + newline


def _default_plan_path(repo: Path | None = None) -> Path:
    if repo is not None:
        return Path(repo) / PLAN_DOC
    # Walk up from cwd for a checkout that has the doc.
    here = Path.cwd().resolve()
    for p in [here, *here.parents]:
        cand = p / PLAN_DOC
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"cannot find {PLAN_DOC}; pass --file")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m factory.docs.cli plan-update",
        description="Add a Done bullet to the Current plan section (does not commit).",
    )
    ap.add_argument("--item", required=True, help="Plain-language Done summary")
    ap.add_argument("--pr", help="Optional PR number to mention in the bullet")
    ap.add_argument("--date", dest="as_of", help="Unused (kept for callers); the Done heading carries the date")
    ap.add_argument("--file", help=f"Path to the plan doc (default: {PLAN_DOC} in this checkout)")
    ap.add_argument("--dry-run", action="store_true", help="Print the new bullet and do not write")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return 0 if e.code == 0 else 1
    try:
        path = Path(a.file) if a.file else _default_plan_path()
        original = path.read_text(encoding="utf-8")
        updated = append_done(original, a.item, pr=a.pr, as_of=a.as_of)
    except (OSError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    bullet = format_done_item(a.item, pr=a.pr, as_of=a.as_of)
    if updated == original:
        print(f"already present: {bullet}")
        return 0
    if a.dry_run:
        print(bullet)
        return 0
    path.write_text(updated, encoding="utf-8")
    print(f"updated {path}: {bullet}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
