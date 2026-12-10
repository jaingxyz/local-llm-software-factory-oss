"""Auto-recovery for stalled/failed hermes-lane rounds.

Triggers only when a round ran on engine `hermes` and its status indicates a
stall or non-zero exit without commits. Launches next round N+1 on engine
`strands` with review findings, stall reason, and small-edit instructions.

Also owns the coder fallback chain (CODER_FALLBACK_CHAIN) and the agy class-P
guard (agy_allowed). The claude -> agy hop is driven by
factory/runner/coder_fallback.py (docs/engine-fallback.md).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Set, Tuple

import yaml
from factory.flags import REPO_ROOT, get_flag, get_local_builder

# Code (not data) root: never FACTORY_DATA_ROOT, which may be an engine-writable worktree.
_CODE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from factory.learn.decisions import DecisionStore, is_on_learning_log
from factory.runner import wrappers

_FLAG_NAME = "auto_stall_recovery"

# Coder fallback chain: a failed round on the key engine is retried on the value.
# Historical / engine: strands map (CODER_FALLBACK_CHAIN): hermes -> strands is gated by
# auto_stall_recovery (decide below). When engine: hermes, the live chain skips strands
# (HERMES_FALLBACK_CHAIN: hermes -> claude); decide() queues nothing. After an OOM crash of a
# local coder, coder_fallback.py walks the *active* chain (factory-43c, docs/oom-guard.md).
# Claude stays the reviewer on every fallback round. There is no automatic claude -> agy
# hop; that hop is added only when escalation_engine is explicitly set to agy.
CODER_FALLBACK_CHAIN: Dict[str, str] = {"hermes": "strands", "strands": "claude"}
HERMES_FALLBACK_CHAIN: Dict[str, str] = {"hermes": "claude", "strands": "claude"}

_DATA_CLASS_RE = re.compile(r"Data class:\s*([OP])\b", re.IGNORECASE)
# Per-card override written by the maintainer in the task file header, e.g.
#   Cloud coding override: the maintainer 2026-10-31 (reason)
_OVERRIDE_RE = re.compile(
    r"^[#*_>\-\s]*Cloud[- ]coding override:\s*(?:approved by\s+)?the maintainer\b",
    re.IGNORECASE | re.MULTILINE,
)


def active_fallback_chain(flags_path: Optional[str] = None) -> Dict[str, str]:
    """Return the live coder fallback chain for the engine flag (installed checkout if omitted).

    The claude -> agy hop is opt-in via escalation_engine: agy. The default
    (claude) never routes a failed Claude round onto agy automatically.
    """
    if get_local_builder(flags_path) == "hermes":
        chain = dict(HERMES_FALLBACK_CHAIN)
    else:
        chain = dict(CODER_FALLBACK_CHAIN)
    from factory.s0.escalation import escalation_target
    if escalation_target(flags_path) == "agy":
        chain["claude"] = "agy"
    return chain


def next_fallback_coder(engine: str, flags_path: Optional[str] = None) -> Optional[str]:
    """Return the engine that follows *engine* in the *live* coder fallback chain."""
    return active_fallback_chain(flags_path).get((engine or "").lower())


# Engine: hermes (fallback: claude).
# Only an explicit `fallback:` clause counts; "Engine: hermes (local)." does not.
_ENGINE_LINE_RE = re.compile(
    r"\bEngine:\s*([a-zA-Z][a-zA-Z0-9_-]*)"
    r"(?:\s*\(\s*fallback:\s*([a-zA-Z][a-zA-Z0-9_-]*)\s*\))?",
    re.IGNORECASE,
)

@dataclass
class CardPolicy:
    """Data-class facts read from the task file header (first 30 lines)."""
    data_class: str = "O"
    cloud_override: bool = False
    allowlist: Optional[List[str]] = None
    engine: Optional[str] = None
    fallback: Optional[str] = None


def read_card_policy(card: str, tasks_dir: Optional[str]) -> CardPolicy:
    """Parse Data class / Cloud coding override / Engine allowlist. Missing file => class O."""
    pol = CardPolicy()
    if not tasks_dir:
        return pol
    try:
        with open(os.path.join(tasks_dir, f"{card}.md"), encoding="utf-8", errors="ignore") as f:
            head = "".join(f.readlines()[:30])
    except OSError:
        return pol
    m = _DATA_CLASS_RE.search(head)
    if m:
        pol.data_class = m.group(1).upper()
    pol.cloud_override = bool(_OVERRIDE_RE.search(head))
    m = re.search(r"Engine allowlist:\s*([a-zA-Z0-9, ]+)", head, re.IGNORECASE)
    if m:
        pol.allowlist = [t.lower() for t in re.split(r"[, ]+", m.group(1)) if t]
    m = _ENGINE_LINE_RE.search(head)
    if m:
        pol.engine = m.group(1).lower()
        if m.group(2):
            pol.fallback = m.group(2).lower()
    return pol


def declared_coder_fallback(
    card: str,
    tasks_dir: Optional[str],
    engine: Optional[str] = None,
) -> Optional[str]:
    """Return the task-file fallback coder from ``Engine: X (fallback: Y).``, or None.

    If *engine* is given, it must match the declared primary (a Hermes-fallback-Claude
    card must not reroute a Claude failure through the same clause). The fallback
    must be a different engine than the primary. Forms like ``Engine: hermes (local).``
    do not declare a coder fallback.
    """
    pol = read_card_policy(card, tasks_dir)
    primary = (pol.engine or "").lower()
    fb = (pol.fallback or "").lower()
    if not primary or not fb or fb == primary:
        return None
    if engine is not None and (engine or "").lower() != primary:
        return None
    return fb


def agy_allowed(
    card: str,
    tasks_dir: Optional[str] = None,
    worktree: Optional[str] = None,
) -> Tuple[bool, str]:
    """Class-P guard for agy: return (allowed, reason).

    agy is refused when the task file says Data class: P or the card/worktree
    matches class_p in config/repos.yaml, unless the task file carries an
    explicit the maintainer "Cloud coding override" line.
    """
    pol = read_card_policy(card, tasks_dir)
    class_p = pol.data_class == "P" or _is_class_p(card, worktree)
    if class_p and not pol.cloud_override:
        return False, "class P without Cloud coding override"
    return True, "class P with the maintainer override" if class_p else "class O"


@dataclass
class RecoveryPlan:
    """A plan to retry a stalled/failed round on strands."""
    card: str
    prev_round: int
    next_round: int
    engine: str = "strands"
    stall_status: str = ""
    last_log_lines: str = ""
    review_findings: str = ""


@dataclass
class EscalationPlan:
    """Plan to escalate a card as stuck after max retries exceeded."""
    card: str
    reason: str
    retries_so_far: int
    round: int = 1
    engine: str = "hermes"


def _is_auto_recovery_enabled(flags_path: Optional[str] = None) -> bool:
    """Return True only when the flag is explicitly 'on'."""
    return get_flag(_FLAG_NAME, "off", flags_path, ("off", "on")) == "on"


def _is_class_p(card: str, worktree: Optional[str] = None) -> bool:
    """Return True if card or worktree matches class_p in config/repos.yaml."""
    repos_path = os.path.join(REPO_ROOT, "config", "repos.yaml")
    if not os.path.exists(repos_path):
        return False
    try:
        with open(repos_path) as f:
            cfg = yaml.safe_load(f)
        if not isinstance(cfg, dict):
            return False
        class_p_entries = cfg.get("class_p", {}).get("repos", [])
        for entry in class_p_entries:
            repo_path = os.path.expanduser(entry.get("path", ""))
            repo_name = os.path.basename(repo_path.rstrip("/"))
            # Basename substring of the card id. A short public-library basename would also
            # match factory cards that merely mention that library, which is why that public
            # memory-only library is not listed under class_p (4 Dec 2026). Keep this match
            # for remaining private repos (the personal KB path in config/repos.yaml).
            # Worktree path matching below is unchanged.
            if repo_name and repo_name in card:
                return True
            if worktree:
                wt = os.path.realpath(os.path.expanduser(worktree))
                rp = os.path.realpath(repo_path)
                if wt.startswith(rp) and (len(wt) == len(rp) or wt[len(rp)] == os.sep):
                    return True
        for p in cfg.get("class_p", {}).get("paths", []):
            base_p = os.path.basename(os.path.expanduser(p).rstrip("/"))
            if base_p and base_p in card:
                return True
            if worktree:
                wt = os.path.realpath(os.path.expanduser(worktree))
                xp = os.path.realpath(os.path.expanduser(p))
                if wt.startswith(xp) and (len(wt) == len(xp) or wt[len(xp)] == os.sep):
                    return True
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# Decision logic
# ---------------------------------------------------------------------------

def decide(
    card: str,
    round: int,
    engine: str,
    status: str,
    jobs_dir: str,
    tasks_dir: str,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    worktree: Optional[str] = None,
    candidate_engine: str = "strands",
    now: float | None = None,
) -> Optional[RecoveryPlan]:
    """Return a RecoveryPlan or None. Triggers only for hermes stalls/failures.

    When the live local builder is hermes, this is a no-op: failed hermes rounds
    follow escalate_after_one_round to Claude and must not bounce to Strands.
    """
    if get_local_builder(flags_path) == "hermes":
        return None
    if not _is_auto_recovery_enabled(flags_path) or engine != "hermes":
        return None

    status_lower = (status or "").lower().strip()
    if status_lower.startswith("aborted preflight-refused"):
        return None

    is_match = (
        status_lower.startswith("aborted stalled")
        or status_lower == "stalled"
        or status_lower.startswith("aborted watchdog-timeout")
        or status_lower == "watchdog-timeout"
        or status_lower.startswith("aborted rc=")
        or "failed empty round" in status_lower
    )
    if not is_match:
        return None

    target_engine = candidate_engine
    if target_engine in ("agy", "antigravity") and not agy_allowed(card, tasks_dir, worktree)[0]:
        target_engine = "strands"

    return RecoveryPlan(
        card=card,
        prev_round=round,
        next_round=round + 1,
        engine=target_engine,
        stall_status=status,
        last_log_lines=_last_log_lines(jobs_dir, card, round),
        review_findings=_latest_review_findings(jobs_dir, card),
    )


# ---------------------------------------------------------------------------
# Note writing & findings extraction
# ---------------------------------------------------------------------------

_FINDING_HEADER_RE = re.compile(
    r'^(?:\s*[-*+]|\s*\d+[\.\)])?\s*(?:\*{1,2})?(BLOCKING|MAJOR|MINOR)(?:\*{1,2})?[:\s]'
)
_CRED_LINE_RE = re.compile(
    r"(tok" + r"en|api[_-]?k" + r"ey|sec" + r"ret|pass" + r"word|au" + r"th|creden" + r"tial)\s*[:=]\s*\S+",
    re.IGNORECASE,
)
_NOTE_CHARS = {i: chr(i) for i in range(32, 127)} | {9: "\t", 10: "\n"}


def _redact_lines(text: str) -> str:
    """Filter out lines containing credentials."""
    out = []
    for line in text.splitlines():
        out.append("[FILTERED] redacted line removed" if _CRED_LINE_RE.search(line) else line)
    cleaned = "\n".join(out)
    return "".join(_NOTE_CHARS.get(ord(c), "") for c in cleaned)


_filter_secrets = _redact_lines


def _extract_findings(text: str) -> str:
    """Extract BLOCKING/MAJOR/MINOR items and their sub-bullets."""
    findings, cur = [], []
    for line in text.splitlines():
        stripped = line.strip()
        if _FINDING_HEADER_RE.match(line):
            if cur:
                findings.append("\n".join(cur).rstrip())
                cur = []
            cur.append(stripped)
        elif cur:
            if line.startswith((" ", "\t")) or stripped.startswith(("-", "*", "+")):
                cur.append(stripped)
            elif not stripped:
                cur.append("")
            else:
                findings.append("\n".join(cur).rstrip())
                cur = []
    if cur:
        findings.append("\n".join(cur).rstrip())
    return _redact_lines("\n\n".join(findings)) if findings else _redact_lines(text[:2000])


def _latest_review_findings(jobs_dir: str, card: str) -> str:
    """Read latest review.md for card and extract findings."""
    try:
        reviews = []
        for f in os.listdir(jobs_dir):
            if f.startswith(f"{card}.r") and f.endswith(".review.md"):
                m = re.search(r'\.r(\d+)\.review\.md$', f)
                if m:
                    reviews.append((int(m.group(1)), f))
        if reviews:
            reviews.sort(key=lambda x: x[0])
            with open(os.path.join(jobs_dir, reviews[-1][1])) as rf:
                return _extract_findings(rf.read())
    except Exception:
        pass
    return ""


def _last_log_lines(jobs_dir: str, card: str, round: int) -> str:
    """Read last ~10 lines of round log."""
    try:
        with open(os.path.join(jobs_dir, f"{card}.r{round}.log")) as f:
            return "".join(f.readlines()[-10:])
    except Exception:
        return ""


def _build_note_content(plan: RecoveryPlan) -> str:
    """Build note text for the next round."""
    lines = [
        f"# Auto-recovery note for {plan.card} round {plan.next_round}",
        f"Engine: {plan.engine}", "",
        "## Stall / failure reason",
        f"Status: {plan.stall_status}",
    ]
    if plan.last_log_lines:
        lines.append(f"Last log lines:\n```\n{_redact_lines(plan.last_log_lines)}\n```")
    lines.append("")
    if plan.review_findings:
        lines.extend(["## Claude's latest review findings", plan.review_findings, ""])
    lines.extend([
        "## Instructions",
        "- Write small files; make edits in small pieces.",
        "- Split big test files into smaller modules.", "",
    ])
    return "\n".join(lines)


def write_note(
    plan: RecoveryPlan,
    jobs_dir: str,
    tasks_dir: str,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
) -> str:
    """Write .note file for next round and return path."""
    path = os.path.join(jobs_dir, f"{plan.card}.r{plan.next_round}.note")
    note_body = "".join(_NOTE_CHARS.get(ord(c), "") for c in _build_note_content(plan))
    with open(path, "w", encoding="utf-8") as f:
        f.write(note_body)
    return path


# ---------------------------------------------------------------------------
# Decision log helpers (via DecisionStore)
# ---------------------------------------------------------------------------

def _append_decision_row(
    row: dict,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
) -> None:
    """Append row to learning log via DecisionStore if learning_log enabled."""
    if not is_on_learning_log(flags_path):
        return
    DecisionStore(flags_path=flags_path, state_dir=state_dir)._append(row)


def _log_auto_retry(plan: RecoveryPlan, flags_path: Optional[str] = None, state_dir: Optional[str] = None) -> None:
    _append_decision_row({
        "row_type": "auto_retry", "card": plan.card, "round": plan.next_round,
        "prev_round": plan.prev_round, "next_round": plan.next_round,
        "engine": plan.engine, "reason": plan.stall_status,
        "stall_status": plan.stall_status, "ts": time.time(),
    }, flags_path=flags_path, state_dir=state_dir)


def _log_escalation(plan: EscalationPlan, flags_path: Optional[str] = None, state_dir: Optional[str] = None) -> None:
    _append_decision_row({
        "row_type": "auto_escalation", "card": plan.card, "round": plan.round,
        "engine": plan.engine, "reason": plan.reason,
        "retries_so_far": plan.retries_so_far, "ts": time.time(),
    }, flags_path=flags_path, state_dir=state_dir)


def _log_deferral(plan: RecoveryPlan, flags_path: Optional[str] = None, state_dir: Optional[str] = None) -> None:
    _append_decision_row({
        "row_type": "auto_deferral", "card": plan.card, "round": plan.next_round,
        "engine": plan.engine, "reason": "local agent running", "ts": time.time(),
    }, flags_path=flags_path, state_dir=state_dir)


# ---------------------------------------------------------------------------
# Launch & Deferral
# ---------------------------------------------------------------------------

def _write_wrapper(scripts_dir: str, wrapper_name: str, plan: RecoveryPlan) -> str:
    # factory-63: detached wrapper (docs/runner-wrappers.md); wrapper_name is fj-<card>-strands-r<N>.sh.
    return wrappers.write_wrapper(scripts_dir, plan.card, "strands", plan.next_round)


def launch(
    plan: RecoveryPlan,
    jobs_dir: str,
    scripts_dir: str,
    runner: Optional[Callable[[list[str]], None]] = None,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
) -> None:
    """Write wrapper and schedule via hermes cron 1m."""
    wrapper = f"fj-{plan.card}-strands-r{plan.next_round}.sh"
    try:
        _write_wrapper(scripts_dir, wrapper, plan)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return

    cmd = [
        "hermes", "cron", "create", "1m",
        "--name", f"fj-{plan.card}-r{plan.next_round}",
        "--no-agent", "--script", wrapper,
        "--repeat", "1", "--deliver", "local",
    ]
    if runner is not None:
        runner(cmd)
    else:
        try:
            subprocess.run(cmd, check=False, capture_output=True, text=True)
        except Exception:
            traceback.print_exc(file=sys.stderr)
    _log_auto_retry(plan, flags_path=flags_path, state_dir=state_dir)


def _reschedule_deferral(
    plan: RecoveryPlan,
    jobs_dir: str,
    scripts_dir: str,
    tasks_dir: Optional[str] = None,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    runner: Optional[Callable[[list[str]], None]] = None,
    delay: str = "2m",
) -> None:
    """Reschedule the auto-recover command itself via hermes cron after delay."""
    wrapper = f"fj-{plan.card}-recover-r{plan.next_round}.sh"
    path = os.path.join(scripts_dir, wrapper)
    os.makedirs(os.path.dirname(path), exist_ok=True)

    cargs = [
        "--card", plan.card,
        "--round", str(plan.prev_round),
        "--engine", "hermes",
        "--status", plan.stall_status,
        "--jobs-dir", jobs_dir,
    ]
    for flag, val in [("--tasks-dir", tasks_dir), ("--scripts-dir", scripts_dir),
                      ("--flags-path", flags_path), ("--state-dir", state_dir)]:
        if val:
            cargs.extend([flag, val])

    quoted_args = " ".join(shlex.quote(a) for a in cargs)

    with open(path, "w") as f:
        f.write("#!/bin/bash\n"
                'rm -f "$0"\n'
                f"cd {shlex.quote(_CODE_ROOT)}\n"
                f'export PYTHONPATH="{shlex.quote(_CODE_ROOT)}:${{PYTHONPATH:-}}"\n'
                'PY="${PY:-$HOME/.venvs/factory/bin/python}"\n'
                f'exec "$PY" -m factory.runner.hooks auto-recover {quoted_args}\n')
    # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions -- intended mode for a private dir or an executable the factory runs
    os.chmod(path, 0o700)

    cron_cmd = [
        "hermes", "cron", "create", delay,
        "--name", f"fj-{plan.card}-r{plan.next_round}",
        "--no-agent", "--script", wrapper,
        "--repeat", "1", "--deliver", "local",
    ]
    if runner is not None:
        runner(cron_cmd)
    else:
        try:
            subprocess.run(cron_cmd, check=False, capture_output=True, text=True)
        except Exception:
            traceback.print_exc(file=sys.stderr)


# ---------------------------------------------------------------------------
# Duplicate launch prevention
# ---------------------------------------------------------------------------

def is_already_launched(
    card: str,
    next_round: int,
    jobs_dir: str,
    scripts_dir: str,
    state_dir: Optional[str] = None,
) -> bool:
    """Return True if round next_round has already launched or is scheduled."""
    if os.path.exists(os.path.join(jobs_dir, f"{card}.r{next_round}.status")):
        return True
    if os.path.exists(os.path.join(jobs_dir, f"{card}.r{next_round}.note")):
        return True
    if os.path.exists(os.path.join(scripts_dir, f"fj-{card}-strands-r{next_round}.sh")):
        return True
    if os.path.exists(os.path.join(scripts_dir, f"fj-{card}-recover-r{next_round}.sh")):
        return True

    store = DecisionStore(flags_path=None, state_dir=state_dir)
    for r in store.read_all():
        if (r.get("row_type") == "auto_retry" and
                r.get("card") == card and r.get("round") == next_round):
            return True
    return False


# ---------------------------------------------------------------------------
# Retry cap & escalation
# ---------------------------------------------------------------------------

def _is_auto_note(note_path: str) -> bool:
    try:
        with open(note_path) as f:
            return "auto-recovery" in "".join(f.readline() for _ in range(5)).lower()
    except Exception:
        return False


def _count_auto_retries(card: str, jobs_dir: str, state_dir: Optional[str] = None) -> int:
    """Count prior auto-retries from notes or decision log."""
    note_count, log_count = 0, 0
    try:
        for f in os.listdir(jobs_dir):
            if f.startswith(f"{card}.r") and f.endswith(".note") and _is_auto_note(os.path.join(jobs_dir, f)):
                note_count += 1
    except Exception:
        pass

    store = DecisionStore(flags_path=None, state_dir=state_dir)
    for r in store.read_all():
        if r.get("row_type") == "auto_retry" and r.get("card") == card:
            log_count += 1
    return max(note_count, log_count)


def check_retry_cap(
    card: str,
    jobs_dir: str,
    tasks_dir: Optional[str] = None,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    round: int = 1,
    engine: str = "hermes",
    runner: Optional[Callable[[list[str]], None]] = None,
) -> Optional[EscalationPlan]:
    """Return an EscalationPlan when the 2-retry cap is exceeded."""
    count = _count_auto_retries(card, jobs_dir, state_dir=state_dir)
    if count >= 2:
        plan = EscalationPlan(
            card=card, reason=f"retry cap exceeded ({count} retries)",
            retries_so_far=count, round=round, engine=engine,
        )
        if not (tasks_dir and os.path.exists(os.path.join(tasks_dir, f"{card}.failed"))):
            _log_escalation(plan, flags_path=flags_path, state_dir=state_dir)
            _escalate_stuck(card, plan.reason, plan.retries_so_far,
                            tasks_dir=tasks_dir, runner=runner)
        return plan
    return None


def _escalate_stuck(
    card: str,
    reason: str,
    retries: int,
    tasks_dir: Optional[str] = None,
    runner: Optional[Callable[[list[str]], None]] = None,
) -> None:
    """Write tasks/<card>.failed and send the needs-action report (the tick blocks the board card)."""
    if tasks_dir:
        try:
            os.makedirs(tasks_dir, exist_ok=True)
            with open(os.path.join(tasks_dir, f"{card}.failed"), "w") as f:
                f.write(f"blocked/stuck: {reason} (retries={retries})\n")
        except Exception:
            traceback.print_exc(file=sys.stderr)

    report_bin = os.path.expanduser("~/.hermes/bin/factory-report.sh")
    if not os.path.exists(report_bin):
        report_bin = "factory-report.sh"
    cmd = [report_bin, card, "needs-action", f"stuck: {reason}"]
    try:
        if runner is not None:
            runner(cmd)
        else:
            subprocess.run(cmd, check=False, capture_output=True, text=True)
    except Exception:
        traceback.print_exc(file=sys.stderr)

    # factory-61: the factory-kanban-sync.sh mirror is retired (it mapped building->ready and
    # would clobber a live claim); the orchestrator tick writes the block back to the board.


# ---------------------------------------------------------------------------
# Single-local-agent guard (process-tree aware)
# ---------------------------------------------------------------------------

def _get_process_table() -> Dict[int, Tuple[int, str]]:
    """Return {pid: (ppid, command_args)} from ps."""
    res = subprocess.run(
        ["ps", "-eo", "pid,ppid,args"],
        capture_output=True, text=True, check=False,
    )
    if res.returncode != 0:
        return {}
    procs: Dict[int, Tuple[int, str]] = {}
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            procs[int(parts[0])] = (int(parts[1]), parts[2] if len(parts) > 2 else "")
        elif len(parts) == 1 and parts[0].isdigit():
            procs[int(parts[0])] = (0, "")
    return procs


def _is_local_agent_running(
    calling_pid: Optional[int] = None,
    card: Optional[str] = None,
) -> bool:
    """Return True if any other agent is running. Excludes calling_pid, descendants & this card."""
    try:
        res = subprocess.run(
            ["pgrep", "-f", "strands_session.py|hermes chat|factory-job.sh"],
            capture_output=True, text=True,
        )
        if res.returncode != 0:
            return False

        matching_pids = [int(p) for p in res.stdout.strip().split() if p.isdigit()]
        if not matching_pids:
            return False

        excluded: Set[int] = {os.getpid()}
        if calling_pid is not None:
            excluded.add(calling_pid)

        if all(p in excluded for p in matching_pids):
            return False

        procs = _get_process_table()
        if procs:
            if card:
                for pid, (_, args) in procs.items():
                    if pid > 1 and card in args:
                        excluded.add(pid)

            changed = True
            while changed:
                changed = False
                for pid, (ppid, _) in procs.items():
                    if pid not in excluded and ppid in excluded and ppid > 1:
                        excluded.add(pid)
                        changed = True

        remaining = [p for p in matching_pids if p not in excluded]
        return len(remaining) > 0
    except Exception:
        return True


def refuse_if_agent_running(
    calling_pid: Optional[int] = None,
    card: Optional[str] = None,
) -> bool:
    """Return True when another local agent is running (refused/deferred)."""
    return _is_local_agent_running(calling_pid=calling_pid, card=card)


# ---------------------------------------------------------------------------
# CLI handler
# ---------------------------------------------------------------------------

def _auto_recover(
    argv: list[str],
    runner: Optional[Callable[[list[str]], None]] = None,
) -> int:
    """CLI handler for auto-recovery."""
    p = argparse.ArgumentParser(description="Auto-recover stalled rounds")
    p.add_argument("--card", required=True)
    p.add_argument("--round", type=int, default=1)
    p.add_argument("--engine", default="hermes")
    p.add_argument("--status", default="")
    p.add_argument("--jobs-dir", default=None, dest="jobs_dir")
    p.add_argument("--tasks-dir", default=None, dest="tasks_dir")
    p.add_argument("--flags-path", default=None, dest="flags_path")
    p.add_argument("--state-dir", default=None, dest="state_dir")
    p.add_argument("--scripts-dir", default=None, dest="scripts_dir")
    p.add_argument("--calling-pid", type=int, default=None, dest="calling_pid")
    p.add_argument("--worktree", default=None, dest="worktree")

    try:
        a = p.parse_args(argv)
    except SystemExit:
        return 0

    jobs_dir = a.jobs_dir or os.path.join(os.path.expanduser("~/.hermes"), "handoffs", "jobs")
    tasks_dir = a.tasks_dir or os.path.join(os.path.expanduser("~/.hermes"), "handoffs", "tasks")
    scripts_dir = a.scripts_dir or os.path.join(os.path.expanduser("~/.hermes"), "scripts")

    if not _is_auto_recovery_enabled(a.flags_path):
        return 0

    plan = decide(
        card=a.card, round=a.round, engine=a.engine, status=a.status,
        jobs_dir=jobs_dir, tasks_dir=tasks_dir, flags_path=a.flags_path,
        state_dir=a.state_dir, worktree=a.worktree,
    )
    if plan is None:
        return 0

    # Check 'already launched' first: the hook runs from both the watchdog and
    # the fin path, and the first call's note would otherwise trip the cap.
    if is_already_launched(plan.card, plan.next_round, jobs_dir, scripts_dir, a.state_dir):
        print(f"already launched: {plan.card} r{plan.next_round}")
        return 0

    esc = check_retry_cap(
        card=a.card, jobs_dir=jobs_dir, tasks_dir=tasks_dir,
        flags_path=a.flags_path, state_dir=a.state_dir, round=a.round,
        engine=a.engine, runner=runner,
    )
    if esc is not None:
        print(f"stuck: {esc.reason}")
        return 3

    if refuse_if_agent_running(calling_pid=a.calling_pid, card=a.card):
        print("defer: local agent running")
        _log_deferral(plan, flags_path=a.flags_path, state_dir=a.state_dir)
        _reschedule_deferral(
            plan, jobs_dir, scripts_dir, tasks_dir=tasks_dir,
            flags_path=a.flags_path, state_dir=a.state_dir, runner=runner,
        )
        return 0

    write_note(plan, jobs_dir, tasks_dir, flags_path=a.flags_path, state_dir=a.state_dir)
    launch(plan, jobs_dir, scripts_dir, runner=runner, flags_path=a.flags_path, state_dir=a.state_dir)
    print(f"recovered {plan.card} round {plan.next_round} on {plan.engine}")
    return 0


if __name__ == "__main__":
    sys.exit(_auto_recover(sys.argv[1:]))
