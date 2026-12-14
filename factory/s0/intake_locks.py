"""Intake plan gate: open questions ("locks") in one pass, one check-in, one answer channel.

When the intake plan gate (``card_intake_plan: on``) ends with open decisions, this
module turns them into one complete, numbered list instead of a drip feed:

  - ``parse_lock_items`` reads the grill's ``NEEDS-LOCKS:`` list (numbered questions,
    each with the recommended ``Default:`` and its ``Reason:``), dedupes it, and drops
    questions already answered under a ``## Decisions (locked)`` section of the card.
  - ``handle_needs_locks`` writes ``tasks/<card>.locks-needed.md``, returns a short
    hold reason that points to that file, and posts exactly one check-in per gate pass
    (status ``needs-locks``). It counts full passes per card; pass ``INTAKE_PASS_CAP``
    is the last one: if it still has open questions it applies the recommended
    defaults to the task file (backup first), posts ``needs-locks-defaulted`` and lets
    the card proceed. A card never stays held because the intake cap ran out.
  - ``apply_answers`` is the ``answer_locks`` request (ops/hermes/factory-requests.py):
    it appends the answers (unanswered questions take their default, marked
    ``(default)``), retires the answered list (so a repeated request is refused) and
    removes only a hold the gate itself wrote.

Standard library only: the requests script imports this from the deployed checkout.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

INTAKE_PASS_CAP = 2
HOLD_PREFIX = "intake plan gate: needs-locks"
STATUS_ASK = "needs-locks"
STATUS_DEFAULTED = "needs-locks-defaulted"
SUMMARY_LIMIT = 900
STATE_NAME = "intake-locks.json"
DECISIONS_HEADING = "## Decisions (locked)"
MAX_ITEMS = 30
MAX_FIELD = 600

_ITEM_START_RE = re.compile(r"^\s*(?:\d+[.)]|[-*])\s+(.*\S)\s*$")
_DEFAULT_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:recommended\s+)?default\s*:\s*(.*)$", re.I)
_REASON_RE = re.compile(r"^\s*(?:[-*]\s*)?reason\s*:\s*(.*)$", re.I)
_INLINE_DEFAULT_RE = re.compile(r"\s*(?:[|—–]|\s-)?\s*\b(?:recommended\s+)?default\s*:\s*", re.I)
_INLINE_REASON_RE = re.compile(r"\s*(?:[|—–]|\s-)?\s*\breason\s*:\s*", re.I)
_LOCKED_HEADING_RE = re.compile(r"^##\s+[^\n]*\blocked\b[^\n]*$", re.M | re.I)
_NUMBERED_RE = re.compile(r"^\s*(\d+)[.)]\s+(.*\S)\s*$")


def _clip(s: str) -> str:
    s = " ".join((s or "").split())
    return s[:MAX_FIELD]


def norm(question: str) -> str:
    """Comparison key for a question: lower case, letters and digits only."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (question or "").lower()).split())


def _split_inline(text: str) -> Tuple[str, str, str]:
    q, default, reason = text, "", ""
    m = _INLINE_REASON_RE.search(q)
    if m:
        q, reason = q[:m.start()], q[m.end():]
    m = _INLINE_DEFAULT_RE.search(q)
    if m:
        q, default = q[:m.start()], q[m.end():]
    return q.strip(" |—–-"), default.strip(), reason.strip()


def parse_lock_items(lines_text: str) -> List[Dict[str, str]]:
    """Parse the lines after ``NEEDS-LOCKS:`` into ``[{question, default, reason}]`` (deduped).

    Accepts numbered or bulleted items, ``Default:`` / ``Reason:`` either inline or on the
    following lines, and plain one-line items (older replies) with no default.
    """
    items: List[Dict[str, str]] = []
    cur: Optional[Dict[str, str]] = None
    for line in (lines_text or "").splitlines():
        if not line.strip():
            continue
        md, mr = _DEFAULT_RE.match(line), _REASON_RE.match(line)
        if cur is not None and md:
            cur["default"] = (cur["default"] + " " + md.group(1)).strip()
            continue
        if cur is not None and mr:
            cur["reason"] = (cur["reason"] + " " + mr.group(1)).strip()
            continue
        m = _ITEM_START_RE.match(line)
        if m or cur is None or cur["default"] or cur["reason"]:
            q, d, r = _split_inline(m.group(1) if m else line.strip())
            cur = {"question": q, "default": d, "reason": r}
            items.append(cur)
        else:  # continuation of a wrapped question
            cur["question"] = (cur["question"] + " " + line.strip()).strip()
    return dedupe([i for i in items if i["question"]])


