"""Standing coder fallbacks (factory-39, docs/engine-fallback.md): Claude is the default escalation and
fallback coder, Claude the reviewer and the final fallback coder.

Local (hermes/strands) failures escalate to Claude by default; a failed agy round, or agy being unavailable
(headless probe fails, not allowlisted, class-P), hands the round to Claude (see "agy first,
Claude last" below). The standing claude -> agy hop is opt-in (escalation_engine: agy): when that
flag is set and a Claude build round fails (stalled, watchdog timeout, aborted rc, EMPTY ROUND,
quota) the next round is queued on agy, with Claude kept as the reviewer. Guards, in order:

- engine must have agy next in the active fallback chain (i.e. claude, and only when opted in);
- round cap (task file "Round cap: N", default 4 like factory-job.sh);
- class-P guard (auto_recovery.agy_allowed): refused unless the maintainer override;
- engine allowlist in the task file (if present) must include agy;
- kill switch off;
- de-dupe: no fj-<card>-r<N> cron, wrapper, status or prior queued row;
- report once: a needs-action row for (card, N) plus the {card}.failed marker
  => "blocked" (no re-probe, no repeat report; clearing .failed re-arms it); a
  refused row => skip until the task file changes (e.g. an override is added);
- infrastructure aborts (worktree/cd failures before "ENGINE START") are not
  coder failures and never fall back;
- one local agent at a time (deferred otherwise; the orchestrator retries);
- agy headless probe (factory/runner/agy_probe.py); failure => needs-action
  "agy headless unavailable: <reason>", nothing queued.

OOM fallback (factory-43c, docs/oom-guard.md): a failed local coder round
(hermes, strands) whose engine output ends in an OOM crash (factory-43b
oom_health.classify_round_log, after ENGINE START) takes the same path, but
the target is the first engine after it in CODER_FALLBACK_CHAIN that is usable:
not on the same breaker key as the crashed engine (local coders share
qwen_local), healthy in engine_health.json (no OOM/quota cooldown), in the card
allowlist, and for cloud coders (claude, agy) class-P guard passed and kill
switch off. Every other guard above applies unchanged; the agy probe runs only
when the target is agy. A non-OOM failure of a local coder is handled by a declared task-file fallback
(below) or, if none, only by escalation (below).

Claude first by default (docs/engine-fallback.md): the escalation target and the automatic
empty-round target are Claude (flag escalation_engine, default claude; ``agy`` is an opt-in
that restores agy-first routing). When agy is the chosen coder for a failed local round and the headless
probe fails (e.g. not signed in) or agy is not in the card allowlist, the same round is queued on
Claude instead (allowlist, class-P, kill switch and Claude breaker still apply); if Claude cannot
take it either, nothing is queued and the usual needs-action is reported. A failed agy round
(stall, timeout, empty, abort) queues the next round on Claude once per card.

Declared card fallback: when the task header is ``Engine: hermes (fallback: claude).``
(or more generally ``Engine: <primary> (fallback: <next>).``) and a non-OOM
empty/failed/stalled/timeout/aborted round ran on that primary, r+1 is queued
on the declared fallback (within the card cap) so the orchestrator does not
leave a stuck ``<card>.failed`` marker. Class-P, allowlist, kill switch, and
(for Claude) the circuit breaker still apply; round cap, de-dupe, report-once
and the one-agent check apply as above. This is not factory-50 escalation
(rows keep escalated=false; the reason cites the Engine line).

Escalation (factory-50, docs/engine-escalation.md): a non-OOM failure of a local
coder (hermes, strands) that brings the card to N failed local rounds (N from
escalate_after_one_round: off => 2, on => 1) queues r+1 on claude via
factory/runner/escalation_route.py (kill switch, claude breaker, allowlist and
class-P guards there); round cap, de-dupe and the one-agent check apply as above.
Below N, and when no declared Engine-line fallback applies, nothing changes
(skip, as before). Rows carry escalated=true.

Low-headroom fallback (factory-43e, docs/oom-guard.md): a hermes/strands round
that factory-job.sh never started because preflight_headroom stayed insufficient
after its bounded wait (status "aborted preflight-headroom") takes the OOM path
above (same target walk and guards); its rows carry headroom=true.

factory-91 (flag memory_degrade, default on; docs/oom-guard.md): the two paths above are replaced,
except that two ``aborted oom-resumable`` rounds in a row on a card take the OOM path above
again (the next round goes to claude, when a usable cloud target exists) instead of burning
a third local round.
A local OOM, a low-headroom abort or an ``aborted oom-resumable`` round is resumable: no cloud
coder is queued (skip, reason "resumable"); factory/runner/memory_degrade.py continues the card
on the same local engine or pauses the factory until memory headroom returns.

Each queued / refused / probe-failed fallback is appended to the decision log
as row_type "engine_fallback" (like factory-job.sh's reviewer_fallback rows);
OOM rows carry oom=true and the skipped engines with their reasons.
The next round always keeps claude as the reviewer.

CLI (called from ops/hermes/factory-job.sh):
  python -m factory.runner.coder_fallback --card C --round N --engine E \
      --status "$(cat C.rN.status)" [--jobs-dir J] [--tasks-dir T] [--scripts-dir S]
      [--worktree WT] [--calling-pid PID] [--state-dir D] [--health-dir H]
Exit 0 = next round queued; 1 = not queued (reason printed).
"""
from __future__ import annotations

