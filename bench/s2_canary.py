#!/usr/bin/env python3
"""Canary harness for S2 coding engines (plan v3 step S2 / canary cutover).

Runs tiny class-O fixture cards in throwaway git repos using Hermes or Strands,
validating outputs via pytest and recording per-card JSONL results.

Default is --dry-run (uses a fake runner, zero model calls).
Real runs require --live and strictly enforce 1 local agent slot (refusing
to start if another local agent process is running). Class-P cards are refused.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path
from typing import Any, Callable

import yaml

# Add repo root to sys.path so factory packages can be imported
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from factory.engine.base import Card, EngineResult
from factory.engine.engine_select import get_engine


def is_local_agent_running() -> bool:
    """Return True if another local agent process (hermes chat or strands) is running."""
    ignored_pids = {str(os.getpid()), str(os.getppid())}
    patterns = [
        "hermes chat",
        "strands_session.py",
        "pilot-runner",
    ]
    for pattern in patterns:
        try:
            res = subprocess.run(
                ["pgrep", "-f", pattern],
                capture_output=True,
                text=True,
                check=False,
            )
            # pgrep rc=0 means process found; rc=1 means no process found.
            # Any rc other than 0 or 1 is a pgrep error -> fail closed (count as agent present).
            if res.returncode not in (0, 1):
                return True
            if res.returncode == 0:
                pids = [p.strip() for p in res.stdout.strip().splitlines() if p.strip()]
                other_pids = [p for p in pids if p not in ignored_pids]
                if other_pids:
                    return True
        except Exception:
            # On exception/pgrep failure, fail closed (agent present).
            return True
    return False


def load_cards(cards_dir: str | Path) -> list[Card]:
    """Load card specifications from YAML/JSON files in cards_dir."""
    p = Path(cards_dir)
    if not p.is_dir():
        raise FileNotFoundError(f"Cards directory not found: {cards_dir}")

    card_files = sorted([f for f in p.iterdir() if f.suffix.lower() in (".yaml", ".yml", ".json")])
    if not card_files:
        raise ValueError(f"No card files found in {cards_dir}")

    cards = []
    for f in card_files:
        with open(f, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        if not isinstance(data, dict):
            warnings.warn(
                f"Skipping non-mapping card file {f}: expected mapping, got {type(data).__name__}",
                UserWarning,
                stacklevel=2,
            )
            continue
        card = Card(
            id=str(data.get("id", f.stem)),
            title=str(data.get("title", f.stem)),
            spec=str(data.get("spec", "")),
            repo_path=str(data.get("repo_path", "")),
            base_branch=str(data.get("base_branch", "main")),
            data_class=str(data.get("data_class", "")),
        )
        cards.append(card)
    return cards


def init_throwaway_repo(repo_dir: Path, base_branch: str = "main", work_branch: str | None = None) -> None:
    """Initialize a clean git repository in repo_dir and switch to work_branch."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", base_branch], cwd=str(repo_dir), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "canary@factory.local"], cwd=str(repo_dir), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Canary Runner"], cwd=str(repo_dir), capture_output=True, check=True)
    gitignore = repo_dir / ".gitignore"
    gitignore.write_text(".factory/\n__pycache__/\n*.pyc\n.pytest_cache/\n")
    readme = repo_dir / "README.md"
    readme.write_text("# Canary Workdir\n")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init canary repo"], cwd=str(repo_dir), capture_output=True, check=True)
    if work_branch:
        subprocess.run(["git", "checkout", "-b", work_branch], cwd=str(repo_dir), capture_output=True, check=True)


def run_tests_in_repo(repo_dir: Path) -> int:
    """Execute pytest inside repo_dir and return process exit code."""
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    res = subprocess.run(cmd, cwd=str(repo_dir), capture_output=True, check=False)
    return res.returncode


def default_fake_runner(cmd: list[str], cwd: str, timeout: int) -> Any:
    """Default fake runner used in dry-run mode."""
    res = type("Result", (), {})()
    res.returncode = 0
    res.stdout = b"[dry-run] simulated engine run\n"
    res.stderr = b""
    return res


