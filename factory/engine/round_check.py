"""Empty-round detection for coding engines.

Determines if a round produced real changes (commits, edits, new files)
or ended empty (0 tool calls, unchanged worktree, or no new commits/diffs).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from factory import flags


@dataclass(frozen=True)
class RoundCheckResult:
    """Outcome of a round check."""

    status: str  # "ok" or "failed"
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def error(self) -> str:
        return self.reason

    def __bool__(self) -> bool:
        return self.ok

    def __repr__(self) -> str:
        if self.status == "failed":
            return f"FAILED({self.reason!r})"
        return f"OK({self.reason!r})"


def FAILED(reason: str = "empty round") -> RoundCheckResult:
    """Return a failed RoundCheckResult."""
    return RoundCheckResult(status="failed", reason=reason)


def OK(reason: str = "") -> RoundCheckResult:
    """Return a successful RoundCheckResult."""
    return RoundCheckResult(status="ok", reason=reason)


def _git_cmd(worktree: str, args: list[str]) -> tuple[int, str]:
    """Execute git in worktree and return (returncode, stdout)."""
    try:
        p = subprocess.run(
            ["git"] + args,
            cwd=worktree,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
        return p.returncode, p.stdout.strip()
    except Exception:
        return 1, ""


def compute_worktree_fingerprint(worktree: str | Path) -> str:
    """Compute sha256 content fingerprint: porcelain status + git diff HEAD + untracked files."""
    wt = os.path.realpath(os.path.expanduser(str(worktree)))
    rc_h, head = _git_cmd(wt, ["rev-parse", "HEAD"])
    rc_s, raw_status = _git_cmd(wt, ["status", "--porcelain"])
    status_lines = [
        line for line in raw_status.splitlines()
        if line.strip()
        and "factory_test_state" not in line
        and ".factory" not in line
    ]
    status = "\n".join(status_lines).strip()

    diff_out = ""
    if rc_h == 0:
        _, diff_out = _git_cmd(wt, ["diff", "HEAD"])

    untracked_records = []
    for line in status_lines:
        if line.startswith("?? "):
            rel = line[3:].strip().strip('"')
            fp = os.path.join(wt, rel)
            if os.path.isfile(fp):
                try:
                    st = os.stat(fp)
                    untracked_records.append(f"{rel}:{st.st_size}:{st.st_mtime_ns}")
                except OSError:
                    pass

    payload = f"STATUS:\n{status}\nDIFF:\n{diff_out}\nUNTRACKED:\n{';'.join(untracked_records)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _round_state_file(card: str, state_dir: str | None = None) -> Path:
    """Return path to saved round check state file for card."""
    base = Path(state_dir) if state_dir else Path(flags.REPO_ROOT) / "state" / "stall"
    return base / f"round_check_{card}.json"


def save_round_start_fingerprint(
    card: str,
    worktree: str | Path,
    state_dir: str | None = None,
) -> str:
    """Save the worktree fingerprint at round start for a card."""
    fp = compute_worktree_fingerprint(worktree)
    out_file = _round_state_file(card, state_dir)
    try:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(json.dumps({"card": card, "start_fingerprint": fp}))
    except Exception:
        pass
    return fp


def load_round_start_fingerprint(
    card: str,
    state_dir: str | None = None,
) -> str | None:
    """Load the saved round start fingerprint for a card, if any."""
    sf = _round_state_file(card, state_dir)
    if not sf.is_file():
        return None
    try:
        data = json.loads(sf.read_text(encoding="utf-8"))
        return data.get("start_fingerprint")
    except Exception:
        return None


def _parse_session_tool_calls(session_log: str | Path) -> int | None:
    """Parse tool_calls count from session log file or content.

    Prefers the last 'Session complete:' summary line, avoiding earlier
    runs in appended logs or 'tool_calls' mentions in assistant text.
    """
    content = ""
    path_str = str(session_log)
    if os.path.isfile(path_str):
        try:
            content = Path(path_str).read_text(encoding="utf-8", errors="replace")
        except Exception:
            return None
    else:
        content = path_str

    lines = content.splitlines()

    # Pass 1: Look specifically for "Session complete:" lines from bottom up
    for line in reversed(lines):
        line = line.strip()
        if "Session complete:" in line and "{" in line and "}" in line:
            start = line.find("{")
            end = line.rfind("}") + 1
            try:
                data = json.loads(line[start:end])
                if isinstance(data, dict) and "tool_calls" in data:
                    return int(data["tool_calls"])
            except Exception:
                pass

    # Pass 2: Look for any JSON dict with "tool_calls" from bottom up
    for line in reversed(lines):
        line = line.strip()
        if "{" in line and "}" in line:
            start = line.find("{")
            end = line.rfind("}") + 1
            try:
                data = json.loads(line[start:end])
                if isinstance(data, dict) and "tool_calls" in data:
                    return int(data["tool_calls"])
            except Exception:
                pass

    # Pass 3: Regex fallback: take the last match
    matches = list(re.finditer(r'["\']?tool_calls["\']?\s*[:=]\s*(\d+)', content))
    if matches:
        return int(matches[-1].group(1))

    return None


def check_round(
    worktree: str,
    start_head: str | None = None,
    start_state: Any = None,
    session_log: str | Path | None = None,
) -> RoundCheckResult:
    """Check whether a round produced work or is empty.

    Returns FAILED("empty round") if:
      - session reported tool_calls == 0
      - no new commits AND no worktree diff vs start

    Returns OK(...) if:
      - new commit exists
      - worktree has diff (edits or new files)
    """
    wt = os.path.realpath(os.path.expanduser(worktree))

    # 1. Check session log for explicit zero tool calls
    if session_log is not None:
        calls = _parse_session_tool_calls(session_log)
        if calls is not None and calls == 0:
            return FAILED("empty round")

    # 2. Check git commits vs start_head
    rc_h, curr_head = _git_cmd(wt, ["rev-parse", "HEAD"])
    if rc_h == 0 and start_head and curr_head != start_head.strip():
        return OK("commit")

    # 3. Check worktree diff / modifications
    if rc_h == 0:
        curr_fp = compute_worktree_fingerprint(wt)
        if start_state is not None:
            if isinstance(start_state, str):
                clean_start = start_state.strip()
                # Compute diff hashes for comparison if start_state was a diff hash / shasum
                _, diff_out = _git_cmd(wt, ["diff", "HEAD"])
                diff_sha256 = hashlib.sha256(diff_out.encode("utf-8")).hexdigest()
                # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1 -- non-security identifier, not used for integrity
                diff_sha1 = hashlib.sha1(diff_out.encode("utf-8"), usedforsecurity=False).hexdigest()

                if clean_start in (curr_fp, diff_sha256, diff_sha1):
                    return FAILED("empty round")

                # Also check raw porcelain status match with no diff
                rc_s, raw_status = _git_cmd(wt, ["status", "--porcelain"])
                status_lines = [
                    line for line in raw_status.splitlines()
                    if line.strip()
                    and "factory_test_state" not in line
                    and ".factory" not in line
                ]
                curr_status = "\n".join(status_lines).strip()
                if clean_start == curr_status and not diff_out:
                    return FAILED("empty round")

                return OK("worktree modified")
            elif isinstance(start_state, dict):
                pass

        # start_state is None: check status and diff vs start_head
        rc_s, raw_status = _git_cmd(wt, ["status", "--porcelain"])
        if rc_s == 0:
            status_lines = [
                line for line in raw_status.splitlines()
                if line.strip()
                and "factory_test_state" not in line
                and ".factory" not in line
            ]
            curr_status = "\n".join(status_lines).strip()
            if curr_status != "":
                return OK("worktree modified")

        if start_head:
            rc_d, diff_out = _git_cmd(wt, ["diff", start_head.strip()])
            if rc_d == 0 and diff_out:
                return OK("worktree diff")

    # Non-git fallback check if git is not available
    if rc_h != 0 and start_state is not None and isinstance(start_state, dict):
        curr_snap = {}
        for root, _, files in os.walk(wt):
            for f in files:
                fp = os.path.join(root, f)
                try:
                    curr_snap[fp] = os.path.getmtime(fp)
                except OSError:
                    pass
        if curr_snap != start_state:
            return OK("files modified")

    return FAILED("empty round")
