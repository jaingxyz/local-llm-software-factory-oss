"""Idle-queue watchdog (factory-74): ping when the inbox queue sits idle for more than 15 minutes.

A small no-agent checker run every 5 minutes by the Hermes cron ``factory-idle-watchdog``
(``scripts/factory-idle-watchdog.sh``, created by ``ops/install.sh``).  It only reads state
and sends one report.  It never starts or kills a card, never writes card markers, never
flips a flag and never touches the Hermes kanban DB.

It fires one Grok Bot check-in webhook (status ``queue idle/blocked``) when ALL of these hold.
This path does not go through ``factory-report.sh``, whose stuck-or-idle gate can swallow the ping.
ALL of these must hold:

1. ``inbox/state/queue.json`` has at least one card that is not merged or superseded;
2. no factory process is running (factory-job.sh, factory-run-round.sh, strands_session.py,
   hermes chat, hermes-coder, agy);
3. the newest activity (a ``jobs/<card>.started`` / ``.rN.status`` / ``.merged`` file, or the
   newest merge commit on main) is more than ``IDLE_THRESHOLD_S`` (15 minutes) old;
4. at least one queued card is eligible to start, or blocked with a concrete reason
   (``.hold``, active ``.failed``, held / unmet / phantom ``Depends:`` token, sequential
   predecessor not merged, stale ``fj-`` wrapper or start marker, round cap reached, ...).

Dedupe: once per idle episode.  The marker (``jobs/.idle-watchdog.json``) records the
activity time it was written for; it is cleared when the queue empties, when a factory
process is seen running, or when any newer activity appears (a new round of the *same*
card, a status update or a merge all count), so the next idle episode can ping again.
"""
from __future__ import annotations

import glob
import json
import os
import re
import socket
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from factory.flags import REPO_ROOT
from factory.inbox.processor import DONE_STATES, default_inbox_dir, load_queue
from factory.kanban.cards import (
    CardMetadata,
    derive_card_state,
    get_merged_cards_from_git,
    is_card_eligible,
    is_dep_merged,
    is_failed_marker_active,
    load_card_metadata,
)
from factory.runner.coder_fallback import _round_cap

Runner = Callable[[List[str]], Any]

IDLE_THRESHOLD_S = 15 * 60
WATCHDOG_CARD = "factory-idle-watchdog"
WATCHDOG_EVENT = "queue idle/blocked"
DEDUPE_FILE = ".idle-watchdog.json"
SUMMARY_PREFIX = "factory queue idle"  # factory/autonomy_policy.py QUEUE_IDLE_RE pings on this
MAX_LISTED = 4  # queued cards named in one ping (head + 3)

# pgrep -f extended regex: every process that means "the factory is busy".
PROCESS_PATTERN = (
    r"factory-job\.sh|factory-run-round\.sh|strands_session\.py|hermes chat|hermes-coder|"
    r"(^|/)agy( |$)"
)

# Round states where a live process should exist (no process => orphaned, reaper's job).
_ACTIVE_STATES = ("building", "running", "in-review")


WEBHOOK_ENV = os.path.expanduser("~/.hermes/secrets/grokbot-webhook.env")
CHECKIN_BOARD = "software-factory"


def _load_webhook_env(path: Optional[str] = None) -> Optional[Dict[str, str]]:
    """Read GROKBOT_WEBHOOK_URL and GROKBOT_WEBHOOK_KEY. Never logs the values."""
    env_path = path or WEBHOOK_ENV
    try:
        raw = open(env_path, encoding="utf-8").read()
    except OSError:
        return None
    vals: Dict[str, str] = {}
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        if s.startswith("export "):
            s = s[len("export "):]
        k, _, v = s.partition("=")
        k, v = k.strip(), v.strip().strip("'").strip('"')
        if k:
            vals[k] = v
    url, key = vals.get("GROKBOT_WEBHOOK_URL") or "", vals.get("GROKBOT_WEBHOOK_KEY") or ""
    if not url or not key:
        return None
    return {"url": url, "key": key}


def _webhook_target_is_live(env_file: Optional[str]) -> bool:
    """True when env_file (or the default) is the host's real grokbot-webhook.env."""
    path = os.path.realpath(os.path.expanduser(env_file or WEBHOOK_ENV))
    try:
        return path == os.path.realpath(WEBHOOK_ENV)
    except OSError:
        return False


