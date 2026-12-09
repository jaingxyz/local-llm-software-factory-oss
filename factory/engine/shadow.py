"""S3 shadow-run harness: Strands runs alongside the primary coder.

Runs StrandsEngine in a separate throwaway worktree copy in dry-run mode
when the ``strands_shadow`` flag is set to ``dryrun``.
Never pushes, commits, or opens PRs.
Never touches the primary worktree or primary result.
Refuses class-P personal data cards using repos.yaml data classification.
Writes comparison rows to state/shadow/<card>.json without code/prompt content.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

import yaml

from factory import flags
from factory.engine.base import Card, EngineResult
from factory.engine.strands_engine import StrandsEngine, _load_strands_cmd_from_config
from factory.flags import get_flag
from factory.runner.hooks import _match_class_p

logger = logging.getLogger("factory.engine.shadow")
_LOG_CHARS = {i: chr(i) for i in range(32, 127)}


def _safe_log(val: object) -> str:
    """Strip control characters before structured logging."""
    return "".join(_LOG_CHARS.get(ord(c), "?") for c in str(val))


def is_class_p(card: Any, workdir: str | None = None, flags_path: str | None = None) -> bool:
    """Return True if card or worktree path is classified as class-P personal data."""
    # 1. Direct card data_class attribute or dict key
    dc = (
        card.get("data_class") if isinstance(card, dict)
        else getattr(card, "data_class", None)
    )
    if dc and str(dc).strip().upper() in ("P", "CLASS-P"):
        return True

    # Determine candidate target paths to evaluate against repos.yaml
    candidate_targets: list[str] = []
    if workdir:
        candidate_targets.append(workdir)
    card_wd = (
        card.get("workdir") if isinstance(card, dict)
        else getattr(card, "workdir", None)
    )
    if card_wd:
        candidate_targets.append(card_wd)
    card_rp = (
        card.get("repo_path") if isinstance(card, dict)
        else getattr(card, "repo_path", None)
    )
    if card_rp:
        candidate_targets.append(card_rp)
    if isinstance(card, str) and (card.startswith("/") or card.startswith("~")):
        candidate_targets.append(card)

    # 2. Inspect repos.yaml without mutating global flags.REPO_ROOT (#117)
    root = flags.REPO_ROOT
    if flags_path:
        p = Path(flags_path).resolve()
        root = str(p.parent.parent if p.parent.name == "config" else p.parent)

    repos_path = os.path.join(root, "config", "repos.yaml")
    try:
        with open(repos_path) as f:
            repos = yaml.safe_load(f)
    except FileNotFoundError:
        repos = None
    except Exception:
        return True  # fail-closed: malformed/unreadable repos.yaml => class-P

    if repos is not None:
        if not isinstance(repos, dict):
            return True  # fail-closed: malformed repos.yaml => class-P
        for target in candidate_targets:
            wt = os.path.realpath(os.path.expanduser(target))
            try:
                if _match_class_p(wt, repos) == "class-P":
                    return True
            except Exception:
                return True

    return False


def _extract_metric(obj: Any, *keys: str, default: Any = 0) -> Any:
    """Extract a numeric/metric value from dict or dataclass object."""
    if obj is None:
        return default
    for k in keys:
        if isinstance(obj, dict) and k in obj:
            return obj[k]
        if hasattr(obj, k):
            val = getattr(obj, k)
            if val is not None:
                return val
    return default


def _create_isolated_worktree_copy(
    primary_workdir: str, temp_dir: str, base_branch: str = "main"
) -> bool:
    """Create a completely isolated throwaway copy of primary_workdir in temp_dir.

    If primary_workdir is a git repository (standalone repo or linked worktree),
    uses `git clone --local --no-checkout` followed by `git checkout --detach <merge-base with base_branch>`.
    This guarantees temp_dir has its own independent repository, index, and HEAD ref,
    ensuring linked worktrees never share git state or index locks.
    Remotes and push configs are stripped/disabled to guarantee no push/commit/PR to remotes.

    Returns:
        True if copy setup succeeded, False if git checkout failed.
    """
    git_indicator = os.path.join(primary_workdir, ".git")
    if os.path.exists(git_indicator):
        proc_clone = subprocess.run(
            ["git", "clone", "--local", "--no-checkout", primary_workdir, temp_dir],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if proc_clone.returncode == 0:
            # Determine merge-base between HEAD and base_branch in primary_workdir (#114)
            target_ref = "HEAD"
            for candidate in (base_branch, f"origin/{base_branch}"):
                proc_mb = subprocess.run(
                    ["git", "merge-base", "HEAD", candidate],
                    cwd=primary_workdir,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=15,
                )
                if proc_mb.returncode == 0 and proc_mb.stdout.strip():
                    target_ref = proc_mb.stdout.strip()
                    break
            else:
                proc_rev = subprocess.run(
                    ["git", "rev-parse", "--verify", base_branch],
                    cwd=primary_workdir,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                if proc_rev.returncode == 0 and proc_rev.stdout.strip():
                    target_ref = base_branch

            # Checkout detached target_ref to prevent moving any branch pointer
            proc_checkout = subprocess.run(
                ["git", "checkout", "--detach", target_ref],
                cwd=temp_dir,
                capture_output=True,
                check=False,
                timeout=30,
            )
            # Check checkout returncode (#118)
            if proc_checkout.returncode != 0:
                logger.warning(
                    "Isolated worktree checkout failed (rc=%s) for ref %s: %s",
                    proc_checkout.returncode,
                    _safe_log(target_ref),
                    _safe_log(proc_checkout.stderr),
                )
                return False

            # Remove all remotes
            proc_remotes = subprocess.run(
                ["git", "remote"],
                cwd=temp_dir,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            if proc_remotes.returncode == 0:
                for r in proc_remotes.stdout.splitlines():
                    r = r.strip()
                    if r:
                        subprocess.run(
                            ["git", "remote", "remove", r],
                            cwd=temp_dir,
                            capture_output=True,
                            check=False,
                            timeout=10,
                        )
            # Disallow all remote pushes via git config overrides
            subprocess.run(
                ["git", "config", "remote.origin.pushurl", "DISABLED"],
                cwd=temp_dir,
                capture_output=True,
                check=False,
                timeout=10,
            )
            for proto in ("https://", "http://", "git@", "ssh://"):
                subprocess.run(
                    ["git", "config", "--add", "url.DISABLED.insteadOf", proto],
                    cwd=temp_dir,
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
            subprocess.run(
                ["git", "config", "credential.helper", ""],
                cwd=temp_dir,
                capture_output=True,
                check=False,
                timeout=10,
            )
            # Exclude .factory in local git exclude
            info_dir = os.path.join(temp_dir, ".git", "info")
            os.makedirs(info_dir, exist_ok=True)
            with open(os.path.join(info_dir, "exclude"), "a", encoding="utf-8") as f:
                f.write("\n.factory\n.factory/**\n")
            # Enforce push prevention with executable pre-push hook
            hooks_dir = os.path.join(temp_dir, ".git", "hooks")
            os.makedirs(hooks_dir, exist_ok=True)
            pre_push = os.path.join(hooks_dir, "pre-push")
            with open(pre_push, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\necho 'Push forbidden in shadow run' >&2\nexit 1\n")
            # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions -- intended mode for a private dir or an executable the factory runs
            os.chmod(pre_push, 0o700)
            return True

    # Fallback for non-git directories: copy tree while excluding heavy/build folders
    ignore_patterns = shutil.ignore_patterns(
        ".git", ".venv", "node_modules", "__pycache__", ".factory"
    )
    shutil.copytree(
        primary_workdir, temp_dir, dirs_exist_ok=True, symlinks=True, ignore=ignore_patterns
    )
    return True


def _compute_diff_stats(shadow_dir: str, primary_dir: str | None = None) -> tuple[int, int]:
    """Calculate files changed count and diff size in bytes for shadow_dir."""
    try:
        # Intent-to-add so untracked files are included in git diff
        subprocess.run(
            ["git", "add", "-N", "."],
            cwd=shadow_dir,
            capture_output=True,
            check=False,
            timeout=10,
        )
        proc_status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=shadow_dir,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if proc_status.returncode == 0:
            lines = [
                line.strip()
                for line in proc_status.stdout.splitlines()
                if line.strip() and ".factory" not in line
            ]
            files_changed = len(lines)
            proc_diff = subprocess.run(
                ["git", "diff", "HEAD"],
                cwd=shadow_dir,
                capture_output=True,
                check=False,
                timeout=10,
            )
            diff_size = len(proc_diff.stdout) if proc_diff.returncode == 0 else 0
            return files_changed, diff_size
    except Exception:
        pass

    # Fallback for plain non-git directories: compare against primary directory
    try:
        if primary_dir and os.path.isdir(primary_dir):
            files_changed = 0
            diff_size = 0
            for root, _, files in os.walk(shadow_dir):
                if ".factory" in root or ".git" in root:
                    continue
                for f in files:
                    s_file = os.path.join(root, f)
                    rel = os.path.relpath(s_file, shadow_dir)
                    p_file = os.path.join(primary_dir, rel)
                    if not os.path.exists(p_file):
                        files_changed += 1
                        diff_size += os.path.getsize(s_file)
                    else:
                        s_stat = os.stat(s_file)
                        p_stat = os.stat(p_file)
                        if s_stat.st_size != p_stat.st_size or s_stat.st_mtime != p_stat.st_mtime:
                            files_changed += 1
                            diff_size += abs(s_stat.st_size - p_stat.st_size)
            return files_changed, diff_size
    except Exception:
        pass

    return 0, 0


def _run_acceptance_tests(workdir: str, timeout: float = 60.0) -> int:
    """Run pytest if test files exist in workdir, returning returncode."""
    has_tests = False
    for root, _, files in os.walk(workdir):
        if ".factory" in root or ".git" in root or ".venv" in root:
            continue
        if any(f.startswith("test_") or f.endswith("_test.py") for f in files):
            has_tests = True
            break
    if not has_tests:
        return 0
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    try:
        res = subprocess.run(cmd, cwd=workdir, capture_output=True, check=False, timeout=max(1.0, timeout))
        return res.returncode
    except subprocess.TimeoutExpired:
        return 124
    except Exception:
        return 1


def _save_shadow_row(safe_card_id: str, row: dict, flags_path: str | None, kwargs: dict) -> None:
    """Write comparison row to state/shadow/<card>.json."""
    shadow_state_dir = kwargs.get("state_dir")
    if not shadow_state_dir:
        if flags_path:
            p = Path(flags_path).resolve()
            base = p.parent.parent if p.parent.name == "config" else p.parent
            shadow_state_dir = str(base / "state" / "shadow")
        else:
            shadow_state_dir = os.path.join(flags.REPO_ROOT, "state", "shadow")

    os.makedirs(shadow_state_dir, exist_ok=True)
    out_file = os.path.join(shadow_state_dir, f"{safe_card_id}.json")
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(row, f, indent=2)


def run_shadow(
    card: Card | dict | str,
    primary_result: Any = None,
    *,
    flags_path: str | None = None,
    runner: Callable | None = None,
    timeout_s: float = 600.0,
    clock: Callable[[], float] | None = None,
    **kwargs: Any,
) -> dict | None:
    """Run Strands coding engine in shadow dry-run mode alongside primary runner.

    Args:
        card: Card object, dict, or card ID.
        primary_result: Result object or dict from primary engine (never modified).
        flags_path: Optional explicit path to factory-flags.yaml.
        runner: Optional injected subprocess runner for tests.
        timeout_s: Hard timeout in seconds (default 600 s).
        clock: Optional monotonic clock for tests (default ``time.monotonic``).
            The engine gets ``timeout_s`` minus the time already spent (worktree
            copy), so tests inject a fake clock instead of depending on how fast
            the machine copies the worktree (factory-118).
        **kwargs: Optional additional kwargs for backward compatibility.

    Returns:
        Comparison row dict if dry-run executes, otherwise None.
    """
    try:
        # Check flag: strands_shadow must be "dryrun"
        flag_val = get_flag("strands_shadow", default="off", path=flags_path)
        if flag_val != "dryrun":
            return None

        # Extract card identification and sanitize for path usage (#116)
        if isinstance(card, dict):
            card_id = card.get("id") or str(card)
            primary_workdir = card.get("workdir") or card.get("repo_path")
            base_branch = card.get("base_branch") or "main"
            title = card.get("title") or str(card_id)
            spec = card.get("spec") or ""
        else:
            card_id = getattr(card, "id", None) or str(card)
            primary_workdir = getattr(card, "workdir", None) or getattr(card, "repo_path", None)
            base_branch = getattr(card, "base_branch", None) or "main"
            title = getattr(card, "title", None) or str(card_id)
            spec = getattr(card, "spec", None) or ""

        safe_card_id = re.sub(r"[^A-Za-z0-9._-]", "_", str(card_id)).strip("._")
        if not safe_card_id:
            safe_card_id = "shadow_card"

        # Refuse if primary_workdir is missing or nonexistent
        if not primary_workdir or not os.path.exists(primary_workdir):
            logger.warning(
                "Shadow run skipped: primary workdir missing or nonexistent for card %s: %s",
                _safe_log(card_id),
                _safe_log(primary_workdir),
            )
            return None

        # Refuse class-P cards
        if is_class_p(card, workdir=primary_workdir, flags_path=flags_path):
            logger.info("Refusing shadow run for class-P card %s", _safe_log(card_id))
            return None

        now = clock or time.monotonic
        start_time = now()

        # Create a separate throwaway worktree copy (never touch primary worktree)
        temp_dir = tempfile.mkdtemp(prefix=f"shadow-{safe_card_id}-")
        try:
            copy_ok = _create_isolated_worktree_copy(
                primary_workdir, temp_dir, base_branch=base_branch
            )
            if not copy_ok:
                # Checkout failed (#118): write a failed comparison row and do not run Strands
                wall_s = round(float(now() - start_time), 4)
                primary_tests_rc = _extract_metric(
                    primary_result, "tests_rc", "tests rc", "exit_code", default=0
                )
                primary_files_changed = _extract_metric(
                    primary_result, "files_changed", "files changed", default=0
                )
                primary_diff_size = _extract_metric(
                    primary_result, "diff_size", "diff size", default=0
                )
                primary_wall_s = _extract_metric(
                    primary_result, "wall_s", "wall_time_s", "wall s", default=0.0
                )
                primary_tokens = _extract_metric(primary_result, "tokens", default=0)

                row = {
                    "card": str(card_id),
                    "status": "failed",
                    "tests_rc": 1,
                    "files_changed": 0,
                    "diff_size": 0,
                    "wall_s": wall_s,
                    "tokens": 0,
                    "primary": {
                        "tests_rc": primary_tests_rc,
                        "files_changed": primary_files_changed,
                        "diff_size": primary_diff_size,
                        "wall_s": primary_wall_s,
                        "tokens": primary_tokens,
                    },
                }
                _save_shadow_row(safe_card_id, row, flags_path, kwargs)
                return row

            # Build throwaway card pointing to the copy
            shadow_card = Card(
                id=str(card_id),
                title=title,
                spec=spec,
                repo_path=temp_dir,
                base_branch=base_branch,
                data_class="O",
                workdir=temp_dir,
            )

            # Fallback command if unconfigured in engines.yaml
            strands_cmd = kwargs.get("cmd") or _load_strands_cmd_from_config() or [
                os.path.expanduser("~/.strands-pilot/bin/python"),
                os.path.expanduser("~/.strands-pilot/strands_session.py"),
                "--prompt",
                "PROMPT_FILE",
                "--in",
                "WORKDIR",
            ]

            elapsed = now() - start_time
            remaining_for_engine = max(1.0, timeout_s - elapsed)

            # Execute StrandsEngine with hard timeout
            engine = StrandsEngine(
                cmd=strands_cmd,
                wall_cap_minutes=remaining_for_engine / 60.0,
                runner=runner,
            )
            engine_result: EngineResult = engine.run(shadow_card, temp_dir)

            test_runner = kwargs.get("test_runner")
            elapsed = now() - start_time
            remaining_for_tests = timeout_s - elapsed

            # Determine acceptance tests returncode & overall status
            status = engine_result.status
            if test_runner is not None:
                try:
                    shadow_tests_rc = test_runner(temp_dir)
                except subprocess.TimeoutExpired:
                    shadow_tests_rc = 124
                    status = "timeout"
            elif engine_result.status == "timeout" or remaining_for_tests <= 0:
                shadow_tests_rc = 124
                status = "timeout"
            elif engine_result.status == "failed":
                shadow_tests_rc = (
                    engine_result.exit_code if engine_result.exit_code is not None else 1
                )
            else:
                shadow_tests_rc = _run_acceptance_tests(temp_dir, timeout=min(60.0, remaining_for_tests))
                if shadow_tests_rc == 124:
                    status = "timeout"

            # Compute files changed and diff size
            files_changed, diff_size = _compute_diff_stats(temp_dir, primary_workdir)

            # Primary metrics extraction (read-only; primary_result is untouched)
            primary_tests_rc = _extract_metric(
                primary_result, "tests_rc", "tests rc", "exit_code", default=0
            )
            primary_files_changed = _extract_metric(
                primary_result, "files_changed", "files changed", default=0
            )
            primary_diff_size = _extract_metric(
                primary_result, "diff_size", "diff size", default=0
            )
            primary_wall_s = _extract_metric(
                primary_result, "wall_s", "wall_time_s", "wall s", default=0.0
            )
            primary_tokens = _extract_metric(primary_result, "tokens", default=0)

            # Assemble comparison row (only numeric/status metadata; no code or prompt content)
            wall_s = round(float(engine_result.wall_time_s), 4)
            tokens = engine_result.tokens if engine_result.tokens is not None else 0

            row = {
                "card": str(card_id),
                "status": status,
                "tests_rc": shadow_tests_rc,
                "files_changed": files_changed,
                "diff_size": diff_size,
                "wall_s": wall_s,
                "tokens": tokens,
                "primary": {
                    "tests_rc": primary_tests_rc,
                    "files_changed": primary_files_changed,
                    "diff_size": primary_diff_size,
                    "wall_s": primary_wall_s,
                    "tokens": primary_tokens,
                },
            }

            _save_shadow_row(safe_card_id, row, flags_path, kwargs)
            return row

        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    except Exception as exc:
        logger.exception("Shadow run failed cleanly for card: %s", exc)
        return None
