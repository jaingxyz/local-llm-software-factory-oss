"""Antigravity (agy CLI) coding engine adapter.

Plan v3 S4 (§5.5).
Executes:
    agy -p <task> --mode accept-edits --sandbox --output-format json --print-timeout <cap>

Guardrails:
- Refuses class-P cards (raises; personal data boundary).
- Refuses when flag ``antigravity`` is off (off|trial|on).
- Refuses when kill switch is on.
- Refuses when the agy circuit breaker is open (factory/breaker).
- NEVER allows --dangerously-skip-permissions or any permission-skip flag (factory-62).
- Scrubbed environment (sensitive secrets and API keys filtered).
- Handles empty stdout => status failed with error "empty-output (agy non-TTY issue #76)"
  and records a circuit breaker infra-failure.
- Classifies quota / "resource exhausted" / 429 errors and trips the breaker.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Any, Callable

from factory.breaker.breaker import BreakerState, CircuitBreaker
from factory.breaker.matchers import matches_quota_error
from factory.engine.base import (
    Card,
    CodingEngine,
    EngineResult,
    _get_commits,
    _get_work_branch,
    _load_engine_cmd_from_config,
    _secret_filter,
    _write_result,
    _write_trace,
)
from factory.flags import FLAGS_PATH, get_flag
from factory.runner import agy_safe
from factory.s0 import killswitch


class AntigravityRefusalError(RuntimeError, ValueError):
    """Raised when Antigravity engine execution is refused due to policy, flag, or health."""
    pass


def _scrub_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a scrubbed copy of environment variables with sensitive keys removed."""
    base_env = dict(os.environ if env is None else env)
    return _secret_filter(base_env)


def _runner_takes_env(runner: Callable) -> bool:
    """Return True if runner callable accepts 'env' parameter or variable kwargs."""
    try:
        sig = inspect.signature(runner)
        for param in sig.parameters.values():
            if param.name == "env" or param.kind == inspect.Parameter.VAR_KEYWORD:
                return True
        return False
    except (ValueError, TypeError):
        return False


def _parse_output_json(stdout_str: str) -> tuple[Any, str, int | None, float]:
    """Parse JSON stdout, returning (parsed, json_error_str, tokens, cost_usd)."""
    parsed: Any = None
    json_err = ""
    try:
        parsed = json.loads(stdout_str)
    except Exception as exc:
        json_err = str(exc)
        return None, json_err, None, 0.0

    tokens: int | None = None
    cost_usd = 0.0
    if isinstance(parsed, dict):
        raw_tokens = parsed.get("tokens") or parsed.get("total_tokens")
        if raw_tokens is not None:
            try:
                tokens = int(raw_tokens)
            except (ValueError, TypeError):
                tokens = None
        if "cost_usd" in parsed:
            try:
                cost_usd = float(parsed["cost_usd"])
            except (ValueError, TypeError):
                cost_usd = 0.0
    return parsed, "", tokens, cost_usd


