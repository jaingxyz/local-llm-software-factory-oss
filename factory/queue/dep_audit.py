"""Dependency auditor (factory-76): audit ``Depends:`` tokens and re-sequence the inbox queue.

Runs inside every orchestrator tick (``factory.kanban.orchestrator.tick``); there is no
separate cron.  It turns the factory-72 signal (:func:`factory.kanban.held_dep_eligibility.classify_dep`)
into findings, a proposed queue order and, within hard limits, fixes.

RCA (the maintainer, 18 Nov 2026): 55a sat all day on a dep on held 53b; 67 stayed ineligible after
64 merged because the prose token ``card-64`` was parsed as a dependency; 58/59 waited on 46d
although 46d had merged (eligibility trusts git merges only) and was not a functional need.

Every tick, whatever the flag, the auditor (read-only part):

1. finds, for every queued (inbox queue / ``waiting.json``) and held card, the phantom, held,
   failed, stalled, orphan (unmerged and nobody will build it), superseded and
   merged-but-unrecognized dependencies, dependency cycles, and stale holds (the inbox decision
   that placed the hold was later superseded by a release of the same card);
2. proposes a topological queue order with in-flight cards first;
3. writes both to ``jobs/dep-audit.json``.

Flag ``dep_auditor`` (``config/factory-flags.yaml``, off|shadow|on, absent = off):

* ``off``    -- steps 1-3 only (read-only, no LLM, no writes besides ``jobs/dep-audit.json``).
* ``shadow`` -- also asks the Hermes LLM pass "is this dependency truly needed?" (cached per card
  text) and records the actions it *would* take in ``jobs/dep-audit.json``.  Nothing is changed.
* ``on``     -- also applies them, at most ``MAX_CHANGES_PER_TICK`` per tick:

  - not needed: back the task file up to ``~/.hermes/backups/dep-audit/``, remove only that
    token from the header, log the reason; rollback = ``cp <backup> tasks/<card>.md``;
  - needed and held: release through the inbox (a decision file, as ``factory-inbox.sh submit``
    does) -- only for holds an inbox decision placed, and never a spend / cloud_cell / chotu /
    security / sizing hold without a matching approval in ``handoffs/approvals/``;
  - needed and failed / stalled: a ``fix_round`` request (``handoffs/requests/``) for the next
    round when it is within the card's ``Round cap:`` (caps are raised only by the factory-80 auto cap policy in factory-requests.py);
  - anything else: a blocker report (``needs-action``), once per problem;
  - re-sequences ``inbox/state/queue.json`` to the proposed order.

  When anything changed: a report in ``~/.hermes/handoffs/reports/`` and one lesson line appended
  to the software-factory-ops ``lessons-learned.md``.

Hard limits in every mode: never touch an in-flight card (no edit, no fix round, never
interrupts a running round), never flips a flag, never raises a cap, never deletes a file
(holds are moved by the inbox, task files are backed up before an edit).
"""
from __future__ import annotations

import fcntl
import hashlib
import heapq
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from factory.flags import REPO_ROOT, get_flag
from factory.inbox.processor import (
    DONE_STATES,
    load_queue,
    load_waiting,
    save_queue,
)
from factory.kanban.cards import derive_card_state, is_dep_merged, load_card_metadata, parse_card_metadata
from factory.kanban.held_dep_eligibility import DepIssue, classify_dep

Runner = Callable[[List[str]], Any]
JudgeFn = Callable[[str], Optional[str]]

FLAG_NAME = "dep_auditor"
MODES = ("off", "shadow", "on")
AUDIT_FILE = "dep-audit.json"
STATE_FILE = "dep-audit-state.json"
VERDICTS_FILE = "dep-audit-verdicts.json"
REPORT_CARD = "factory-dep-auditor"
CHANGE_EVENT = "dep-audit"
BLOCKER_EVENT = "needs-action"
SOURCE = "dep-auditor"

MAX_JUDGE_PER_TICK = 2       # LLM calls per tick (verdicts are cached per card text)
MAX_CHANGES_PER_TICK = 3     # token drops + releases + fix_round requests per tick
JUDGE_TIMEOUT_S = 240
JUDGE_RETRY_S = 3600         # an unavailable verdict is retried at most hourly
MAX_CARD_CHARS = 12000

# Kinds the LLM judges.  ``alias_merged`` is decided without it (the named card is merged).
JUDGED_KINDS = ("held", "failed", "stalled", "orphan", "phantom", "superseded",
                "merged_unrecognized", "cycle")

# A hold whose text (or originating decision's note) matches one of these is never released
# without a matching approval on record.
PROTECTED_HOLD_RE: Dict[str, re.Pattern] = {
    "spend": re.compile(r"spend|budget|\bcost|\bpaid\b|\$\s?\d", re.I),
    "cloud_cell": re.compile(r"cloud[_ -]?cell", re.I),
    "chotu": re.compile(r"chotu", re.I),
    "security": re.compile(r"securit|secret|credential|isolation", re.I),
    "sizing": re.compile(r"card sizing|\bsplit\b", re.I),
}
_HOLD_SRC_RE = re.compile(r"held by inbox decision (\S+) at (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
_RELEASE_LOG_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) accepted (\S+): .*?release=\[([^\]]*)\]")
_VERDICT_RE = re.compile(r"VERDICT:\s*\**\s*(NOT[ _-]?NEEDED|NEEDED)", re.I)
_REASON_RE = re.compile(r"REASON:\s*(.+)", re.I)
_HEADER_BREAK_RE = re.compile(r"^(?:Build|Acceptance|Files|Source to read|\d+\.)\b", re.I)
_DEP_TRIGGER_ONLY_RE = re.compile(
    r"^(\s*[#*\s]*(?:DEPENDENCY|Depends(?:\s+on)?|Dependencies|Chain\s+after|HELD\s+until|Runs?\s+(?:only\s+)?after)"
    r"\s*:?)\s*(?:after:?)?\s*$", re.I)


