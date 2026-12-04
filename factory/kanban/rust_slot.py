"""Rust slot-gate helper for the dispatcher.

When ``controller == rust`` (factory-flags.yaml), the dispatcher delegates the
pre-``start_round`` slot test to the Rust binary
``~/.hermes/bin/factory-cell-controller`` (overridable via ``CELL_CONTROLLER_BIN``
env var for tests).  The helper parses the binary's JSON output and returns
``slots_total``, ``slots_used``, ``slots_free``, ``next_card``, ``status``, and
``reason``.

On any error (binary missing, non-zero exit, bad JSON) the helper **fails
closed** — returns ``slots_free == 0`` so ``start_round`` is never called.

The binary echoes any ``--next-card`` it is given, so the dispatcher sends none
and passes ``inbox_dir`` instead: the binary then selects ``next_card`` itself
from the inbox ``queue.json`` / ``waiting.json`` (factory-45a).  Without
``--queue`` it would look under ``--repo-root`` and find no queue at all.

The engine depends on the card Rust picks, so the budget gate takes a second
call (factory-45b): ``check_slot`` asks for the pick with ``--select-only``,
and ``check_budget`` sends that card and its engine before ``start_round``.

The binary also mirrors breaker state into its result as ``breaker_states``
(factory-45c).  No helper here reads it: it is for ``divergence_report``, and
routing stays with the Python breaker.  ``state/engine_health.json`` lives in the
repo, not the inbox, so ``inbox_dir`` does not move it; isolated runs pass
``engine_health_path``.

The caller (``orchestrator.tick``) resolves the controller mode once and
calls ``check_slot`` only when it is ``rust``; in every other mode the
dispatcher uses the existing Python slot test.  ``check_slot`` itself does
not re-read the flags file.
"""
from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Callable, List, Optional, Set, Tuple

from factory.flags import REPO_ROOT


def _binary_path() -> str:
    """Return the path to the Rust controller binary.

    Test override: ``CELL_CONTROLLER_BIN`` env var.
    Production: ``~/.hermes/bin/factory-cell-controller``.
    """
    env_bin = os.environ.get("CELL_CONTROLLER_BIN")
    if env_bin:
        return env_bin
    return os.path.expanduser("~/.hermes/bin/factory-cell-controller")


def slot_is_free(slots_free: int, status: str) -> bool:
    """True only when the Rust result allows ``start_round``.

    Fails closed: ``slots_free <= 0`` (busy or over-booked), a ``disabled`` or
    ``budget`` status, or any ``error...`` status all mean "do not start".
    """
    if slots_free <= 0:
        return False
    if status in ("disabled", "budget") or status.startswith("error"):
        return False
    return True


def _query(
    extra_args: List[str],
    active_crons: Optional[set],
    agent_running: bool,
    flags_path: Optional[str],
    tasks_dir: Optional[str],
    runner: Optional[Callable[[List[str]], Any]],
    inbox_dir: Optional[str],
    engine_health_path: Optional[str] = None,
    jobs_dir: Optional[str] = None,
    scripts_dir: Optional[str] = None,
    merged_cards: Optional[Set[str]] = None,
) -> Tuple[Optional[dict], str]:
    """Run the binary; return ``(result, "")`` or ``(None, error status)``."""
    try:
        bin_path = _binary_path()
        if not os.path.exists(bin_path):
            return None, "error: rust binary unavailable"

        args = [bin_path, "--repo-root", REPO_ROOT, "--dry-run"]
        if flags_path:
            args += ["--flags", flags_path]
        if tasks_dir:
            args += ["--tasks-dir", tasks_dir]
        if inbox_dir:
            args += ["--queue", os.path.join(inbox_dir, "state", "queue.json")]
            args += ["--waiting", os.path.join(inbox_dir, "state", "waiting.json")]
        if engine_health_path:
            args += ["--engine-health", engine_health_path]
        if jobs_dir:
            args += ["--jobs-dir", jobs_dir]
        if scripts_dir:
            args += ["--scripts-dir", scripts_dir]
        if merged_cards is not None:
            # factory-96: the dispatcher's own merged set, so both pick from the same one.
            args += ["--merged-cards", json.dumps(sorted(merged_cards))]
        if active_crons:
            args += ["--active-crons", json.dumps(sorted(active_crons))]
        args += extra_args
        args += ["--agent-running", "true" if agent_running else "false"]

        if runner is not None:
            res = runner(args)
            rc = getattr(res, "returncode", 0)
            stdout = getattr(res, "stdout", "") or ""
        else:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=30)
            rc = proc.returncode
            stdout = proc.stdout

        if rc != 0:
            return None, "error: rust binary failed"

        out = json.loads(stdout)
        if not isinstance(out, dict):
            return None, "error: rust binary unavailable"
        return out, ""

    except Exception:
        # Any failure (bad JSON, timeout, OSError) fails closed.
        return None, "error: rust binary unavailable"