class AntigravityEngine(CodingEngine):
    engine_name = "antigravity"

    def __init__(
        self,
        cmd: list[str] | None = None,
        wall_cap_minutes: float = 45,
        runner: Callable | None = None,
        breaker: CircuitBreaker | None = None,
        flags_path: str | None = None,
        caps_path: str | None = None,
        kill_file: str | None = None,
    ) -> None:
        """Initialize an Antigravity engine adapter.

        Args:
            cmd: Explicit command template (overrides config/default).
            wall_cap_minutes: Maximum wall-clock time in minutes (default 45).
            runner: Injected subprocess-like callable for tests.
            breaker: CircuitBreaker instance (defaults to new instance).
            flags_path: Optional explicit path to factory-flags.yaml.
            caps_path: Optional explicit path to cost-caps.yaml.
            kill_file: Optional explicit path to KILL file.
        """
        super().__init__(wall_cap_minutes=wall_cap_minutes, runner=runner)
        self._cmd = cmd
        self._breaker = breaker
        self._flags_path = flags_path
        self._caps_path = caps_path
        self._kill_file = kill_file

    def _get_breaker(self) -> CircuitBreaker:
        if self._breaker is None:
            self._breaker = CircuitBreaker()
        return self._breaker

    def run(self, card: Card, workdir: str) -> EngineResult:
        """Run the Antigravity adapter on *card* in *workdir*."""
        # 1. Refuse class-P cards (raise)
        if getattr(card, "data_class", "O") == "P":
            raise AntigravityRefusalError(
                f"Card '{card.id}' is class-P; Antigravity engine is refused for personal data."
            )

        # 2. Refuse when flag 'antigravity' is off
        flag_val = get_flag(
            "antigravity",
            default="off",
            path=self._flags_path,
            allowed=("off", "trial", "on"),
        )
        if flag_val == "off":
            raise AntigravityRefusalError(
                f"Antigravity engine is refused: flag 'antigravity' is off."
            )

        # 3. Refuse when kill switch is on
        if not killswitch.allow(
            self.engine_name,
            flags_path=self._flags_path,
            caps_path=self._caps_path,
            kill_file=self._kill_file,
        ):
            raise AntigravityRefusalError(
                "Antigravity engine is refused: kill switch is active."
            )

        # 4. Refuse when the agy breaker is open
        breaker = self._get_breaker()
        if breaker.get_state(self.engine_name) == BreakerState.OPEN:
            raise AntigravityRefusalError(
                f"Antigravity engine is refused: circuit breaker for '{self.engine_name}' is open."
            )

        # Execution setup
        start = time.time()
        factory_dir = Path(workdir) / ".factory"
        factory_dir.mkdir(parents=True, exist_ok=True)
        trace_path = str(factory_dir / "trace.jsonl")

        # Write prompt file
        prompt_file = factory_dir / f"{self.engine_name}_prompt.txt"
        prompt_content = f"{card.title}\n{card.spec}" if card.title else card.spec
        prompt_file.write_text(prompt_content)

        task = prompt_content
        cap = f"{int(self.wall_cap_s)}s"

        cmd_template = self._cmd
        if cmd_template is None:
            cmd_template = _load_engine_cmd_from_config(self.engine_name)
        if cmd_template is None:
            cmd_template = [
                "agy",
                "-p",
                "<task>",
                "--mode",
                "accept-edits",
                "--sandbox",
                "--output-format",
                "json",
                "--print-timeout",
                "<cap>",
            ]

        # Template substitutions (avoid recursive rewriting of task text or placeholders inside task)
        cmd: list[str] = []
        task_indices: set[int] = set()
        for part in cmd_template:
            p = str(part)
            if p in ("<task>", "TASK", "PROMPT_CONTENT"):
                task_indices.add(len(cmd))
                cmd.append(task)
            elif p in ("<cap>", "CAP", "TIMEOUT_CAP"):
                cmd.append(cap)
            elif p in ("<settings>", "SETTINGS_FILE"):
                # factory-62: per-session allowlist (worktree-only file access, test + git commands).
                # Written outside the worktree so agy's write_file(<worktree>) rule can't rewrite it.
                settings_dir = tempfile.mkdtemp(prefix="factory-agy-settings-")
                cmd.append(agy_safe.write_settings(os.path.join(settings_dir, "agy-settings.json"),
                                                   str(workdir), sys.executable))
            elif p == "PROMPT_FILE":
                cmd.append(str(prompt_file))
            elif p == "WORKDIR":
                cmd.append(str(workdir))
            else:
                p = p.replace("PROMPT_FILE", str(prompt_file)).replace("WORKDIR", str(workdir))
                p = p.replace("<cap>", cap).replace("TIMEOUT_CAP", cap)
                if "<task>" in p:
                    p = p.replace("<task>", task)
                    task_indices.add(len(cmd))
                elif "PROMPT_CONTENT" in p:
                    p = p.replace("PROMPT_CONTENT", task)
                    task_indices.add(len(cmd))
                cmd.append(p)

        # Security check (factory-62): NEVER --dangerously-skip-permissions or any other
        # permission-skip flag, not even inside --sandbox. Check flag tokens outside task
        # content; match on prefixes (e.g. --dangerously-skip-permissions=true).
        flag_tokens = [cmd[i] for i in range(len(cmd)) if i not in task_indices]
        if agy_safe.has_skip_flag(flag_tokens):
            raise ValueError(
                "Security violation: NEVER --dangerously-skip-permissions (or any permission-skip flag) for agy"
            )
        has_sandbox = "--sandbox" in flag_tokens
        if not has_sandbox:
            raise ValueError(
                "Security violation: command template missing required flag '--sandbox'"
            )

        has_mode_accept_edits = False
        for i, tok in enumerate(flag_tokens):
            if tok == "--mode" and i + 1 < len(flag_tokens) and flag_tokens[i + 1] == "accept-edits":
                has_mode_accept_edits = True
                break
            if tok == "--mode=accept-edits":
                has_mode_accept_edits = True
                break
        if not has_mode_accept_edits:
            raise ValueError(
                "Security violation: command template missing required flag '--mode accept-edits'"
            )

        completed = None
        stdout: str | bytes = b""
        stderr: str | bytes = b""
        timed_out = False

        safe_env = _scrub_env()
        try:
            if self._runner:
                if _runner_takes_env(self._runner):
                    completed = self._runner(cmd, workdir, int(self.wall_cap_s), env=safe_env)
                else:
                    completed = self._runner(cmd, workdir, int(self.wall_cap_s))
            else:
                completed = subprocess.run(
                    cmd,
                    cwd=workdir,
                    capture_output=True,
                    timeout=self.wall_cap_s,
                    env=safe_env,
                )
        except TimeoutExpired as exc:
            timed_out = True
            stdout = getattr(exc, "stdout", b"") or b""
            stderr = getattr(exc, "stderr", b"") or b""
        except Exception as exc:
            stderr = str(exc).encode("utf-8")

        end = time.time()
        wall_time_s = end - start

        if not timed_out and completed is not None:
            stdout = getattr(completed, "stdout", b"") or b""
            stderr = getattr(completed, "stderr", b"") or b""
            exit_code = getattr(completed, "returncode", None)
            if exit_code == 124:
                timed_out = True
        elif timed_out:
            exit_code = 124
        else:
            exit_code = 1

        stdout_str = stdout.decode("utf-8", errors="replace") if isinstance(stdout, bytes) else str(stdout)
        stderr_str = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else str(stderr)

        commits = _get_commits(workdir, card.base_branch)
        work_branch = _get_work_branch(workdir) or card.base_branch

        def _finish(status: str, exit_c: int | None, err: str, tokens: int | None = None, cost_usd: float = 0.0) -> EngineResult:
            res = EngineResult(
                card_id=card.id,
                engine=self.engine_name,
                branch=work_branch,
                status=status,
                exit_code=exit_c,
                commits=commits,
                wall_time_s=wall_time_s,
                tokens=tokens,
                cost_usd=cost_usd,
                trace_path=trace_path,
                error=err,
            )
            trace = [{
                "command": cmd,
                "start_time": start,
                "end_time": end,
                "wall_time_s": wall_time_s,
                "exit_code": exit_c,
                "stdout_tail": stdout_str[-500:] if stdout_str else "",
            }]
            _write_result(res, workdir)
            _write_trace(workdir, trace)
            return res

        def _record_failure_and_finish(
            exit_c: int,
            err_msg: str,
            tokens: int | None = None,
            cost_usd: float = 0.0,
        ) -> EngineResult:
            breaker.record_failure(
                engine=self.engine_name,
                card=card.id,
                error_text=err_msg,
                kind="infra",
            )
            return _finish("failed", exit_c, err_msg, tokens=tokens, cost_usd=cost_usd)

        # 5. Timeout handling (timed out or exit code 124)
        if timed_out or exit_code == 124:
            err_msg = stderr_str.strip() or "timed out waiting for response"
            breaker.record_failure(
                engine=self.engine_name,
                card=card.id,
                error_text=err_msg,
                kind="infra",
            )
            return _finish("timeout", 124, err_msg)

        # 6. Non-zero exit code handling
        if exit_code != 0:
            # Check stderr for quota / 429 / resource exhausted before empty-stdout branch
            if matches_quota_error(stderr_str):
                return _record_failure_and_finish(exit_code, stderr_str.strip() or "quota exceeded")

            # EMPTY stdout => status failed with error "empty-output (agy non-TTY issue #76)"
            if not stdout_str.strip():
                return _record_failure_and_finish(exit_code, "empty-output (agy non-TTY issue #76)")

            parsed, _, tokens, cost_usd = _parse_output_json(stdout_str)
            json_err = str(parsed.get("error") or "") if isinstance(parsed, dict) else ""
            if json_err and matches_quota_error(json_err):
                return _record_failure_and_finish(exit_code, json_err, tokens=tokens, cost_usd=cost_usd)

            err_msg = stderr_str.strip() or json_err or f"Process exited with code {exit_code}"
            return _record_failure_and_finish(exit_code, err_msg, tokens=tokens, cost_usd=cost_usd)

        # 7. exit_code == 0
        if not stdout_str.strip():
            return _record_failure_and_finish(1, "empty-output (agy non-TTY issue #76)")

        parsed, json_err, tokens, cost_usd = _parse_output_json(stdout_str)
        if json_err:
            return _record_failure_and_finish(1, f"invalid JSON output: {json_err}")

        if isinstance(parsed, dict) and parsed.get("status") == "failed":
            err_msg = str(parsed.get("error") or "execution reported failure in JSON")
            return _record_failure_and_finish(1, err_msg, tokens=tokens, cost_usd=cost_usd)

        # Success! Card output is never fed into error classification.
        breaker.record_success(engine=self.engine_name, card=card.id)
        return _finish("ok", 0, "", tokens=tokens, cost_usd=cost_usd)