def run_canary(
    engine_name: str,
    cards_source: list[Card] | str | Path,
    live: bool = False,
    output_path: str | Path | None = None,
    runner: Callable | None = None,
    agent_detector: Callable[[], bool] | None = None,
    keep_repos: bool = False,
) -> tuple[list[dict], Path]:
    """Run canary cards against specified engine.

    Returns:
        tuple of (list of result row dicts, Path to written JSONL file)
    Raises:
        ValueError: If a class-P card is supplied or engine unknown.
        RuntimeError: If live run is requested while another local agent runs.
    """
    if engine_name not in ("hermes", "strands"):
        raise ValueError(f"Unknown engine: {engine_name!r}. Must be 'hermes' or 'strands'.")

    # Load cards if a directory path was provided
    if isinstance(cards_source, (str, Path)):
        cards = load_cards(cards_source)
    else:
        cards = cards_source

    if not cards:
        raise ValueError("No cards to run.")

    # Class-P refusal guard: fail-closed — only class-O cards are permitted in canary runs.
    for card in cards:
        dc = str(card.data_class).strip().lower()
        # Fail-closed: empty or unknown data_class is refused (treated as class-P).
        if dc not in ("o", "class-o", "class_o"):
            raise ValueError(
                f"Class-P card {card.id!r} refused: only class-O cards are permitted in canary runs."
            )

    # Local agent slot guard for live runs
    if live:
        detector = agent_detector if agent_detector is not None else is_local_agent_running
        if detector():
            raise RuntimeError(
                "Another local agent is running; refusing to start live canary "
                "(strictly 1 local agent slot permitted on 64 GB host)."
            )

    # Prepare output path
    if output_path is not None:
        out_file = Path(output_path)
    else:
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        out_file = REPO_ROOT / "bench" / "results" / f"s2-canary-{ts}.jsonl"
    out_file.parent.mkdir(parents=True, exist_ok=True)

    # Determine runner for the engine
    active_runner = runner
    if not live and active_runner is None:
        active_runner = default_fake_runner

    rows: list[dict] = []

    for original_card in cards:
        tmp_dir = tempfile.mkdtemp(prefix=f"canary-{original_card.id}-")
        tmp_path = Path(tmp_dir)
        try:
            init_throwaway_repo(tmp_path, base_branch=original_card.base_branch, work_branch=f"canary/{original_card.id}")
            card = dataclasses.replace(
                original_card,
                repo_path=str(tmp_path),
                workdir=str(tmp_path),
            )

            engine_cls = get_engine(card, name=engine_name)
            engine = engine_cls(runner=active_runner)
            result = engine.run(card, str(tmp_path))

            # Run acceptance tests in throwaway repo
            test_rc = run_tests_in_repo(tmp_path)

            row = {
                "card_id": card.id,
                "engine": engine_name,
                "status": result.status,
                "wall_time_s": round(result.wall_time_s, 4),
                "commits": result.commits,
                "tests_rc": test_rc,
                "error": result.error,
            }
            rows.append(row)

            # Append to JSONL immediately
            with open(out_file, "a", encoding="utf-8") as out_f:
                out_f.write(json.dumps(row) + "\n")

        finally:
            if not keep_repos:
                shutil.rmtree(tmp_path, ignore_errors=True)

    return rows, out_file


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Canary harness for S2 coding engines")
    parser.add_argument(
        "--engine",
        required=True,
        choices=["hermes", "strands"],
        help="Target coding engine",
    )
    parser.add_argument(
        "--cards",
        default=str(REPO_ROOT / "bench" / "canary-cards"),
        help="Path to fixture cards directory (default: bench/canary-cards)",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="Run in dry-run mode using fake runner (default)",
    )
    group.add_argument(
        "--live",
        dest="live",
        action="store_true",
        default=False,
        help="Execute real live model calls (enforces 1-slot guard)",
    )
    parser.add_argument(
        "--out",
        "--output",
        dest="output",
        default=None,
        help="Path to output JSONL file",
    )
    parser.add_argument(
        "--keep-repos",
        action="store_true",
        default=False,
        help="Keep throwaway repositories instead of deleting them",
    )

    args = parser.parse_args(argv)
    live = bool(args.live)

    try:
        rows, out_file = run_canary(
            engine_name=args.engine,
            cards_source=args.cards,
            live=live,
            output_path=args.output,
            keep_repos=args.keep_repos,
        )
        print(f"Canary completed: {len(rows)} cards processed. Results written to {out_file}")
        for r in rows:
            print(f"  [{r['engine']}] {r['card_id']}: status={r['status']} commits={len(r['commits'])} tests_rc={r['tests_rc']}")
        return 0
    except (ValueError, RuntimeError, FileNotFoundError) as exc:
        sys.stderr.write(f"Canary refused or failed: {exc}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