def dedupe(items: List[Dict[str, str]]) -> List[Dict[str, str]]:
    seen, out = set(), []
    for it in items:
        key = norm(it.get("question", ""))
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({k: _clip(str(it.get(k) or "")) for k in ("question", "default", "reason")})
    return out[:MAX_ITEMS]


def answered_questions(card_text: str) -> set:
    """Normalised questions recorded under any ``## ... locked`` heading of the card."""
    out = set()
    text = card_text or ""
    for m in _LOCKED_HEADING_RE.finditer(text):
        rest = text[m.end():]
        nxt = re.search(r"^##\s", rest, re.M)
        for line in (rest[:nxt.start()] if nxt else rest).splitlines():
            n = _NUMBERED_RE.match(line)
            if n:
                out.add(norm(n.group(2)))
    return out


def drop_answered(items: List[Dict[str, str]], card_text: str) -> List[Dict[str, str]]:
    done = answered_questions(card_text)
    return [i for i in items if norm(i["question"]) not in done]


# --- files ---------------------------------------------------------------------------------

def locks_path(tasks_dir: str, card: str) -> str:
    return os.path.join(tasks_dir, f"{card}.locks-needed.md")


def render_locks_needed(card: str, items: List[Dict[str, str]], pass_no: int,
                        cap: int = INTAKE_PASS_CAP) -> str:
    out = [f"# Locks needed: {card}", "",
           f"Intake pass {pass_no} of {cap}. Every open question is listed here at once.",
           "Answer with one requests action `answer_locks` (answers: numbered lines, e.g. `2. use X`).",
           "Questions left unanswered take the recommended default and are not asked again.", ""]
    for n, it in enumerate(items, 1):
        out.append(f"{n}. {it['question']}")
        out.append(f"   Recommended default: {it['default'] or '(none given)'}")
        out.append(f"   Reason: {it['reason'] or '(none given)'}")
    return "\n".join(out) + "\n"


def parse_locks_needed(text: str) -> List[Dict[str, str]]:
    """Read back the numbered list written by :func:`render_locks_needed`."""
    items: List[Dict[str, str]] = []
    for line in (text or "").splitlines():
        m = _NUMBERED_RE.match(line)
        if m and not line.startswith(" "):
            items.append({"question": m.group(2), "default": "", "reason": ""})
            continue
        if not items:
            continue
        s = line.strip()
        if s.lower().startswith("recommended default:"):
            d = s.split(":", 1)[1].strip()
            items[-1]["default"] = "" if d == "(none given)" else d
        elif s.lower().startswith("reason:"):
            r = s.split(":", 1)[1].strip()
            items[-1]["reason"] = "" if r == "(none given)" else r
    return items


