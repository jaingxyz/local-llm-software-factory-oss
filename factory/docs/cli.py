"""CLI entry point for factory.docs (docs↔code drift gate, design-impact gate).

Usage:
    python -m factory.docs.cli check
    python -m factory.docs.cli design-impact [--base REF] [--head REF]
        [--files-file F] [--messages-file F] [--body-file F]
        [--diff-file F] [--plan-file F]
    python -m factory.docs.cli plan-update --item TEXT [--pr N] [--file PATH] [--dry-run]
"""
from __future__ import annotations

import sys

from factory.docs import design_impact, plan_update
from factory.docs.drift import main


def cli(argv: list[str] | None = None) -> int:
    """Dispatch to the drift checker, the factory-97 design-impact checker, or plan-update."""
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["design-impact"]:
        return design_impact.main(argv[1:])
    if argv[:1] == ["plan-update"]:
        return plan_update.main(argv[1:])
    return main(argv)


if __name__ == "__main__":
    sys.exit(cli())
