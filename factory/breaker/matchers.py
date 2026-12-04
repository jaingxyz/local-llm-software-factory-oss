"""Error-signature matchers for quota/rate-limit and out-of-memory detection.

Covers claude (Anthropic API + Claude Code CLI), grok (xAI), antigravity/agy
(Google, RESOURCE_EXHAUSTED) and local qwen (Rapid-MLX / OpenAI-compatible 429).
Quota/rate-limit signatures classify as "quota"; local model out-of-memory
crashes (Rapid-MLX / Metal, strands EventLoopException) classify as "oom"
(factory-43b, docs/oom-guard.md). Both trip the breaker at once; everything
else is an "infra" failure (counted toward N=3) or a card-level failure (never trips).
"""
import datetime
import math
import re
from typing import Optional, Dict

QUOTA_PATTERNS = [
    re.compile(r"usage limit", re.IGNORECASE),                 # Claude Code / Anthropic
    re.compile(r"rate[ _-]?limit", re.IGNORECASE),             # generic, rate_limit_exceeded
    re.compile(r"rateLimitExceeded", re.IGNORECASE),           # Google APIs
    re.compile(r"too many requests", re.IGNORECASE),
    re.compile(r"quota exceeded", re.IGNORECASE),
    re.compile(r"exceeded (your|the) .*quota", re.IGNORECASE),
    re.compile(r"\b(?:insufficient|out of|exhausted)\s+quota\b", re.IGNORECASE),
    re.compile(r"\bquota\s+(?:limit|error|failure|exceeded|exhausted)\b", re.IGNORECASE),
    re.compile(r"resource[ _-]?(?:(?:has|is|was)\s+been\s+)?exhausted", re.IGNORECASE),     # Gemini / Antigravity / gRPC
    re.compile(r"billing information", re.IGNORECASE),         # Anthropic billing block
    re.compile(r"credit balance is too low", re.IGNORECASE),   # Anthropic API
    re.compile(r"\b\d+-hour limit reached", re.IGNORECASE),    # Claude Code "5-hour limit reached"
    # A bare "429" (e.g. "line 429", "429 passed", compiler/traceback output) is NOT enough:
    # require an HTTP/status/error context next to it.
    re.compile(r"(?:https?|status(?:[ _-]?code)?|error[ _-]?code|client\s*error)[^\n\d]{0,12}(?<!\bline\s)\b429\b", re.IGNORECASE),
    re.compile(r"(?<!\bline\s)\b429\b[^\n\d]{0,12}(?:status|client\s+error|too many|resource[ _-]?exhausted)", re.IGNORECASE),
    re.compile(r"(?<!\bline\s)\b429\b\s+(?:client\s+)?error\b", re.IGNORECASE),
    re.compile(r"\berror\s*[:=]?\s*429\b", re.IGNORECASE),
    re.compile(r'["\']code["\']\s*:\s*429\b', re.IGNORECASE),
    re.compile(r'\bcode\s*:\s*429\b', re.IGNORECASE),
]

# Local model OOM (factory-43b). Crash-shaped lines only: an exception repr, a Metal abort or an
# HTTP 5xx error body. A bare "ran out of memory" in prose ("round 1 ran out of memory itself")
# or a backtick-quoted / markdown-quoted line is not a crash and never matches (see matches_oom_error).
OOM_PATTERNS = [
    # MLX / strands / openai client: APIError('The model ran out of memory ...'),
    # "500 Internal Server Error: ... ran out of memory", "Error code: 500 - {... ran out of memory}".
    re.compile(r"(?:\b\w*(?:Error|Exception)\(\s*['\"]|\b5\d\d\s+Internal Server Error\b"
               r"|\b(?:Error code|status(?:[ _-]?code)?|HTTP(?:/[\d.]+)?)\s*[:=]?\s*5\d\d\b)"
               r"[^\n]*?\bran out of memory\b", re.IGNORECASE),
    # Metal command buffer OOM, as printed by the libc++abi abort / [METAL] error.
    re.compile(r"(?:\blibc\+\+abi\b|\[METAL\])[^\n]*\bkIOGPUCommandBufferCallbackErrorOutOfMemory\b"),
    # strands EventLoopException repr carrying an OOM message (same line).
    re.compile(r"\bEventLoopException\(\s*['\"][^\n]{0,300}?(?:out[ _-]?of[ _-]?memory|\bOOM\b)", re.IGNORECASE),
]
# Lines that quote rather than report: markdown quotes/lists/headings, or anything with a backtick.
_QUOTED_LINE = re.compile(r"^\s*(?:>|[-*+]\s|#)|`")

