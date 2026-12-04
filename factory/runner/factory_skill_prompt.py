"""Load the local-factory skill text into a per-card Hermes build prompt.

Factory-builder rounds use toolsets file/terminal/todo only, so Hermes cannot
load skills through the skills tool. factory-job.sh appends this block instead.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence, Union

Pathish = Union[str, Path, None]


def skill_candidates(repo: Pathish = None, home: Pathish = None) -> list[Path]:
    h = Path(home) if home is not None else Path.home()
    out = [
        h / ".hermes" / "profiles" / "factory-builder" / "skills" / "local-factory" / "SKILL.md",
        h / ".hermes" / "skills" / "local-factory" / "SKILL.md",
    ]
    if repo is not None:
        out.append(Path(repo) / "ops" / "hermes" / "skills" / "local-factory" / "SKILL.md")
    return out


def prompt_block(repo: Pathish = None, home: Pathish = None) -> str:
    """Return a markdown section with the skill body, or empty if none is found."""
    for path in skill_candidates(repo=repo, home=home):
        try:
            body = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not body:
            continue
        return (
            "## Factory skill (local-factory) — standing rules for this factory build\n"
            "Follow these rules for the rest of the round.\n\n"
            f"{body}\n"
        )
    return ""


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Print the local-factory skill prompt block")
    p.add_argument("--repo", default=None)
    p.add_argument("--home", default=None)
    a = p.parse_args(argv)
    sys.stdout.write(prompt_block(repo=a.repo, home=a.home))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
