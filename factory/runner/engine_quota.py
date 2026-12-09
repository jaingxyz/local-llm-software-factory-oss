"""Claude quota window (factory-85, docs/engine-fallback.md "Claude quota window").

One shared state file tells every factory job whether Claude's subscription quota is out:

    $HERMES_HOME/state/engines/claude-quota.json      (HERMES_HOME defaults to ~/.hermes)
    {"status": "available"|"exhausted", "until": "<ISO, America/Los_Angeles offset>",
     "source": "detected"|"operator", "reason": "...", "set_at": "...", ...}

It lives under the Hermes home, NOT under FACTORY_DATA_ROOT: factory-job.sh points FACTORY_DATA_ROOT
at each card's worktree, so a repo-relative file would be per-card and the operator CLI would write a
file no job reads. FACTORY_CLAUDE_QUOTA_FILE overrides the path (tests).

While the window is active (status exhausted and now < until):
  * reviewer/build/fix claude -> agy only when escalation_engine is agy (opt-in) and the card is class O;
    otherwise the card waits (no agy, no Claude call) until the window ends.
After ``until`` the window is over by itself; the next Claude call is the (cheap, single) re-probe:
success clears the file, another usage-limit error records a new window (parsed reset, else +1h).

CLI (python -m factory.runner.engine_quota ...):
  set-exhausted --until 23:00|11pm|+90m|<ISO> [--reason TEXT]    operator sets the window
  clear                                                          Claude is back
  status                                                         JSON state + active flag
  route --engine E --use review|build|fix --card C [--tasks-dir T] [--round N] [--log-decision]
        prints E, "agy <until>" or "wait <until>"
  observe --output FILE --rc N --kind review|build [--after-marker M]
        detection hook after every claude -p call
  rereview enqueue|list|run ...                                  Claude re-review of agy-approved PRs
  merge-ok --status-file F --review-file F --card C --tasks-dir T
        rc 0 iff an agy quota-window APPROVE is mergeable (class O only)
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

PT = "America/Los_Angeles"
DEFAULT_WINDOW = dt.timedelta(hours=1)
AGY_QUOTA_ROUTE = "hermes-cron-agy-quota-window"
QUOTA_MARK = "reviewed by agy (Claude quota out)"
REREVIEW_MAX_PER_RUN = 3

# Claude Code usage-limit lines not covered by factory/breaker/matchers.py QUOTA_PATTERNS.
_CLAUDE_LIMIT_RE = re.compile(
    r"you'?ve (?:hit|reached) your (?:usage )?limit|limit will reset|"
    r"\b(?:weekly|session|opus|sonnet) limit reached|rate_limit_error",
    re.IGNORECASE,
)
_VERDICT_RE = re.compile(r"^[*_ #]*VERDICT[*_ ]*:?[*_ ]*(APPROVE|CHANGES REQUESTED)", re.IGNORECASE | re.MULTILINE)
# "Claude AI usage limit reached|1732252800"
_EPOCH_RE = re.compile(r"limit reached\s*\|\s*(\d{9,11})\b", re.IGNORECASE)
# "resets 11pm", "reset at 11:30 pm (America/Los_Angeles)", "resets Nov 24, 9am"
_CLOCK_RE = re.compile(
    r"\bresets?(?:\s+at)?\s+(?:(?P<mon>[A-Z][a-z]{2})[a-z]*\s+(?P<day>\d{1,2}),?\s+(?:at\s+)?)?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap]\.?m\.?)"
    r"(?:\s*\((?P<tz>[A-Za-z_]+/[A-Za-z_/]+)\))?",
    re.IGNORECASE,
)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _tz(name: str = PT):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo(PT)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso_pt(t: dt.datetime) -> str:
    return t.astimezone(_tz()).isoformat(timespec="seconds")


def _parse_iso(s: str) -> Optional[dt.datetime]:
    """ISO with Z/offset; naive means Pacific time."""
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=_tz())
    return t.astimezone(dt.timezone.utc)


# --- paths / state ---------------------------------------------------------------------------

def hermes_home() -> str:
    return os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")


def state_path() -> str:
    return os.environ.get("FACTORY_CLAUDE_QUOTA_FILE") or os.path.join(
        hermes_home(), "state", "engines", "claude-quota.json")


def rereview_path() -> str:
    return os.path.join(os.path.dirname(state_path()), "claude-rereview.jsonl")


def read_state(path: Optional[str] = None) -> Dict[str, Any]:
    try:
        with open(path or state_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(state: Dict[str, Any], path: Optional[str] = None) -> None:
    p = path or state_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = f"{p}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        f.write("\n")
    os.replace(tmp, p)


def active_until(now: Optional[dt.datetime] = None, path: Optional[str] = None) -> Optional[dt.datetime]:
    """End of the active window, or None when Claude counts as available (incl. expired windows)."""
    st = read_state(path)
    if st.get("status") != "exhausted":
        return None
    until = _parse_iso(st.get("until") or "")
    if until is None:  # malformed file: fail open to Claude (the old behaviour), never stuck on agy
        return None
    return until if (now or _now()) < until else None


def is_exhausted(now: Optional[dt.datetime] = None, path: Optional[str] = None) -> bool:
    return active_until(now, path) is not None


def set_exhausted(until: dt.datetime, source: str, reason: str = "",
                  now: Optional[dt.datetime] = None, path: Optional[str] = None) -> Dict[str, Any]:
    now = now or _now()
    st = {"status": "exhausted", "until": _iso_pt(until), "source": source,
          "reason": reason[:300], "set_at": _iso_pt(now)}
    _write_state(st, path)
    return st


def clear(source: str = "operator", now: Optional[dt.datetime] = None,
          path: Optional[str] = None) -> Dict[str, Any]:
    prev = read_state(path)
    st = {"status": "available", "until": None, "source": source, "cleared_at": _iso_pt(now or _now())}
    if prev.get("status") == "exhausted":
        st["previous"] = {k: prev.get(k) for k in ("until", "source", "reason", "set_at")}
    _write_state(st, path)
    return st


def parse_until(text: str, now: Optional[dt.datetime] = None) -> dt.datetime:
    """Operator --until: HH:MM / 11pm / 11:30pm (next such time in PT), +90m / +2h, or ISO (naive = PT).

    Raises ValueError for anything else or for a time that is not in the future.
    """
    now = now or _now()
    s = (text or "").strip().lower()
    m = re.fullmatch(r"\+(\d+)\s*([mh])", s)
    if m:
        n = int(m.group(1))
        out = now + (dt.timedelta(minutes=n) if m.group(2) == "m" else dt.timedelta(hours=n))
    else:
        m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*([ap]m)?", s)
        if m and (m.group(2) is not None or m.group(3)):
            h, mi = int(m.group(1)), int(m.group(2) or 0)
            if m.group(3):
                if not 1 <= h <= 12:
                    raise ValueError(f"bad hour in --until {text!r}")
                h = h % 12 + (12 if m.group(3) == "pm" else 0)
            if h > 23 or mi > 59:
                raise ValueError(f"bad time in --until {text!r}")
            out = _next_clock(now, h, mi, _tz())
        else:
            out = _parse_iso(text)
            if out is None:
                raise ValueError(f"unrecognised --until {text!r} (use 23:00, 11pm, +90m or an ISO time)")
    if out <= now:
        raise ValueError(f"--until {text!r} is not in the future")
    return out


def _next_clock(now: dt.datetime, h: int, mi: int, tz) -> dt.datetime:
    local = now.astimezone(tz)
    cand = local.replace(hour=h, minute=mi, second=0, microsecond=0)
    if cand <= local:
        cand = (local + dt.timedelta(days=1)).replace(hour=h, minute=mi, second=0, microsecond=0)
    return cand.astimezone(dt.timezone.utc)


# --- detection -------------------------------------------------------------------------------

def is_quota_error(text: str) -> bool:
    """Usage/rate-limit signature. Auth failures (not logged in, invalid api key) are NOT quota."""
    if not text:
        return False
    from factory.breaker.matchers import matches_quota_error
    return matches_quota_error(text) or bool(_CLAUDE_LIMIT_RE.search(text))


def parse_reset(text: str, now: Optional[dt.datetime] = None) -> Optional[dt.datetime]:
    """Reset time named in a usage-limit message, or None."""
    now = now or _now()
    if not text:
        return None
    m = _EPOCH_RE.search(text)
    if m:
        return dt.datetime.fromtimestamp(int(m.group(1)), tz=dt.timezone.utc)
    m = _CLOCK_RE.search(text)
    if m:
        tz = _tz(m.group("tz") or PT)
        h = int(m.group("h")) % 12 + (12 if m.group("ap").lower().startswith("p") else 0)
        mi = int(m.group("m") or 0)
        if m.group("mon") and m.group("mon").lower()[:3] in _MONTHS:
            local = now.astimezone(tz)
            try:
                cand = local.replace(month=_MONTHS[m.group("mon").lower()[:3]], day=int(m.group("day")),
                                     hour=h, minute=mi, second=0, microsecond=0)
            except ValueError:
                cand = None
            if cand is not None:
                if cand <= local:
                    cand = cand.replace(year=cand.year + 1)
                return cand.astimezone(dt.timezone.utc)
        return _next_clock(now, h, mi, tz)
    from factory.breaker.matchers import parse_reset_time
    iso = parse_reset_time(text)
    return _parse_iso(iso) if iso else None


def _tail_after(text: str, marker: str = "", max_chars: int = 8000) -> str:
    if marker and marker in text:
        text = text[text.rindex(marker):]
    return text[-max_chars:]


BUILD_TAIL_LINES = 15


def build_tail(text: str, max_lines: int = BUILD_TAIL_LINES) -> str:
    """The last lines a failed claude build printed before ``ENGINE EXIT``. The CLI's usage-limit error
    is its final output, so a quota hit shows here; rate-limit talk earlier in the session does not."""
    lines = (text or "").splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("ENGINE EXIT"):
            lines = lines[:i]
            break
    lines = [ln for ln in lines if ln.strip() and not ln.startswith(("SCOPE ", "SCOPEDENIED"))]
    return "\n".join(lines[-max_lines:])


def observe(output: str, rc: int, kind: str, now: Optional[dt.datetime] = None,
            path: Optional[str] = None) -> str:
    """Detection hook after a claude -p call. Returns 'cleared', 'exhausted until=...' or 'noop'.

    success = a VERDICT line (review) or rc 0 (build). Quota signatures count only on a failed call,
    so a review that merely talks about rate limits never opens a window.
    """
    now = now or _now()
    ok = bool(_VERDICT_RE.search(output or "")) if kind == "review" else rc == 0
    if kind == "build" and not ok:
        output = build_tail(output)
    if ok:
        if read_state(path).get("status") == "exhausted":
            clear("claude-success", now, path)
            return "cleared"
        return "noop"
    if not is_quota_error(output):
        return "noop"
    reset = parse_reset(output, now)
    until = reset if reset and reset > now else now + DEFAULT_WINDOW
    cur = active_until(now, path)
    if cur and cur > until:
        until = cur
    line = next((ln.strip() for ln in (output or "").splitlines() if is_quota_error(ln)), "")
    set_exhausted(until, "detected", f"claude {kind} rc={rc}: {line}", now, path)
    return f"exhausted until={_iso_pt(until)} ({'parsed reset' if reset and reset > now else 'default +1h'})"


# --- routing ---------------------------------------------------------------------------------

def card_is_class_p(card: str, tasks_dir: Optional[str], worktree: Optional[str] = None) -> bool:
    """Class P per the task file or config/repos.yaml. A missing task file is NOT proof of class O
    here: without it we cannot tell, so the card waits (fail closed)."""
    if not tasks_dir or not os.path.isfile(os.path.join(tasks_dir, f"{card}.md")):
        return True
    from factory.runner.auto_recovery import _is_class_p, read_card_policy
    return read_card_policy(card, tasks_dir).data_class == "P" or _is_class_p(card, worktree)


def agy_refused(card: str, tasks_dir: Optional[str], worktree: Optional[str] = None) -> Optional[str]:
    """Why the quota window may NOT swap this card to agy, or None when it may.

    Same rules as the reactive agy fallback (docs/engine-fallback.md): class P (or unknown class)
    never goes to agy, and an explicit ``Engine allowlist:`` must name agy. This does not
    consult escalation_engine; use may_swap_to_agy() before *starting* a new agy run.
    """
    if card_is_class_p(card, tasks_dir, worktree):
        return "class P (or unknown class)"
    from factory.runner.auto_recovery import read_card_policy
    allow = read_card_policy(card, tasks_dir).allowlist
    if allow is not None and "agy" not in allow:
        return "agy not in Engine allowlist"
    return None


def may_swap_to_agy(card: str, tasks_dir: Optional[str], worktree: Optional[str] = None,
                    flags_path: Optional[str] = None) -> Optional[str]:
    """Why a live quota-window or no-verdict path must not start agy, or None if allowed.

    Refuses when escalation_engine is not agy (the default), then applies agy_refused().
    """
    from factory.s0.escalation import escalation_target
    if escalation_target(flags_path) != "agy":
        return "escalation_engine is not agy"
    return agy_refused(card, tasks_dir, worktree)


def route(engine: str, card: str, tasks_dir: Optional[str], worktree: Optional[str] = None,
          now: Optional[dt.datetime] = None, path: Optional[str] = None,
          flags_path: Optional[str] = None) -> str:
    """engine unchanged, 'agy <until>' (opt-in, class O, agy allowlisted) or 'wait <until>'."""
    if engine != "claude":
        return engine
    until = active_until(now, path)
    if until is None:
        return engine
    return f"{'wait' if may_swap_to_agy(card, tasks_dir, worktree, flags_path) else 'agy'} {_iso_pt(until)}"


def log_decision(row_type: str, card: str, rnd: int, use: str, frm: str, to: str, reason: str) -> None:
    try:
        from factory.learn.decisions import DecisionStore
        DecisionStore(state_dir=os.environ.get("FACTORY_LEARN_STATE_DIR"))._append({
            "row_type": row_type, "card": card, "round": rnd, "use": use,
            "from_engine" if row_type == "engine_fallback" else "from_reviewer": frm,
            "to_engine" if row_type == "engine_fallback" else "to_reviewer": to,
            "reason": reason, "outcome": "quota-window", "ts": time.time()})
    except Exception:
        pass


# --- merge exception (factory-71 gate) -------------------------------------------------------

def merge_ok(status_line: str, review_text: str, card: str, tasks_dir: Optional[str]) -> Tuple[bool, str]:
    toks = f" {status_line.strip()} "
    if f" review_route={AGY_QUOTA_ROUTE} " not in toks:
        return False, "not an agy quota-window review"
    if " verdict=APPROVE " not in toks:
        return False, "verdict not APPROVE"
    if QUOTA_MARK not in (review_text or ""):
        return False, f"review file lacks '{QUOTA_MARK}'"
    why = agy_refused(card, tasks_dir)
    if why:
        return False, f"{why}: agy review never merges"
    return True, "agy APPROVE during Claude quota window (class O); Claude re-review queued"


# --- Claude re-review queue ------------------------------------------------------------------

def _read_jsonl(path: str) -> List[Dict[str, Any]]:
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                try:
                    rows.append(json.loads(ln))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows


def _write_jsonl(path: str, rows: List[Dict[str, Any]]) -> None:
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    os.replace(tmp, path)


class _Lock:
    def __init__(self, path: str, blocking: bool = True):
        self.path, self.blocking, self.fd = path + ".lock", blocking, None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fd = open(self.path, "w")
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB))
        except OSError:
            self.fd.close()
            self.fd = None
        return self.fd is not None

    def __exit__(self, *a):
        if self.fd:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            self.fd.close()


def rereview_enqueue(card: str, rnd: int, pr: str, until: str = "", path: Optional[str] = None,
                     now: Optional[dt.datetime] = None) -> bool:
    """Queue a read-only Claude re-review of an agy-approved PR. De-duped per (card, round)."""
    p = path or rereview_path()
    with _Lock(p):
        rows = _read_jsonl(p)
        if any(r.get("card") == card and r.get("round") == rnd for r in rows):
            return False
        rows.append({"card": card, "round": rnd, "pr": pr or "", "reviewed_by": "agy",
                     "quota_until": until, "status": "pending", "queued_at": _iso_pt(now or _now())})
        os.makedirs(os.path.dirname(p), exist_ok=True)
        _write_jsonl(p, rows)
    return True


def rereview_pending(path: Optional[str] = None) -> List[Dict[str, Any]]:
    return [r for r in _read_jsonl(path or rereview_path()) if r.get("status") == "pending"]


def _rereview_update(card: str, rnd: int, path: str, **fields) -> None:
    with _Lock(path):
        rows = _read_jsonl(path)
        for r in rows:
            if r.get("card") == card and r.get("round") == rnd:
                r.update(fields)
        _write_jsonl(path, rows)


def blocking_findings(review: str) -> List[str]:
    return [ln.strip() for ln in (review or "").splitlines()
            if re.search(r"\bBLOCKING\b", ln) and not re.search(r"\bno BLOCKING\b|BLOCKING/MAJOR", ln, re.I)]


def _header_field(head: str, name: str) -> Optional[str]:
    m = re.search(rf"\b{name}:\s*([^.\n]+?)\s*(?:\.|\n|$)", head, re.IGNORECASE)
    return m.group(1).strip() if m else None


def fix_card_header(card: str, tasks_dir: Optional[str]) -> str:
    """Policy header for a re-review fix card, copied from the original card so the fix card never gets a
    wider engine set (or other repo/reviewer/builder) than the card it fixes. Missing original => the
    narrowest safe default (claude, strands; no agy)."""
    head = ""
    if tasks_dir:
        try:
            with open(os.path.join(tasks_dir, f"{card}.md"), encoding="utf-8", errors="ignore") as f:
                head = "".join(f.readlines()[:30])
        except OSError:
            head = ""
    from factory.runner.auto_recovery import read_card_policy
    pol = read_card_policy(card, tasks_dir) if head else None
    repo = _header_field(head, "Repo") or "local-llm-software-factory"
    dclass = pol.data_class if pol else "O"
    allow = ", ".join(pol.allowlist) if pol and pol.allowlist else ("" if head else "claude, strands")
    reviewer = _header_field(head, "Reviewer") or "claude"
    builder = _header_field(head, "Builder") or "strands"
    return (f"Repo: {repo}. Data class: {dclass}. " + (f"Engine allowlist: {allow}. " if allow else "")
            + f"Reviewer: {reviewer}. Builder: {builder}. Base: main. Round cap: 3. Auto-merge on approval.\n")


def fix_card_text(entry: Dict[str, Any], findings: List[str], review_file: str,
                  tasks_dir: Optional[str] = None) -> str:
    card, rnd, pr = entry["card"], entry["round"], entry.get("pr") or "(no PR url)"
    return (f"# {card}-rereview-fix — fix BLOCKING findings from the post-window Claude re-review of {card}\n"
            + fix_card_header(card, tasks_dir) +
            "$0 beyond existing subscriptions. Never force-push. Never push to main directly or use --no-verify.\n\n"
            "## Context\n"
            f"{card} r{rnd} ({pr}) was approved and merged on an agy review while Claude's quota was out "
            f"(factory-85). The follow-up Claude re-review found BLOCKING issues (full review: {review_file}).\n\n"
            "## Scope\nFix each BLOCKING finding below and add tests:\n"
            + "".join(f"- {f}\n" for f in findings) +
            "\n## Out of scope\nAnything not named above.\n")


def _default_runner(cmd: List[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def rereview_run(jobs_dir: str, tasks_dir: str, max_items: int = REREVIEW_MAX_PER_RUN,
                 runner: Callable[..., Any] = _default_runner, path: Optional[str] = None,
                 now: Optional[dt.datetime] = None) -> List[str]:
    """Drain pending re-reviews once Claude is back. Read-only claude -p per PR; findings posted as a PR
    comment; any BLOCKING writes a fix card (tasks/<card>-rereview-fix.md, never overwritten) and reports
    needs-action. A quota error stops the drain and records a new window. Single runner (flock)."""
    p = path or rereview_path()
    out: List[str] = []
    if is_exhausted(now):
        return ["claude quota window active; re-reviews wait"]
    with _Lock(p + ".run", blocking=False) as got:
        if not got:
            return ["another re-review run holds the lock"]
        for e in rereview_pending(p)[:max_items]:
            card, rnd, pr = e["card"], int(e["round"]), e.get("pr") or ""
            base = os.path.join(jobs_dir, f"{card}.r{rnd}.claude-rereview")
            diff_ref = f"git diff/log of branch card/{card} vs main"
            if pr:
                d = runner(["gh", "pr", "diff", pr])
                if getattr(d, "returncode", 1) == 0:
                    with open(base + ".diff", "w", encoding="utf-8") as f:
                        f.write(d.stdout or "")
                    diff_ref = f"the merged GitHub PR {pr}; its diff is saved at {base}.diff"
            prompt = (f"READ-ONLY follow-up code review. {card} r{rnd} was approved by agy and merged while "
                      f"Claude's quota was out (factory-85). Re-review {diff_ref} against the card spec in "
                      f"{os.path.join(tasks_dir, card + '.md')}. Do not edit, create or delete files; do not commit. "
                      "Structure the review in two parts: (1) Spec and correctness — does the change meet the card's spec and is it correct? "
                      "(2) Code quality and tests — do the tests fit the change, test at clearly named seams, "
                      "and avoid depending on the job's environment (for example env vars like FACTORY_CLAUDE_AUTH leaking into tests). "
                      "Report only real, evidenced issues; each finding must point at a file:line or a concrete failing behavior. "
                      "Style nitpicks and speculative suggestions do not block approval — list them as optional notes at most, never as BLOCKING or MAJOR. "
                      "Produce a summary, the two parts above, and numbered findings with severity (BLOCKING/MAJOR/MINOR) and file:line, "
                      "final line exactly VERDICT: APPROVE or VERDICT: CHANGES REQUESTED.")
            r = runner(["claude", "-p", prompt, "--setting-sources", "user", "--strict-mcp-config",
                        "--allowedTools", "Read,Grep,Glob,Bash(git show:*),Bash(git log:*),Bash(git diff:*),Bash(cat:*)",
                        "--disallowedTools", "Edit,Write,NotebookEdit,Bash(git commit:*),Bash(git push:*),Bash(rm:*)",
                        "--add-dir", jobs_dir])
            text = (getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")
            with open(base + ".md", "w", encoding="utf-8") as f:
                f.write(text)
            obs = observe(text, getattr(r, "returncode", 1), "review", now, None)
            m = _VERDICT_RE.findall(text)
            if not m:
                out.append(f"{card} r{rnd}: no verdict ({obs}); left pending")
                if obs.startswith("exhausted"):
                    break
                continue
            verdict = m[-1].upper()
            if pr:
                body = base + ".comment.md"
                with open(body, "w", encoding="utf-8") as f:
                    f.write(f"**Claude follow-up re-review (factory-85; r{rnd} was {QUOTA_MARK}) — "
                            f"verdict: {verdict}**\n\n{text}")
                runner(["gh", "pr", "comment", pr, "--body-file", body])
            blocking = blocking_findings(text)
            fields: Dict[str, Any] = {"status": "done", "verdict": verdict, "review": base + ".md",
                                      "reviewed_at": _iso_pt(now or _now()), "blocking": len(blocking)}
            if blocking:
                fc = os.path.join(tasks_dir, f"{card}-rereview-fix.md")
                if not os.path.exists(fc):
                    with open(fc, "w", encoding="utf-8") as f:
                        f.write(fix_card_text(e, blocking, base + ".md", tasks_dir))
                fields["fix_card"] = os.path.basename(fc)[:-3]
                rep = os.path.join(hermes_home(), "bin", "factory-report.sh")
                runner([rep if os.path.exists(rep) else "factory-report.sh", card, "needs-action",
                        f"Claude re-review of agy-approved r{rnd} found {len(blocking)} BLOCKING; "
                        f"fix card {fields['fix_card']} written to tasks (queue it)"])
            _rereview_update(card, rnd, p, **fields)
            out.append(f"{card} r{rnd}: {verdict} blocking={len(blocking)}")
    return out


# --- CLI -------------------------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m factory.runner.engine_quota", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    se = sub.add_parser("set-exhausted")
    se.add_argument("--until", required=True)
    se.add_argument("--reason", default="operator")
    sub.add_parser("clear")
    sub.add_parser("status")
    ro = sub.add_parser("route")
    ro.add_argument("--engine", required=True)
    ro.add_argument("--use", choices=["review", "build", "fix"], required=True)
    ro.add_argument("--card", required=True)
    ro.add_argument("--tasks-dir")
    ro.add_argument("--worktree")
    ro.add_argument("--flags-path")
    ro.add_argument("--round", type=int, default=0)
    ro.add_argument("--log-decision", action="store_true")
    ob = sub.add_parser("observe")
    ob.add_argument("--output", required=True)
    ob.add_argument("--rc", type=int, default=1)
    ob.add_argument("--kind", choices=["review", "build"], required=True)
    ob.add_argument("--after-marker", default="")
    rr = sub.add_parser("rereview")
    rr.add_argument("action", choices=["enqueue", "list", "run"])
    rr.add_argument("--card")
    rr.add_argument("--round", type=int, default=0)
    rr.add_argument("--pr", default="")
    rr.add_argument("--until", default="")
    rr.add_argument("--jobs-dir", default=os.path.join(hermes_home(), "handoffs", "jobs"))
    rr.add_argument("--tasks-dir", default=os.path.join(hermes_home(), "handoffs", "tasks"))
    rr.add_argument("--max", type=int, default=REREVIEW_MAX_PER_RUN)
    mo = sub.add_parser("merge-ok")
    mo.add_argument("--status-file", required=True)
    mo.add_argument("--review-file", required=True)
    mo.add_argument("--card", required=True)
    mo.add_argument("--tasks-dir", required=True)
    return p


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def main(argv: Optional[List[str]] = None) -> int:
    try:
        a = _parser().parse_args(argv)
    except SystemExit as e:  # argparse error/--help: never report success for a bad call
        return int(e.code or 0) if e.code in (0, None) else 2
    if a.cmd == "set-exhausted":
        try:
            until = parse_until(a.until)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        st = set_exhausted(until, "operator", a.reason)
        print(f"claude quota: exhausted until {st['until']} (source=operator; file {state_path()})")
        return 0
    if a.cmd == "clear":
        clear("operator")
        print(f"claude quota: available (file {state_path()})")
        return 0
    if a.cmd == "status":
        until = active_until()
        st = read_state()
        print(json.dumps({"file": state_path(), "active": until is not None,
                          "probe_pending": st.get("status") == "exhausted" and until is None,
                          "state": st, "rereview_pending": len(rereview_pending())}, indent=2))
        return 0
    if a.cmd == "route":
        flags_path = getattr(a, "flags_path", None)
        res = route(a.engine, a.card, a.tasks_dir, a.worktree, flags_path=flags_path)
        kind, _, until = res.partition(" ")
        # the job logs the review swap itself (log_reviewer_fallback); everything else is logged here
        if a.log_decision and res != a.engine and not (a.use == "review" and kind == "agy"):
            why_wait = may_swap_to_agy(a.card, a.tasks_dir, a.worktree, flags_path)
            log_decision("reviewer_fallback" if a.use == "review" else "engine_fallback", a.card, a.round,
                         a.use, a.engine, "agy" if kind == "agy" else "", f"Claude quota out until {until}"
                         + (f" ({why_wait}: card waits, no agy)" if kind == "wait"
                            else " (class O -> agy safe mode)"))
        print(res)
        return 0
    if a.cmd == "observe":
        res = observe(_tail_after(_read(a.output), a.after_marker), a.rc, a.kind)
        if res != "noop":
            print(f"CLAUDE QUOTA: {res}")
        return 0
    if a.cmd == "rereview":
        if a.action == "enqueue":
            if not a.card:
                print("error: --card required", file=sys.stderr)
                return 2
            print("queued" if rereview_enqueue(a.card, a.round, a.pr, a.until) else "already queued")
        elif a.action == "list":
            for r in rereview_pending():
                print(json.dumps(r))
        else:
            for ln in rereview_run(a.jobs_dir, a.tasks_dir, a.max):
                print(f"CLAUDE REREVIEW: {ln}")
        return 0
    if a.cmd == "merge-ok":
        status = _read(a.status_file).splitlines()
        ok, why = merge_ok(status[0] if status else "", _read(a.review_file), a.card, a.tasks_dir)
        print(why)
        return 0 if ok else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
