"""Live slot probes: active hermes crons and a running local agent.

Moved out of ``factory.kanban.orchestrator`` (factory-96) so the per-tick
LaunchAgent wrapper (``factory.kanban.controller_tick``) can probe without
importing the whole dispatcher (board, engines, publish, inbox, ...).  The
orchestrator re-exports both functions under their old names.

Standard library only; keep it that way.
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import Any, Callable, Dict, List, Optional, Set


def is_local_agent_running(
    calling_pid: Optional[int] = None,
    card: Optional[str] = None,
    runner: Optional[Callable[[List[str]], Any]] = None,
) -> bool:
    """Check if any factory-job.sh / strands_session.py / hermes chat / agy build is running.

    Process-tree aware and fails closed (returns True) on any error.
    """
    pattern = r"factory-job\.sh|strands_session\.py|hermes chat|agy build|agy -p"
    cmd = ["pgrep", "-f", pattern]
    try:
        if runner is not None:
            res = runner(cmd)
            rc = getattr(res, "returncode", 0)
            stdout = getattr(res, "stdout", "") or ""
        else:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            rc = proc.returncode
            stdout = proc.stdout

        if rc == 1:
            # pgrep rc=1 means no matching processes
            return False
        if rc != 0:
            # pgrep failed with non-zero rc (e.g. rc 2/3) -> fail closed
            return True

        matching_pids = [int(p) for p in stdout.strip().split() if p.isdigit()]
        if not matching_pids:
            return False

        excluded: Set[int] = {os.getpid()}
        if calling_pid is not None:
            excluded.add(calling_pid)

        # Process-tree awareness
        try:
            if runner is not None:
                ps_proc = runner(["ps", "-eo", "pid,ppid,args"])
                ps_rc = getattr(ps_proc, "returncode", 0)
                ps_stdout = getattr(ps_proc, "stdout", "") or ""
            else:
                proc = subprocess.run(["ps", "-eo", "pid,ppid,args"], capture_output=True, text=True, check=False)
                ps_rc = proc.returncode
                ps_stdout = proc.stdout
            if ps_rc == 0:
                procs: Dict[int, int] = {}
                args_map: Dict[int, str] = {}
                for line in ps_stdout.splitlines():
                    parts = line.strip().split(None, 2)
                    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                        p = int(parts[0])
                        procs[p] = int(parts[1])
                        if len(parts) > 2:
                            args_map[p] = parts[2]
                if card:
                    for pid, cmd_args in args_map.items():
                        if pid > 1 and card in cmd_args:
                            excluded.add(pid)
                changed = True
                while changed:
                    changed = False
                    for pid, ppid in procs.items():
                        if pid not in excluded and ppid in excluded and ppid > 1:
                            excluded.add(pid)
                            changed = True
        except Exception:
            pass

        remaining = [p for p in matching_pids if p not in excluded]
        return len(remaining) > 0
    except Exception:
        # Fail closed on any check error
        return True


# ``hermes cron list`` job-block parsing.  Header: "<id> [state]".
_CRON_HEADER_RE = re.compile(r"^([^\s:]+)\s+\[(.*?)\]")
_CRON_NAME_RE = re.compile(r"^Name:\s*(\S+)", re.IGNORECASE)
_CRON_FJ_RE = re.compile(r"\b(fj-[a-zA-Z0-9_.-]+)\b")
# Only these states are treated as not-running; anything else (active,
# scheduled, unknown) counts as live so the check fails closed.
_CRON_IDLE_STATES = ("paused", "completed")


def get_active_cron_names(
    runner: Optional[Callable[[List[str]], Any]] = None,
) -> Optional[Set[str]]:
    """Return the set of live hermes cron job names.

    Names from every job block count unless the block's state is
    ``[paused]`` or ``[completed]``.  Fails closed (returns None) on any
    execution error, non-zero rc, or output that mentions an ``fj-`` job
    without a parseable ``<id> [state]`` header.

    Differs from the per-card check in ops/hermes/new-round.sh on purpose:
    that one only needs "is *this* card's cron active" and may fail open,
    whereas this feeds idle gates (tick, dreaming, tuning, coder_fallback)
    and must treat any unrecognised state as busy.
    """
    cmd = ["hermes", "cron", "list"]
    names: Set[str] = set()
    try:
        if runner is not None:
            res = runner(cmd)
            rc = getattr(res, "returncode", 0)
            stdout = getattr(res, "stdout", "") or ""
        else:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            rc = proc.returncode
            stdout = proc.stdout

        if rc != 0:
            return None

        in_block = False
        live = False
        for raw in stdout.splitlines():
            line = raw.strip()
            m_header = _CRON_HEADER_RE.match(line)
            if m_header:
                in_block = True
                state = m_header.group(2).strip().lower()
                live = not any(s in state for s in _CRON_IDLE_STATES)
                continue

            m_name = _CRON_NAME_RE.match(line)
            fj = _CRON_FJ_RE.findall(line)
            if not in_block and fj:
                # fj- job data before any recognisable header: unparseable.
                return None
            if live:
                if m_name:
                    names.add(m_name.group(1))
                names.update(fj)
        return names
    except Exception:
        return None
