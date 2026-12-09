"""fj-<card>-<engine>-rN.sh round wrappers (factory-63, factory-64, docs/runner-wrappers.md).

A Hermes no-agent cron script is killed after 3600s together with every descendant, so a wrapper must
not run the round inside the cron process. Every wrapper only hands the round to
``factory-detach.sh`` (new session, own log/pid under ~/.hermes/handoffs/jobs) and exits in about a
second; the detached ``factory-run-round.sh`` sources ~/.hermes/config/factory-stall.env and execs
factory-job.sh.

The same text is written inline by ops/hermes/factory-job.sh (fix rounds) and by
ops/hermes/new-round.sh; tests/test_runner_wrappers.py keeps the three byte-identical.
``FACTORY_REVIEWER`` stays an ``export`` line in the wrapper: factory-boot-recover.sh reads it back.

Factory-64: the wrapper also exports ``FACTORY_WORKTREE`` so that factory-job.sh can enforce
per-card worktree scoping before launching any engine (agy, claude, strands, hermes).
"""
import os
from typing import Optional

DETACH = '"$HOME/.hermes/bin/factory-detach.sh"'
RUN_ROUND = '"$HOME/.hermes/bin/factory-run-round.sh"'
HEADER = ("# factory-63 detached round (docs/runner-wrappers.md): factory-detach.sh starts the round in "
          "its own session; this cron script exits in ~1s.\n")


def wrapper_name(card: str, engine: str, round_num: int) -> str:
    return f"fj-{card}-{engine}-r{round_num}"


def wrapper_text(card: str, engine: str, round_num: int, reviewer: Optional[str] = None,
                 mode: Optional[str] = None) -> str:
    name = wrapper_name(card, engine, round_num)
    args = f"{card} {engine} {round_num}" + (f" {mode}" if mode else "")
    # factory-64: export the worktree so factory-job.sh can enforce per-card scoping.
    wt_line = f'export FACTORY_WORKTREE="$HOME/code/factory-wt/{card}"\n'
    return ("#!/bin/bash\n" + HEADER
            + (f"export FACTORY_REVIEWER={reviewer}\n" if reviewer else "")
            + wt_line
            + f"exec {DETACH} {name} /bin/bash {RUN_ROUND} {args}\n")


def write_wrapper(scripts_dir: str, card: str, engine: str, round_num: int,
                  reviewer: Optional[str] = None, mode: Optional[str] = None) -> str:
    """Write ``<scripts_dir>/fj-<card>-<engine>-r<N>.sh`` (mode 0755) and return its path."""
    os.makedirs(scripts_dir, exist_ok=True)
    path = os.path.join(scripts_dir, wrapper_name(card, engine, round_num) + ".sh")
    with open(path, "w", encoding="utf-8") as f:
        f.write(wrapper_text(card, engine, round_num, reviewer=reviewer, mode=mode))
    # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions -- intended mode for a private dir or an executable the factory runs
    os.chmod(path, 0o700)
    return path