def check_slot(
    active_crons: Optional[set],
    next_card: Optional[str],
    agent_running: bool,
    flags_path: Optional[str] = None,
    tasks_dir: Optional[str] = None,
    runner: Optional[Callable[[List[str]], Any]] = None,
    inbox_dir: Optional[str] = None,
    engine_health_path: Optional[str] = None,
    jobs_dir: Optional[str] = None,
    scripts_dir: Optional[str] = None,
    merged_cards: Optional[Set[str]] = None,
) -> Tuple[int, int, int, Optional[str], str]:
    """Query the Rust binary for slot status.

    Returns ``(slots_total, slots_used, slots_free, next_card, status)``.

    On any error (binary missing, non-zero exit, bad JSON) returns
    ``(1, 1, 0, None, "error: rust binary unavailable")`` — fail closed.
    A ``next_card`` that is not a non-empty string is returned as None.

    Args:
        active_crons: Set of active cron job names (from ``get_active_cron_names``).
        next_card: Card to echo back, or None to let the binary select one.
        agent_running: ``is_local_agent_running()`` result.
        flags_path: Optional path to factory-flags.yaml (passed as ``--flags``).
        tasks_dir: Optional tasks dir (passed as ``--tasks-dir``).
        runner: Optional test runner for subprocess calls.
        inbox_dir: Optional inbox dir (its state/ files are passed as
            ``--queue`` and ``--waiting``).
        engine_health_path: Optional path to engine_health.json (passed as
            ``--engine-health``); the binary defaults to the repo's store.
        jobs_dir: Optional jobs dir (passed as ``--jobs-dir``) so the binary
            skips cards whose round already started or merged (factory-95).
        scripts_dir: Optional scripts dir (``--scripts-dir``): a leftover
            ``fj-<card>-*-r1.sh`` wrapper means started (factory-96).
        merged_cards: The dispatcher's merged set (``--merged-cards``); None
            lets the binary read ``git log`` in ``REPO_ROOT`` itself.
    """
    extra_args = ["--select-only"]
    if next_card:
        extra_args += ["--next-card", next_card]
    out, error = _query(
        extra_args, active_crons, agent_running, flags_path, tasks_dir, runner, inbox_dir,
        engine_health_path, jobs_dir, scripts_dir, merged_cards,
    )
    if out is None:
        return (1, 1, 0, None, error)
    try:
        slots_total = int(out.get("slots_total", 1))
        slots_used = int(out.get("slots_used", 0))
        slots_free = int(out.get("slots_free", slots_total - slots_used))
    except (TypeError, ValueError):
        return (1, 1, 0, None, "error: rust binary unavailable")
    next_card_out = out.get("next_card")
    if not isinstance(next_card_out, str) or not next_card_out:
        next_card_out = None
    status = str(out.get("status", "idle"))
    return (slots_total, slots_used, slots_free, next_card_out, status)


def check_budget(
    card: str,
    engine: str,
    active_crons: Optional[set],
    agent_running: bool,
    flags_path: Optional[str] = None,
    tasks_dir: Optional[str] = None,
    runner: Optional[Callable[[List[str]], Any]] = None,
    inbox_dir: Optional[str] = None,
    engine_health_path: Optional[str] = None,
) -> Tuple[int, str, str]:
    """Ask the Rust binary whether *card* may start on *engine*.

    Returns ``(slots_free, status, reason)`` for ``slot_is_free``; ``reason`` is
    the binary's.  Any failure, or a result with no usable status or
    ``slots_free``, returns ``slots_free == 0`` and an ``error...`` status.
    """
    out, error = _query(
        ["--next-card", card, "--engine", engine],
        active_crons, agent_running, flags_path, tasks_dir, runner, inbox_dir,
        engine_health_path,
    )
    if out is None:
        return (0, error, error)
    try:
        slots_free = int(out["slots_free"])
        status = out["status"]
    except (KeyError, TypeError, ValueError):
        slots_free, status = 0, None
    if not isinstance(status, str) or not status:
        return (0, "error: rust binary unavailable", "error: rust binary unavailable")
    return (slots_free, status, str(out.get("reason", "")))