def send_idle_checkin(summary: str, status: str = WATCHDOG_EVENT, env_file: Optional[str] = None,
                      board: str = CHECKIN_BOARD, feature: str = WATCHDOG_CARD, timeout: float = 20) -> bool:
    """POST one check-in to the Grok Bot webhook. Returns True if HTTP 2xx. Never prints secrets.

    ``board`` and ``feature`` default to the watchdog's own; the merge check-in passes the card's.

    Under pytest this never posts to the live webhook; tests must mock or pass a temp env_file.
    """
    import urllib.error
    import urllib.request
    if os.environ.get("PYTEST_CURRENT_TEST") and (env_file is None or _webhook_target_is_live(env_file)):
        return False
    creds = _load_webhook_env(env_file)
    if not creds:
        return False
    body = json.dumps({
        "board": board,
        "feature": feature,
        "status": status,
        "summary": (summary or "")[:900],
        "host": socket.gethostname(),
    }).encode("utf-8")
    req = urllib.request.Request(
        creds["url"], data=body, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + creds["key"],
            "X-Webhook-Key": creds["key"],
        },
    )
    try:
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL comes from local config or env, not request input
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 0) < 300
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def _run(cmd: List[str], runner: Optional[Runner]) -> Tuple[int, str]:
    if runner is not None:
        res = runner(cmd)
        return getattr(res, "returncode", 0), getattr(res, "stdout", "") or ""
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)
    return proc.returncode, proc.stdout


def is_factory_process_running(runner: Optional[Runner] = None) -> bool:
    """True when any factory process is running.  Fails closed (True) on any error."""
    try:
        rc, out = _run(["pgrep", "-f", PROCESS_PATTERN], runner)
    except Exception:
        return True
    if rc == 1:
        return False
    if rc != 0:
        return True
    pids = [int(p) for p in out.split() if p.isdigit()]
    return any(p != os.getpid() for p in pids)


def last_merge_time(repo_dir: str = REPO_ROOT, runner: Optional[Runner] = None) -> Optional[float]:
    """Commit time of the newest merge on main (None when unknown)."""
    try:
        rc, out = _run(["git", "-C", repo_dir, "log", "--merges", "-1", "--format=%ct", "main"], runner)
        return float(out.strip()) if rc == 0 and out.strip() else None
    except Exception:
        return None


def last_activity_time(jobs_dir: str, merge_time: Optional[float] = None) -> Optional[float]:
    """Newest of: any jobs/*.started, *.rN.status, *.merged mtime and the last merge time."""
    times: List[float] = [merge_time] if merge_time else []
    for pattern in ("*.started", "*.r[0-9]*.status", "*.merged"):
        for f in glob.glob(os.path.join(jobs_dir, pattern)):
            try:
                times.append(os.path.getmtime(f))
            except OSError:
                pass
    return max(times) if times else None


def _resolve_card(token: str, tasks_dir: str) -> Optional[str]:
    """Map a Depends token to a card spec in tasks_dir (exact, else unique <token>-* prefix)."""
    t = token.removeprefix("card/")
    if os.path.exists(os.path.join(tasks_dir, f"{t}.md")):
        return t
    hits = sorted(
        os.path.basename(p)[:-3]
        for p in glob.glob(os.path.join(tasks_dir, f"{t}-*.md"))
        if not p.endswith((".claude-review.md", ".locks-needed.md"))
    )
    return hits[0] if hits else None


def _dep_reason(
    dep: str, tasks_dir: str, jobs_dir: str, merged_cards: Set[str],
) -> Optional[str]:
    """Why a single Depends token is unmet (None when merged)."""
    if is_dep_merged(dep, merged_cards):
        return None
    dep_card = _resolve_card(dep, tasks_dir)
    if dep_card is None:
        return f"phantom dependency token {dep} (no tasks/{dep}.md and not merged)"
    if is_dep_merged(dep_card, merged_cards):
        return None
    if os.path.exists(os.path.join(tasks_dir, f"{dep_card}.hold")):
        return f"held dependency {dep_card} (.hold marker)"
    try:
        state, desc, _, _ = derive_card_state(dep_card, tasks_dir, jobs_dir, merged_cards)
    except Exception:
        state, desc = "unknown", ""
    # is_card_eligible only accepts a merge commit on main, so say why a "done" dep still blocks.
    if state == "merged":
        return f"dependency {dep_card} has a .merged marker but no merge commit on main"
    if state == "superseded":
        return f"dependency {dep_card} is superseded, not merged (update Depends:)"
    return f"unmet dependency {dep_card} ({state}{': ' + desc if desc and desc != state else ''})"


