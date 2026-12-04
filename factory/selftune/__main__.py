"""CLI entry point for ``python -m factory.selftune``.

Usage::

    python -m factory.selftune [--card C] [--engine E] [--flags-path F] [--state-dir D]
    python -m factory.selftune digest [--flags-path F] [--state-dir D]
    python -m factory.selftune caps --engine E [--flags-path F] [--state-dir D]
    python -m factory.selftune rollback [--card C] [--engine E] [--state-dir D]

Delegates to ``shadow.main()``.
"""
from __future__ import annotations

from factory.selftune.shadow import main

if __name__ == "__main__":
    raise SystemExit(main())
