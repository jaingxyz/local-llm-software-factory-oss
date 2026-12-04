"""Base types and shared utilities for coding engine adapters.

Defines: Card, EngineResult, CodingEngine (abstract), and helper
functions for writing results/traces, computing commits, filtering secrets,
and executing engine commands.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Any, Callable

import yaml


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

@dataclass
class Card:
    """A factory card describing a coding task."""

    id: str
    title: str
    spec: str  # plain-text specification
    repo_path: str  # absolute path to the target repo
    base_branch: str  # branch from which to start
    data_class: str = "O"  # "O" (open) or "P" (personal data)
    workdir: str | None = None  # optional explicit workdir (worktree)


@dataclass
class EngineResult:
    """Result produced by a coding engine."""

    card_id: str
    engine: str
    branch: str
    status: str  # "ok", "failed", or "timeout"
    exit_code: int | None = None
    commits: list[str] = field(default_factory=list)
    wall_time_s: float = 0.0
    tokens: int | None = None
    cost_usd: float = 0.0
    trace_path: str = ""
    error: str = ""

    def to_json(self) -> str:
        """Serialize the result to a JSON string."""
        from dataclasses import asdict
        return json.dumps(asdict(self))


# ---------------------------------------------------------------------------
# Helpers (callable by adapters)
# ---------------------------------------------------------------------------

def _get_commits(workdir: str, base_branch: str) -> list[str]:
    """Return commits reachable from HEAD but not from ``base_branch``
    in the given workdir (a worktree or working directory)."""
    try:
        result = subprocess.run(
            ["git", "rev-list", f"{base_branch}..HEAD"],
            cwd=workdir,
            capture_output=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            return []
        output = result.stdout.decode("utf-8", errors="replace").strip()
        return output.splitlines() if output else []
    except Exception:
        return []


def _get_work_branch(workdir: str) -> str:
    """Return the current branch name from a git repo at *workdir*."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=workdir,
            capture_output=True,
            timeout=10,
            check=False,
        )
        if result.returncode == 0:
            branch = result.stdout.decode("utf-8", errors="replace").strip()
            if branch and branch != "HEAD":
                return branch
        return ""
    except Exception:
        return ""