# Failure classes that open the breaker on the first occurrence.
TRIPPING_CLASSES = ("quota", "oom")

# ISO timestamp after a reset-ish keyword; captures optional fraction + zone.
RESET_TIME_PATTERN = re.compile(
    r"(?:reset(?:s|_time|_at)?|retry[_-]?after|x-ratelimit-reset)[\"':\s=]+"
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:?\d{2})?",
    re.IGNORECASE,
)
RETRY_AFTER_SECS = re.compile(r"retry[-_ ]?after[\"':\s=]+(\d+)\s*(?:s|sec|seconds)?\b", re.IGNORECASE)


def matches_quota_error(error_message: str, http_status: int = 0) -> bool:
    """True if the status or message indicates a quota / rate-limit error."""
    if http_status == 429:
        return True
    if not error_message:
        return False
    return any(p.search(error_message) for p in QUOTA_PATTERNS)


def matches_oom_error(error_message: str) -> bool:
    """True if the message carries a local model out-of-memory crash signature."""
    if not error_message:
        return False
    return any(p.search(line) for line in error_message.splitlines()
               if not _QUOTED_LINE.search(line) for p in OOM_PATTERNS)


def _iso_z(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(ts: str) -> Optional[datetime.datetime]:
    """Parse an ISO timestamp (Z or offset or naive=UTC) into an aware UTC datetime."""
    if not ts:
        return None
    try:
        s = ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def parse_reset_time(error_message: str = "",
                     headers: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Extract a known reset time as ISO-8601 UTC ('...Z'), or None.

    Headers (case-insensitive): x-ratelimit-reset (epoch seconds or ISO),
    anthropic-ratelimit-*-reset (ISO), retry-after (seconds).
    Message: 'reset: <ISO>' / 'retry_after: <ISO>' / 'retry-after: <secs>'.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    if headers:
        h = {k.lower(): str(v).strip() for k, v in headers.items()}
        cands = []
        for key in ["x-ratelimit-reset"] + [k for k in h if k.startswith("anthropic-ratelimit") and k.endswith("-reset")]:
            v = h.get(key)
            if not v:
                continue
            if v.isdigit():
                n = int(v)
                # Small numbers are seconds-until-reset (some providers), not epoch.
                dt = (now + datetime.timedelta(seconds=n)) if n < 10**9 else \
                    datetime.datetime.fromtimestamp(n, tz=datetime.timezone.utc)
            else:
                dt = parse_iso(v)
            if dt:
                cands.append(dt)
        if cands:
            return _iso_z(max(cands))     # latest reset wins
        v = h.get("retry-after", "")
        if v.isdigit():
            return _iso_z(now + datetime.timedelta(seconds=int(v)))
        if v:
            try:
                import email.utils
                dt = email.utils.parsedate_to_datetime(v)
                if dt:
                    return _iso_z(dt)
            except (TypeError, ValueError):
                pass
    if error_message:
        m = RESET_TIME_PATTERN.search(error_message)
        if m:
            dt = parse_iso(m.group(1) + (m.group(3) or "Z"))
            if dt:
                return _iso_z(dt)
        m = re.search(r"limit reached\|(\d{9,11})\b", error_message, re.IGNORECASE)
        if m:                         # Claude Code: "Claude AI usage limit reached|<epoch>"
            return _iso_z(datetime.datetime.fromtimestamp(int(m.group(1)), tz=datetime.timezone.utc))
        m = RETRY_AFTER_SECS.search(error_message)
        if m:
            return _iso_z(now + datetime.timedelta(seconds=int(m.group(1))))
    return None


def minutes_until(ts: str) -> Optional[int]:
    """Whole minutes (ceil, >=1) from now until ts; None if unparseable."""
    dt = parse_iso(ts)
    if dt is None:
        return None
    secs = (dt - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    return max(1, math.ceil(secs / 60.0))


def classify_error(text: str, http_status: int = 0) -> Optional[str]:
    """'oom' for out-of-memory crashes, 'quota' for quota/rate-limit signatures, else None.

    OOM wins when both appear: the engine crashed, a quota line nearby is incidental.
    """
    if matches_oom_error(text):
        return "oom"
    return "quota" if matches_quota_error(text, http_status) else None
