"""Factory stall escalation to Taskfree (factory-86, docs/stall-escalation.md).

A cheap, no-LLM checker run every 5 minutes by the Hermes cron ``factory-stall-escalate``
(``scripts/factory-stall-escalate.sh``, created by ``ops/install.sh``).  It is read-only:
it never starts, kills, requeues or restarts anything, never writes card markers and never
flips a flag.  Its only writes are its own state files in ``state/escalations/`` and the
reports it sends through ``~/.hermes/bin/factory-report.sh``.

Stall conditions (each one is a distinct *reason* with a stable key):

``queue-idle``          the inbox queue has a releasable card, no factory process runs, no
                        ``fj-`` round cron is queued, and nothing has happened in the jobs dir
``failed-marker``       a queued card has an active ``tasks/<card>.failed`` marker, no
                        ``.hold`` and no next round queued; a card with a pending request
                        listed in ``requests/state/waiting.json`` (e.g. a fix_round waiting
                        for an earlier card to merge) is not stuck and is reported in the
                        pass result as ``<card> waiting: <reason>`` instead
``no-log-growth``       a running round's log has not grown, minus factory-84 paused time
                        (``overlap.json``); a round whose last log line is a memgate wait
                        (``memgate: ...``) is waiting on purpose and is skipped
``gh-auth``             ``gh auth status`` fails
``engine-auth:<eng>``   a recent claude/agy round failed with an auth error
``gateway``             ``hermes gateway status`` does not report a running gateway
``cron:<name>``         a required Hermes cron (orchestrator/inbox tick, requests, reaper)
                        is missing, disabled, or has not run for two intervals

Lifecycle per reason (one state file ``state/escalations/<id>.json`` each):

1. First detection: the state file is written (``first_seen``) and nothing is posted.  Hermes'
   normal self-fix rules (orchestrator tick + ``auto_stall_recovery``, status reaper, request
   processor) get the chance to clear it.  The detector itself never mutates the factory.
2. Still present on a later pass and stalled for ``>= stall_escalation_minutes`` (15): post ONE
   ``escalation`` report (card id or ``factory``, plain reason, minutes stalled, what Hermes
   already tried, suggested next action).
3. Dedupe: at most one escalation per reason per 60 minutes; re-escalate after 60 minutes if
   still unresolved.
4. When the reason clears: post ``escalation-resolved`` (only if an escalation was posted) and
   delete the state file.

Flags (config/factory-flags.yaml): ``stall_escalation: off|on``; ``stall_escalation_minutes``
(default 15).  Off => the cron exits immediately without reading or writing anything.
"""
from __future__ import annotations

import datetime as _dt
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set

from factory.flags import REPO_ROOT, get_flag, load_flags

Runner = Callable[[List[str]], Any]

FLAG = "stall_escalation"
MINUTES_FLAG = "stall_escalation_minutes"
DEFAULT_MINUTES = 15
DEDUPE_S = 60 * 60
# A reason seen for the first time is never posted on that pass (self-fix window); later passes
# may post once it has been known for at least this long (one cron interval, minus jitter).
SELF_FIX_GRACE_S = 4 * 60
# A running round's log must be idle at least this long before it counts as a candidate stall.
MIN_LOG_IDLE_S = 5 * 60
EVENT = "escalation"
RESOLVED_EVENT = "escalation-resolved"
FACTORY_CARD = "factory"
SUMMARY_MAX = 850  # factory-report.sh truncates at 900

# Hermes crons the factory needs (the orchestrator tick also processes the inbox).
REQUIRED_CRONS = ("factory-kanban-orchestrator", "factory-requests", "factory-status-reaper")
CRON_DEFAULT_INTERVAL_S = 5 * 60

AUTH_FAIL_RE = re.compile(
    r"not logged in|please run /login|invalid api key|authentication[_ ](?:failed|error)|"
    r"oauth token (?:has )?expired|unauthori[sz]ed|\b401\b",
    re.I,
)
_SECRET_RE = re.compile(
    r"(?i)\b(?:token|key|password|secret|authorization)\s*[:=]\s*[^\s,;]+"
    r"|(?i:\bbearer\s+)[^\s,;]+"
    r"|\b(?:gh[pousr]_|github_pat_|sk-|xox[abp]-)[A-Za-z0-9_\-]{8,}"
)