# --- paths / flag ---------------------------------------------------------------------------

def audit_mode(flags_path: Optional[str] = None) -> str:
    """``dep_auditor`` flag: off | shadow | on (absent or unknown => off)."""
    return get_flag(FLAG_NAME, default="off", path=flags_path, allowed=MODES)


def hermes_home() -> str:
    return os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")


def default_backups_dir() -> str:
    return os.path.join(hermes_home(), "backups", "dep-audit")


def default_lessons_path() -> str:
    return os.path.join(hermes_home(), "skills", "software-factory", "software-factory-ops",
                        "references", "lessons-learned.md")


def _load_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_json(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True, default=str)
        f.write("\n")
    os.replace(tmp, path)


def _card_text(card: str, tasks_dir: str) -> str:
    try:
        with open(os.path.join(tasks_dir, f"{card}.md"), encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""


def _sha(text: str) -> str:
    # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1 -- non-security identifier, not used for integrity
    return hashlib.sha1(text.encode("utf-8", "ignore"), usedforsecurity=False).hexdigest()[:12]


# --- findings -------------------------------------------------------------------------------

@dataclass
class Finding:
    card: str
    token: str
    kind: str
    dep_card: Optional[str]
    detail: str
    dep_state: str = ""

    @classmethod
    def of(cls, card: str, issue: DepIssue) -> "Finding":
        return cls(card, issue.token, issue.kind, issue.dep_card, issue.detail, issue.dep_state)


# --- holds ----------------------------------------------------------------------------------

def _inbox_releases(inbox_dir: str) -> List[Tuple[str, str, Set[str]]]:
    """[(ts, decision file, released cards)] from ``inbox/state/inbox.log``."""
    out: List[Tuple[str, str, Set[str]]] = []
    try:
        with open(os.path.join(inbox_dir, "state", "inbox.log"), encoding="utf-8", errors="ignore") as f:
            for line in f:
                m = _RELEASE_LOG_RE.match(line)
                if m:
                    out.append((m.group(1), m.group(2), {c.strip() for c in m.group(3).split(",") if c.strip()}))
    except OSError:
        pass
    return out


def _decision_note(source: str, inbox_dir: str) -> str:
    """Raw text of the processed decision file(s) that may have placed a hold ('' when none).

    The inbox's ``_unique_dest`` renames a processed file to ``<name>.<n>`` when the name is
    taken, so every ``<name>`` / ``<name>.<n>`` copy is read; more text can only add protection.
    """
    pdir = os.path.join(inbox_dir, "processed")
    base = os.path.basename(source)
    try:
        names = sorted(n for n in os.listdir(pdir)
                       if n == base or (n.startswith(f"{base}.") and n[len(base) + 1:].isdigit()))
    except OSError:
        return ""
    parts: List[str] = []
    for n in names:
        try:
            with open(os.path.join(pdir, n), encoding="utf-8", errors="ignore") as f:
                parts.append(f.read(64 * 1024))
        except OSError:
            continue
    return "\n".join(parts)


_APPROVED_BY_RE = re.compile(r"^approved_by\s*:\s*\S", re.M)
_APPROVES_RE = re.compile(r"^(?:categories|approves)\s*:\s*(.*)$", re.M | re.I)


def _approved_categories(text: str) -> Set[str]:
    """Categories named on structured ``categories:`` / ``approves:`` lines (lower case)."""
    out: Set[str] = set()
    for m in _APPROVES_RE.finditer(text):
        out.update(t.lower() for t in re.split(r"[\s,\[\]'\"]+", m.group(1)) if t)
    return out


def has_approval(card: str, categories: Iterable[str], handoffs_dir: str) -> bool:
    """True when a ``handoffs/approvals/<card>*`` file has an ``approved_by:`` line and a
    structured ``categories: [...]`` (or ``approves: ...``) line naming every category, or ``all``.

    Free text is ignored: "approved_by: the maintainer -- all tests green" approves nothing.
    """
    cats = [c.lower() for c in categories]
    adir = os.path.join(handoffs_dir, "approvals")
    try:
        names = sorted(os.listdir(adir))
    except OSError:
        return False
    for name in names:
        if not (name == card or name.startswith(f"{card}.") or name.startswith(f"{card}-")):
            continue
        try:
            with open(os.path.join(adir, name), encoding="utf-8", errors="ignore") as f:
                text = f.read(16 * 1024)
        except OSError:
            continue
        if not _APPROVED_BY_RE.search(text):
            continue
        approved = _approved_categories(text)
        if "all" in approved or (cats and all(c in approved for c in cats)):
            return True
    return False


def hold_info(card: str, tasks_dir: str, inbox_dir: str) -> Optional[Dict[str, Any]]:
    """Provenance of ``tasks/<card>.hold`` (None when there is no hold).

    ``source``: the inbox decision that placed it (None: unknown origin, e.g. a hand-written
    or sizing hold).  ``protected``: spend / cloud_cell / chotu / security / sizing categories
    found in the hold text or the originating decision.  ``stale_by``: a later accepted inbox
    decision that released the card (the hold should no longer be there).
    """
    path = os.path.join(tasks_dir, f"{card}.hold")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            text = f.read(16 * 1024)
        mtime = os.path.getmtime(path)
    except OSError:
        text, mtime = "", time.time()
    m = _HOLD_SRC_RE.search(text)
    source = m.group(1) if m else None
    held_ts = m.group(2) if m else time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))
    context = text + "\n" + (_decision_note(source, inbox_dir) if source else "")
    protected = [cat for cat, rx in PROTECTED_HOLD_RE.items() if rx.search(context)]
    stale_by = None
    for ts, name, cards in _inbox_releases(inbox_dir):
        if card in cards and ts > held_ts and name != source:
            stale_by = name
    return {"path": path, "text": text.strip()[:300], "source": source, "held_ts": held_ts,
            "mtime": mtime, "protected": protected, "stale_by": stale_by}


