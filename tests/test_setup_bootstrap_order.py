"""factory-105: docs/SETUP.md must bootstrap an empty Mac in an order that never needs a missing tool.

Read-only; only reads docs/SETUP.md.
"""
from __future__ import annotations

import re
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "SETUP.md"


def _lines() -> list[str]:
    return GUIDE.read_text(encoding="utf-8").splitlines()


def _first(pattern: str) -> int:
    rx = re.compile(pattern)
    for i, line in enumerate(_lines()):
        if rx.search(line):
            return i
    raise AssertionError(f"no line in docs/SETUP.md matches {pattern!r}")


BREW_INSTALL_GH = r"^\s*brew install\b(?=.*\bgh\b)"


def test_gh_is_installed_before_the_first_clone():
    assert _first(BREW_INSTALL_GH) < _first(r"gh repo clone")


def test_gh_is_installed_before_the_brewfile_is_used():
    # Command lines only (the prerequisites table mentions brew bundle as prose before step 3).
    assert _first(BREW_INSTALL_GH) < _first(r"^\s*brew bundle --file ops/Brewfile")


def test_clone_comes_before_brew_bundle():
    assert _first(r"^\s*gh repo clone") < _first(r"^\s*brew bundle --file ops/Brewfile")


def test_clt_and_homebrew_come_first_with_headless_path_and_checks():
    text = GUIDE.read_text(encoding="utf-8")
    assert "softwareupdate --install" in text
    assert "xcode-select -p" in text
    assert 'eval "$(/opt/homebrew/bin/brew shellenv)"' in text
    assert "NONINTERACTIVE=1" in text
    assert _first(r"xcode-select --install") < _first(r"Homebrew/install/HEAD/install\.sh") < _first(BREW_INSTALL_GH)