import argparse
import glob
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, List, Optional, Tuple

from factory.breaker.matchers import matches_oom_error, matches_quota_error
from factory.learn.decisions import DecisionStore
from factory.runner import agy_probe, auto_recovery, oom_health, wrappers
from factory.s0 import killswitch

DEFAULT_ROUND_CAP = 4  # factory-job.sh queues fix rounds only while round < 4
CLOUD_CODERS = ("claude", "agy")  # class-P guard + kill switch apply to these targets


@dataclass
class FallbackDecision:
    action: str  # queue | needs-action | refused | blocked | defer | skip
    card: str
    prev_round: int
    from_engine: str
    to_engine: str = "claude"
    reason: str = ""
    failure: str = ""
    oom: bool = False
    skipped: List[str] = field(default_factory=list)  # OOM path: "<engine>: <why>"
    headroom: bool = False  # factory-43e: preflight headroom insufficient, engine never started
    escalated: bool = False  # factory-50: N failed local rounds => escalation target (default claude) (escalation_route)
    escalation_reason: str = ""
    agy_preferred: bool = False  # agy was the first-choice coder for a failed local round; claude is the final fallback
    scope_retry: bool = False  # empty local round with many scope denials => one local retry, strong reminder
    scope_denials: int = 0

    @property
    def next_round(self) -> int:
        return self.prev_round + 1


def classify_failure(status: str, log_tail: str = "") -> Optional[str]:
    """Return a short failure reason for a coder round, or None if it did not fail."""
    st = (status or "").lower().strip()
    # factory-43a: `failed engine=E rc=N` is the mid-round mark (tests/review still running), not a result.
    if not st or st.startswith(("running", "done", "failed engine=")) or st.startswith("aborted preflight-refused"):
        return None
    # A hung engine is retried (or the card held) by factory.runner.hung_engine, not by a fallback.
    if st.startswith("aborted hung-engine"):
        return None
    if st.startswith(HEADROOM_STATUS):
        return "preflight headroom insufficient"
    if st.startswith(OOM_RESUMABLE_STATUS):
        return "oom (resumable)"
    if "failed empty round" in st:
        reason = "empty round"
    elif "stalled" in st:
        reason = "stalled"
    elif "watchdog-timeout" in st or "timeout" in st:
        reason = "timeout"
    elif st.startswith(("aborted", "failed")):
        m = re.search(r"rc=(\d+)", st)
        reason = f"failed rc={m.group(1)}" if m else "failed"
    else:
        return None
    if log_tail and matches_oom_error(log_tail):
        reason += " (oom)"
    elif log_tail and matches_quota_error(log_tail):
        reason += " (quota)"
    return reason


ENGINE_MARKERS = ("ENGINE START", "ENGINE EXIT")
HEADROOM_STATUS = "aborted preflight-headroom"  # factory-job.sh, factory-43e
OOM_RESUMABLE_STATUS = "aborted oom-resumable"  # factory-job.sh, factory-91 (memory_degrade.OOM_RESUMABLE_STATUS)


def _degrade_on() -> bool:
    """Flag memory_degrade (installed checkout). Errors => off (legacy 43c/43e path)."""
    try:
        from factory.runner import memory_degrade
        return memory_degrade.enabled()
    except Exception:
        return False


OOM_STREAK_LIMIT = 2  # consecutive local oom-resumable rounds before the card leaves the local engine


def oom_resumable_streak(jobs_dir: str, card: str, rnd: int) -> int:
    """Count consecutive rounds ending at ``rnd`` whose status is ``aborted oom-resumable``.

    The count is per card, not per engine: host memory is shared, so two local engines
    that both stop for memory still count as one streak.
    """
    n = 0
    while rnd >= 1:
        try:
            with open(os.path.join(jobs_dir, f"{card}.r{rnd}.status"), encoding="utf-8", errors="ignore") as f:
                st = f.read().strip().lower()
        except OSError:
            break
        if not st.startswith(OOM_RESUMABLE_STATUS):
            break
        n += 1
        rnd -= 1
    return n


def pressure_critical(jobs_dir: Optional[str]) -> bool:
    """True while factory/memory_pressure.py's last tick saw critical host memory pressure."""
    if not jobs_dir:
        return False
    try:
        from factory import memory_pressure
        return memory_pressure.critical(jobs_dir)
    except Exception:  # noqa: BLE001 - a broken detector never changes routing
        return False


def headroom_round(status: str, engine: str) -> bool:
    """True if a local coder round was not started for lack of memory/context headroom (43e)."""
    return oom_health.is_local(engine) and (status or "").strip().lower().startswith(HEADROOM_STATUS)