def _hold_releasable(card: str, info: Dict[str, Any], handoffs_dir: str) -> Tuple[bool, str]:
    if info["protected"] and not has_approval(card, info["protected"], handoffs_dir):
        return False, (f"{card} hold is {'/'.join(info['protected'])}; needs a matching approval in "
                       f"handoffs/approvals/ before it can be released")
    if not info["source"] and not info["stale_by"]:
        return False, f"{card} hold has no inbox-decision origin ({info['text'][:80] or 'empty'}); release by hand"
    return True, ""


# --- graph ----------------------------------------------------------------------------------

def _tarjan(graph: Dict[str, List[str]]) -> List[List[str]]:
    index: Dict[str, int] = {}
    low: Dict[str, int] = {}
    stack: List[str] = []
    on: Set[str] = set()
    out: List[List[str]] = []
    counter = [0]

    def visit(v: str) -> None:
        # iterative-safe enough for card graphs (tens of nodes)
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on.add(v)
        for w in graph.get(v, []):
            if w not in index:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp = []
            while True:
                w = stack.pop()
                on.discard(w)
                comp.append(w)
                if w == v:
                    break
            out.append(comp)

    for v in sorted(graph):
        if v not in index:
            visit(v)
    return out


def find_cycles(graph: Dict[str, List[str]]) -> List[List[str]]:
    """Dependency cycles (SCCs of size > 1, or a self edge), each sorted."""
    return [sorted(c) for c in _tarjan(graph) if len(c) > 1 or c[0] in graph.get(c[0], [])]


def proposed_order(queue_cards: List[str], graph: Dict[str, List[str]], in_flight: Set[str]) -> List[str]:
    """In-flight cards first (queue order), then a stable topological order of the rest.

    A card goes after every queued card it depends on, directly or through cards outside the
    queue.  Edges inside a cycle are ignored (the cycle keeps queue order; it is reported).
    """
    pos = {c: i for i, c in enumerate(queue_cards)}
    scc_of: Dict[str, int] = {}
    for i, comp in enumerate(_tarjan(graph)):
        for c in comp:
            scc_of[c] = i

    def reach(c: str) -> Set[str]:
        seen: Set[str] = set()
        todo = list(graph.get(c, []))
        while todo:
            n = todo.pop()
            if n in seen:
                continue
            seen.add(n)
            todo.extend(graph.get(n, []))
        return {n for n in seen if n in pos and n != c and scc_of.get(n) != scc_of.get(c)}

    head = [c for c in queue_cards if c in in_flight]
    rest = [c for c in queue_cards if c not in in_flight]
    rest_set = set(rest)
    needs = {c: reach(c) & rest_set for c in rest}
    dependents: Dict[str, List[str]] = {c: [] for c in rest}
    for c, ds in needs.items():
        for d in ds:
            dependents[d].append(c)
    indeg = {c: len(ds) for c, ds in needs.items()}
    ready = [(pos[c], c) for c in rest if indeg[c] == 0]
    heapq.heapify(ready)
    out: List[str] = []
    while ready:
        _, c = heapq.heappop(ready)
        out.append(c)
        for d in dependents[c]:
            indeg[d] -= 1
            if indeg[d] == 0:
                heapq.heappush(ready, (pos[d], d))
    out += [c for c in rest if c not in out]  # defensive: never lose a card
    return head + out


# --- LLM judgment ---------------------------------------------------------------------------

_JUDGE_PROMPT = """You are Hermes, auditing a software-factory card's dependencies.
The repository is the current directory; read files, flags (config/factory-flags.yaml) and
contracts as needed.  Do not modify anything.

Question: does card {card} TRULY need its dependency token `{token}` to be merged first?
A dependency is needed only when the card's work functionally relies on code, flags, files or
contracts that the dependency delivers and that are not already on main.  Prose mentions,
ordering preferences, "context" references and already-delivered work are NOT needed.
Never recommend flipping a flag (e.g. cloud_cell) to satisfy a dependency.

Problem found by the deterministic audit: {kind}: {detail}

=== card {card} (tasks/{card}.md) ===
{card_text}

=== dependency {dep_card} ===
{dep_text}

Answer with exactly two lines:
VERDICT: NEEDED or VERDICT: NOT_NEEDED
REASON: <one sentence citing the file / flag / contract that decided it>
"""


def build_judge_prompt(f: Finding, tasks_dir: str) -> str:
    dep_text = _card_text(f.dep_card, tasks_dir)[:4000] if f.dep_card else ""
    return _JUDGE_PROMPT.format(
        card=f.card, token=f.token, kind=f.kind, detail=f.detail, dep_card=f.dep_card or f.token,
        card_text=_card_text(f.card, tasks_dir)[:MAX_CARD_CHARS],
        dep_text=dep_text or "(no task file)",
    )


