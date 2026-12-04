"""factory-111: docs/SETUP.md headings are numbered uniquely and every in-doc #anchor resolves.

Read-only. Parses the guide's markdown headings (outside fenced code blocks), then checks:

* numbered headings ("## 7.", "### 7.3", ...) are unique per level, in reading order, and each
  subsection number sits under its parent section (7.3 lives under "## 7.");
* every ``](#anchor)`` link in the guide matches a heading slug built with GitHub's rules
  (lowercase, drop punctuation except ``-`` and ``_``, spaces to ``-``, duplicates get ``-1``, ``-2``, ...).
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "SETUP.md"

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_NUMBER = re.compile(r"^(\d+(?:\.\d+)*)\.?\s")
_ANCHOR_LINK = re.compile(r"\]\(#([^)\s]+)\)")
_FENCE = re.compile(r"^\s*(```|~~~)")


def _prose_lines(text: str) -> list[str]:
    """Lines outside fenced code blocks (fence lines themselves dropped)."""
    out, in_fence = [], False
    for line in text.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return out


def _headings(text: str) -> list[tuple[int, str]]:
    found = []
    for line in _prose_lines(text):
        m = _HEADING.match(line)
        if m:
            found.append((len(m.group(1)), m.group(2)))
    return found


def github_slug(title: str) -> str:
    # Inline markup does not reach the anchor text: drop link targets and code/emphasis markers.
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", title)
    text = text.replace("`", "").replace("*", "")
    text = text.strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def heading_slugs(text: str) -> set[str]:
    seen: dict[str, int] = {}
    slugs = set()
    for _level, title in _headings(text):
        base = github_slug(title)
        n = seen.get(base, 0)
        slugs.add(base if n == 0 else f"{base}-{n}")
        seen[base] = n + 1
    return slugs


def numbering_problems(text: str) -> list[str]:
    problems = []
    seen: set[str] = set()
    last_child: dict[str, int] = {}  # parent number ("" for top level) -> last child index seen
    current = {}  # level -> number string most recently seen at that level
    for level, title in _headings(text):
        m = _NUMBER.match(title)
        if not m:
            continue
        number = m.group(1)
        if number in seen:
            problems.append(f"duplicate heading number {number}: {title!r}")
        seen.add(number)
        parts = number.split(".")
        parent = ".".join(parts[:-1])
        if parent:
            enclosing = current.get(level - 1)
            if enclosing != parent:
                problems.append(f"{number} is not under section {parent} (enclosing: {enclosing}): {title!r}")
        index = int(parts[-1])
        expected = last_child.get(parent, 0) + 1
        if index != expected:
            problems.append(f"{number} out of order, expected {parent + '.' if parent else ''}{expected}: {title!r}")
        last_child[parent] = index
        current[level] = number
        for deeper in [k for k in current if k > level]:
            del current[deeper]
    return problems


def test_github_slug_rules():
    assert github_slug("7.4 Staging code into the isolated VM") == "74-staging-code-into-the-isolated-vm"
    assert github_slug("3. Local model serving (Rapid-MLX on :8000)") == "3-local-model-serving-rapid-mlx-on-8000"
    assert github_slug("6.2 Optional: frontier CLI") == "62-optional-frontier-cli"
    assert github_slug("The adapter contract (`factory/runner/frontier_cli.py`)") == \
        "the-adapter-contract-factoryrunnerfrontier_clipy"
    assert heading_slugs("# A\n## A\n```\n# A\n```\n") == {"a", "a-1"}


def test_numbering_checker_flags_duplicates():
    bad = "## 7. VM\n### 7.1 Build\n### 7.2 Test\n### 7.1 What\n"
    assert any("duplicate heading number 7.1" in p for p in numbering_problems(bad))
    assert numbering_problems("## 1. A\n### 1.1 B\n## 2. C\n### 2.1 D\n### 2.2 E\n") == []


def test_setup_heading_numbers_are_unique_and_ordered():
    problems = numbering_problems(GUIDE.read_text(encoding="utf-8"))
    assert not problems, "\n".join(problems)


def test_setup_anchor_links_resolve():
    text = GUIDE.read_text(encoding="utf-8")
    slugs = heading_slugs(text)
    links = [a for line in _prose_lines(text) for a in _ANCHOR_LINK.findall(line)]
    assert links, "expected in-doc anchor links in SETUP.md"
    broken = sorted({a for a in links if a not in slugs})
    assert not broken, f"anchors with no matching heading: {broken}"


def test_section7_subsections_listed_in_contents():
    text = GUIDE.read_text(encoding="utf-8")
    contents = text.split("## Contents", 1)[1].split("\n## ", 1)[0]
    for anchor in ("#71-build-the-vm-from-a-restore-image", "#72-a-throwaway-test-vm",
                   "#721-internet-only-networking-for-an-approved-test-vm",
                   "#73-what-the-vm-can-and-cannot-run", "#74-staging-code-into-the-isolated-vm"):
        assert f"]({anchor})" in contents, anchor