def _atomic_write(path: str, text: str) -> None:
    part = f"{path}.{os.getpid()}.part"
    with open(part, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(part, path)


def backup_dir() -> str:
    return os.environ.get("FACTORY_BACKUPS_DIR") or os.path.join(os.path.expanduser("~"), "factory-backups")


def backup_task(task_path: str, why: str = "answer-locks") -> str:
    """Copy the task file to ``<backups>/<name>.bak-before-<why>-<ts>`` and return that path."""
    d = backup_dir()
    os.makedirs(d, exist_ok=True)
    base = os.path.join(d, f"{os.path.basename(task_path)}.bak-before-{why}-{time.strftime('%Y%m%d-%H%M%S')}")
    dest, k = base, 1
    while os.path.exists(dest):
        dest, k = f"{base}.{k}", k + 1
    shutil.copy2(task_path, dest)
    return dest


def render_decisions(items: List[Dict[str, str]], answers: Dict[int, str], source: str,
                     note: str = "") -> str:
    stamp = time.strftime("%Y-%m-%d %H:%M %Z")
    out = ["", DECISIONS_HEADING, f"Recorded {stamp} ({source}). Locked; do not ask these again.", ""]
    for n, it in enumerate(items, 1):
        ans = (answers.get(n) or "").strip()
        out.append(f"{n}. {it['question']}")
        if ans:
            out.append(f"   Answer: {ans}")
        else:
            out.append(f"   Answer: {it['default'] or 'planner choice'} (default)")
    if note and note.strip():
        out += ["", "Note: " + " ".join(note.split())]
    return "\n".join(out) + "\n"


def append_decisions(task_path: str, section: str, why: str) -> str:
    """Back up the task file, then append ``section``. Returns the backup path."""
    bak = backup_task(task_path, why)
    with open(task_path, encoding="utf-8") as f:
        body = f.read()
    _atomic_write(task_path, body.rstrip("\n") + "\n" + section)
    return bak


def is_gate_hold(hold_text: Optional[str]) -> bool:
    """True only for the single-line hold the gate writes (never an inbox or human hold)."""
    lines = [l for l in (hold_text or "").splitlines() if l.strip()]
    return len(lines) == 1 and lines[0].strip().startswith(HOLD_PREFIX)


def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def waiting_on_locks(card: str, tasks_dir: str) -> bool:
    """The card is held by the gate's own hold and has an open locks list."""
    return (is_gate_hold(_read(os.path.join(tasks_dir, f"{card}.hold")))
            and os.path.isfile(locks_path(tasks_dir, card)))


def hold_reason(card: str, count: int) -> str:
    return f"{HOLD_PREFIX}: {count} open question(s); full list in {card}.locks-needed.md"


# --- pass counter ----------------------------------------------------------------------------

def _state_file(state_dir: str) -> str:
    return os.path.join(state_dir, STATE_NAME)


def asked_passes(state_dir: str, card: str) -> int:
    try:
        with open(_state_file(state_dir), encoding="utf-8") as f:
            return int((json.load(f).get(card) or {}).get("asked", 0))
    except (OSError, ValueError, AttributeError, TypeError):
        return 0


def _record(state_dir: str, card: str, asked: int, outcome: str) -> None:
    try:
        with open(_state_file(state_dir), encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[card] = {"asked": asked, "last": outcome, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
    os.makedirs(state_dir, exist_ok=True)
    _atomic_write(_state_file(state_dir), json.dumps(data, indent=1, sort_keys=True))


# --- notification ----------------------------------------------------------------------------

def summary(card: str, board: str, items: List[Dict[str, str]], status: str,
            limit: int = SUMMARY_LIMIT) -> str:
    head = (f"{card} (board {board}): " + (
        f"{len(items)} open question(s) before the build can start; answer with answer_locks."
        if status == STATUS_ASK else
        f"intake pass cap reached; {len(items)} recommended default(s) applied, card proceeds."))
    tail = f" Full list: {card}.locks-needed.md"
    body = " ".join(f"{n}. {it['question']} (default: {it['default'] or 'none'})"
                    for n, it in enumerate(items, 1))
    text = f"{head} {body}{tail}"
    if len(text) <= limit:
        return text
    room = max(0, limit - len(head) - len(tail) - 5)
    return f"{head} {body[:room].rstrip()} ...{tail}"


def default_post(text: str, status: str) -> bool:
    from factory.runner.hung_engine import _post_checkin
    return _post_checkin(text, status)


# --- gate outcome ----------------------------------------------------------------------------

def handle_needs_locks(card: str, items: List[Dict[str, str]], *, tasks_dir: str, state_dir: str,
                       board: str, cap: int = INTAKE_PASS_CAP,
                       post: Optional[Callable[[str, str], bool]] = None) -> Dict[str, Any]:
    """Act on one gate pass that ended with open questions. Exactly one post per call.

    Returns ``{"action": "hold"|"proceed", "reason", "notified", "pass", ...}``.
    """
    post = post or default_post
    asked = asked_passes(state_dir, card)
    task = os.path.join(tasks_dir, f"{card}.md")
    out: Dict[str, Any] = {"pass": asked + 1, "count": len(items)}
    if asked + 1 >= cap:
        # Pass ``cap`` is the last full intake pass: it applies the defaults and proceeds.
        bak = append_decisions(task, render_decisions(items, {}, f"intake pass cap {cap} reached; "
                                                      "recommended defaults applied"),
                               "intake-defaults")
        retire_locks_list(card, tasks_dir)
        status = STATUS_DEFAULTED
        out.update(action="proceed", backup=bak,
                   reason=f"intake pass cap ({cap}) reached; {len(items)} default(s) applied")
        _record(state_dir, card, asked + 1, "defaulted")
    else:
        _atomic_write(locks_path(tasks_dir, card), render_locks_needed(card, items, asked + 1, cap))
        status = STATUS_ASK
        out.update(action="hold", reason=hold_reason(card, len(items)))
        _record(state_dir, card, asked + 1, "asked")
    try:
        out["notified"] = bool(post(summary(card, board, items, status), status))
    except Exception as e:  # noqa: BLE001 - best effort; the next pass sends again
        out["notified"] = False
        out["notify_error"] = type(e).__name__
    out["status"] = status
    return out


# --- answer_locks request --------------------------------------------------------------------

def parse_answers(block: str, count: int) -> Tuple[Dict[int, str], str]:
    """Parse ``N. answer`` lines (continuations join the previous answer). Returns (answers, error)."""
    answers: Dict[int, str] = {}
    cur: Optional[int] = None
    for line in (block or "").splitlines():
        if not line.strip():
            continue
        m = _NUMBERED_RE.match(line)
        if m:
            n = int(m.group(1))
            if n < 1 or n > count:
                return {}, f"answer {n} is out of range (1..{count})"
            if n in answers:
                return {}, f"answer {n} given twice"
            answers[n], cur = m.group(2).strip(), n
        elif cur is None:
            return {}, "answers must be numbered lines like '1. <answer>'"
        else:
            answers[cur] = (answers[cur] + " " + line.strip()).strip()
    if not answers:
        return {}, "answers has no numbered answer"
    return {n: a[:2000] for n, a in answers.items()}, ""


def retire_locks_list(card: str, tasks_dir: str, backup_dir: Optional[str] = None) -> Optional[str]:
    """Move an answered ``<card>.locks-needed.md`` out of tasks/ (into hold-backup/, which no
    card glob reads). Returns the new path, or None when there was no list."""
    src = locks_path(tasks_dir, card)
    if os.path.islink(src) or not os.path.isfile(src):
        return None
    dest_dir = backup_dir or os.path.join(tasks_dir, "hold-backup")
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, f"{card}.locks-answered.md.{time.strftime('%Y%m%d-%H%M%S')}")
    k = 1
    while os.path.exists(dest):
        dest, k = f"{dest}.{k}", k + 1
    shutil.move(src, dest)
    return dest


def apply_answers(card: str, tasks_dir: str, answers_block: str, *, source: str = "answer_locks",
                  note: str = "", hold_backup_dir: Optional[str] = None) -> str:
    """Append the answers to the card, then remove the gate's own hold. Returns a summary.

    Raises ValueError for a request that cannot apply (no open list, bad answers).
    """
    items = parse_locks_needed(_read(locks_path(tasks_dir, card)) or "")
    if not items:
        raise ValueError(f"no open locks list for {card}")
    answers, err = parse_answers(answers_block, len(items))
    if err:
        raise ValueError(err)
    task = os.path.join(tasks_dir, f"{card}.md")
    bak = append_decisions(task, render_decisions(items, answers, source, note), "answer-locks")
    # The list is answered: retire it so a repeated request cannot append a second block.
    retire_locks_list(card, tasks_dir, hold_backup_dir)
    defaults = len(items) - len(answers)
    msg = f"{card}: {len(answers)} answer(s), {defaults} default(s) locked (backup {bak})"
    hold = os.path.join(tasks_dir, f"{card}.hold")
    text = _read(hold)
    if text is None:
        return msg + "; no .hold"
    if not is_gate_hold(text):
        return msg + "; .hold kept (not written by the intake gate)"
    dest_dir = hold_backup_dir or os.path.join(tasks_dir, "hold-backup")
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, f"{card}.hold.{time.strftime('%Y%m%d-%H%M%S')}")
    k = 1
    while os.path.exists(dest):
        dest, k = f"{dest}.{k}", k + 1
    shutil.move(hold, dest)
    return msg + "; intake gate hold removed (the gate runs once more)"
