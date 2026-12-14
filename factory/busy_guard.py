"""Shared busy guard for the factory installers and the post-merge self-install.

The factory is busy only while its own work runs: ``factory-job.sh``, ``factory-merge-pr.sh``,
``strands_session.py`` or a detached runner under ``factory-runners/`` (``fj-``, ``req-``,
``unstall-chain``). A process counts only when one of those is the program being run (after any
``env``/shell/python interpreter), so an editor, ``tail`` or ``grep`` naming the script does not.
A person's own agy, claude or codex session never counts. An agent CLI started by a factory
runner counts through that runner and is listed with it.

The caller's own ancestors are skipped: the post-merge self-install runs inside
``factory-merge-pr.sh`` and must not be blocked by the merge that started it.

CLI::

    python -m factory.busy_guard     # exit 0 = idle; exit 3 = busy (lists pid, start, command)

If ``ps`` cannot be read the guard fails closed (exit 3).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

BUSY_RC = 3
PS_ARGV = ["ps", "-axo", "pid=,ppid=,lstart=,command="]
FACTORY_SCRIPTS = frozenset({"factory-job.sh", "factory-merge-pr.sh", "strands_session.py"})
RUNNER_RE = re.compile(r"(^|/)factory-runners/(fj-|req-|unstall-chain)[^/]*$")
AGENT_CLIS = frozenset({"agy", "claude", "codex"})
INTERPRETER_RE = re.compile(r"^(env|nohup|bash|sh|zsh|dash|python(\d+(\.\d+)?)?)$")
# "  123   1 Sat Dec  6 09:00:00 2026 /bin/bash ..." (lstart is five fields).
PS_LINE_RE = re.compile(r"^\s*(\d+)\s+(\d+)\s+(\S+\s+\S+\s+\d+\s+\S+\s+\d+)\s+(.*)$")
HEAD_LEN = 160


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    start: str
    command: str


def parse_ps(text: str) -> List[Proc]:
    """Parse ``ps -axo pid=,ppid=,lstart=,command=``. Raises ValueError on an unparsable line."""
    out = []
    for line in text.splitlines():
        if not line.strip():
            continue
        m = PS_LINE_RE.match(line)
        if not m:
            raise ValueError("unexpected ps line")
        out.append(Proc(int(m.group(1)), int(m.group(2)), " ".join(m.group(3).split()), m.group(4)))
    return out


def program(command: str) -> str:
    """The program a command line runs, skipping env/shell/python interpreters and their options."""
    for tok in command.split():
        base = tok.rsplit("/", 1)[-1]
        if tok.startswith("-") or "=" in tok or INTERPRETER_RE.match(base):
            continue
        return tok
    return ""


def is_factory_program(command: str) -> bool:
    prog = program(command)
    return prog.rsplit("/", 1)[-1] in FACTORY_SCRIPTS or bool(RUNNER_RE.search(prog))


def _ancestors(pid: int, by_pid: Dict[int, Proc]) -> List[int]:
    chain, seen = [], set()
    p = by_pid.get(pid)
    while p is not None and p.ppid not in seen and p.ppid > 1:
        seen.add(p.ppid)
        chain.append(p.ppid)
        p = by_pid.get(p.ppid)
    return chain


def factory_work(procs: Sequence[Proc], self_pid: Optional[int] = None) -> List[Proc]:
    """Processes that make the factory busy, excluding the caller and its own ancestors."""
    by_pid = {p.pid: p for p in procs}
    me = os.getpid() if self_pid is None else self_pid
    skip = {me, *_ancestors(me, by_pid)}
    factory = {p.pid for p in procs if p.pid not in skip and is_factory_program(p.command)}
    out = []
    for p in procs:
        if p.pid in skip:
            continue
        if p.pid in factory:
            out.append(p)
        elif (program(p.command).rsplit("/", 1)[-1] in AGENT_CLIS
              and any(a in factory for a in _ancestors(p.pid, by_pid))):
            out.append(p)  # an agent CLI the factory started; a person's session never gets here
    return out


def read_ps() -> List[Proc]:
    p = subprocess.run(PS_ARGV, capture_output=True, text=True, timeout=30, check=False)
    if p.returncode != 0:
        raise OSError(f"ps exited {p.returncode}")
    return parse_ps(p.stdout)


def factory_busy() -> List[Proc]:
    """Busy processes right now. Raises OSError/ValueError/SubprocessError if ps cannot be read."""
    return factory_work(read_ps())


def describe(procs: Sequence[Proc]) -> str:
    return "\n".join(f"pid {p.pid} started {p.start}: {p.command[:HEAD_LEN]}" for p in procs)


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        busy = factory_busy()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"refused: factory busy check could not run ({type(exc).__name__}); install when idle")
        return BUSY_RC
    if busy:
        print("refused: factory busy (install when idle):")
        print(describe(busy))
        return BUSY_RC
    print("idle: no factory work running")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