def _ensure_factory_excluded(workdir: str | Path) -> None:
    """Ensure .factory/ is present in the worktree's git info/exclude."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-path", "info/exclude"],
            cwd=str(workdir),
            capture_output=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            return
        path_str = result.stdout.decode("utf-8", errors="replace").strip()
        if not path_str:
            return
        exclude_path = Path(path_str) if os.path.isabs(path_str) else Path(workdir) / path_str
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        if exclude_path.exists():
            content = exclude_path.read_text(encoding="utf-8", errors="replace")
            lines = [line.strip() for line in content.splitlines()]
            if ".factory" in lines or ".factory/" in lines or ".factory/**" in lines:
                return
            with open(exclude_path, "a", encoding="utf-8") as f:
                if content and not content.endswith("\n"):
                    f.write("\n")
                f.write(".factory/\n")
        else:
            exclude_path.write_text(".factory/\n", encoding="utf-8")
    except Exception:
        pass


def _write_result(result: EngineResult, workdir: str) -> None:
    """Write EngineResult to ``<workdir>/.factory/result.json``."""
    _ensure_factory_excluded(workdir)
    factory_dir = Path(workdir) / ".factory"
    factory_dir.mkdir(parents=True, exist_ok=True)
    (factory_dir / "result.json").write_text(result.to_json())


def _write_trace(workdir: str, entries: list[dict]) -> None:
    """Write trace entries to ``<workdir>/.factory/trace.jsonl``."""
    _ensure_factory_excluded(workdir)
    factory_dir = Path(workdir) / ".factory"
    factory_dir.mkdir(parents=True, exist_ok=True)
    trace_file = factory_dir / "trace.jsonl"
    with open(trace_file, "w") as f:
        for entry in entries:
            f.write(json.dumps(entry) + "\n")


def _secret_filter(env: dict[str, str]) -> dict[str, str]:
    """Return a copy of *env* with secret-sensitive variables removed.

    Removes any variable whose name contains 'PASSWORD', 'SECRET',
    'TOKEN', or 'API_KEY' (case-insensitive substring match).
    """
    sensitive_patterns = ("PASSWORD", "SECRET", "TOKEN", "API_KEY")
    return {
        k: v for k, v in env.items()
        if not any(p in k.upper() for p in sensitive_patterns)
    }


def _load_engine_cmd_from_config(
    engine_name: str,
    repo_root: str | None = None,
) -> list[str] | None:
    """Load engine command from ``config/engines.yaml``.

    Returns ``None`` when the config file is missing, the engine entry
    is missing, or when the command contains placeholder/unverified tokens
    ('TODO' or 'unverified').
    """
    root = repo_root or str(Path(__file__).resolve().parent.parent.parent)
    path = os.path.join(root, "config", "engines.yaml")
    try:
        with open(path) as fh:
            data = yaml.safe_load(fh)
        if isinstance(data, dict):
            engines = data.get("engines", {})
            if isinstance(engines, dict):
                entry = engines.get(engine_name, {})
                cmd = entry.get("cmd")
                if isinstance(cmd, list):
                    if any(
                        "TODO" in str(c) or "unverified" in str(c).lower()
                        for c in cmd
                    ):
                        return None
                    return list(cmd)
    except Exception:
        pass
    return None


def _parse_tokens_from_output(stdout: str | bytes) -> int | None:
    """Default token parser: scans stdout for common token-count patterns.

    Handles:
    - JSON ``{"input_tokens": 1234, "output_tokens": 5678}``
    - JSON snippets embedded in text (including decimal + K/M suffix)
    - Plain text: ``input_tokens: 1234``, ``output_tokens: 5678``
    - Token shorthand: ``1.23M``, ``4.56k`` (K=thousands, M=millions)
    """
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", errors="replace")

    def _convert(val: str) -> int:
        """Convert a token count string (plain, decimal, or K/M suffix) to int."""
        upper = val.upper()
        if upper.endswith("M"):
            return int(float(val[:-1]) * 1_000_000)
        if upper.endswith("K"):
            return int(float(val[:-1]) * 1_000)
        return int(float(val))

    # ---- try full JSON (only input_tokens + output_tokens; skip 'tokens' key
    #      to avoid double-counting when it appears alongside the others) ----
    try:
        data = json.loads(stdout)
        if isinstance(data, dict):
            total = 0
            for key in ("input_tokens", "output_tokens"):
                val = data.get(key)
                if val is not None and isinstance(val, (int, float)) and val > 0:
                    total += int(val)
            if total > 0:
                return total
    except (json.JSONDecodeError, TypeError, ValueError):
        pass

    # ---- JSON snippets + plain-text: unified regex ----
    _token_re = re.compile(
        r"""(?:input|output)_tokens
            ["']?          # optional closing quote on key
            \s*:\s*        # colon separator (with optional whitespace)
            (\d+(?:\.\d+)?[kKmM]?)""",
        re.IGNORECASE | re.VERBOSE,
    )
    total = 0
    found = False
    for m in _token_re.finditer(stdout):
        total += _convert(m.group(1))
        found = True

    return total if found else None


def _run_engine(
    engine_name: str,
    card: Card,
    workdir: str,
    cmd_template: list[str] | None,
    wall_cap_s: float,
    runner: Callable | None = None,
    unconfigured_error: str | None = None,
    token_parser: Callable[[str | bytes], int | None] | None = None,
) -> EngineResult:
    """Shared execution helper for coding engine adapters.

    Executes the command, writes prompt, result.json, and trace.jsonl,
    handles timeouts and errors cleanly, and returns an EngineResult.

    Args:
        engine_name: Name identifier for this engine.
        card: Card describing the coding task.
        workdir: Working directory for the card.
        cmd_template: Command template (may contain PROMPT_FILE/WORKDIR placeholders).
        wall_cap_s: Maximum wall-clock time in seconds.
        runner: Injected subprocess-like callable for tests (or None for real subprocess).
        unconfigured_error: Error message when no command is configured.
        token_parser: Optional callback to parse token counts from stdout (or None).

    Returns:
        EngineResult with the actual output, status, commits, etc.
    """
    start = time.time()
    _ensure_factory_excluded(workdir)
    factory_dir = Path(workdir) / ".factory"
    factory_dir.mkdir(parents=True, exist_ok=True)
    trace_path = str(factory_dir / "trace.jsonl")

    # Write prompt file (title + spec if title exists, else spec)
    prompt_file = factory_dir / f"{engine_name}_prompt.txt"
    prompt_content = f"{card.title}\n{card.spec}" if card.title else card.spec
    prompt_file.write_text(prompt_content)

    # If command template is missing/unconfigured, write result/trace and return failed
    if not cmd_template:
        end = time.time()
        err = unconfigured_error or (
            f"Engine '{engine_name}' is not configured. Provide an explicit command "
            f"or add a verified 'engines.{engine_name}.cmd' entry in config/engines.yaml."
        )
        work_branch = _get_work_branch(workdir) or card.base_branch
        result = EngineResult(
            card_id=card.id,
            engine=engine_name,
            branch=work_branch,
            status="failed",
            exit_code=None,
            wall_time_s=end - start,
            trace_path=trace_path,
            error=err,
        )
        trace = [{
            "command": None,
            "start_time": start,
            "end_time": end,
            "wall_time_s": end - start,
            "exit_code": None,
            "stdout_tail": "",
        }]
        _write_result(result, workdir)
        _write_trace(workdir, trace)
        return result

    # Substitute placeholders in command (avoiding over-replacement), expand leading ~
    def _substitute_part(part: Any) -> str:
        s = str(part)
        replaced = re.sub(
            r"\b(PROMPT_FILE|WORKDIR)\b",
            lambda m: str(prompt_file) if m.group(0) == "PROMPT_FILE" else str(workdir),
            s,
        )
        return os.path.expanduser(replaced)

    cmd = [_substitute_part(part) for part in cmd_template]

    stdout = b""
    stderr = b""
    timed_out = False
    exit_code: int | None = None

    try:
        if runner:
            completed = runner(cmd, workdir, int(wall_cap_s))
            stdout = getattr(completed, "stdout", b"") or b""
            stderr = getattr(completed, "stderr", b"") or b""
            exit_code = getattr(completed, "returncode", None)
            if isinstance(stdout, str):
                stdout = stdout.encode("utf-8")
            if isinstance(stderr, str):
                stderr = stderr.encode("utf-8")
        else:
            safe_env = _secret_filter(dict(os.environ))
            process = subprocess.Popen(
                cmd,
                cwd=workdir,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=safe_env,
                start_new_session=True,  # new process group for killing on timeout
            )
            try:
                stdout, stderr = process.communicate(timeout=wall_cap_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass  # process may have exited or no children
                stdout, stderr = process.communicate()  # drain pipes after kill
            exit_code = process.returncode
    except TimeoutExpired as exc:
        timed_out = True
        raw_out = getattr(exc, "stdout", getattr(exc, "output", b"")) or b""
        raw_err = getattr(exc, "stderr", b"") or b""
        stdout = raw_out.encode("utf-8") if isinstance(raw_out, str) else raw_out
        stderr = raw_err.encode("utf-8") if isinstance(raw_err, str) else raw_err
        exit_code = 124
    except Exception as exc:
        stderr = str(exc).encode("utf-8")

    end = time.time()

    if not timed_out and exit_code is not None and exit_code == 124:
        timed_out = True

    if timed_out:
        status = "timeout"
        exit_code = 124
    elif exit_code == 0:
        status = "ok"
    else:
        status = "failed"

    error = ""
    if status != "ok":
        stderr_text = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else stderr
        error = stderr_text[-500:].strip()
        if status == "timeout" and not error:
            error = f"Process timed out after {wall_cap_s:g}s"

    commits = _get_commits(workdir, card.base_branch)
    work_branch = _get_work_branch(workdir) or card.base_branch

    stdout_text = stdout.decode("utf-8", errors="replace") if isinstance(stdout, bytes) else stdout

    # Parse tokens if a parser was provided
    tokens = None
    if token_parser:
        tokens = token_parser(stdout)

    result = EngineResult(
        card_id=card.id,
        engine=engine_name,
        branch=work_branch,
        status=status,
        exit_code=exit_code,
        commits=commits,
        wall_time_s=end - start,
        trace_path=trace_path,
        error=error,
        tokens=tokens,
    )
    trace = [{
        "command": cmd,
        "start_time": start,
        "end_time": end,
        "wall_time_s": end - start,
        "exit_code": exit_code,
        "stdout_tail": stdout_text[-1000:],
    }]

    _write_result(result, workdir)
    _write_trace(workdir, trace)

    return result


# ---------------------------------------------------------------------------
# Abstract base class
# ---------------------------------------------------------------------------

class CodingEngine(ABC):
    """Abstract base for coding engine adapters.

    Subclasses implement ``run(card, workdir)`` which must:
    1. Execute the engine's command (via injected ``runner`` or real subprocess).
    2. Compute committed changes via ``git rev-list base..HEAD`` in *workdir*.
    3. Write ``result.json`` to ``<workdir>/.factory/result.json``.
    4. Write ``trace.jsonl`` to ``<workdir>/.factory/trace.jsonl``
       (command, timings, stdout tail; never env/secrets).
    5. Return an ``EngineResult`` with the actual output branch, status, commits, etc.
    """

    engine_name: str = "base"

    def __init__(
        self,
        wall_cap_minutes: float = 45,
        runner: Callable | None = None,
    ) -> None:
        """Initialize with an injectable runner for tests.

        Args:
            wall_cap_minutes: Maximum wall-clock time in minutes (default 45).
            runner: A callable ``(cmd, cwd, timeout) -> result`` that mimics
                    ``subprocess.run`` for testing purposes.  Pass ``None``
                    to use the real subprocess.
        """
        self._runner = runner
        self.wall_cap_s = wall_cap_minutes * 60

    @abstractmethod
    def run(self, card: Card, workdir: str) -> EngineResult:
        """Execute a coding card and return the result."""