NEXT_ACTIONS = {
    "queue-idle": "check why the orchestrator tick did not start the queue head "
                  "(factory-kanban-orchestrator cron, kanban board, memgate) and start it",
    "failed-marker": "read the last round log/review, then requeue a fix round or put a .hold on the card",
    "no-log-growth": "inspect the running engine process; kill the stuck round so auto-recovery can requeue it",
    "gh-auth": "run `gh auth login` (or refresh the token) on the factory host",
    "engine-auth": "re-authenticate the engine CLI on the factory host (claude /login or agy login)",
    "gateway": "run `hermes gateway restart` and check ~/.hermes/logs",
    "cron": "recreate or resume the Hermes cron (ops/install.sh creates missing ones)",
    "merge-hung": "inspect the factory-merge-pr.sh process and its jobs/<card>.merge-*.log",
}


# ---------------------------------------------------------------------------------------------
# context / helpers
# ---------------------------------------------------------------------------------------------

@dataclass
class Ctx:
    tasks_dir: str
    jobs_dir: str
    scripts_dir: str
    inbox_dir: str
    cron_jobs: str
    state_dir: str
    flags_path: Optional[str] = None
    runner: Optional[Runner] = None          # gh / hermes gateway / git
    proc_runner: Optional[Runner] = None     # pgrep
    report_runner: Optional[Runner] = None   # factory-report.sh
    merged_cards: Optional[Set[str]] = None
    merge_time: Optional[float] = None
    maintenance: Optional[Callable[[], Optional[Dict[str, Any]]]] = None  # Hermes maintenance lock
    orch_lock_dirs: Optional[List[str]] = None  # orchestrator tick lock dirs (None = $TMPDIR and /tmp)
    merged_checker: Optional[Callable[[str], Optional[bool]]] = None  # card -> PR merged on GitHub?


def _maintenance_held() -> Optional[Dict[str, Any]]:
    try:
        from factory.maintenance import lock
        return lock.held()
    except Exception:  # noqa: BLE001 - an unreadable lock never hides a real stall
        return None


def default_ctx(**over: Any) -> Ctx:
    hermes = os.path.expanduser("~/.hermes")
    home = os.path.join(hermes, "handoffs")
    tasks = over.pop("tasks_dir", None) or os.path.join(home, "tasks")
    inbox = over.pop("inbox_dir", None)
    if inbox is None:
        from factory.inbox.processor import default_inbox_dir
        inbox = default_inbox_dir(tasks)
    return Ctx(
        tasks_dir=tasks,
        jobs_dir=over.pop("jobs_dir", None) or os.path.join(home, "jobs"),
        scripts_dir=over.pop("scripts_dir", None) or os.path.join(hermes, "scripts"),
        inbox_dir=inbox,
        cron_jobs=over.pop("cron_jobs", None) or os.path.join(hermes, "cron", "jobs.json"),
        state_dir=over.pop("state_dir", None) or os.path.join(REPO_ROOT, "state", "escalations"),
        **over,
    )


def _run(cmd: List[str], runner: Optional[Runner], timeout: int = 30):
    if runner is not None:
        res = runner(cmd)
        return getattr(res, "returncode", 0), (getattr(res, "stdout", "") or "")
    p = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def redact(text: str) -> str:
    """Drop anything that looks like a credential (key=value pairs, bearer and token prefixes)."""
    return _SECRET_RE.sub("[redacted]", text or "")


def is_enabled(flags_path: Optional[str] = None) -> bool:
    return get_flag(FLAG, "off", flags_path, ("off", "on")) == "on"


def threshold_minutes(flags_path: Optional[str] = None) -> float:
    raw = load_flags(flags_path).get(MINUTES_FLAG)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return float(DEFAULT_MINUTES)
    return val if val > 0 else float(DEFAULT_MINUTES)


def _mtime(path: str) -> Optional[float]:
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _tail(path: str, n: int = 4096) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - n))
            return f.read().decode("utf-8", "ignore")
    except OSError:
        return ""


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read().strip()
    except OSError:
        return ""


