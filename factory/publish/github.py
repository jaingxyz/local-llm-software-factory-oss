"""GitHub availability: failure classification, secret redaction, outage state (factory-94).

An external outage (gh auth 401, git push auth failure, DNS/network, GitHub 5xx or rate limit) is
``github-unavailable``: not a card failure, never burns a round, never blocks a card.  Approved work
stays committed locally with a ``<card>.pending-publish`` marker (factory/publish/markers.py) and the
publish retrier (factory/publish/retrier.py, cron) publishes it once GitHub answers again.

Outage state lives in ``<jobs>/github-status.json`` and is shared by factory-job.sh,
factory-merge-pr.sh, the orchestrator and the retrier.  Exactly one needs-action ping is sent per
outage (``notified`` flips under a file lock); recovery resets it.  Reasons are redacted
(``redact``) and truncated before they are stored or sent: no tokens in logs.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import time
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional

STATUS_FILENAME = "github-status.json"
LOCK_FILENAME = "github-status.lock"
# Exit code factory-merge-pr.sh uses for "GitHub unavailable" (EX_TEMPFAIL): not a merge refusal.
EXIT_GITHUB_UNAVAILABLE = 75
# A "down" record older than this is no longer trusted by the orchestrator (it retries the merge
# itself, which re-classifies and refreshes the record if GitHub is still down).
STALE_DOWN_S = 3600

AUTH_FIX = ("gh auth login --hostname github.com --git-protocol https --web && gh auth setup-git"
            " (verify: gh auth status)")
NETWORK_FIX = ("none on this Mac if GitHub/network is down (check: gh api rate_limit; "
               "https://www.githubstatus.com)")

_AUTH_PATTERNS = (
    r"\bHTTP 401\b",
    r"\b401 Unauthorized\b",
    r"bad credentials",
    r"authentication failed",
    r"gh auth login",
    r"not logged in",
    r"invalid username or password",
    r"requires authentication",
    r"could not read username",
    r"terminal prompts disabled",
    r"permission denied \(publickey\)",
    r"token (?:has )?expired",
    r"\b(?:invalid|expired|revoked) (?:oauth )?token\b",
    r"the token in \S+ is (?:invalid|expired)",
)
_NETWORK_PATTERNS = (
    r"could not resolve host",
    r"failed to connect to",
    r"connection (?:timed out|refused|reset)",
    r"operation timed out",
    r"network is (?:unreachable|down)",
    r"no route to host",
    r"error connecting to",
    r"tls handshake timeout",
    r"i/o timeout",
    r"no such host",
    r"ssh: connect to host",
    r"temporary failure in name resolution",
    r"\bHTTP 5\d\d\b",
    r"\b50[234] (?:bad gateway|service unavailable|gateway time-?out)\b",
    r"\bserver error\b",
    r"(?:api|secondary) rate limit exceeded",
)
AUTH_RE = re.compile("|".join(_AUTH_PATTERNS), re.I)
NETWORK_RE = re.compile("|".join(_NETWORK_PATTERNS), re.I)

# Redaction: GitHub tokens, credentials in URLs, Authorization headers, key=value secrets.
_REDACT = (
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})\b"), "[REDACTED]"),
    (re.compile(r"(https?://)[^/\s:@]+(?::[^/\s@]*)?@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)\b(authorization\s*:\s*)(?:bearer|token|basic)?\s*\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b((?:gh_|github_)?token\s*[=:]\s*)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(password\s*[=:]\s*)\S+"), r"\1[REDACTED]"),
)
MAX_REASON = 300


def scrub(text: str) -> str:
    """Strip secrets, keeping the text's layout (for log files)."""
    s = text or ""
    for rx, repl in _REDACT:
        s = rx.sub(repl, s)
    return s


def redact(text: str, limit: int = MAX_REASON) -> str:
    """Strip secrets and collapse whitespace; never returns more than ``limit`` chars."""
    s = " ".join(scrub(text).split())
    return s[:limit]


def classify(text: str) -> Optional[str]:
    """``"auth"`` / ``"network"`` when ``text`` (gh/git stderr+stdout) is an external outage, else None.

    Auth wins over network.  Anything else (non-fast-forward, 404, merge conflict, a refusal by our
    own gates) is not an outage and stays a normal failure.
    """
    if not text:
        return None
    if AUTH_RE.search(text):
        return "auth"
    if NETWORK_RE.search(text):
        return "network"
    return None


def fix_hint(kind: Optional[str]) -> str:
    return AUTH_FIX if kind == "auth" else NETWORK_FIX


# --------------------------------------------------------------------------------------------
# Outage state
# --------------------------------------------------------------------------------------------
def status_path(jobs_dir: str) -> str:
    return os.path.join(jobs_dir, STATUS_FILENAME)