def card_idle_reason(
    card: str,
    tasks_dir: str,
    jobs_dir: str,
    scripts_dir: str,
    merged_cards: Set[str],
    after: Optional[str] = None,
) -> Optional[str]:
    """Concrete reason a queued card is not running, or None (merged/superseded/no spec).

    The eligible case reads "eligible to start but not started" (is_card_eligible).
    """
    if not os.path.exists(os.path.join(tasks_dir, f"{card}.md")):
        return None
    meta: Optional[CardMetadata] = load_card_metadata(card, tasks_dir)
    try:
        state, desc, rn, _ = derive_card_state(card, tasks_dir, jobs_dir, merged_cards)
    except Exception:
        state, desc, rn = "unknown", "", 0
    if state in DONE_STATES:
        return None

    if os.path.exists(os.path.join(tasks_dir, f"{card}.hold")):
        return "held (.hold marker)"
    if is_failed_marker_active(card, tasks_dir, jobs_dir, merged_cards):
        return "blocked (.failed marker)"

    deps = [r for d in (meta.depends if meta else []) if (r := _dep_reason(d, tasks_dir, jobs_dir, merged_cards))]
    if deps:
        return "; ".join(deps)
    if after and not is_dep_merged(after, merged_cards):
        a_state = "unknown"
        try:
            a_state = derive_card_state(after, tasks_dir, jobs_dir, merged_cards)[0]
        except Exception:
            pass
        if a_state not in DONE_STATES:
            return f"sequential: waiting on {after} ({a_state})"

    if rn:
        cap = _round_cap(card, tasks_dir)
        if rn >= cap and state not in ("approved", "board-held") + _ACTIVE_STATES:
            return f"round cap reached (r{rn} of cap {cap}): {desc}"
        if state in _ACTIVE_STATES:
            return f"round status says {state} (r{rn}) but no factory process is running"
        return f"{state}: {desc}"

    # No rounds yet.
    if is_card_eligible(card, meta, tasks_dir, None, merged_cards, jobs_dir=jobs_dir, scripts_dir=scripts_dir):
        return "eligible to start but not started"
    wrappers = glob.glob(os.path.join(scripts_dir, f"fj-{card}-*-r1.sh"))
    if wrappers:
        return f"stale fj- wrapper {os.path.basename(sorted(wrappers)[0])} (no round status)"
    for marker in (f"{card}.started", f"{card}.state"):
        if os.path.exists(os.path.join(jobs_dir, marker)):
            return f"start marker jobs/{marker} present but no round status"
    return f"not eligible ({state}: {desc})"


# --- dedupe -----------------------------------------------------------------------------------

def _dedupe_path(state_dir: str) -> str:
    return os.path.join(state_dir, DEDUPE_FILE)