def engine_phase_ran(jobs_dir: str, card: str, rnd: int) -> bool:
    """True if factory-job.sh reached the engine phase for this round (log markers)."""
    try:
        with open(os.path.join(jobs_dir, f"{card}.r{rnd}.log"), encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except OSError:
        return False
    return any(m in text for m in ENGINE_MARKERS)


def _read_log(jobs_dir: str, card: str, rnd: int) -> str:
    try:
        with open(os.path.join(jobs_dir, f"{card}.r{rnd}.log"), encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""


def oom_round(jobs_dir: str, card: str, rnd: int, engine: str) -> bool:
    """True if a local coder's round log shows the engine phase ending in an OOM crash.

    Uses the factory-43b classifier (crash-shaped lines in the last lines after
    ENGINE START). Remote engines and rounds that never reached the engine are never OOM.
    """
    if not oom_health.is_local(engine):
        return False
    text = _read_log(jobs_dir, card, rnd)
    if not any(m in text for m in ENGINE_MARKERS):
        return False
    return oom_health.classify_round_log(text) == "oom"


def _engine_healthy(engine: str, health_dir: Optional[str]) -> bool:
    """engine_health.json says the engine is usable (no unexpired cooldown, breaker closed or probe due)."""
    try:
        from factory.breaker.breaker import is_healthy
        from factory.breaker.store import EngineHealthStore
        rec = EngineHealthStore(health_dir).get_record(oom_health.breaker_engine(engine))
    except Exception:
        return True  # unreadable health file: do not block the fallback on it
    return is_healthy(rec)


def _allowlisted(engine: str, allow: Optional[List[str]]) -> bool:
    if allow is None:
        return True
    return engine in allow or (engine == "agy" and "antigravity" in allow)


def _pick_oom_target(d: "FallbackDecision", tasks_dir: Optional[str], worktree: Optional[str],
                     health_dir: Optional[str], flags_path: Optional[str] = None) -> Tuple[Optional[str], str]:
    """Walk the live CODER_FALLBACK_CHAIN after d.from_engine; return (engine, guard reason) or (None, "").

    Fills d.skipped. Class-P refusals of cloud coders are recorded as "<e>: refused ...".
    """
    allow = auto_recovery.read_card_policy(d.card, tasks_dir).allowlist
    crashed_key = oom_health.breaker_engine(d.from_engine)
    cause = "OOM'd" if d.oom else "low-headroom"
    seen = {d.from_engine}
    e = auto_recovery.next_fallback_coder(d.from_engine, flags_path)
    while e and e not in seen:
        seen.add(e)
        why = ""
        if oom_health.breaker_engine(e) == crashed_key:
            why = f"shares {crashed_key} with the {cause} {d.from_engine}"
        elif not _engine_healthy(e, health_dir):
            why = "unhealthy (engine_health cooldown)"
        elif not _allowlisted(e, allow):
            why = "not in card engine allowlist"
        elif e in CLOUD_CODERS:
            ok, guard = auto_recovery.agy_allowed(d.card, tasks_dir, worktree)
            if not ok:
                why = f"refused: {guard}"
            elif killswitch.is_killed():
                why = "kill switch on (no cloud coder)"
            else:
                return e, guard
        else:
            return e, "local coder"
        d.skipped.append(f"{e}: {why}")
        e = auto_recovery.next_fallback_coder(e, flags_path)
    return None, ""


def can_escape_oom_to_cloud(card: str, from_engine: str, tasks_dir: Optional[str],
                            worktree: Optional[str] = None, health_dir: Optional[str] = None,
                            flags_path: Optional[str] = None) -> bool:
    """True if the OOM fallback chain can leave this local engine for a usable target."""
    d = FallbackDecision(action="skip", card=card, prev_round=0, from_engine=from_engine, oom=True)
    target, _ = _pick_oom_target(d, tasks_dir, worktree, health_dir, flags_path)
    return bool(target)


def _round_cap(card: str, tasks_dir: Optional[str]) -> int:
    try:
        with open(os.path.join(tasks_dir or "", f"{card}.md"), encoding="utf-8", errors="ignore") as f:
            m = re.search(r"(?<!plan )Round cap:\s*(\d+)", "".join(f.readlines()[:30]), re.IGNORECASE)
        return int(m.group(1)) if m else DEFAULT_ROUND_CAP
    except OSError:
        return DEFAULT_ROUND_CAP


def _log_tail(jobs_dir: str, card: str, rnd: int, n: int = 40) -> str:
    try:
        with open(os.path.join(jobs_dir, f"{card}.r{rnd}.log"), encoding="utf-8", errors="ignore") as f:
            return "".join(f.readlines()[-n:])
    except OSError:
        return ""


def is_round_queued(
    card: str,
    next_round: int,
    jobs_dir: str,
    scripts_dir: str,
    active_crons: Iterable[str],
    state_dir: Optional[str] = None,
) -> bool:
    """True if round next_round already has a cron, wrapper, status/note or queued row."""
    name = f"fj-{card}-r{next_round}"
    script_re = re.compile(rf"fj-{re.escape(card)}-[a-z]+-r{next_round}\.sh")
    if any(c == name or script_re.fullmatch(c) for c in active_crons):
        return True
    if glob.glob(os.path.join(glob.escape(scripts_dir), f"fj-{glob.escape(card)}-*-r{next_round}.sh")):
        return True
    if auto_recovery.is_already_launched(card, next_round, jobs_dir, scripts_dir, state_dir):
        return True
    for r in DecisionStore(state_dir=state_dir).read_all():
        if (r.get("row_type") == "engine_fallback" and r.get("card") == card
                and r.get("next_round") == next_round and r.get("outcome") == "queued"):
            return True
    return False


def prior_outcome(card: str, next_round: int, state_dir: Optional[str] = None) -> Optional[dict]:
    """Latest engine_fallback row for (card, next_round), if any."""
    last = None
    for r in DecisionStore(state_dir=state_dir).read_all():
        if r.get("row_type") == "engine_fallback" and r.get("card") == card and r.get("next_round") == next_round:
            last = r
    return last


def already_reported(card: str, next_round: int, tasks_dir: Optional[str],
                     state_dir: Optional[str] = None) -> Optional[str]:
    """Return the prior outcome ("needs-action"/"refused") if it still stands, else None.

    needs-action stands while {card}.failed exists (clear it to re-probe);
    refused stands until the task file is modified after the row (override added).
    """
    row = prior_outcome(card, next_round, state_dir)
    if not row:
        return None
    out = row.get("outcome")
    if out == "needs-action":
        if tasks_dir and os.path.exists(os.path.join(tasks_dir, f"{card}.failed")):
            return out
    elif out == "refused":
        try:
            mtime = os.path.getmtime(os.path.join(tasks_dir or "", f"{card}.md"))
        except OSError:
            mtime = 0.0
        if mtime <= float(row.get("ts") or 0):
            return out
    return None



def is_empty_round(status: str) -> bool:
    return "failed empty round" in (status or "").lower()


def empty_claude_fallback_used(card: str, jobs_dir: Optional[str], scripts_dir: Optional[str] = None) -> bool:
    """True if this card already had a Claude coder round (once-per-card cap)."""
    return _engine_round_exists(card, jobs_dir, "claude", scripts_dir)


def empty_cloud_fallback_used(card: str, jobs_dir: Optional[str], scripts_dir: Optional[str] = None) -> bool:
    """True if this card already had a cloud coder round (claude or agy): once-per-card cap."""
    return (_engine_round_exists(card, jobs_dir, "claude", scripts_dir)
            or _engine_round_exists(card, jobs_dir, "agy", scripts_dir))


def _engine_round_exists(card: str, jobs_dir: Optional[str], engine: str,
                         scripts_dir: Optional[str] = None) -> bool:
    """True if some round of the card was (or is queued to be) coded by ``engine``.

    The engine of a round is read from its log header (``=== ... engine=E round=N``), which survives
    stalled / timed-out / aborted rounds whose status line carries no ``engine=``, then from the
    status line, and a queued ``fj-<card>-<engine>-rN.sh`` round wrapper also counts.
    """
    engine = (engine or "").lower()
    if scripts_dir and glob.glob(os.path.join(glob.escape(scripts_dir), f"fj-{glob.escape(card)}-{engine}-r*.sh")):
        return True
    if not jobs_dir or not os.path.isdir(jobs_dir):
        return False
    try:
        names = os.listdir(jobs_dir)
    except OSError:
        return False
    head_re = re.compile(r"^=== .*\bengine=(\S+)\s+round=\d+", re.MULTILINE)
    for name in names:
        if not (name.startswith(f"{card}.r") and name.endswith((".status", ".log"))):
            continue
        if not re.fullmatch(rf"{re.escape(card)}\.r\d+\.(status|log)", name):
            continue
        try:
            body = open(os.path.join(jobs_dir, name), encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        if name.endswith(".log"):
            if any(h.lower() == engine for h in head_re.findall(body)):
                return True
        elif f"engine={engine}" in body.lower():
            return True
    return False


def _claude_unusable(d: "FallbackDecision", tasks_dir: Optional[str], worktree: Optional[str],
                     health_dir: Optional[str]) -> str:
    """Why Claude cannot take this round ("" when it can): allowlist, class P, kill switch, breaker."""
    from factory.runner import escalation_route
    allow = auto_recovery.read_card_policy(d.card, tasks_dir).allowlist
    if not _allowlisted("claude", allow):
        return "claude not in card engine allowlist"
    ok, guard = auto_recovery.agy_allowed(d.card, tasks_dir, worktree)
    if not ok:
        return f"claude refused: {guard}"
    if killswitch.is_killed():
        return "kill switch on (no cloud coder)"
    if escalation_route._claude_breaker_open(health_dir):
        return "claude circuit breaker open"
    return ""


def _agy_statically_unusable(d: "FallbackDecision", tasks_dir: Optional[str], worktree: Optional[str]) -> str:
    allow = auto_recovery.read_card_policy(d.card, tasks_dir).allowlist
    if not _allowlisted("agy", allow):
        return "agy not in card engine allowlist"
    ok, guard = auto_recovery.agy_allowed(d.card, tasks_dir, worktree)
    return "" if ok else f"agy refused: {guard}"


def decide(
    card: str,
    round: int,
    engine: str,
    status: str,
    jobs_dir: str,
    tasks_dir: Optional[str],
    scripts_dir: str,
    worktree: Optional[str] = None,
    active_crons: Optional[Iterable[str]] = None,
    agent_running: Callable[[], bool] = lambda: False,
    probe: Optional[Callable[[], agy_probe.ProbeResult]] = None,
    state_dir: Optional[str] = None,
    health_dir: Optional[str] = None,
    flags_path: Optional[str] = None,
) -> FallbackDecision:
    """Pure-ish decision (reads files, calls agent_running/probe); queues nothing.

    health_dir: breaker state dir holding engine_health.json (default: repo state/).
    flags_path: factory-flags.yaml for escalate_after_one_round (default: repo config).
    """
    d = FallbackDecision(action="skip", card=card, prev_round=round, from_engine=engine)
    d.oom = oom_round(jobs_dir, card, round, engine)
    d.headroom = not d.oom and headroom_round(status, engine)
    resumable = oom_health.is_local(engine) and (status or "").strip().lower().startswith(OOM_RESUMABLE_STATUS)
    # Repeated memory aborts on the same card (host memory, any local engine): more local rounds
    # just loop, so after OOM_STREAK_LIMIT in a row the card walks the fallback chain off the
    # local server (claude) for the next round, when a usable cloud target exists. Caps are
    # unchanged; one-off OOMs stay local.
    # While the memory-pressure detector reports critical (factory/memory_pressure.py), one memory
    # stop is already enough: the host will not recover by itself between rounds.
    streak_escape = (resumable and oom_health.is_local(engine) and _degrade_on()
                     and (oom_resumable_streak(jobs_dir, card, round) >= OOM_STREAK_LIMIT
                          or pressure_critical(jobs_dir)))
    if streak_escape:
        d.oom = True
    if (d.oom or d.headroom or resumable) and not streak_escape and oom_health.is_local(engine) and _degrade_on():
        # factory-91 (docs/oom-guard.md): a local OOM / low headroom is resumable with a smaller
        # context; memory_degrade continues the card locally (or pauses the factory). Never a cloud
        # coder only because of memory.
        d.reason = (f"{engine} {'OOM' if d.oom or resumable else 'low headroom'} is resumable "
                    "(memory_degrade on): no cloud fallback; memory_degrade continues the card")
        return d
    local_path = d.oom or d.headroom  # 43c/43e: walk CODER_FALLBACK_CHAIN off the local server
    escalated = False
    declared = False
    empty_auto = False
    agy_final = False
    agy_exhausted = False
    claude_note = ""
    if not local_path and oom_health.is_local(engine):
        # factory-50: N failed local rounds (this one included) => r+1 on claude (escalation_route guards:
        # threshold, kill switch, claude breaker, allowlist, class P). Below N: unchanged (skip)
        # unless the task file declares an Engine-line fallback (below).
        from factory.runner import escalation_route
        # The agy headless probe runs once, in the queue step below (which falls back to claude).
        esc = escalation_route.decide(card, round, engine, jobs_dir, tasks_dir, status=status,
                                      worktree=worktree, flags_path=flags_path, health_dir=health_dir,
                                      probe=lambda: agy_probe.ProbeResult(True))
        escalated = esc.action == "escalate"
        if escalated:
            d.to_engine, d.escalated, d.escalation_reason = esc.to_engine, True, esc.reason
            d.agy_preferred = esc.to_engine == "agy"
    d.failure = classify_failure(status, _log_tail(jobs_dir, card, round)) or ""
    if not d.failure:
        d.reason = f"round did not fail (status={status!r})"
        return d
    if d.oom and not re.search(r"\boom\b", d.failure, re.I):
        d.failure = re.sub(r" \(quota\)$", "", d.failure) + " (oom)"  # 43b: oom wins over quota
    if not d.headroom and d.failure.startswith("failed") and not engine_phase_ran(jobs_dir, card, round):
        d.reason = f"{d.failure} before the engine phase (infrastructure abort, not a coder failure)"
        return d
    # t-ref: a hermes watchdog timeout or stall does not hand coding to Claude. Claude
    # reviews the partial work and the card is split into smaller sub-cards queued on
    # hermes. This check is before the declared-fallback / "no agy fallback" returns
    # so a plain `Engine: hermes` card still splits. Rollback: hermes_timeout_split: off.
    # A card that is already a timeout-split child does not split again: fall through
    # to the declared Engine-line fallback (Claude) instead of inventing grandchildren.
    from factory.runner.timeout_split import should_split as _hermes_timeout_split
    from factory.runner.timeout_split import is_split_child as _is_timeout_split_child
    if _hermes_timeout_split(engine, d.failure, flags_path) and not _is_timeout_split_child(card, tasks_dir):
        d.action, d.to_engine = "timeout-split", ""
        d.reason = (f"{engine} {d.failure} -> Claude reviews partial work and splits "
                    "into sub-cards queued on hermes (hermes_timeout_split)")
        return d
    # An empty local round that spent itself on refused reads outside the worktree (~/Library etc.)
    # gets one more local round on the same engine with a stronger scope reminder, before any cloud
    # coder (which class P cards refuse anyway). Once per card (scope_reminder.RETRY_MARK in a note).
    scope_retry = False
    if not local_path and oom_health.is_local(engine) and is_empty_round(status):
        from factory.runner import scope_reminder
        n_denied = scope_reminder.wants_local_retry(card, round, jobs_dir)
        if n_denied:
            scope_retry = True
            d.scope_retry, d.scope_denials = True, n_denied
            d.to_engine = (engine or "").lower()
            escalated = d.escalated = d.agy_preferred = False
            d.escalation_reason = ""
    if not local_path and not escalated and not scope_retry:
        fb = auto_recovery.declared_coder_fallback(card, tasks_dir, engine)
        if fb:
            d.to_engine = fb
            declared = True
            d.agy_preferred = fb == "agy" and oom_health.is_local(engine)
        elif (
            oom_health.is_local(engine)
            and is_empty_round(status)
            and (engine or "").lower() != "claude"
            and not empty_cloud_fallback_used(card, jobs_dir, scripts_dir)
        ):
            # Empty rc=0 (or any empty) Hermes/Strands round: queue the escalation coder (Claude by default;
            # agy if escalation_engine is agy) once even when the card header omitted a fallback. Capped to
            # one automatic cloud empty-round fallback per card; timeouts still take timeout-split.
            from factory.s0 import escalation as _esc
            d.to_engine = _esc.escalation_target(flags_path)
            d.agy_preferred = d.to_engine == "agy"
            declared = True
            empty_auto = True
        elif (engine or "").lower() == "agy":
            # agy is the escalation coder: a failed agy round (stall, timeout, empty, abort) hands the
            # card to Claude, the final fallback, once per card (a later agy failure is reported).
            if _engine_round_exists(card, jobs_dir, "claude", scripts_dir):
                agy_exhausted = True
            else:
                d.to_engine = "claude"
                declared = True
                agy_final = True
        elif auto_recovery.next_fallback_coder(engine, flags_path) == "agy":
            # Opt-in only: the claude -> agy hop exists when escalation_engine is agy.
            # agy_preferred stays False: a failed headless probe is needs-action, not a
            # second Claude round (Claude already just failed).
            d.to_engine = "agy"
        else:
            d.reason = f"no agy fallback after engine {engine} (and no OOM crash)"
            return d
    prior = already_reported(card, d.next_round, tasks_dir, state_dir)
    if prior == "needs-action":
        d.action, d.reason = "blocked", f"r{d.next_round} coder fallback already reported (needs-action); clear {card}.failed to re-probe"
        return d
    if prior == "refused":
        d.reason = f"r{d.next_round} coder fallback already refused (task file unchanged)"
        return d
    cap = _round_cap(card, tasks_dir)
    if d.next_round > cap:
        d.reason = f"round cap {cap} reached"
        return d
    if agy_exhausted:
        d.action, d.to_engine = "needs-action", "claude"
        d.reason = f"agy {d.failure}; the Claude final fallback was already used for this card"
        return d
    if local_path:
        target, why = _pick_oom_target(d, tasks_dir, worktree, health_dir, flags_path)
        if target is None:
            d.to_engine = ""
            skipped = "; ".join(d.skipped) or "chain ends"
            if any(": refused:" in s for s in d.skipped):
                d.action = "refused"
            d.reason = f"{engine} {'OOM' if d.oom else 'low headroom'}: no usable fallback engine ({skipped})"
            return d
        d.to_engine = target
    elif scope_retry:
        why = (f"empty round with {d.scope_denials} scope denials: one local retry on {d.to_engine} "
               "with a stronger scope reminder")
        allow = auto_recovery.read_card_policy(card, tasks_dir).allowlist
        if not _allowlisted(d.to_engine, allow):
            d.reason = f"{why}: not in card engine allowlist"
            return d
    elif escalated:
        why = f"escalation: {d.escalation_reason}"
    elif declared:
        if d.agy_preferred and d.to_engine == "agy":
            # agy first, claude last: a static refusal of agy (allowlist, class P) hands the round to claude.
            no_agy = _agy_statically_unusable(d, tasks_dir, worktree)
            if no_agy:
                no_claude = _claude_unusable(d, tasks_dir, worktree, health_dir)
                if no_claude:
                    claude_note = f"; claude fallback unavailable: {no_claude}"
                else:
                    d.skipped.append(f"agy: {no_agy}")
                    d.to_engine, d.agy_preferred = "claude", False
        if empty_auto:
            why = f"empty round automatic fallback: {d.to_engine}"
        elif agy_final:
            why = f"agy {d.failure} -> claude (final fallback after a failed agy round)"
        else:
            why = f"card Engine line fallback: {d.to_engine}"
        allow = auto_recovery.read_card_policy(card, tasks_dir).allowlist
        if not _allowlisted(d.to_engine, allow):
            d.reason = f"{why}: not in card engine allowlist{claude_note}"
            return d
        if d.to_engine in CLOUD_CODERS:
            ok, guard = auto_recovery.agy_allowed(card, tasks_dir, worktree)
            if not ok:
                d.action, d.reason = "refused", f"{d.to_engine} refused: {guard}{claude_note}"
                return d
            if killswitch.is_killed():
                d.reason = "kill switch on (no cloud coder)"
                return d
            from factory.runner import escalation_route
            if d.to_engine == "claude" and escalation_route._claude_breaker_open(health_dir):
                d.reason = "claude circuit breaker open"
                return d
            why = f"{why} ({guard})"
    else:
        ok, why = auto_recovery.agy_allowed(card, tasks_dir, worktree)
        if not ok:
            d.action, d.reason = "refused", f"agy refused: {why}"
            return d
        allow = auto_recovery.read_card_policy(card, tasks_dir).allowlist
        if not _allowlisted("agy", allow):
            d.reason = "agy not in card engine allowlist"
            return d
        if killswitch.is_killed():
            d.reason = "kill switch on (no cloud coder)"
            return d
    if active_crons is None:
        d.action, d.reason = "defer", "hermes cron list failed (fail closed)"
        return d
    if is_round_queued(card, d.next_round, jobs_dir, scripts_dir, active_crons, state_dir):
        d.reason = f"r{d.next_round} already queued/launched"
        return d
    if agent_running():
        d.action, d.reason = "defer", "another local agent is running"
        return d
    if d.to_engine == "agy":
        res = (probe or agy_probe.probe)()
        if not res.ok:
            no_claude = _claude_unusable(d, tasks_dir, worktree, health_dir) if d.agy_preferred else "not an agy-first round"
            if no_claude:
                d.action, d.reason = "needs-action", f"agy headless unavailable: {res.reason}" + (
                    f"; claude fallback unavailable: {no_claude}" if d.agy_preferred else "")
                return d
            d.skipped.append(f"agy: headless unavailable: {res.reason}")
            d.to_engine, d.agy_preferred = "claude", False
            why = f"{why}; agy unavailable, claude is the final fallback"
    skipped = f"; skipped {', '.join(d.skipped)}" if d.skipped else ""
    d.action, d.reason = "queue", f"{engine} {d.failure} -> {d.to_engine} ({why}{skipped})"
    return d


def _run(runner: Optional[Callable[[List[str]], Any]], cmd: List[str]) -> int:
    try:
        if runner is not None:
            return int(getattr(runner(cmd), "returncode", 0) or 0)
        return subprocess.run(cmd, capture_output=True, text=True, check=False).returncode
    except Exception:
        return 1


def _report(card: str, event: str, msg: str, runner: Optional[Callable[[List[str]], Any]]) -> None:
    rep = os.path.expanduser("~/.hermes/bin/factory-report.sh")
    _run(runner, [rep if os.path.exists(rep) else "factory-report.sh", card, event, msg])


def log_fallback(d: FallbackDecision, outcome: str, state_dir: Optional[str] = None) -> None:
    """Append an engine_fallback row (always on, like reviewer_fallback rows)."""
    DecisionStore(state_dir=state_dir)._append({
        "row_type": "engine_fallback", "card": d.card, "round": d.prev_round,
        "next_round": d.next_round, "from_engine": d.from_engine,
        "to_engine": d.to_engine if outcome == "queued" else "",
        "reason": d.reason, "failure": d.failure, "outcome": outcome,
        "oom": d.oom, "headroom": d.headroom, "escalated": d.escalated,
        "skipped": list(d.skipped), "ts": time.time(),
    })


def queue(d: FallbackDecision, jobs_dir: str, scripts_dir: str,
          runner: Optional[Callable[[List[str]], Any]] = None) -> bool:
    """Write the note + fj-<card>-<engine>-r<N>.sh wrapper and create the 1m one-shot cron.

    The reviewer is always claude, whatever the coder.
    """
    # factory-63: detached wrapper (docs/runner-wrappers.md).
    wrapper = wrappers.write_wrapper(scripts_dir, d.card, d.to_engine, d.next_round, reviewer="claude")
    cmd = ["hermes", "cron", "create", "1m", "--name", f"fj-{d.card}-r{d.next_round}",
           "--no-agent", "--script", os.path.basename(wrapper),
           "--repeat", "1", "--deliver", "local"]
    if _run(runner, cmd) != 0:
        try:
            os.remove(wrapper)
        except OSError:
            pass
        return False
    note = os.path.join(jobs_dir, f"{d.card}.r{d.next_round}.note")
    try:
        os.makedirs(jobs_dir, exist_ok=True)
        with open(note, "w") as f:
            f.write(f"# Coder fallback note for {d.card} round {d.next_round}\n"
                    f"Engine: {d.to_engine} ({'escalation' if d.escalated else 'fallback'} after "
                    f"{d.from_engine} r{d.prev_round}: {d.failure}).\n"
                    f"The previous round produced no usable result, so there may be no "
                    f"review for r{d.prev_round}; work from the card spec and the branch state.\n")
            if d.scope_retry:
                from factory.runner import scope_reminder
                f.write(f"\n{scope_reminder.RETRY_MARK}: r{d.prev_round} had {d.scope_denials} refused reads "
                        "outside the worktree.\n")
    except OSError:
        pass
    return True


def _failed_marker(card: str, tasks_dir: Optional[str], reason: Optional[str]) -> None:
    """Write (reason) or remove (None) the {card}.failed marker the orchestrator uses."""
    if not tasks_dir:
        return
    path = os.path.join(tasks_dir, f"{card}.failed")
    try:
        if reason is None:
            if os.path.exists(path):
                os.remove(path)
        else:
            os.makedirs(tasks_dir, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(reason + "\n")
    except OSError:
        pass


def apply(d: FallbackDecision, jobs_dir: str, scripts_dir: str,
          runner: Optional[Callable[[List[str]], Any]] = None,
          state_dir: Optional[str] = None,
          report_runner: Optional[Callable[[List[str]], Any]] = None,
          tasks_dir: Optional[str] = None,
          worktree: Optional[str] = None,
          flags_path: Optional[str] = None) -> bool:
    """Act on a decision: queue + log + report. Returns True when a round was queued.

    With tasks_dir, a queued round clears a stale {card}.failed marker and a
    needs-action writes it, so later ticks/jobs report the same round only once.
    """
    rep_runner = report_runner or runner
    split_continuation = False
    if d.action == "timeout-split":
        from factory.runner import timeout_split
        inbox_dir = os.path.join(os.path.dirname(os.path.abspath(jobs_dir)), "inbox") if jobs_dir else None
        result = timeout_split.apply(
            card=d.card, rnd=d.prev_round, status=d.failure,
            tasks_dir=tasks_dir or "", jobs_dir=jobs_dir, worktree=worktree,
            inbox_dir=inbox_dir, flags_path=flags_path,
        )
        if result.ok:
            _failed_marker(d.card, tasks_dir, None)
            log_fallback(d, "timeout-split", state_dir)
            _report(d.card, "queued",
                    f"r{d.prev_round} hermes {d.failure}: split into {', '.join(result.written) or 'sub-cards'} "
                    f"queued on hermes; parent held (review: {result.proposal_path or 'n/a'})",
                    rep_runner)
            return True
        if result.continuation:
            # Refused split within the cap: one continuation round of the parent itself on
            # hermes (Claude reviews), from the saved WIP (the parent's Base: line).
            d.action, d.to_engine, d.reason = "queue", "hermes", result.reason
            split_continuation = True
        elif result.already_refused:
            # Same round, same inputs: do not re-hold or rewrite .failed after a released hold.
            d.action, d.reason = "blocked", result.reason
            return False
        else:
            d.action, d.reason = "needs-action", result.reason
    if d.action == "queue":
        if queue(d, jobs_dir, scripts_dir, runner=runner):
            _failed_marker(d.card, tasks_dir, None)
            log_fallback(d, "queued", state_dir)
            via = "escalation" if d.escalated else "fallback"
            _report(d.card, "queued", f"r{d.next_round} via {via} coder {d.to_engine} ({d.reason}); reviewer stays claude", rep_runner)
            return True
        d.action, d.reason = "needs-action", f"{d.to_engine} fallback cron create failed for r{d.next_round}"
        if split_continuation and tasks_dir:
            # The continuation never got queued: drop the refusal record so a later tick retries.
            from factory.runner import timeout_split
            timeout_split.clear_refusal(tasks_dir, d.card, d.prev_round)
    if d.action == "needs-action":
        log_fallback(d, "needs-action", state_dir)
        _failed_marker(d.card, tasks_dir, f"{d.to_engine or 'coder'} fallback r{d.next_round}: {d.reason}")
        _report(d.card, "needs-action", f"r{d.prev_round} engine={d.from_engine} {d.failure}: {d.reason}", rep_runner)
    elif d.action == "refused":
        log_fallback(d, "refused", state_dir)
    return False


def main(argv: Optional[List[str]] = None,
         runner: Optional[Callable[[List[str]], Any]] = None) -> int:
    p = argparse.ArgumentParser(description="claude -> agy coder fallback; OOM -> next healthy coder")
    p.add_argument("--card", required=True)
    p.add_argument("--round", type=int, required=True)
    p.add_argument("--engine", required=True)
    p.add_argument("--status", default="")
    p.add_argument("--jobs-dir", dest="jobs_dir", default=None)
    p.add_argument("--tasks-dir", dest="tasks_dir", default=None)
    p.add_argument("--scripts-dir", dest="scripts_dir", default=None)
    p.add_argument("--worktree", default=None)
    p.add_argument("--calling-pid", dest="calling_pid", type=int, default=None)
    p.add_argument("--state-dir", dest="state_dir", default=os.environ.get("FACTORY_LEARN_STATE_DIR"))
    p.add_argument("--health-dir", dest="health_dir", default=None)
    p.add_argument("--flags-path", dest="flags_path", default=None)
    a = p.parse_args(argv)
    hh = os.path.expanduser("~/.hermes")
    jobs_dir = a.jobs_dir or os.path.join(hh, "handoffs", "jobs")
    tasks_dir = a.tasks_dir or os.path.join(hh, "handoffs", "tasks")
    scripts_dir = a.scripts_dir or os.path.join(hh, "scripts")

    from factory.kanban.orchestrator import get_active_cron_names
    d = decide(
        card=a.card, round=a.round, engine=a.engine, status=a.status,
        jobs_dir=jobs_dir, tasks_dir=tasks_dir, scripts_dir=scripts_dir,
        worktree=a.worktree, active_crons=get_active_cron_names(runner=runner),
        agent_running=lambda: auto_recovery.refuse_if_agent_running(a.calling_pid, a.card),
        state_dir=a.state_dir, health_dir=a.health_dir, flags_path=a.flags_path,
    )
    queued = apply(d, jobs_dir, scripts_dir, runner=runner, state_dir=a.state_dir, tasks_dir=tasks_dir, worktree=a.worktree, flags_path=a.flags_path)
    print(f"coder-fallback: {d.action} {a.card} r{d.next_round}: {d.reason}")
    return 0 if queued else 1


if __name__ == "__main__":
    sys.exit(main())