def parse_verdict(output: Optional[str]) -> Tuple[Optional[bool], str]:
    """(needed, reason); needed is None when the output has no verdict line."""
    if not output:
        return None, ""
    m = _VERDICT_RE.search(output)
    if not m:
        return None, ""
    needed = not m.group(1).upper().startswith("NOT")
    r = _REASON_RE.search(output[m.end():]) or _REASON_RE.search(output)
    return needed, (r.group(1).strip()[:300] if r else "")


def cloud_judge_blocked(flags_path: Optional[str] = None, health_dir: Optional[str] = None) -> str:
    """Why the default (cloud Claude) judge must not run now ('' when it may).

    Same gates as the other cloud paths: the kill switch and the Claude circuit breaker
    (fail safe: an unreadable state blocks).
    """
    try:
        from factory.s0 import killswitch
        if killswitch.is_killed(flags_path=flags_path):
            return "kill switch on"
    except Exception:
        return "kill switch state unreadable"
    try:
        from factory.runner.escalation_route import _claude_breaker_open
        if _claude_breaker_open(health_dir):
            return "claude breaker open"
    except Exception:
        return "claude breaker state unreadable"
    return ""


def judge_privacy_block(f: Finding, tasks_dir: str) -> str:
    """'' when the card (and its dependency) may be shown to a cloud LLM, else the reason.

    Class P (local only): no cloud engine or reviewer may see the content unless the task file
    carries the maintainer's ``Cloud coding override``.
    """
    from factory.runner.auto_recovery import read_card_policy

    for c in (f.card, f.dep_card):
        if c and os.path.isfile(os.path.join(tasks_dir, f"{c}.md")):
            pol = read_card_policy(c, tasks_dir)
            if pol.data_class == "P" and not pol.cloud_override:
                return f"{c} is Data class P (local only)"
    return ""


def fix_round_engine(card: str, tasks_dir: str) -> Tuple[Optional[str], str]:
    """(engine, '') for a ``fix_round`` request on ``card``, or (None, reason).

    The engine comes from the card's ``Engine allowlist:`` (claude preferred, then strands; no
    allowlist = claude).  Class P without a ``Cloud coding override`` gets no automatic request:
    the request schema only offers cloud reviewers (claude / agy).
    """
    from factory.runner.auto_recovery import read_card_policy

    pol = read_card_policy(card, tasks_dir)
    if pol.data_class == "P" and not pol.cloud_override:
        return None, (f"{card} is Data class P (local only) and fix_round requests use a cloud reviewer; "
                      f"queue its next round by hand on a local engine")
    allowed = pol.allowlist if pol.allowlist else ["claude"]
    for eng in ("claude", "strands"):
        if eng in allowed:
            return eng, ""
    return None, f"{card} allows neither claude nor strands (Engine allowlist: {', '.join(allowed)})"


def claude_judge(prompt: str) -> Optional[str]:
    """Default judge: the local Claude CLI, read-only tools, in the repo.  None on any error.

    Callers check :func:`cloud_judge_blocked` and :func:`judge_privacy_block` first.
    """
    try:
        proc = subprocess.run(
            ["claude", "-p", "--tools", "Read,Grep,Glob"],
            input=prompt, capture_output=True, text=True, timeout=JUDGE_TIMEOUT_S,
            check=False, cwd=REPO_ROOT,
        )
        return proc.stdout if proc.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


# --- apply helpers ----------------------------------------------------------------------------

def _tidy(line: str) -> str:
    s = re.sub(r"\(\s*[,;]?\s*\)", "", line)
    s = re.sub(r"([,;])\s*[,;]", r"\1", s)
    s = re.sub(r":\s*[,;]\s*", ": ", s)
    s = re.sub(r"\s*[,;]\s*$", "", s)
    s = re.sub(r"\s+([,;.)])", r"\1", s)
    s = re.sub(r"(?<=\S) {2,}", " ", s).rstrip()
    if _DEP_TRIGGER_ONLY_RE.match(s):
        s = _DEP_TRIGGER_ONLY_RE.match(s).group(1).rstrip(":") + ": none"
    return s


def drop_dep_token(card: str, token: str, tasks_dir: str, backups_dir: str) -> Optional[Dict[str, str]]:
    """Remove ``token`` from the header lines of ``tasks/<card>.md`` (backup first).

    Returns {"backup", "rollback"} or None when the token could not be removed without
    changing any other dependency (the file is then left untouched).
    """
    path = os.path.join(tasks_dir, f"{card}.md")
    text = _card_text(card, tasks_dir)
    if not text:
        return None
    before = parse_card_metadata(card, text).depends
    if token not in before:
        return None
    rx = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(token)}(?![A-Za-z0-9_-])")
    lines = text.split("\n")
    for i, line in enumerate(lines[:30]):
        stripped = line.strip()
        if stripped and _HEADER_BREAK_RE.match(stripped):
            break
        # only lines the parser reads the token from (prose elsewhere stays as written)
        if rx.search(line) and token in parse_card_metadata(card, line).depends:
            lines[i] = _tidy(rx.sub("", line))
    new_text = "\n".join(lines)
    expected = [d for d in before if d != token]
    if new_text == text or parse_card_metadata(card, new_text).depends != expected:
        return None
    os.makedirs(backups_dir, exist_ok=True)
    base = os.path.join(backups_dir, f"{card}.md.{time.strftime('%Y%m%d-%H%M%S')}")
    backup, n = base, 1
    while os.path.exists(backup):
        backup, n = f"{base}.{n}", n + 1
    with open(backup, "w", encoding="utf-8") as f:
        f.write(text)
    tmp = f"{path}.dep-audit.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(new_text)
    os.replace(tmp, path)
    return {"backup": backup, "rollback": f"cp {shlex.quote(backup)} {shlex.quote(path)}"}


