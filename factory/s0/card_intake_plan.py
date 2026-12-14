"""Card intake plan — flag + gather-and-log step (factory-133) plus the
read-only frontier calls (factory-134).

When the flag ``card_intake_plan`` is ``off`` this is a no-op.  When it is
``shadow`` or ``on`` it:

  - loads the card text from the tasks dir,
  - gathers lessons already used today from the learning-loop advisor
    (approved lessons injected via advice rows dated today),
  - reads the KB recall when the ``worker_kb`` reader is enabled,
  - reads the Hermes coding-learnings section of the engine-scope page,
  - runs the existing card size estimate,
  - asks the frontier model (Claude, the $0 Claude Pro path the factory
    already uses for review: native Claude first, then the secret-file
    fallback) to break the work down.  Local model never breaks cards down.
  - when a plan is passed in, asks Claude to grill it (challenges to
    assumptions, scope, what to verify, risks), and
  - appends one JSON line to ``state/intake-plan.jsonl`` naming the card, the
    flag value, the lessons used, the size estimate, the breakdown verdict
    (or skip reason) and the grill verdict (or skip reason).

The frontier calls are gated: if the kill switch is on, the Claude circuit
breaker is open, the frontier caller is missing, times out, or returns no
parseable verdict, the call is skipped and the log line says why — the card
is never treated as split and the plan is never treated as approved.

It never mutates the inbox queue, never holds or splits the parent card, and
never writes child files.  The revise-until-approved loop and any split
application live in factory-135.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from factory.flags import REPO_ROOT, get_flag
from factory.s0 import cardsize

FLAG_NAME = "card_intake_plan"
ALLOWED = ("off", "shadow", "on")
LOG_NAME = "intake-plan.jsonl"
CLAUDE_TIMEOUT_S = 120

_LEARNINGS_RE = re.compile(r"^\s*\*\s+(.+?)\s*$", re.M)
_SECTION_RE = re.compile(r"(Hermes coding launch\s*[—-]\s*learnings)", re.IGNORECASE)
_VERDICT_RE = re.compile(r"^\s*VERDICT:\s*(OK|SPLIT)\s*$")
_GRILL_RE = re.compile(r"^\s*VERDICT:\s*(APPROVE|CHANGES REQUESTED|NEEDS-LOCKS)\s*$")


def _flag_value(flags_path: Optional[str] = None) -> str:
    """Return the flag value; a missing key or a bad value reads as on."""
    return get_flag(FLAG_NAME, default="on", path=flags_path, allowed=ALLOWED)


def _read_card_text(card: str, tasks_dir: str) -> Optional[str]:
    path = os.path.join(tasks_dir, f"{card}.md")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except Exception:
        return None


def _lessons_used_today(state_dir: str, flags_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Approved lessons injected via advice rows dated today (UTC)."""
    from factory.learn.lessons import get_approved_lessons

    learn_dir = os.path.join(state_dir, "learn")
    lessons_path = os.path.join(learn_dir, "lessons.json")
    approved = {str(l.get("id", "")): l for l in get_approved_lessons(lessons_path) if l.get("text")}
    if not approved:
        return []

    decisions_path = os.path.join(learn_dir, "decisions.jsonl")
    today = datetime.now(timezone.utc).date().isoformat()
    used_ids: set = set()
    try:
        with open(decisions_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("row_type") != "advice":
                    continue
                ts = str(row.get("ts") or "")
                if not ts.startswith(today):
                    continue
                for lid in row.get("lesson_ids") or []:
                    if lid in approved:
                        used_ids.add(str(lid))
                texts = set(row.get("lessons") or [])
                for lid, lesson in approved.items():
                    if lesson.get("text") in texts:
                        used_ids.add(lid)
    except OSError:
        pass
    out = []
    for lid in used_ids:
        lesson = approved[lid]
        out.append({"id": lid, "text": lesson.get("text", ""), "theme": lesson.get("theme", "")})
    return out


def _kb_query(card: str, card_text: str) -> str:
    """Query KB recall on the card's title (falling back to the id)."""
    for line in card_text.splitlines():
        line = line.strip()
        m = re.match(r"^#\s+(.+)$", line)
        if m:
            return m.group(1).strip() or card
    for line in card_text.splitlines():
        if line.strip():
            return line.strip()
    return card


def _kb_recall(card: str, card_text: str, flags_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """KB recall when the worker_kb reader is enabled; empty otherwise."""
    if get_flag("worker_kb", default="off", path=flags_path, allowed=("off", "on")) != "on":
        return []
    try:
        from factory.kb.client import KBClient
        client = KBClient(engine="hermes", flags_path=flags_path)
        return client.recall(query=_kb_query(card, card_text))
    except Exception:
        return []


def _engine_scope_learnings(repo_root: str = REPO_ROOT) -> List[str]:
    """Full text of each bullet under the 'Hermes coding launch — learnings' section."""
    path = os.path.join(repo_root, "docs", "engine-scope.md")
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except Exception:
        return []
    m = _SECTION_RE.search(text)
    if not m:
        return []
    section = text[m.end():]
    # stop at the next top-level bullet/section (a line starting with '* *' at col 0)
    next_sec = re.search(r"\n\*\s+\*\*", section)
    if next_sec:
        section = section[: next_sec.start()]
    bullets: List[str] = []
    current: List[str] = []
    for line in section.splitlines():
        if re.match(r"^\s*\*\s+", line):
            if current:
                bullets.append(" ".join(current).strip())
            current = [re.sub(r"^\s*\*\s+", "", line).strip()]
        elif current and line.strip():
            current.append(line.strip())
    if current:
        bullets.append(" ".join(current).strip())
    return [b for b in bullets if b][:20]


# --- Frontier calls (factory-134) -------------------------------------------

_BREAKDOWN_PROMPT = """\
You are a card-breakdown reviewer for a local software factory.
Read the card text below and decide how the work should be broken down.

Rules:
- Your response MUST start with exactly one line: VERDICT: OK or VERDICT: SPLIT
- If VERDICT: SPLIT, follow the verdict line with the proposed child list.
  For each child give:
    ### <parent card id>-a   (then -b, -c, ... in order)
    Title: <one line>
    Order: <1, 2, 3, ...>
    Depends on: <child ids, or none>
    Scope: <bullet list>
    Tests: <bullet list>
- If VERDICT: OK, add at most one sentence of reasoning.

Card text:
---
"""

_GRILL_PROMPT = """\
You are a plan reviewer for a local software factory.
Read the card text, gathered lessons, size estimate and the proposed plan below.
Challenge the plan: assumptions, scope, what to verify, and risks.

Rules:
- Your response MUST start with exactly one line: VERDICT: APPROVE, VERDICT: CHANGES REQUESTED or VERDICT: NEEDS-LOCKS
- Follow the verdict line with your challenges (bullet list).
- The card's "Design decisions" section (repeated as LOCKED DECISIONS below when present) is authoritative. Do not re-open, weaken or re-litigate it. Challenge the plan only where it contradicts a locked decision or the card text, or is unsafe, unbounded or untestable within them.
- A point that is only an open decision the task file should lock (the plan cannot settle it alone) must not be sent back to the plan writer. List it under a final line `NEEDS-LOCKS:`.
- The NEEDS-LOCKS list must be complete in this one reply: list every open decision at once (never only the first few), merge duplicates, and number them. Give each one as:
    1. <question>
       Default: <the answer you recommend>
       Reason: <why that default>
- Do not ask what you can answer yourself from the card text, the repo, the design docs, the lessons or the knowledge base: answer it in your challenges instead. Never ask again about anything already answered in a locked section; ask only about genuinely new ambiguities.
- Use VERDICT: NEEDS-LOCKS when that list is all that blocks approval. Use VERDICT: CHANGES REQUESTED only for problems the plan itself must fix. Use VERDICT: APPROVE when the plan can be built safely and only minor points remain (list them as minor).

Card text:
---
"""


# "## Design decisions" plus any "## ... locked" section (e.g. "## Decisions (locked)" written by
# the answer_locks request) is authoritative for the grill.
_DESIGN_HEADING_RE = re.compile(r"^##\s+(?:Design decisions\s*|[^\n]*\blocked\b[^\n]*)$", re.M | re.I)
_NEEDS_LOCKS_RE = re.compile(r"^\W*NEEDS-LOCKS:?\W*$", re.M | re.I)


def locked_decisions(card_text: str) -> str:
    """Return the bodies of the card's locked sections (``## Design decisions`` and any
    ``## ... locked`` heading), joined, or ``""``."""
    text = card_text or ""
    parts = []
    for m in _DESIGN_HEADING_RE.finditer(text):
        rest = text[m.end():]
        nxt = re.search(r"^##\s", rest, re.M)
        body = (rest[:nxt.start()] if nxt else rest).strip()
        if body:
            parts.append(body)
    return "\n\n".join(parts)


def split_needs_locks_items(challenges: str) -> Tuple[str, List[Dict[str, str]]]:
    """Split a grill reply into (challenges for the plan writer, ``[{question, default, reason}]``)."""
    from factory.s0.intake_locks import parse_lock_items
    text = challenges or ""
    m = _NEEDS_LOCKS_RE.search(text)
    if not m:
        return text.strip(), []
    return text[:m.start()].strip(), parse_lock_items(text[m.end():])


def split_needs_locks(challenges: str) -> Tuple[str, List[str]]:
    """Split a grill reply into (challenges for the plan writer, needs-locks questions)."""
    rest, items = split_needs_locks_items(challenges)
    return rest, [i["question"] for i in items]


def _claude_token_file() -> str:
    return os.path.join(os.path.expanduser("~"), ".hermes", "secrets", "claude-token")


def _prefer_tokenfile() -> bool:
    """True when host config FACTORY_CLAUDE_AUTH=tokenfile is set."""
    return os.environ.get("FACTORY_CLAUDE_AUTH", "").strip() == "tokenfile"


def _read_claude_token() -> Optional[str]:
    """Same read as factory-job.sh / timeout_split.read_claude_token (drop all whitespace)."""
    try:
        with open(_claude_token_file(), encoding="utf-8") as f:
            token = "".join(f.read().split())
    except OSError:
        return None
    return token or None


def _run_claude(prompt: str, env: Optional[dict] = None):
    return subprocess.run(
        ["claude", "-p", "--tools", ""],
        input=prompt,
        capture_output=True,
        text=True,
        timeout=CLAUDE_TIMEOUT_S,
        check=False,
        env=env,
    )


def _is_auth_fail(proc) -> bool:
    err = (proc.stderr or "") + " " + (proc.stdout or "")
    return bool(re.search(
        r"oauth token (has )?expired|not logged in|invalid api key|please run /login|failed to authenticate|authentication_error",
        err, re.I,
    ))


def _claude_invocation(prompt: str) -> Optional[str]:
    """Run the read-only Claude call: native first, then the secret-file fallback.

    When ``FACTORY_CLAUDE_AUTH=tokenfile`` and the token file is non-empty, the
    secret-file call goes first and native login is the auth-error fallback.

    Returns raw output or None on error/timeout/missing CLI.
    Never echoes, prints or stores credentials.

    The secret-file retry (or native retry, when token-file is first) happens
    only on an auth failure (same rule as the review step, factory-85: no
    retry on timeout or quota).
    """
    import shutil
    if shutil.which("claude") is None:
        return None
    token = _read_claude_token()
    token_env = dict(os.environ, CLAUDE_CODE_OAUTH_TOKEN=token) if token else None
    order = ("token", "native") if (_prefer_tokenfile() and token_env) else ("native", "token")
    try:
        for i, kind in enumerate(order):
            env = token_env if kind == "token" else None
            if kind == "token" and token_env is None:
                return None
            proc = _run_claude(prompt, env)
            auth_fail = _is_auth_fail(proc)
            if proc.returncode == 0 and proc.stdout.strip() and not auth_fail:
                return proc.stdout
            if not auth_fail:
                return None
            # auth failure: try the other route once
            continue
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None


def parse_breakdown(output: Optional[str]) -> Tuple[Optional[str], str]:
    """Return (verdict, split_plan) from the breakdown reply.

    The contract: the first non-empty line is exactly ``VERDICT: OK`` or
    ``VERDICT: SPLIT``. A SPLIT with no child list after it is unparseable.
    """
    text = output or ""
    lines = text.splitlines()
    idx = next((i for i, line in enumerate(lines) if line.strip()), None)
    if idx is None:
        return None, ""
    m = _VERDICT_RE.match(lines[idx].strip())
    if not m:
        return None, ""
    verdict = m.group(1)
    rest = "\n".join(lines[idx + 1:]).strip()
    if verdict == "SPLIT" and not rest:
        return None, ""
    return verdict, rest


def parse_grill(output: Optional[str]) -> Tuple[Optional[str], str]:
    """Return (verdict, challenges) from the grill reply.

    The contract: the first non-empty line is exactly ``VERDICT: APPROVE`` or
    ``VERDICT: CHANGES REQUESTED``.
    """
    text = output or ""
    lines = text.splitlines()
    idx = next((i for i, line in enumerate(lines) if line.strip()), None)
    if idx is None:
        return None, ""
    m = _GRILL_RE.match(lines[idx].strip())
    if not m:
        return None, ""
    verdict = m.group(1)
    rest = "\n".join(lines[idx + 1:]).strip()
    return verdict, rest


def _gate_reason(
    flags_path: Optional[str],
    state_dir: str,
) -> Optional[str]:
    """Return a skip reason if the frontier call must not happen, else None."""
    from factory.s0.killswitch import is_killed
    if is_killed(flags_path=flags_path):
        return "kill switch on"
    try:
        from factory.breaker.store import EngineHealthStore
        if EngineHealthStore(state_dir).get_engine_state("claude") in ("open", "half_open"):
            return "claude breaker open"
    except Exception:
        return "claude breaker state unreadable"
    return None


def frontier_breakdown(
    card_text: str,
    lessons: List[Dict[str, Any]],
    estimate: Dict[str, Any],
    *,
    call_fn: Optional[Callable[[str], Optional[str]]] = None,
    gate_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Ask the frontier model to break the work down. Returns a dict."""
    if gate_reason:
        return {"verdict": None, "split_plan": "", "skipped": True, "skip_reason": gate_reason}
    prompt = (
        _BREAKDOWN_PROMPT + card_text
        + "\n---\nLessons used today:\n"
        + "\n".join(f"- {l.get('text','')}" for l in lessons)
        + "\n---\nSize estimate:\n"
        + json.dumps(estimate)
        + "\n"
    )
    call = call_fn or _claude_invocation
    raw = call(prompt)
    if raw is None:
        return {"verdict": None, "split_plan": "", "skipped": True,
                "skip_reason": "frontier caller missing, timed out, or returned nothing"}
    verdict, plan = parse_breakdown(raw)
    if verdict is None:
        return {"verdict": None, "split_plan": "", "skipped": True,
                "skip_reason": "no parseable VERDICT in frontier reply"}
    return {"verdict": verdict, "split_plan": plan, "skipped": False, "skip_reason": ""}


def frontier_grill(
    card_text: str,
    lessons: List[Dict[str, Any]],
    estimate: Dict[str, Any],
    plan: str,
    *,
    call_fn: Optional[Callable[[str], Optional[str]]] = None,
    gate_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Ask Claude to grill the plan. Returns a dict."""
    if gate_reason:
        return {"verdict": None, "challenges": "", "skipped": True, "skip_reason": gate_reason}
    locked = locked_decisions(card_text)
    prompt = (
        _GRILL_PROMPT + card_text
        + ("\n---\nLOCKED DECISIONS (authoritative; do not re-open):\n" + locked + "\n" if locked else "")
        + "\n---\nLessons used today:\n"
        + "\n".join(f"- {l.get('text','')}" for l in lessons)
        + "\n---\nSize estimate:\n"
        + json.dumps(estimate)
        + "\n---\nPlan:\n"
        + plan
        + "\n"
    )
    call = call_fn or _claude_invocation
    raw = call(prompt)
    if raw is None:
        return {"verdict": None, "challenges": "", "skipped": True,
                "skip_reason": "frontier caller missing, timed out, or returned nothing"}
    verdict, challenges = parse_grill(raw)
    if verdict is None:
        return {"verdict": None, "challenges": "", "skipped": True,
                "skip_reason": "no parseable VERDICT in frontier reply"}
    return {"verdict": verdict, "challenges": challenges, "skipped": False, "skip_reason": ""}


def gather_and_log(
    card: str,
    *,
    tasks_dir: Optional[str] = None,
    state_dir: Optional[str] = None,
    flags_path: Optional[str] = None,
    repo_root: Optional[str] = None,
    plan: Optional[str] = None,
    call_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[Dict[str, Any]]:
    """Run the intake plan helper. Returns the log line, or None when off."""
    flag = _flag_value(flags_path)
    if flag == "off":
        return None

    repo_root = repo_root or REPO_ROOT
    tasks_dir = tasks_dir or os.path.join(repo_root, "tasks")
    state_dir = state_dir or os.path.join(repo_root, "state")

    card_text = _read_card_text(card, tasks_dir) or ""
    estimate = cardsize.estimate(card_text).as_dict()

    learnings = _lessons_used_today(state_dir, flags_path)
    kb_entries = _kb_recall(card, card_text, flags_path)
    scope_learnings = _engine_scope_learnings(repo_root)

    gate_reason = _gate_reason(flags_path, state_dir)

    breakdown = frontier_breakdown(card_text, learnings, estimate,
                                   call_fn=call_fn, gate_reason=gate_reason)
    grill: Optional[Dict[str, Any]] = None
    if plan:
        grill = frontier_grill(card_text, learnings, estimate, plan,
                               call_fn=call_fn, gate_reason=gate_reason)

    line = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "card": card,
        "flag": flag,
        "lessons": [l["text"] for l in learnings],
        "lesson_ids": [l["id"] for l in learnings],
        "kb_entries": [e.get("filename", "") for e in kb_entries],
        "engine_scope_learnings": scope_learnings,
        "size_estimate": estimate,
        "breakdown": breakdown,
        "grill": grill,
    }

    os.makedirs(state_dir, exist_ok=True)
    log_path = os.path.join(state_dir, LOG_NAME)
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
    except Exception:
        pass
    return line


def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="Card intake plan gather-and-log helper.")
    p.add_argument("card", help="card id (e.g. factory-133-intake-plan-lessons)")
    p.add_argument("--tasks-dir", default=None)
    p.add_argument("--state-dir", default=None)
    p.add_argument("--flags-path", default=None)
    p.add_argument("--repo-root", default=None)
    p.add_argument("--plan", default=None, help="plan text to grill with Claude")
    args = p.parse_args(argv)
    line = gather_and_log(
        args.card,
        tasks_dir=args.tasks_dir,
        state_dir=args.state_dir,
        flags_path=args.flags_path,
        repo_root=args.repo_root,
        plan=args.plan,
    )
    if line is None:
        print("card_intake_plan: off (no-op)")
        return 0
    print(json.dumps(line))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