def _load_dedupe(state_dir: str) -> Optional[Dict[str, Any]]:
    try:
        with open(_dedupe_path(state_dir), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return None
    except Exception:
        return {}  # unreadable marker: re-armed below (pings once and rewrites it)


def _clear_dedupe(state_dir: str) -> None:
    try:
        os.remove(_dedupe_path(state_dir))
    except OSError:
        pass


def _record_dedupe(state_dir: str, activity: Optional[float], now: float, head: str) -> None:
    os.makedirs(state_dir, exist_ok=True)
    path = _dedupe_path(state_dir)
    with open(f"{path}.tmp", "w", encoding="utf-8") as f:
        json.dump({"activity": activity, "pinged": now, "head": head}, f)
    os.replace(f"{path}.tmp", path)


# --- main check -------------------------------------------------------------------------------

def check_idle_queue(
    tasks_dir: Optional[str] = None,
    jobs_dir: Optional[str] = None,
    scripts_dir: Optional[str] = None,
    inbox_dir: Optional[str] = None,
    state_dir: Optional[str] = None,
    merged_cards: Optional[Set[str]] = None,
    merge_time: Optional[float] = None,
    runner: Optional[Runner] = None,
    proc_runner: Optional[Runner] = None,
    report_runner: Optional[Runner] = None,
    checkin_runner: Optional[Callable[[str, str], Any]] = None,
    now: Optional[float] = None,
    threshold_s: float = IDLE_THRESHOLD_S,
) -> Dict[str, Any]:
    """One watchdog pass.  Returns {"status": ...}; status "pinged" means a check-in was sent.

    ``merged_cards`` / ``merge_time`` default to git (``runner`` runs git); ``proc_runner``
    runs pgrep; ``checkin_runner(status, summary)`` posts the check-in (default:
    ``send_idle_checkin``).  ``report_runner`` is accepted for compatibility and unused.
    Dedupe state lives in ``state_dir`` (default: jobs_dir).
    """
    home = os.path.join(os.path.expanduser("~/.hermes"), "handoffs")
    tasks_dir = tasks_dir or os.path.join(home, "tasks")
    jobs_dir = jobs_dir or os.path.join(home, "jobs")
    scripts_dir = scripts_dir or os.path.join(os.path.expanduser("~/.hermes"), "scripts")
    inbox_dir = inbox_dir or default_inbox_dir(tasks_dir)
    state_dir = state_dir or jobs_dir
    now = time.time() if now is None else now

    queue = load_queue(inbox_dir)
    if not queue:
        _clear_dedupe(state_dir)
        return {"status": "empty"}

    try:  # a Hermes maintenance pause is intentional idle, not a stall (factory/maintenance/lock.py)
        from factory.maintenance import lock
        held = lock.held()
    except Exception:  # noqa: BLE001
        held = None
    if held:
        return {"status": "paused", "reason": lock.describe(held)}

    if is_factory_process_running(runner=proc_runner):
        _clear_dedupe(state_dir)  # a job is running: this idle episode is over
        return {"status": "running"}

    if merged_cards is None:
        # factory-96: the tick's merged set (named direct/ merges, .merged/.done markers too).
        merged_cards = get_merged_cards_from_git(REPO_ROOT, runner=runner, jobs_dir=jobs_dir, tasks_dir=tasks_dir)
    if merge_time is None:
        merge_time = last_merge_time(runner=runner)
    activity = last_activity_time(jobs_dir, merge_time)

    marker = _load_dedupe(state_dir)
    if marker is not None:
        recorded = marker.get("activity")
        if activity is not None and (recorded is None or activity > float(recorded)):
            _clear_dedupe(state_dir)  # something ran since the ping: re-arm
            marker = None

    idle_s = now - activity if activity is not None else None
    if idle_s is not None and idle_s <= threshold_s:
        return {"status": "recent", "idle_s": idle_s}

    from factory.merge_aware import merge_activity, pr_merged_on_github, reset_gh_budget

    reset_gh_budget()

    try:
        busy, hung = merge_activity(jobs_dir, now, queue=queue, tasks_dir=tasks_dir, scripts_dir=scripts_dir,
                                    merged_cards=merged_cards, proc_runner=proc_runner)
    except Exception:  # never let the busy check hide a stall or crash the cron
        busy, hung = None, None
    if busy is not None and hung is None:
        return {"status": "busy", "reason": f"{busy.kind}: {busy.detail}"}

    reasons: List[Tuple[str, str]] = []
    stale_bookkeeping: List[str] = []
    for entry in queue:
        card = entry["card"]
        try:
            reason = card_idle_reason(card, tasks_dir, jobs_dir, scripts_dir, merged_cards, entry.get("after"))
        except Exception as exc:  # one bad card must not hide the rest
            reason = f"state unreadable ({type(exc).__name__})"
        merged_on_gh = None
        if reason == "blocked (.failed marker)":
            try:
                merged_on_gh = pr_merged_on_github(card, REPO_ROOT, jobs_dir, now=now, runner=runner)
            except Exception:  # unknown: treat the .failed marker normally
                merged_on_gh = None
        if merged_on_gh:
            stale_bookkeeping.append(card)  # merged on GitHub; local .failed marker is stale
            continue
        if reason:
            reasons.append((card, reason))
    if hung is not None:
        reasons.insert(0, ("factory", hung.detail))
    elif reasons and all(r == "held (.hold marker)" for _, r in reasons):
        # Every queued card is held on purpose: deliberate idle, not a stall.
        _clear_dedupe(state_dir)
        return {"status": "held", "reasons": reasons}
    if not reasons:
        _clear_dedupe(state_dir)
        return {"status": "no-reason", "stale_bookkeeping": stale_bookkeeping}

    if marker is not None:
        return {"status": "deduped", "idle_s": idle_s, "reasons": reasons}

    summary = build_summary(reasons, idle_s)
    if checkin_runner is not None:
        checkin_runner(WATCHDOG_EVENT, summary)
    else:
        send_idle_checkin(summary, status=WATCHDOG_EVENT)
    try:
        _record_dedupe(state_dir, activity, now, reasons[0][0])
    except OSError:
        pass
    return {"status": "pinged", "idle_s": idle_s, "reasons": reasons, "summary": summary}


def build_summary(reasons: List[Tuple[str, str]], idle_s: Optional[float]) -> str:
    """'factory queue idle for 37 min (nothing running); queue head <card>: <reason>; ...'."""
    idle = f"for {int(idle_s // 60)} min" if idle_s is not None else "(no round has ever started)"
    head, head_reason = reasons[0]
    parts = [f"{SUMMARY_PREFIX} {idle} (nothing running); queue head {head}: {head_reason}"]
    for card, reason in reasons[1:MAX_LISTED]:
        parts.append(f"{card}: {reason}")
    if len(reasons) > MAX_LISTED:
        parts.append(f"+{len(reasons) - MAX_LISTED} more queued")
    return "; ".join(parts)


def main(argv: Optional[List[str]] = None) -> int:
    """Cron entry point.  Prints one line only when it pings (silent cron otherwise)."""
    try:
        res = check_idle_queue()
    except Exception as exc:  # never fail the cron
        print(f"idle-watchdog error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 0
    if res.get("status") == "pinged":
        print(res["summary"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