def _atomic_drop(directory: str, name: str, body: str) -> str:
    os.makedirs(directory, exist_ok=True)
    part = os.path.join(directory, f".{name}.part")
    dest = os.path.join(directory, name)
    with open(part, "w", encoding="utf-8") as f:
        f.write(body)
    os.replace(part, dest)
    return dest


def submit_release(card: str, inbox_dir: str, tasks_dir: str, note: str) -> Optional[str]:
    """Drop an inbox ``release`` decision (validated first, like ``factory-inbox.sh submit``)."""
    from factory.inbox.schema import validate_file

    name = f"dep-audit-{time.strftime('%Y%m%d-%H%M%S')}-release-{card}.yaml"
    body = (f"release: [{card}]\norder: listed\nfrom: {SOURCE}\n"
            f"note: {json.dumps(note[:400])}\n")
    with tempfile.TemporaryDirectory(prefix="dep-audit-") as scratch:
        probe = os.path.join(scratch, name)
        with open(probe, "w", encoding="utf-8") as f:
            f.write(body)
        if validate_file(probe, tasks_dir):
            return None
    return _atomic_drop(inbox_dir, name, body)


def request_fix_round(card: str, round_num: int, handoffs_dir: str, note: str,
                      engine: str = "claude") -> str:
    """Drop a ``fix_round`` request file (handoffs/requests/; processed by the host request cron)."""
    if engine not in ("claude", "strands"):
        raise ValueError(f"fix_round engine must be claude or strands, not {engine!r}")
    rid = f"dep-audit-{time.strftime('%Y%m%d-%H%M%S')}-fix-{card}-r{round_num}"
    body = (f"id: {rid}\naction: fix_round\ncard: {card}\nround: {round_num}\n"
            f"engine: {engine}\nreviewer: claude\nfrom: {SOURCE}\nnote: {json.dumps(note[:400])}\n")
    return _atomic_drop(os.path.join(handoffs_dir, "requests"), f"{rid}.yaml", body)


def _send(event: str, summary: str, runner: Optional[Runner]) -> None:
    from factory.kanban.orchestrator import send_report  # lazy: orchestrator imports this module

    send_report(REPORT_CARD, event, summary[:900], runner=runner)


