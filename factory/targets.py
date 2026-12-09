"""Resolve a card's ``Repo:`` value against ``config/targets.yaml``.

CLI: ``python -m factory.targets resolve <Repo: value> [--card <card>]``.
Accepts a bare target name or ``owner/name``; anything not listed is refused.
``ops/hermes/factory-job.sh`` uses it (see docs/design/multi-repo-factory.md).
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "targets.yaml"


class UnknownTargetError(ValueError):
    """The Repo: value does not name a configured target."""


@dataclass(frozen=True)
class Target:
    name: str
    path: Path
    gh: str
    base: str
    test_command: str
    worktree_dir: Path
    setup_command: str = ""


def _load(config_path: Path) -> dict:
    with config_path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data.get("targets"), dict):
        raise ValueError(f"{config_path}: expected a 'targets' mapping")
    return data


def resolve(repo_value: str, card: str = "<card>", config_path: Path = CONFIG_PATH) -> Target:
    """Return the target for ``repo_value`` or raise UnknownTargetError."""
    data = _load(config_path)
    targets: dict = data["targets"]
    value = repo_value.strip().rstrip(".").strip()
    owner, _, name = value.rpartition("/")
    entry = targets.get(name)
    if not name or entry is None:
        raise UnknownTargetError(f"unknown target repo: {repo_value!r}")
    gh = str(entry["gh"])
    if owner and gh.lower() != f"{owner}/{name}".lower():
        raise UnknownTargetError(f"unknown target repo: {repo_value!r} (configured as {gh})")
    root = Path(str(data.get("worktree_root", "~/code/factory-wt"))).expanduser()
    worktree = root / card if name == data.get("default") else root / name / card
    return Target(
        name=name,
        path=Path(str(entry["path"])).expanduser(),
        gh=gh,
        base=str(entry.get("base", "main")),
        test_command=str(entry["test_command"]),
        worktree_dir=worktree,
        setup_command=str(entry.get("setup_command", "") or ""),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m factory.targets")
    sub = parser.add_subparsers(dest="cmd", required=True)
    res = sub.add_parser("resolve", help="resolve a card's Repo: value")
    res.add_argument("repo", help="bare target name or owner/name")
    res.add_argument("--card", default="<card>", help="card id for the worktree dir")
    res.add_argument("--config", type=Path, default=CONFIG_PATH)
    args = parser.parse_args(argv)
    try:
        target = resolve(args.repo, card=args.card, config_path=args.config)
    except UnknownTargetError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(f"name: {target.name}")
    print(f"path: {target.path}")
    print(f"gh: {target.gh}")
    print(f"base: {target.base}")
    print(f"test_command: {target.test_command}")
    print(f"setup_command: {target.setup_command}")
    print(f"worktree_dir: {target.worktree_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