@contextmanager
def _locked(jobs_dir: str) -> Iterator[None]:
    os.makedirs(jobs_dir, exist_ok=True)
    with open(os.path.join(jobs_dir, LOCK_FILENAME), "a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def read_status(jobs_dir: str) -> Dict[str, Any]:
    try:
        with open(status_path(jobs_dir), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_status(jobs_dir: str, d: Dict[str, Any]) -> None:
    p = status_path(jobs_dir)
    tmp = f"{p}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, p)


def is_down(jobs_dir: str, now: Optional[float] = None, stale_s: float = STALE_DOWN_S) -> bool:
    """True while a fresh (``last_seen`` within ``stale_s``) outage is recorded."""
    d = read_status(jobs_dir)
    if d.get("state") != "down":
        return False
    now = time.time() if now is None else now
    try:
        return now - float(d.get("last_seen", 0)) <= stale_s
    except (TypeError, ValueError):
        return False


Reporter = Callable[[str, str, str], None]


def default_reporter(card: str, event: str, summary: str) -> None:
    """factory-report.sh (same lookup as the orchestrator's send_report); errors are swallowed."""
    report_bin = os.path.expanduser("~/.hermes/bin/factory-report.sh")
    if not os.path.exists(report_bin):
        report_bin = "factory-report.sh"
    try:
        subprocess.run([report_bin, card, event, summary], capture_output=True, text=True,
                       check=False, timeout=120)
    except Exception:  # noqa: BLE001 - reporting must never break the caller
        pass


def outage_summary(kind: Optional[str], reason: str, pending: int) -> str:
    """The single needs-action text.  Starts with "github unavailable" (autonomy policy pings it as
    queue_stalled, factory/autonomy_policy.py) and names the exact fix."""
    what = "gh/git auth failure" if kind == "auth" else "GitHub/network unreachable"
    return (f"github unavailable ({kind or 'unknown'}): {what}: {redact(reason, 200)}. "
            f"Local building continues; {pending} card(s) pending publish. "
            f"Fix: {fix_hint(kind)}. The publish retrier (factory-publish-retry cron) then pushes, "
            f"opens PRs and merges pending cards in queue order.")


def _count_pending(jobs_dir: str) -> int:
    try:
        return sum(1 for n in os.listdir(jobs_dir) if n.endswith(".pending-publish"))
    except OSError:
        return 0


def note_outage(jobs_dir: str, kind: Optional[str], reason: str, source: str,
                report: Optional[Reporter] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """Record that GitHub is unavailable; ping once per outage.  Returns the new record."""
    now = time.time() if now is None else now
    report = report or default_reporter
    send = None
    with _locked(jobs_dir):
        d = read_status(jobs_dir)
        if d.get("state") != "down":
            d = {"state": "down", "outage": int(d.get("outage", 0) or 0) + 1, "since": now,
                 "since_iso": time.strftime("%F %T", time.localtime(now)), "notified": False}
        d.update({"kind": kind or d.get("kind") or "unknown", "reason": redact(reason),
                  "source": source, "last_seen": now,
                  "last_seen_iso": time.strftime("%F %T", time.localtime(now))})
        if not d.get("notified"):
            d["notified"] = True
            d["notified_iso"] = time.strftime("%F %T", time.localtime(now))
            send = outage_summary(d["kind"], d["reason"], _count_pending(jobs_dir))
        _write_status(jobs_dir, d)
    if send:
        report("factory", "needs-action", send)
    return d


def note_up(jobs_dir: str, report: Optional[Reporter] = None, now: Optional[float] = None) -> bool:
    """Record GitHub as reachable.  Returns True when this ended an outage (logged, not pinged)."""
    now = time.time() if now is None else now
    ended = None
    with _locked(jobs_dir):
        d = read_status(jobs_dir)
        was_down = d.get("state") == "down"
        if was_down:
            ended = d
        d = {"state": "up", "outage": int(d.get("outage", 0) or 0), "last_ok": now,
             "last_ok_iso": time.strftime("%F %T", time.localtime(now))}
        if ended:
            d["last_outage"] = {k: ended.get(k) for k in ("kind", "since_iso", "reason")}
            d["last_outage"]["ended_iso"] = d["last_ok_iso"]
        _write_status(jobs_dir, d)
    if ended:
        (report or default_reporter)(
            "factory", "github-up",
            f"github reachable again after {ended.get('kind', 'unknown')} outage since "
            f"{ended.get('since_iso', '?')}; publishing {_count_pending(jobs_dir)} pending card(s)")
    return bool(ended)


def read_text(paths: List[str]) -> str:
    out = []
    for p in paths:
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                out.append(f.read())
        except OSError:
            pass
    return "\n".join(out)
