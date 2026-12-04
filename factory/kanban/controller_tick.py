"""LaunchAgent wrapper for the Rust cell controller (factory-95, factory-96).

``com.example.factory-cell-controller`` runs this every ``StartInterval``.  A
static plist cannot carry live values, so each tick this wrapper discovers

* the live hermes crons (``probes.get_active_cron_names``), and
* whether a factory-job / local agent is running
  (``probes.is_local_agent_running``),

the same probes the Python dispatcher uses, then runs the Rust binary with the
given arguments plus ``--active-crons <json>`` and ``--agent-running
true|false``.  The binary keeps its own contract: it only records a shadow row
(``controller: rust-shadow``); nothing here starts a job or reads/sets a flag.

factory-96: the probes come from the small stdlib-only ``factory.kanban.probes``
(not the whole orchestrator), and the binary runs as a *child* process rather
than via ``exec``, so its peak RSS is its own: after it exits the wrapper logs
``controller_tick: rust rc=<rc> maxrss_bytes=<n>`` to stderr, taken from
``wait4`` for that child only (the Python launcher and the probe subprocesses are
not counted).  The wrapper exits with the binary's exit code.

Fail closed: a failed ``hermes cron list`` passes ``--active-crons []`` and
``--agent-running true`` (the slot counts as busy, never free).  The agent
probe already returns True on error.

Usage::

    python -m factory.kanban.controller_tick --binary PATH [--] BINARY_ARGS...
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Callable, List, Optional, Sequence, Set, Tuple

from factory.kanban.probes import get_active_cron_names, is_local_agent_running

# Flags this wrapper owns; a caller passing them would be overridden silently.
OWNED_FLAGS = ("--active-crons", "--agent-running")


def live_args(
    crons_fn: Optional[Callable[[], Optional[Set[str]]]] = None,
    agent_fn: Optional[Callable[[], bool]] = None,
) -> List[str]:
    """``--active-crons``/``--agent-running`` for this moment (fail closed)."""
    crons = (crons_fn or get_active_cron_names)()
    if crons is None:
        return ["--active-crons", "[]", "--agent-running", "true"]
    agent = bool((agent_fn or is_local_agent_running)())
    return ["--active-crons", json.dumps(sorted(crons)),
            "--agent-running", "true" if agent else "false"]


def build_argv(binary: str, passthrough: Sequence[str], extra: Sequence[str]) -> List[str]:
    """Full argv for the binary; refuses a passthrough that sets an owned flag."""
    for arg in passthrough:
        if arg.split("=", 1)[0] in OWNED_FLAGS:
            raise ValueError(f"{arg.split('=', 1)[0]} is set by the wrapper, not the caller")
    return [binary, *passthrough, *extra]


def maxrss_bytes(ru_maxrss: int, platform: str = sys.platform) -> int:
    """``ru_maxrss`` in bytes (macOS reports bytes, Linux KiB)."""
    return int(ru_maxrss) if platform == "darwin" else int(ru_maxrss) * 1024


def spawn(binary: str, argv: List[str]) -> Tuple[int, Optional[int]]:
    """Run the binary as a child (stdio inherited); return ``(rc, child maxrss bytes)``."""
    proc = subprocess.Popen(argv, executable=binary)
    _, status, usage = os.wait4(proc.pid, 0)
    proc.returncode = os.waitstatus_to_exitcode(status)  # reaped here; keep Popen consistent
    return proc.returncode, maxrss_bytes(usage.ru_maxrss)


def main(
    argv: Optional[List[str]] = None,
    run: Callable[[str, List[str]], Tuple[int, Optional[int]]] = spawn,
) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2 or args[0] != "--binary":
        print("usage: python -m factory.kanban.controller_tick --binary PATH [--] ARGS...",
              file=sys.stderr)
        return 2
    binary, rest = args[1], args[2:]
    if rest[:1] == ["--"]:
        rest = rest[1:]
    try:
        # A shadow tick is a pick, not a start-shaped budget check.
        extra = [] if "--select-only" in rest else ["--select-only"]
        full = build_argv(binary, rest, [*extra, *live_args()])
    except ValueError as e:
        print(f"controller_tick: {e}", file=sys.stderr)
        return 2
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        rc, rss = run(binary, full)
    except OSError as e:
        print(f"controller_tick: cannot run {binary}: {e}", file=sys.stderr)
        return 127
    print(f"controller_tick: rust rc={rc} maxrss_bytes={rss if rss is not None else 'unknown'}",
          file=sys.stderr)
    return rc if rc >= 0 else 128 - rc


if __name__ == "__main__":
    sys.exit(main())