def _parse_ts(value: Any) -> Optional[float]:
    if not value:
        return None
    try:
        return _dt.datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def load_cron_jobs(path: str) -> Optional[List[Dict[str, Any]]]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    jobs = data.get("jobs") if isinstance(data, dict) else data
    return [j for j in jobs if isinstance(j, dict)] if isinstance(jobs, list) else None


def queued_round_crons(jobs: Optional[List[Dict[str, Any]]]) -> List[str]:
    """Names of enabled, not-yet-finished ``fj-`` round crons (a round is queued)."""
    out = []
    for j in jobs or []:
        name = str(j.get("name") or "")
        if name.startswith("fj-") and j.get("enabled") and j.get("state") not in ("completed", "paused"):
            out.append(name)
    return out


def latest_rounds(jobs_dir: str) -> Dict[str, int]:
    """card -> newest round number with a ``<card>.rN.status`` file."""
    best: Dict[str, int] = {}
    for f in glob.glob(os.path.join(jobs_dir, "*.r*.status")):
        m = re.match(r"(.+)\.r(\d+)\.status$", os.path.basename(f))
        if m:
            card, n = m.group(1), int(m.group(2))
            if n > best.get(card, 0):
                best[card] = n
    return best


# ---------------------------------------------------------------------------------------------
# detection
# ---------------------------------------------------------------------------------------------

