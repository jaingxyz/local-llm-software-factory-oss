"""Fixture helpers for the Python/Git resolution contract.

Ops scripts resolve the interpreter and git through ``ops/lib/toolchain.sh``.
A PATH-front ``python3`` or ``git`` that exits non-zero stands in for Apple's
``/usr/bin`` Command Line Tools shims. Configured tools (``FACTORY_PYTHON``,
``GARVIS_VENV_PYTHON``, ``FACTORY_GIT``) or a later working binary must win.
"""
from __future__ import annotations

import stat
from pathlib import Path


def broken_shim_dir(parent: Path) -> Path:
    """Directory whose ``python3`` and ``git`` exist, are executable, and fail."""
    directory = parent / "broken-toolchain"
    directory.mkdir(parents=True, exist_ok=True)
    script = "#!/bin/sh\necho \"unusable $0\" >&2\nexit 1\n"
    for name in ("python3", "git"):
        path = directory / name
        path.write_text(script)
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return directory