def _resequence_queue(inbox_dir: str, order: List[str]) -> bool:
    """Rewrite queue.json in ``order`` under the inbox lock.  False when busy or unchanged."""
    os.makedirs(os.path.join(inbox_dir, "state"), exist_ok=True)
    with open(os.path.join(inbox_dir, "state", ".lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        queue = load_queue(inbox_dir)
        rank = {c: i for i, c in enumerate(order)}
        new = sorted(queue, key=lambda e: (rank.get(e["card"], len(rank)), queue.index(e)))
        if [e["card"] for e in new] == [e["card"] for e in queue]:
            return False
        save_queue(inbox_dir, new)
        return True


# --- the audit --------------------------------------------------------------------------------

def _is_done(card: str, card_states: Dict[str, str], merged: Set[str]) -> bool:
    return card_states.get(card) in DONE_STATES or is_dep_merged(card, merged)


def _held_cards(tasks_dir: str) -> List[str]:
    try:
        return sorted(n[:-5] for n in os.listdir(tasks_dir) if n.startswith("factory-") and n.endswith(".hold"))
    except OSError:
        return []


def run_audit(
    tasks_dir: str,
    jobs_dir: str,
    inbox_dir: str,
    merged_cards: Set[str],
    card_states: Optional[Dict[str, str]] = None,
    in_flight: Iterable[str] = (),
    mode: str = "off",
    judge_fn: Optional[JudgeFn] = None,
    report_runner: Optional[Runner] = None,
    backups_dir: Optional[str] = None,
    lessons_path: Optional[str] = None,
    reports_dir: Optional[str] = None,
    flags_path: Optional[str] = None,
    health_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """One audit pass.  Returns a summary dict (also written to ``jobs/dep-audit.json``)."""
    mode = mode if mode in MODES else "off"
    states: Dict[str, str] = dict(card_states or {})
    in_flight_set = set(in_flight)
    handoffs_dir = os.path.dirname(os.path.abspath(tasks_dir))

    def state_of(c: str) -> str:
        if c not in states:
            try:
                states[c] = derive_card_state(c, tasks_dir, jobs_dir, merged_cards)[0]
            except Exception:
                states[c] = "unknown"
        return states[c]

    queue = load_queue(inbox_dir)
    waiting = load_waiting(inbox_dir)
    after_of = {e["card"]: e.get("after") for e in queue}
    for c, w in waiting.items():
        if isinstance(w, dict) and not after_of.get(c):
            after_of[c] = w.get("after")
    queued: List[str] = []
    for c in [e["card"] for e in queue] + [c for c in waiting if isinstance(c, str)]:
        if c not in queued and os.path.exists(os.path.join(tasks_dir, f"{c}.md")) \
                and not _is_done(c, states, merged_cards) and state_of(c) not in DONE_STATES:
            queued.append(c)
    held = [c for c in _held_cards(tasks_dir) if c not in queued
            and os.path.exists(os.path.join(tasks_dir, f"{c}.md"))
            and not _is_done(c, states, merged_cards) and state_of(c) not in DONE_STATES]
    builders = set(queued) | in_flight_set

    # 1. findings + dependency graph (edges card -> unmerged dep card)
    findings: List[Finding] = []
    graph: Dict[str, List[str]] = {}
    edge_token: Dict[Tuple[str, str], str] = {}
    todo = list(queued) + held
    seen: Set[str] = set()
    audited = set(todo)
    while todo:
        c = todo.pop(0)
        if c in seen:
            continue
        seen.add(c)
        meta = load_card_metadata(c, tasks_dir)
        edges: List[str] = []
        for tok in (meta.depends if meta else []):
            try:
                issue = classify_dep(tok, tasks_dir, jobs_dir, merged_cards, builders, states)
            except Exception as exc:
                issue = DepIssue(tok, "phantom", None, f"dependency {tok} unreadable ({type(exc).__name__})")
            if issue is None:
                continue
            if c in audited and issue.kind != "waiting":
                findings.append(Finding.of(c, issue))
            if issue.dep_card and issue.kind not in ("phantom", "alias_merged", "merged_unrecognized"):
                edges.append(issue.dep_card)
                edge_token.setdefault((c, issue.dep_card), tok)
                if issue.dep_card not in seen and not _is_done(issue.dep_card, states, merged_cards):
                    todo.append(issue.dep_card)
        a = after_of.get(c)
        if a and not _is_done(a, states, merged_cards) and a not in edges:
            edges.append(a)
            if a not in seen:
                todo.append(a)
        graph[c] = edges

    cycles = find_cycles(graph)
    for cyc in cycles:
        members = set(cyc)
        for c in cyc:
            for d in graph.get(c, []):
                if d in members and c in audited:
                    tok = edge_token.get((c, d))
                    findings.append(Finding(c, tok or f"after:{d}", "cycle", d,
                                            f"dependency cycle {' -> '.join(cyc)} ({c} -> {d})"))

    # 2. stale holds on audited cards and on held deps
    hold_cards = sorted({c for c in queued + held} | {f.dep_card for f in findings if f.kind == "held" and f.dep_card})
    holds = {c: info for c in hold_cards if (info := hold_info(c, tasks_dir, inbox_dir))}
    stale = {c: info for c, info in holds.items() if info["stale_by"]}

    # 3. proposed order
    live_queue = [e["card"] for e in queue if e["card"] in queued or e["card"] in in_flight_set]
    order = proposed_order(live_queue, graph, in_flight_set)

    result: Dict[str, Any] = {
        "ts": time.strftime("%F %T"), "mode": mode,
        "findings": [asdict(f) for f in findings],
        "cycles": cycles,
        "stale_holds": {c: {k: v for k, v in i.items() if k != "mtime"} for c, i in stale.items()},
        "queue_order": live_queue, "proposed_order": order,
        "actions": [], "applied": [], "edited": [], "report": None,
    }

    if mode != "off":
        actions = _plan(findings, stale, holds, queued, in_flight_set, order, live_queue,
                        tasks_dir, jobs_dir, handoffs_dir, merged_cards, states, judge_fn,
                        flags_path=flags_path, health_dir=health_dir)
        result["actions"] = actions
        if mode == "on":
            _apply(result, tasks_dir, jobs_dir, inbox_dir, handoffs_dir, report_runner,
                   backups_dir or default_backups_dir(), lessons_path or default_lessons_path(),
                   reports_dir or os.path.join(handoffs_dir, "reports"))

    try:
        _save_json(os.path.join(jobs_dir, AUDIT_FILE), result)
    except Exception:
        pass
    return result


def _plan(
    findings: List[Finding],
    stale: Dict[str, Dict[str, Any]],
    holds: Dict[str, Dict[str, Any]],
    queued: List[str],
    in_flight: Set[str],
    order: List[str],
    live_queue: List[str],
    tasks_dir: str,
    jobs_dir: str,
    handoffs_dir: str,
    merged_cards: Set[str],
    states: Dict[str, str],
    judge_fn: Optional[JudgeFn],
    flags_path: Optional[str] = None,
    health_dir: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Decide (not apply) the fix for each finding of a queued, not in-flight card."""
    from factory.runner.coder_fallback import _round_cap

    verdicts_path = os.path.join(jobs_dir, VERDICTS_FILE)
    verdicts = _load_json(verdicts_path)
    calls = 0
    actions: List[Dict[str, Any]] = []
    planned: Set[Tuple[str, str]] = set()

    def add(action: str, card: str, **kw: Any) -> None:
        key = (action, card if action != "drop_token" else f"{card}|{kw.get('token')}")
        if key in planned:
            return
        planned.add(key)
        actions.append({"action": action, "card": card, **kw})

    def unblock(f: Finding, why: str) -> None:
        dep = f.dep_card
        if f.kind == "held" and dep:
            info = holds.get(dep) or hold_info(dep, tasks_dir, os.path.join(handoffs_dir, "inbox"))
            if info:
                ok, block = _hold_releasable(dep, info, handoffs_dir)
                if ok:
                    add("release", dep, reason=f"{f.card} needs {dep}: {why}", hold_mtime=info["mtime"])
                    return
                add("blocker", f.card, token=f.token, kind=f.kind, reason=f"{f.detail}; {block}")
                return
        if f.kind in ("failed", "stalled") and dep and f.dep_state == "board-held":
            # board-held counts as in flight for the tick, but nothing is running: tell someone
            add("blocker", f.card, token=f.token, kind=f.kind,
                reason=f"{f.detail}; {dep} is held on the board; move it back to Ready")
            return
        if f.kind in ("failed", "stalled") and dep and dep not in in_flight:
            try:
                _, desc, rn, _ = derive_card_state(dep, tasks_dir, jobs_dir, merged_cards)
            except Exception:
                desc, rn = "", 0
            cap = _round_cap(dep, tasks_dir)
            engine, no_engine = fix_round_engine(dep, tasks_dir)
            if "merge failed" in desc:
                block = f"{dep}: {desc}; needs a manual merge"
            elif rn < 1:
                block = f"{dep} has no round to fix ({desc or f.dep_state}); clear tasks/{dep}.failed or release it"
            elif rn + 1 > cap:
                block = f"{dep} reached its round cap (r{rn} of {cap}); the Hermes auto cap policy (factory-80) raises it or holds it for re-scope"
            elif not engine:
                block = no_engine
            else:
                add("fix_round", dep, round=rn + 1, engine=engine, reason=f"{f.card} needs {dep}: {why}")
                return
            add("blocker", f.card, token=f.token, kind=f.kind, reason=f"{f.detail}; {block}")
            return
        if f.kind in ("failed", "stalled") and dep in in_flight:
            return  # a round is running; never interrupt it
        hint = {
            "phantom": "fix the token to a real factory-* id or remove it",
            "superseded": "point Depends at the superseding card",
            "merged_unrecognized": "confirm the merge (branch name differs?) or drop the token",
            "orphan": f"queue {dep} (inbox release) or drop the token",
            "cycle": "break the cycle: one side must not depend on the other",
        }.get(f.kind, "unblock the dependency by hand")
        add("blocker", f.card, token=f.token, kind=f.kind, reason=f"{f.detail}; {hint}")

    for f in findings:
        if f.card not in queued or f.card in in_flight:
            continue  # held cards are reported only; running cards are never touched
        if f.kind == "alias_merged":
            add("drop_token", f.card, token=f.token, kind=f.kind, reason=f.detail)
            continue
        if f.kind not in JUDGED_KINDS:
            continue
        text = _card_text(f.card, tasks_dir)
        key = f"{f.card}|{f.token}|{_sha(text)}"
        v = verdicts.get(key) or {}
        retry = v.get("needed") is None and time.time() - float(v.get("ts") or 0) > JUDGE_RETRY_S
        private = judge_privacy_block(f, tasks_dir)
        if private:
            # class P: no LLM judgment (the judge may be cloud); a person decides
            add("blocker", f.card, token=f.token, kind=f.kind,
                reason=f"{f.detail}; {private}: decide by hand whether {f.token} is needed")
            continue
        if not v or retry:
            gate = "" if judge_fn else cloud_judge_blocked(flags_path, health_dir)
            if gate:
                actions.append({"action": "pending_judgment", "card": f.card, "token": f.token,
                                "kind": f.kind, "reason": f"{f.detail}; judge skipped: {gate}"})
                continue
        if (not v or retry) and calls < MAX_JUDGE_PER_TICK:
            calls += 1
            try:
                raw = (judge_fn or claude_judge)(build_judge_prompt(f, tasks_dir))
            except Exception:
                raw = None
            needed, reason = parse_verdict(raw)
            v = {"needed": needed, "reason": reason, "ts": time.time(), "kind": f.kind}
            verdicts[key] = v
        if not v or v.get("needed") is None:
            actions.append({"action": "pending_judgment", "card": f.card, "token": f.token, "kind": f.kind,
                            "reason": f.detail})
            continue
        if v["needed"] is False:
            if f.kind == "cycle" and f.token.startswith("after:"):
                add("blocker", f.card, token=f.token, kind=f.kind,
                    reason=f"{f.detail}; sequential order is not needed: re-send the inbox decision as listed")
            else:
                add("drop_token", f.card, token=f.token, kind=f.kind,
                    reason=f"not needed: {v.get('reason') or 'judged not needed'} ({f.detail})")
        else:
            unblock(f, v.get("reason") or "judged needed")

    # a cycle needs one edge dropped, not all of them
    dropped_cycles: Set[str] = set()
    pruned: List[Dict[str, Any]] = []
    for a in actions:
        if a["action"] == "drop_token" and a.get("kind") == "cycle":
            cyc = next((f.detail for f in findings if f.card == a["card"] and f.token == a["token"]), "")
            sig = cyc.split(" (")[0]
            if sig in dropped_cycles:
                continue
            dropped_cycles.add(sig)
        pruned.append(a)
    actions = pruned

    for c, info in stale.items():
        if c in in_flight:
            continue
        ok, block = _hold_releasable(c, info, handoffs_dir)
        if ok:
            add("release", c, reason=f"stale hold: placed by {info['source'] or 'unknown'} at "
                                     f"{info['held_ts']}, superseded by release {info['stale_by']}",
                hold_mtime=info["mtime"])
        else:
            add("blocker", c, token="", kind="stale_hold",
                reason=f"stale hold (released later by {info['stale_by']}); {block}")

    if order != live_queue:
        actions.append({"action": "resequence", "card": "", "order": order,
                        "reason": "dependencies before dependents, in-flight first"})
    try:
        _save_json(verdicts_path, verdicts)
    except Exception:
        pass
    return actions


def _apply(
    result: Dict[str, Any],
    tasks_dir: str,
    jobs_dir: str,
    inbox_dir: str,
    handoffs_dir: str,
    report_runner: Optional[Runner],
    backups_dir: str,
    lessons_path: str,
    reports_dir: str,
) -> None:
    state_path = os.path.join(jobs_dir, STATE_FILE)
    state = _load_json(state_path)
    done: Dict[str, Any] = state.setdefault("done", {})
    applied: List[Dict[str, Any]] = result["applied"]
    blockers: List[str] = []
    changes = 0

    for a in result["actions"]:
        kind, card = a["action"], a["card"]
        try:
            if kind == "drop_token":
                if changes >= MAX_CHANGES_PER_TICK:
                    continue
                res = drop_dep_token(card, a["token"], tasks_dir, backups_dir)
                if not res:
                    key = f"blocker|{card}|{a['token']}|undroppable"
                    if key not in done:
                        done[key] = time.strftime("%F %T")
                        blockers.append(f"{card}: could not remove token {a['token']} cleanly "
                                        f"(edit tasks/{card}.md by hand): {a['reason']}")
                    continue
                changes += 1
                result["edited"].append(card)
                applied.append({**a, **res})
            elif kind == "release":
                key = f"release|{card}|{a.get('hold_mtime')}"
                if key in done or changes >= MAX_CHANGES_PER_TICK:
                    continue
                path = submit_release(card, inbox_dir, tasks_dir, a["reason"])
                if not path:
                    continue
                done[key] = time.strftime("%F %T")
                changes += 1
                applied.append({**a, "decision": path,
                                "rollback": f"factory-inbox.sh submit <hold decision for {card}>"})
            elif kind == "fix_round":
                key = f"fix|{card}|r{a['round']}"
                if key in done or changes >= MAX_CHANGES_PER_TICK:
                    continue
                path = request_fix_round(card, a["round"], handoffs_dir, a["reason"],
                                         engine=a.get("engine") or "claude")
                done[key] = time.strftime("%F %T")
                changes += 1
                applied.append({**a, "request": path, "rollback": f"rm {shlex.quote(path)} (before it is processed)"})
            elif kind == "resequence":
                if _resequence_queue(inbox_dir, a["order"]):
                    applied.append(a)
            elif kind == "blocker":
                key = f"blocker|{card}|{a.get('token')}|{a.get('kind')}"
                if key in done:
                    continue
                done[key] = time.strftime("%F %T")
                blockers.append(f"{card}: {a['reason']}")
        except Exception as exc:  # one failed action must not stop the rest (or the tick)
            print(f"dep_audit: {kind} {card} failed: {type(exc).__name__}: {exc}", file=sys.stderr)

    if not applied and not blockers:
        _save_json(state_path, state)
        return
    report = _write_report(result, blockers, reports_dir)
    result["report"] = report
    if applied:
        _append_lesson(applied, report, lessons_path)
        _send(CHANGE_EVENT, "dep-auditor: " + "; ".join(_describe(a) for a in applied)
              + (f" (report {report})" if report else ""), report_runner)
    if blockers:
        _send(BLOCKER_EVENT, "dep-auditor blocker: " + "; ".join(blockers)
              + (f" (report {report})" if report else ""), report_runner)
    state["last_report"] = report
    _save_json(state_path, state)


def _describe(a: Dict[str, Any]) -> str:
    k = a["action"]
    if k == "drop_token":
        return f"removed Depends token {a['token']} from {a['card']} ({a['reason']}); rollback: {a['rollback']}"
    if k == "release":
        return f"released hold on {a['card']} via inbox ({a['reason']})"
    if k == "fix_round":
        return f"requested fix_round r{a['round']} for {a['card']} ({a['reason']})"
    if k == "resequence":
        return f"re-sequenced inbox queue: {', '.join(a['order'])}"
    return f"{k} {a.get('card', '')}"


def _write_report(result: Dict[str, Any], blockers: List[str], reports_dir: str) -> Optional[str]:
    try:
        os.makedirs(reports_dir, exist_ok=True)
        path = os.path.join(reports_dir, f"{time.strftime('%Y%m%d-%H%M%S')}-dep-audit.md")
        lines = [f"# Dependency audit ({result['ts']}, dep_auditor={result['mode']})", ""]
        if result["applied"]:
            lines += ["## Changes", ""] + [f"- {_describe(a)}" for a in result["applied"]] + [""]
        if blockers:
            lines += ["## Blockers (need a human)", ""] + [f"- {b}" for b in blockers] + [""]
        if result["findings"]:
            lines += ["## Findings", ""] + [f"- {f['card']}: {f['kind']} `{f['token']}`: {f['detail']}"
                                            for f in result["findings"]] + [""]
        lines += ["## Queue", "", f"- before: {', '.join(result['queue_order']) or '(empty)'}",
                  f"- proposed: {', '.join(result['proposed_order']) or '(empty)'}", ""]
        rollbacks = [a["rollback"] for a in result["applied"] if a.get("rollback")]
        if rollbacks:
            lines += ["## Rollback", "", "```bash"] + rollbacks + ["```", ""]
        lines.append("No flags, caps, factory-job.sh or running rounds were touched.")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        return path
    except Exception:
        return None


def _append_lesson(applied: List[Dict[str, Any]], report: Optional[str], lessons_path: str) -> None:
    what = "; ".join(_describe(a).split("; rollback")[0] for a in applied if a["action"] != "resequence")
    if not what:
        return  # a re-sequence alone is routine, not a lesson
    line = (f"- [{time.strftime('%Y-%m-%d')}] dep-auditor (factory-76) fixed the queue: {what}. "
            f"Fix/rule: keep Depends lines to real, functionally needed factory-* ids; the tick audits "
            f"them every pass and drops/unblocks with a backup. (evidence: {report or 'jobs/dep-audit.json'})\n")
    try:
        os.makedirs(os.path.dirname(lessons_path), exist_ok=True)
        with open(lessons_path, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