@dataclass
class Condition:
    key: str            # stable reason key (dedupe unit together with card)
    card: str           # card id or "factory"
    reason: str         # plain words
    since: Optional[float] = None   # best estimate of when the stall began (None = first_seen)
    paused_s: float = 0.0           # intentional pause inside [since, now] (not stall time)
    tried: List[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{self.card}--{self.key}")

    @property
    def action_key(self) -> str:
        return self.key.split(":", 1)[0]


def waiting_cards(ctx: Ctx) -> Dict[str, str]:
    """{card: reason} for pending requests (``<handoffs>/requests/*.yaml``) that the request
    processor lists in ``state/waiting.json``, e.g. a fix_round waiting for another card to merge.
    Such a card is waiting on purpose, not stuck."""
    from factory.health_watch import waiting_requests
    return waiting_requests(os.path.join(os.path.dirname(ctx.tasks_dir), "requests"))


def github_merged(ctx: Ctx, card: str, now: float) -> Optional[bool]:
    """Is ``card``'s PR merged on GitHub (origin/main ref, then gh)?  None = unknown."""
    if ctx.merged_checker is not None:
        try:
            return ctx.merged_checker(card)
        except Exception:
            return None
    from factory.merge_aware import pr_merged_on_github
    try:
        return pr_merged_on_github(card, REPO_ROOT, ctx.jobs_dir, now=now, runner=ctx.runner)
    except Exception:
        return None


def _merge_activity(ctx: Ctx, now: float, queue: Optional[List[Dict[str, Any]]] = None,
                   merged: Optional[Set[str]] = None):
    from factory.merge_aware import merge_activity as _ma
    return _ma(ctx.jobs_dir, now, queue=queue, tasks_dir=ctx.tasks_dir, scripts_dir=ctx.scripts_dir,
               merged_cards=merged, proc_runner=ctx.proc_runner, lock_dirs=ctx.orch_lock_dirs)


def detect_queue_and_failed(ctx: Ctx, cron_list: Optional[List[Dict[str, Any]]], now: float) -> List[Condition]:
    from factory.inbox.processor import load_queue
    from factory.kanban.cards import get_merged_cards_from_git, is_failed_marker_active
    from factory.kanban.idle_watchdog import (card_idle_reason, is_factory_process_running,
                                              last_activity_time, last_merge_time)

    queue = load_queue(ctx.inbox_dir)
    if not queue:
        return []
    merged = ctx.merged_cards
    if merged is None:
        merged = get_merged_cards_from_git(REPO_ROOT, runner=ctx.runner)
    queued = queued_round_crons(cron_list)
    out: List[Condition] = []
    try:
        busy, hung = _merge_activity(ctx, now, queue, merged)
    except Exception:  # a broken busy check must not drop failed-marker or queue-idle
        busy, hung = None, None

    releasable: List[str] = []
    approved: List[str] = []
    for entry in queue:
        card = entry["card"]
        try:
            reason = card_idle_reason(card, ctx.tasks_dir, ctx.jobs_dir, ctx.scripts_dir, merged,
                                      entry.get("after"))
        except Exception:
            continue
        if reason == "eligible to start but not started" or (reason or "").startswith("round status says"):
            releasable.append(card)
        if (reason or "").startswith("approved") and "awaiting merge" in (reason or ""):
            approved.append(card)
        if (reason == "blocked (.failed marker)"
                and card not in waiting_cards(ctx)
                and is_failed_marker_active(card, ctx.tasks_dir, ctx.jobs_dir, merged)
                and not os.path.exists(os.path.join(ctx.tasks_dir, f"{card}.hold"))
                and not any(n.startswith(f"fj-{card}-") for n in queued)):
            if github_merged(ctx, card, now):
                continue  # merged on GitHub; the .failed marker is stale local bookkeeping
            out.append(Condition(
                key="failed-marker", card=card,
                reason=f"card {card} has a .failed marker, no hold and no next round queued",
                since=_mtime(os.path.join(ctx.tasks_dir, f"{card}.failed"))))

    if (releasable or approved) and not queued and not is_factory_process_running(runner=ctx.proc_runner):
        merge_time = ctx.merge_time if ctx.merge_time is not None else last_merge_time(runner=ctx.runner)
        waiting = releasable + [c for c in approved if c not in releasable]
        names = ", ".join(waiting[:3]) + (f" (+{len(waiting) - 3} more)" if len(waiting) > 3 else "")
        what = ("queue has releasable cards" if releasable
                else "queue has approved cards awaiting merge")
        out.append(Condition(
            key="queue-idle", card=FACTORY_CARD,
            reason=f"{what} ({names}) but no factory job is running and no round is queued",
            since=last_activity_time(ctx.jobs_dir, merge_time)))
    if busy is not None:
        # A merge in progress, a fresh merge log, a running tick or an approved card inside the
        # grace window is work, not a stall.
        out = [c for c in out if c.key not in ("queue-idle",)]
    if hung is not None:
        out.append(Condition(key="merge-hung", card=FACTORY_CARD, reason=hung.detail))
    return out


def detect_no_log_growth(ctx: Ctx, now: float) -> List[Condition]:
    from factory.kanban.overlap import paused_seconds_for

    out: List[Condition] = []
    for card, n in latest_rounds(ctx.jobs_dir).items():
        status = _read(os.path.join(ctx.jobs_dir, f"{card}.r{n}.status"))
        if not status.startswith(("running", "failed engine=")):
            continue
        log = os.path.join(ctx.jobs_dir, f"{card}.r{n}.log")
        last_growth = _mtime(log)
        if last_growth is None:
            continue
        lines = [ln for ln in _tail(log).splitlines() if ln.strip()]
        if lines and lines[-1].lstrip().startswith("memgate:"):
            continue  # waiting on the memory gate, logged as such: not a stall
        try:
            paused = paused_seconds_for(ctx.jobs_dir, card, n, last_growth, now)
        except Exception:
            paused = 0.0
        if now - last_growth - paused < MIN_LOG_IDLE_S:
            continue  # log grew recently (or the round was paused): healthy
        out.append(Condition(
            key="no-log-growth", card=card,
            reason=f"round r{n} is running but its log has not grown",
            since=last_growth, paused_s=paused))
    return out


def detect_gh_auth(ctx: Ctx) -> List[Condition]:
    try:
        rc, _ = _run(["gh", "auth", "status"], ctx.runner, timeout=30)
    except FileNotFoundError:
        rc = 127
    except Exception:
        return []  # timeout / transient: say nothing rather than a false alarm
    if rc == 0:
        return []
    return [Condition(key="gh-auth", card=FACTORY_CARD, reason="GitHub CLI auth is invalid (gh auth status fails)")]


def detect_engine_auth(ctx: Ctx, now: float, window_s: float = 2 * 3600) -> List[Condition]:
    """A claude/agy round that ended in the last ``window_s`` with an auth error in status or log tail."""
    found: Dict[str, Condition] = {}
    for card, n in latest_rounds(ctx.jobs_dir).items():
        sp = os.path.join(ctx.jobs_dir, f"{card}.r{n}.status")
        t = _mtime(sp)
        if t is None or now - t > window_s:
            continue
        status = _read(sp)
        text = status + "\n" + _tail(os.path.join(ctx.jobs_dir, f"{card}.r{n}.log"))
        m = re.search(r"engine=(\w+)", text)
        eng = (m.group(1) if m else "").lower()
        if eng not in ("claude", "agy") or status.startswith("done") or not AUTH_FAIL_RE.search(text):
            continue
        if eng not in found or (found[eng].since or 0) < t:
            found[eng] = Condition(key=f"engine-auth:{eng}", card=FACTORY_CARD,
                                   reason=f"{eng} auth failure (last seen in {card} r{n})", since=t)
    return list(found.values())


def _hermes_bin() -> str:
    """Hermes CLI path, same order as ops/lib/hermes_find.sh (factory-116); first executable file wins."""
    env = os.environ.get("HERMES_BIN")
    cands = ([env] if env else []) + [os.path.expanduser(p) for p in (
        "~/.hermes/hermes-agent/venv/bin/hermes", "~/.hermes/hermes-agent/.hermes/bin/hermes",
        "~/.local/bin/hermes")]
    for c in cands:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return shutil.which("hermes") or cands[0]


def detect_gateway(ctx: Ctx) -> List[Condition]:
    hermes = _hermes_bin()
    try:
        rc, out = _run([hermes, "gateway", "status"], ctx.runner, timeout=30)
    except FileNotFoundError:
        return []  # no hermes install: nothing to check
    except Exception:
        return []
    if rc == 0 and re.search(r"gateway is (running|supervised)", out, re.I):
        return []
    return [Condition(key="gateway", card=FACTORY_CARD, reason="Hermes gateway is not running")]


def _interval_s(job: Dict[str, Any]) -> float:
    m = re.match(r"every (\d+)\s*m", str(job.get("schedule_display") or ""))
    return int(m.group(1)) * 60 if m else CRON_DEFAULT_INTERVAL_S


def detect_crons(cron_list: Optional[List[Dict[str, Any]]], now: float,
                 ctx: Optional[Ctx] = None) -> List[Condition]:
    if cron_list is None:
        return []  # jobs.json unreadable: unknown, not a stall
    by_name = {str(j.get("name")): j for j in cron_list}
    out: List[Condition] = []
    tick_busy = False
    if ctx is not None:
        from factory.merge_aware import TICK_BUSY_MIN_S, TICK_HUNG_S, merge_processes, orchestrator_tick_lock_age
        lock_age = orchestrator_tick_lock_age(now, ctx.orch_lock_dirs)
        # The tick runs the merge step itself, so a long merge leaves last_run_at stale while the
        # tick is alive and holding its lock.  A lock older than TICK_HUNG_S is stale.
        # Only a tick that has held its lock for a while (it runs the merge step) counts; a normal
        # short tick must not hide or flap a real stall.
        tick_busy = lock_age is not None and TICK_BUSY_MIN_S <= lock_age < TICK_HUNG_S
        if not tick_busy and merge_processes(ctx.proc_runner):
            try:
                busy, _hung = _merge_activity(ctx, now)
            except Exception:
                busy = None
            tick_busy = busy is not None and busy.kind == "merge-running"
    for name in REQUIRED_CRONS:
        job = by_name.get(name)
        if job is None:
            out.append(Condition(key=f"cron:{name}", card=FACTORY_CARD,
                                 reason=f"required Hermes cron {name} does not exist"))
            continue
        if not job.get("enabled") or job.get("paused") or job.get("state") == "paused":
            out.append(Condition(key=f"cron:{name}", card=FACTORY_CARD,
                                 reason=f"required Hermes cron {name} is disabled or paused"))
            continue
        last = _parse_ts(job.get("last_run_at"))
        if last is not None and now - last > 2 * _interval_s(job):
            if name == "factory-kanban-orchestrator" and tick_busy:
                continue
            out.append(Condition(key=f"cron:{name}", card=FACTORY_CARD,
                                 reason=f"required Hermes cron {name} has not run for "
                                        f"{int((now - last) // 60)} min", since=last))
    return out


def detect_all(ctx: Ctx, now: float) -> List[Condition]:
    """Every stall condition present right now.  One failing detector never hides the rest."""
    cron_list = load_cron_jobs(ctx.cron_jobs)
    out: List[Condition] = []
    for fn in (lambda: detect_queue_and_failed(ctx, cron_list, now),
               lambda: detect_no_log_growth(ctx, now),
               lambda: detect_gh_auth(ctx),
               lambda: detect_engine_auth(ctx, now),
               lambda: detect_gateway(ctx),
               lambda: detect_crons(cron_list, now, ctx)):
        try:
            out.extend(fn())
        except Exception as exc:  # pragma: no cover - defensive
            print(f"stall-escalate: detector error {type(exc).__name__}: {exc}", file=sys.stderr)
    return out


# ---------------------------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------------------------

def _state_path(state_dir: str, cid: str) -> str:
    return os.path.join(state_dir, f"{cid}.json")


def load_states(state_dir: str) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for p in glob.glob(os.path.join(state_dir, "*.json")):
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if isinstance(data, dict) and data.get("id"):
            out[data["id"]] = data
    return out


def save_state(state_dir: str, st: Dict[str, Any]) -> None:
    os.makedirs(state_dir, exist_ok=True)
    path = _state_path(state_dir, st["id"])
    with open(f"{path}.tmp", "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2, sort_keys=True)
    os.replace(f"{path}.tmp", path)


def drop_state(state_dir: str, cid: str) -> None:
    try:
        os.remove(_state_path(state_dir, cid))
    except OSError:
        pass


# ---------------------------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------------------------

def stalled_minutes(st: Dict[str, Any], now: float) -> float:
    start = st.get("since") or st["first_seen"]
    return max(0.0, now - float(start) - float(st.get("paused_s") or 0.0)) / 60.0


def hermes_tried(ctx: Ctx, st: Dict[str, Any], now: float) -> str:
    """Read-only evidence of what Hermes' own self-fix rules did while the reason was known."""
    parts = [f"self-fix window {int((now - st['first_seen']) // 60)} min "
             f"(orchestrator tick, status reaper, auto_stall_recovery="
             f"{get_flag('auto_stall_recovery', 'off', ctx.flags_path)})"]
    card = st.get("card")
    if card and card != FACTORY_CARD:
        newer = sorted(
            os.path.basename(p) for p in glob.glob(os.path.join(ctx.jobs_dir, f"{card}.r*.*"))
            if p.endswith((".note", ".status")) and (_mtime(p) or 0) >= st["first_seen"])
        parts.append("new round files: " + ", ".join(newer[:4]) if newer
                     else "no new round, auto-recovery note or status for the card")
    return "; ".join(parts)


def build_summary(ctx: Ctx, st: Dict[str, Any], now: float) -> str:
    action = NEXT_ACTIONS.get(st["key"].split(":", 1)[0], "inspect the factory host")
    text = (f"factory stalled {int(stalled_minutes(st, now))} min: {st['reason']}. "
            f"Hermes already tried: {hermes_tried(ctx, st, now)}. Next: {action}.")
    return redact(text)[:SUMMARY_MAX]


def send(ctx: Ctx, card: str, event: str, summary: str) -> bool:
    report_bin = os.path.expanduser("~/.hermes/bin/factory-report.sh")
    if not os.path.exists(report_bin):
        report_bin = "factory-report.sh"
    cmd = [report_bin, card, event, redact(summary)]
    try:
        rc, _ = _run(cmd, ctx.report_runner, timeout=60)
    except Exception:
        return False
    return rc == 0


# ---------------------------------------------------------------------------------------------
# main pass
# ---------------------------------------------------------------------------------------------

def check(ctx: Ctx, now: Optional[float] = None, conditions: Optional[List[Condition]] = None) -> Dict[str, Any]:
    """One pass.  Returns {"status": "off"|"ok", "posted": [...], "resolved": [...], "detected": [...]}."""
    if not is_enabled(ctx.flags_path):
        return {"status": "off"}
    now = time.time() if now is None else now
    # A Hermes maintenance job holds the factory on purpose (factory/maintenance/lock.py): report
    # "paused", never "stalled". Conditions not yet escalated start over (fresh self-fix grace)
    # once the pause ends, so the paused time is not counted as stall time.
    held = (ctx.maintenance or _maintenance_held)()
    if held:
        from factory.maintenance import lock
        for cid, st in load_states(ctx.state_dir).items():
            if not st.get("escalated_at"):
                drop_state(ctx.state_dir, cid)
        return {"status": "paused", "reason": lock.describe(held), "posted": [], "resolved": [],
                "detected": [], "pending": []}
    threshold_s = threshold_minutes(ctx.flags_path) * 60
    from factory.merge_aware import reset_gh_budget
    reset_gh_budget()
    current = detect_all(ctx, now) if conditions is None else conditions
    states = load_states(ctx.state_dir)
    res: Dict[str, Any] = {"status": "ok", "posted": [], "resolved": [], "detected": [], "pending": []}
    try:
        res["waiting"] = [f"{c} waiting: {why}" for c, why in sorted(waiting_cards(ctx).items())]
    except Exception:  # pragma: no cover - reporting only, never fails the pass
        res["waiting"] = []

    seen: Set[str] = set()
    for c in current:
        if c.id in seen:
            continue
        seen.add(c.id)
        st = states.get(c.id)
        if st is None:  # first detection: record, let Hermes self-fix, never post now
            st = {"id": c.id, "key": c.key, "card": c.card, "first_seen": now, "escalated_at": None,
                  "escalations": 0}
            res["detected"].append(c.id)
        st.update(reason=c.reason, since=c.since, paused_s=c.paused_s, last_seen=now)
        known_s = now - float(st["first_seen"])
        due = (known_s >= SELF_FIX_GRACE_S and stalled_minutes(st, now) * 60 >= threshold_s
               and (not st.get("escalated_at") or now - float(st["escalated_at"]) >= DEDUPE_S))
        if due:
            summary = build_summary(ctx, st, now)
            if send(ctx, c.card, EVENT, summary):
                st["escalated_at"] = now
                st["escalations"] = int(st.get("escalations") or 0) + 1
                st["last_summary"] = summary
                res["posted"].append(c.id)
            else:
                res["pending"].append(c.id)  # post failed: retried next pass, not recorded as sent
        save_state(ctx.state_dir, st)

    for cid, st in states.items():
        if cid in seen:
            continue
        if st.get("escalated_at"):
            mins = int((now - float(st["first_seen"])) // 60)
            if not send(ctx, st.get("card") or FACTORY_CARD, RESOLVED_EVENT,
                        f"factory progress resumed after {mins} min; cleared: {st.get('reason', st['key'])}"):
                res["pending"].append(cid)
                continue  # keep the state: retry the resolution next pass
            res["resolved"].append(cid)
        drop_state(ctx.state_dir, cid)
    return res


def main(argv: Optional[List[str]] = None) -> int:
    """Cron entry point.  Prints one line per post (silent cron otherwise); never fails the cron."""
    import argparse
    ap = argparse.ArgumentParser(description="factory-86 stall escalation pass")
    ap.add_argument("--state-dir")
    ap.add_argument("--jobs-dir")
    ap.add_argument("--tasks-dir")
    ap.add_argument("--flags-path")
    ap.add_argument("--dry-run", action="store_true",
                    help="print busy/hung and detected conditions; post nothing and write no state")
    a = ap.parse_args(argv)
    try:
        if a.dry_run:
            ctx = default_ctx(state_dir=a.state_dir, jobs_dir=a.jobs_dir, tasks_dir=a.tasks_dir,
                              flags_path=a.flags_path)
            now = time.time()
            busy, hung = _merge_activity(ctx, now)
            print("busy: " + (f"{busy.kind}: {busy.detail}" if busy else "no"))
            print("merge-hung: " + (hung.detail if hung else "no"))
            for c in detect_all(ctx, now):
                print(f"condition: {c.key} card={c.card}: {c.reason}")
            return 0
        res = check(default_ctx(state_dir=a.state_dir, jobs_dir=a.jobs_dir, tasks_dir=a.tasks_dir,
                                flags_path=a.flags_path))
    except Exception as exc:
        print(f"stall-escalate error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 0
    if res.get("status") == "paused":
        print(f"factory {res['reason']}")
    for cid in res.get("posted", []):
        print(f"escalated {cid}")
    for cid in res.get("resolved", []):
        print(f"resolved {cid}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
