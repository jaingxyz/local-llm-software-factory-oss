"""Standing autonomy policy: which factory events ping the maintainer (factory-57).

Single source of truth for the notify classifier.
``ops/hermes/factory-autonomy-notify.py`` (called by ``factory-report.sh``)
imports this module; it holds no regexes of its own.

Ping only for (exact list, mirrored in ops/hermes/factory-autonomy-policy.yaml
``notify_gaurav_only_for``):

  * ``new_spend``                      new spend / budget / billing / paid cloud
  * ``security_or_isolation_changes``  security, isolation, net-fd, VNC, ...
  * ``round_cap_reached``              no more automatic rounds, retry/runtime cap
  * ``test_regressions``               host or guest suite red
  * ``queue_stalled``                  idle-queue watchdog (factory-74): queued cards,
                                       nothing running for >20 min
  * ``factory_stalled``                stall escalation (factory-86): ``escalation`` and
                                       ``escalation-resolved`` events from
                                       factory/runner/stall_escalate.py (already deduped there)

Everything else (started, committed, review, queued, done, ...) is suppressed
and only logged locally in report-sent.log.

``auto-fixed`` events (factory-80: Hermes fixed it itself, e.g. an automatic
round-cap raise under the standing approval) never ping, even though their
summary mentions the round cap.  When the auto raises are used up the
request processor posts a ``blocked`` event ("blocked: needs the maintainer ... round
cap ...") which pings as ``round_cap_reached``.
"""
from __future__ import annotations

import re
from typing import Optional

REASONS = (
    "new_spend",
    "security_or_isolation_changes",
    "round_cap_reached",
    "test_regressions",
    "queue_stalled",
    "factory_stalled",
)

# Bare words like "cost", "tokens" or "quota" are deliberately absent: routine
# summaries ("token count", "cost model") must not ping.
SPEND_RE = re.compile(
    r"\b(new spend|spend|budget|billing|invoice|paid cloud|gpu trial|"
    r"cloud_cell:\s*on|cloud_cell=on|new cost|price cap|cost cap)\b"
    r"|\$[1-9]\d*(?:\.\d+)?",
    re.I,
)
SECURITY_RE = re.compile(
    r"\b(security|isolation|filevault|net-fd|clipboard|no-usb|usb-accessories|"
    r"auto-login|credential|secret|nat share|shared folder|vnc|keychain|"
    r"permission-skip|forced shutdown)\b",
    re.I,
)
CAP_RE = re.compile(
    r"no more automatic rounds|round cap|retry cap|exceeded card cap|"
    r"runtime[- ]?cap|check_retry_cap|cap reached",
    re.I,
)
TESTS_FAIL_RE = re.compile(
    r"\btests_rc\s*=\s*(?!0\b)\d+|\brc\s*=\s*(?!0\b)\d+|"
    r"\b\d+\s+failed\b|failing tests|test regression|suite failed|"
    r"host suite failed|guest suite failed",
    re.I,
)
# Only the factory-74 idle-queue watchdog's needs-action summary; the inbox's
# "queue stalled: ..." ack (event "inbox") stays suppressed.
QUEUE_IDLE_RE = re.compile(r"^factory queue idle\b", re.I)
# factory-94: the single per-outage needs-action from factory/publish/github.py (queue cannot publish).
GITHUB_DOWN_RE = re.compile(r"^github unavailable\b", re.I)
GUEST_RED_RE = re.compile(r"guest suite failed|\bguest=(?:fail|blocked)\b", re.I)
FAILURE_EVENTS = ("needs-action", "failed", "blocked")
# factory-80: events Hermes resolved by itself; logged only, never pinged.
SELF_RESOLVED_EVENTS = ("auto-fixed",)
# factory-86: stall escalations to Taskfree and their all-clear (deduped by the detector).
STALL_EVENTS = ("escalation", "escalation-resolved")


def _rc_zero(summary: str) -> bool:
    """True when the summary's first ``rc=N`` is ``rc=0`` (pytest passed)."""
    m = re.search(r"\brc\s*=\s*(\d+)", summary, re.I)
    return bool(m) and m.group(1) == "0"


def _strip_card(card: str, summary: str) -> str:
    """Drop the card id from the summary so ids like
    ``factory-45b-s7-rust-budget-gate`` (often inside log paths) never ping."""
    return summary.replace(card, " ") if card else summary


def classify(card: str, event: str, summary: str) -> Optional[str]:
    """Return one of REASONS when the event pings, else None (suppress)."""
    ev = (event or "").strip().lower()
    summary = _strip_card(card or "", summary or "")
    text = f"{event} {summary}"

    if ev in SELF_RESOLVED_EVENTS:
        return None
    if ev in STALL_EVENTS:
        return "factory_stalled"
    if ev == "needs-action" and GITHUB_DOWN_RE.search(summary.strip()):
        return "queue_stalled"
    if CAP_RE.search(text):
        return "round_cap_reached"
    if ev == "tests":
        # A red/blocked guest gate always pings: its reason may quote an exit
        # code (even 0 with garbled output), so rc=0 must not suppress it.
        if GUEST_RED_RE.search(summary):
            return "test_regressions"
        if TESTS_FAIL_RE.search(summary) and not _rc_zero(summary):
            return "test_regressions"
        return None
    if ev in FAILURE_EVENTS and TESTS_FAIL_RE.search(text):
        return "test_regressions"
    if ev == "needs-action" and QUEUE_IDLE_RE.search(summary.strip()):
        return "queue_stalled"
    if SPEND_RE.search(summary):
        return "new_spend"
    if SECURITY_RE.search(summary):
        return "security_or_isolation_changes"
    return None


def decide(card: str, event: str, summary: str) -> dict:
    """Classification dict printed by ``factory-autonomy-notify.py decide``."""
    reason = classify(card, event, summary)
    return {
        "ping": bool(reason),
        "reason": reason,
        "card": card,
        "event": event,
        "summary": (summary or "")[:200],
    }
