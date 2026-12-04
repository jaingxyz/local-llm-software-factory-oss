"""Factory runner stall-check, escalate, and postflight phases.

CLI usage:
    python -m factory.runner.stall stall-check  --card ID --worktree PATH --flags-path PATH
    python -m factory.runner.stall escalate     --card ID --worktree PATH --flags-path PATH
    python -m factory.runner.stall postflight   --card ID --engine E --round N \
                                               --tests-rc N --verdict V --wall-s N \
                                               [--flags-path PATH]

stall-check phase:
    - One factory.s0.stall.decide observation, StallTracker state persisted
      in state/stall/<card>.json (state_dir overridable for tests).
    - Prints ok | stalled; exit 4 only when stall_detection=on and stalled.
    - Shadow => logs only; off => noop (exit 0).

escalate phase:
    - Prints factory.s0.escalation.local_rounds_before_escalation().

postflight phase:
    - Delegates to factory.runner.postflight.run_postflight.

All phases never raise (exit 0) except explicit stall exit 4.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from factory.flags import get_flag
from factory.s0 import escalation
from factory.s0.stall import (STALL_MINUTES, StallTracker, decide, env_stall_minutes,
                              git_head)


# ---------------------------------------------------------------------------
# State persistence helpers
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(os.environ.get("FACTORY_DATA_ROOT") or Path(__file__).resolve().parents[2])  # factory-64
_DEFAULT_STATE_DIR = os.path.join(str(_REPO_ROOT), "state", "stall")


def _stall_state_path(card: str, state_dir: str | None = None) -> str:
    """Return the path to the stall state file for a card."""
    base = state_dir or _DEFAULT_STATE_DIR
    return os.path.join(base, f"{card}.json")


_stale_state_path = _stall_state_path  # Backwards compatibility alias


def _read_state(path: str) -> dict[str, Any]:
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def _write_state(path: str, state: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(state, f)


# ---------------------------------------------------------------------------
# Worktree working-tree fingerprint helper
# ---------------------------------------------------------------------------

def worktree_fingerprint(
    worktree: str | Path | None,
    state_dir: str | Path | None = None,
) -> str | None:
    """Compute sha256 fingerprint of the worktree working-tree changes.

    Fingerprint = sha256 of `git status --porcelain` output plus
    (path, mtime_ns, size) of every changed and untracked file, sorted,
    excluding .factory/ and state/ dirs (and state paths under the worktree).

    Returns None for missing or non-git worktrees.
    """
    if worktree is None:
        return None
    wt = Path(worktree)
    if not wt.is_dir():
        return None

    try:
        proc = subprocess.run(
            ["git", "-C", str(wt), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        )
    except Exception:
        return None

    def _is_excluded(rel_p: str) -> bool:
        p_clean = rel_p.replace("\\", "/").strip("/")
        if not p_clean:
            return False
        parts = p_clean.split("/")
        if parts[0] in (".factory", "state") or ".factory" in parts:
            return True
        if state_dir is not None:
            try:
                sd_path = Path(state_dir)
                candidates = [sd_path]
                if not sd_path.is_absolute():
                    candidates.append(wt / sd_path)
                for c in candidates:
                    try:
                        rel_sd = str(c.resolve().relative_to(wt.resolve())).replace("\\", "/").strip("/")
                        if rel_sd and rel_sd != ".":
                            if p_clean == rel_sd or p_clean.startswith(rel_sd + "/"):
                                return True
                    except (ValueError, Exception):
                        pass
            except Exception:
                pass
        return False

    filtered_lines: list[str] = []
    file_records: dict[str, tuple[int, int]] = {}

    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        path_part = line[3:].strip().strip('"')
        if " -> " in path_part:
            old_p, new_p = path_part.split(" -> ", 1)
            old_p = old_p.strip().strip('"')
            target_p = new_p.strip().strip('"')
            if _is_excluded(old_p) or _is_excluded(target_p):
                continue
        else:
            target_p = path_part
            if _is_excluded(target_p):
                continue

        filtered_lines.append(line)
        full_target = wt / target_p
        if full_target.is_file():
            try:
                st = full_target.stat()
                file_records[target_p] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
        elif full_target.is_dir():
            for root, dirs, files in os.walk(full_target):
                dirs[:] = [
                    d for d in dirs
                    if not _is_excluded(str((Path(root) / d).relative_to(wt)))
                ]
                for f in files:
                    fpath = Path(root) / f
                    rel = str(fpath.relative_to(wt)).replace("\\", "/")
                    if not _is_excluded(rel):
                        try:
                            st = fpath.stat()
                            file_records[rel] = (st.st_mtime_ns, st.st_size)
                        except OSError:
                            pass

    sorted_records = [
        (p, file_records[p][0], file_records[p][1])
        for p in sorted(file_records.keys())
    ]

    hasher = hashlib.sha256()
    for l in filtered_lines:
        hasher.update(l.encode("utf-8"))
        hasher.update(b"\n")
    hasher.update(b"---\n")
    for p, mtime_ns, size in sorted_records:
        hasher.update(f"{p}:{mtime_ns}:{size}\n".encode("utf-8"))
    return hasher.hexdigest()


# ---------------------------------------------------------------------------
# stall-check phase
# ---------------------------------------------------------------------------

_UNSET = object()


def _stall_check(argv: list[str], now: float | None = None,
                 head: str | None = None,
                 worktree_fp: Any = _UNSET) -> int:
    """Run the stall-check phase.

    Reads prior state, performs one observe() + decide(), persists state.
    Prints ok | stalled; exits 4 only when stall_detection=on and stalled.

    :param argv: CLI arguments.
    :param now: Injected current time (float). When None, uses time.time().
    :param head: Injected git HEAD. When None, calls git_head().
    :param worktree_fp: Injected worktree fingerprint. When _UNSET, calls worktree_fingerprint().
    """
    p = argparse.ArgumentParser(description="Stall-check phase")
    p.add_argument("--card", required=True)
    p.add_argument("--worktree", default=None)
    p.add_argument("--flags-path", default=None, dest="flags_path")
    p.add_argument("--state-dir", default=None, dest="state_dir")
    p.add_argument("--passed", type=int, default=None)
    p.add_argument("--failed", type=int, default=None)
    # factory-84: paused overlap time (overlap.json in the jobs dir) is not idle time.
    p.add_argument("--jobs-dir", default=None, dest="jobs_dir")
    p.add_argument("--round", type=int, default=None, dest="round")

    try:
        a = p.parse_args(argv)
    except SystemExit:
        return 0

    mode = get_flag("stall_detection", "off", a.flags_path,
                    ("off", "shadow", "on"))
    if mode == "off":
        print("ok")
        return 0

    state_path = _stall_state_path(a.card, a.state_dir)

    try:
        actual_now = time.time() if now is None else now
        default_repo = a.worktree if a.worktree else str(_REPO_ROOT)
        actual_head = head if head is not None else git_head(default_repo)

        prior = _read_state(state_path)
        last_fp = prior.get("worktree_fp")
        # factory-60: an explicit FACTORY_STALL_MINUTES always wins over the value
        # persisted in a prior state file, so an older timeout is never pinned.
        env_minutes = env_stall_minutes()
        if prior:
            tracker = StallTracker(
                started=prior.get("started", actual_now),
                stall_minutes=(env_minutes if env_minutes is not None
                               else prior.get("stall_minutes", STALL_MINUTES)),
                last_progress=prior.get("last_progress", 0.0),
                last_head=prior.get("last_head"),
                best_passed=prior.get("best_passed", -1),
                best_failed=prior.get("best_failed"),
                initial_head=prior.get("initial_head"),
            )
        else:
            tracker = StallTracker(
                started=actual_now,
                stall_minutes=env_minutes if env_minutes is not None else STALL_MINUTES,
                initial_head=actual_head,
                last_head=actual_head,
            )

        tracker.observe(actual_now, head=actual_head,
                        passed=a.passed, failed=a.failed)

        if worktree_fp is not _UNSET:
            current_fp = worktree_fp
        else:
            effective_state_dir = a.state_dir or _DEFAULT_STATE_DIR
            current_fp = worktree_fingerprint(a.worktree, state_dir=effective_state_dir)

        if current_fp is not None and last_fp is not None and current_fp != last_fp:
            tracker.last_progress = actual_now

        # Decide (must happen before persist — we want to persist state
        # even in shadow/on, so we can resume checking later)
        paused_s = 0.0
        if a.jobs_dir:
            try:
                from factory.kanban.overlap import paused_seconds_for
                paused_s = paused_seconds_for(a.jobs_dir, a.card, a.round, tracker.last_progress, actual_now)
            except Exception:
                paused_s = 0.0
        result = decide(tracker, now=actual_now, flags_path=a.flags_path, paused_s=paused_s)

        # Persist state (shadow writes, on writes; off exited early)
        _write_state(state_path, {
            "card": a.card,
            "started": tracker.started,
            "stall_minutes": tracker.stall_minutes,
            "last_progress": tracker.last_progress,
            "last_head": tracker.last_head,
            "best_passed": tracker.best_passed,
            "best_failed": tracker.best_failed,
            "initial_head": tracker.initial_head,
            "worktree_fp": current_fp,
        })

        if result == "escalate":
            print("stalled")
            return 4
        elif result == "log":
            print("stalled")  # shadow: print stalled but don't exit 4
            return 0
        else:
            print("ok")
            return 0

    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 0


# ---------------------------------------------------------------------------
# escalate phase
# ---------------------------------------------------------------------------

def _escalate(argv: list[str]) -> int:
    """Run the escalate phase: print local_rounds_before_escalation()."""
    p = argparse.ArgumentParser(description="Escalate phase")
    p.add_argument("--card", required=True)
    p.add_argument("--worktree", default=None)
    p.add_argument("--flags-path", default=None, dest="flags_path")
    p.add_argument("--rounds", type=int, default=None)

    try:
        a = p.parse_args(argv)
    except SystemExit:
        return 0

    try:
        rounds = escalation.local_rounds_before_escalation(
            flags_path=a.flags_path)
        print(f"local_rounds={rounds}")
        return 0
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 0


# ---------------------------------------------------------------------------
# postflight phase
# ---------------------------------------------------------------------------

def _postflight(argv: list[str]) -> int:
    """Run the postflight phase: delegate to run_postflight."""
    p = argparse.ArgumentParser(description="Postflight phase")
    p.add_argument("--card", required=True)
    p.add_argument("--engine", default="hermes")
    p.add_argument("--round", type=int, default=0)
    p.add_argument("--tests-rc", type=int, default=0)
    p.add_argument("--verdict", default="NONE")
    p.add_argument("--wall-s", type=float, default=0.0)
    p.add_argument("--flags-path", default=None, dest="flags_path")
    p.add_argument("--round-models", default="", dest="round_models")

    try:
        a = p.parse_args(argv)
    except SystemExit:
        return 0

    try:
        from factory.runner.postflight import models_arg, run_postflight
        return run_postflight(
            models=models_arg(a.round_models),
            card=a.card,
            engine=a.engine,
            round=a.round,
            tests_rc=a.tests_rc,
            verdict=a.verdict,
            wall_s=a.wall_s,
            flags_path=a.flags_path,
        )
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 0


# ---------------------------------------------------------------------------
# CLI argument helpers (reuse parsed namespace instead of sys.argv)
# ---------------------------------------------------------------------------

def _forward_argv(a: argparse.Namespace, *keys: str) -> list[str]:
    argv = ["--card", str(a.card)]
    for key in keys:
        val = getattr(a, key, None)
        if val is not None:
            argv.extend([f"--{key.replace('_', '-')}", str(val)])
    return argv


def _build_stall_argv(a: argparse.Namespace) -> list[str]:
    return _forward_argv(a, "worktree", "flags_path", "state_dir", "passed", "failed")


def _build_escalate_argv(a: argparse.Namespace) -> list[str]:
    return _forward_argv(a, "worktree", "flags_path")


def _build_postflight_argv(a: argparse.Namespace) -> list[str]:
    return _forward_argv(a, "engine", "round", "tests_rc", "verdict", "wall_s", "flags_path")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Factory runner stall-check, escalate, postflight")
    parser.add_argument("phase", choices=["stall-check", "escalate",
                                         "postflight"],
                        help="Phase to run")
    parser.add_argument("--card", default=None, dest="card")
    parser.add_argument("--worktree", default=None, dest="worktree")
    parser.add_argument("--flags-path", default=None, dest="flags_path")
    parser.add_argument("--state-dir", default=None, dest="state_dir")
    parser.add_argument("--passed", type=int, default=None)
    parser.add_argument("--failed", type=int, default=None)
    parser.add_argument("--engine", default="hermes")
    parser.add_argument("--round", type=int, default=0)
    parser.add_argument("--tests-rc", type=int, default=0)
    parser.add_argument("--verdict", default="NONE")
    parser.add_argument("--wall-s", type=float, default=0.0)

    try:
        a = parser.parse_args(argv if argv is not None else sys.argv[1:])
    except SystemExit:
        return 0

    if a.card is None:
        return 0

    if a.phase == "stall-check":
        try:
            return _stall_check(_build_stall_argv(a))
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return 0
    elif a.phase == "escalate":
        try:
            return _escalate(_build_escalate_argv(a))
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return 0
    elif a.phase == "postflight":
        try:
            return _postflight(_build_postflight_argv(a))
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return 0
    else:
        print("noop")
        return 0


if __name__ == "__main__":
    sys.exit(main())
