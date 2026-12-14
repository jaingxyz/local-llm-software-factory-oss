"""One-way kanban mirror for every project board (extends ops/hermes/factory-kanban-sync.sh).

The factory board (``FACTORY_KANBAN_BOARD`` or ``software-factory``) keeps its own loop in the
sync script.  This module mirrors the other boards: each factory card goes to the board of its
target repo (the card-216 helpers :func:`factory.kanban.board_membership.card_repo` and
:func:`~factory.kanban.board_membership.repo_board`), and its task state comes from factory records:

    merged (jobs/<card>.merged) > running round > .hold / .failed > queue.json > no record
      done                        running         blocked             ready         todo

Rules (locked card decisions):

* Boards are never created.  A card whose repo has no board is skipped and reported.
* Only the newest version of a card family (``-v2``, ``-v3`` ...) is mirrored; older versions
  and cards superseded by a fixed phrase plus a card-id token are reported, never changed.
* Existing tasks are matched by stored card id first, then by title.  A matched task gets its
  title, body and status from factory records (a done task is never reopened).
* An unmatched open task is archived (never deleted) only when its title clearly names exactly
  one merged card on the same board; everything else is left alone and reported.
* Quiet: a run with nothing to change writes nothing (no backup, log line or report).
* First write lock: the armed marker stores the installed script's sha256.  A missing or
  mismatched marker makes the pass a dry run that writes only the report and then the marker.
* Every writing pass backs up each changed board DB once (``<board>.<timestamp>.db``).
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from factory.kanban.board_membership import card_repo, repo_board
from factory.kanban.card_text import (
    card_body,
    card_id_from_task,
    display_title,
    heading_and_summary,
    is_lineage_board,
)

ACTOR = "factory-kanban-sync"
ASSIGNEE = "factory-mirror"
DEFAULT_FACTORY_BOARD = "software-factory"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_KEEP = 3
CARD_FILE_RE = re.compile(r"factory-[^.]+")
CARD_TOKEN = r"factory-\d+[A-Za-z]?(?:-[A-Za-z0-9]+)*"
# Supersede detection: one fixed phrase immediately followed by a card-id token.  Inbox request
# ids (``Resubmit of 20261213-2215-...``) never start with ``factory-`` so they never count.
SUPERSEDES_RE = re.compile(rf"(?i)\b(?:supersedes|replaces|resubmit of)\s+(?:card\s+)?`?({CARD_TOKEN})")
SUPERSEDED_BY_RE = re.compile(rf"(?i)\b(?:superseded by|replaced by)\s+(?:card\s+)?`?({CARD_TOKEN})")
VERSION_RE = re.compile(r"^(?P<base>.+?)(?:-v(?P<n>\d+))?$")

# A running factory round maps to ``ready`` with a "Building, round N" body, not to ``running``:
# the mirror holds no claim, and the Hermes dispatcher's orphan reconciler requeues every
# unclaimed ``running`` task to ``ready`` on each tick, so writing ``running`` would flip back
# and forth on every pass.
TARGET = {"merged": "done", "running": "ready", "blocked": "blocked", "queued": "ready", "none": "todo"}
# Board statuses that already satisfy a state (Hermes promotes parentless todo tasks to ready;
# a task Hermes itself claimed as running is left alone for a running card).
ACCEPT = {"merged": {"done"}, "running": {"ready", "todo", "running"}, "blocked": {"blocked"},
          "queued": {"ready", "todo"}, "none": {"todo", "ready"}}
BACKUP_KEEP = 48  # newest per-board backups kept (same as the sync script's own KEEP)
CLOSED = {"done", "archived"}
_STOP = {"the", "and", "for", "with", "from", "into", "that", "this", "add", "card", "task", "factory"}


# --------------------------------------------------------------------------------------------
# Paths (every one overridable, so tests never touch a real path)
# --------------------------------------------------------------------------------------------
@dataclass
class Paths:
    tasks_dir: str
    jobs_dir: str
    queue_path: str
    boards_root: str
    backups_dir: str
    armed_marker: str
    report: str
    log: str

    def all(self) -> Dict[str, str]:
        return dict(self.__dict__)


ENV_KEYS = {
    "tasks_dir": "FACTORY_KANBAN_MIRROR_TASKS",
    "jobs_dir": "FACTORY_KANBAN_MIRROR_JOBS",
    "queue_path": "FACTORY_KANBAN_MIRROR_QUEUE",
    "boards_root": "FACTORY_KANBAN_BOARDS_ROOT",
    "backups_dir": "FACTORY_KANBAN_MIRROR_BACKUPS",
    "armed_marker": "FACTORY_KANBAN_MIRROR_ARMED",
    "report": "FACTORY_KANBAN_MIRROR_REPORT",
    "log": "FACTORY_KANBAN_SYNC_LOG",
}


def resolve_paths(env: Optional[Mapping[str, str]] = None, home: Optional[str] = None) -> Paths:
    env = os.environ if env is None else env
    home = home or env.get("HOME") or os.path.expanduser("~")
    handoffs = os.path.join(home, ".hermes", "handoffs")
    jobs = env.get(ENV_KEYS["jobs_dir"]) or os.path.join(handoffs, "jobs")
    tasks = env.get(ENV_KEYS["tasks_dir"]) or os.path.join(handoffs, "tasks")
    defaults = {
        "tasks_dir": tasks,
        "jobs_dir": jobs,
        "queue_path": os.path.join(os.path.dirname(tasks), "inbox", "state", "queue.json"),
        "boards_root": os.path.join(home, ".hermes", "kanban", "boards"),
        "backups_dir": os.path.join(home, "factory-backups", "kanban-sync"),
        "armed_marker": os.path.join(jobs, "kanban-mirror.armed"),
        "report": os.path.join(jobs, "kanban-mirror.report.md"),
        "log": os.path.join(jobs, "kanban-sync.log"),
    }
    return Paths(**{k: env.get(ENV_KEYS[k]) or v for k, v in defaults.items()})


# --------------------------------------------------------------------------------------------
# Log rotation and the armed marker
# --------------------------------------------------------------------------------------------
def rotate_log(path: str, max_bytes: int = LOG_MAX_BYTES, keep: int = LOG_KEEP) -> bool:
    """Rotate ``path`` to ``path.1`` once it exceeds ``max_bytes``; older copies shift up and
    only the oldest numbered copy (``path.<keep>``) is dropped.  Returns True when rotated."""
    try:
        if os.path.getsize(path) <= max_bytes:
            return False
    except OSError:
        return False
    for i in range(keep - 1, 0, -1):
        src = f"{path}.{i}"
        if os.path.exists(src):
            os.replace(src, f"{path}.{i + 1}")
    os.replace(path, f"{path}.1")
    return True


def script_hash(script_path: str) -> str:
    with open(script_path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def is_armed(marker: str, script_path: Optional[str]) -> bool:
    """Armed only when the marker exists and holds the current script's sha256."""
    if not script_path:
        return False
    try:
        with open(marker, encoding="utf-8") as f:
            stored = f.read().strip()
        return bool(stored) and stored == script_hash(script_path)
    except OSError:
        return False


def arm(marker: str, script_path: str) -> None:
    os.makedirs(os.path.dirname(marker) or ".", exist_ok=True)
    tmp = f"{marker}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(script_hash(script_path) + "\n")
    os.replace(tmp, marker)


# --------------------------------------------------------------------------------------------
# Cards: families, supersede detection, state, board
# --------------------------------------------------------------------------------------------
def _read(path: str, limit: int = 65536) -> str:
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read(limit)
    except OSError:
        return ""


def list_cards(tasks_dir: str) -> List[str]:
    out = []
    for p in glob.glob(os.path.join(tasks_dir, "factory-*.md")):
        name = os.path.basename(p)[:-3]
        if CARD_FILE_RE.fullmatch(name):
            out.append(name)
    return sorted(out)


def card_family(card: str) -> Tuple[str, int]:
    m = VERSION_RE.match(card)
    assert m  # the pattern matches any non-empty string
    return m.group("base"), int(m.group("n") or 1)


def select_cards(cards: Sequence[str], tasks_dir: str) -> Tuple[List[str], Dict[str, str]]:
    """(cards to mirror, {skipped card: reason}).  Newest version per family only; cards named
    after a supersede phrase in another card (or by their own "superseded by") are skipped."""
    skipped: Dict[str, str] = {}
    newest: Dict[str, Tuple[int, str]] = {}
    for c in cards:
        base, n = card_family(c)
        if base not in newest or n > newest[base][0]:
            newest[base] = (n, c)
    for c in cards:
        base, _ = card_family(c)
        if newest[base][1] != c:
            skipped[c] = f"superseded by {newest[base][1]}, not mirrored"
    known = set(cards)
    for c in cards:
        md = _read(os.path.join(tasks_dir, f"{c}.md"))
        if md.lstrip().upper().startswith("# SUPERSEDED"):
            skipped.setdefault(c, "superseded (task file heading), not mirrored")
        for m in SUPERSEDES_RE.finditer(md):
            old = m.group(1).rstrip(".,;:`")
            if old in known and old != c:
                skipped.setdefault(old, f"superseded by {c}, not mirrored")
        m = SUPERSEDED_BY_RE.search(md)
        if m:
            new = m.group(1).rstrip(".,;:`")
            if new != c:
                skipped.setdefault(c, f"superseded by {new}, not mirrored")
    return [c for c in cards if c not in skipped], skipped


def _first_line(path: str) -> str:
    for line in _read(path, 4096).splitlines():
        if line.strip():
            return re.sub(r"\s+", " ", line.strip())[:160]
    return ""


def _merged_info(path: str) -> Tuple[Optional[str], str]:
    text = _read(path, 8192)
    pr = re.search(r"^PR=\s*(https://\S+)", text, re.M)
    when = re.search(r"^when=\s*(.+)$", text, re.M)
    return (pr.group(1) if pr else None), (when.group(1).strip() if when else "")


def _latest_round(jobs_dir: str, card: str) -> Tuple[Optional[int], str]:
    best: Tuple[Optional[int], str] = (None, "")
    for f in glob.glob(os.path.join(jobs_dir, f"{glob.escape(card)}.r*.status")):
        m = re.search(r"\.r(\d+)\.status$", f)
        if m and (best[0] is None or int(m.group(1)) > best[0]):
            best = (int(m.group(1)), _read(f, 4096).strip())
    return best


@dataclass
class CardState:
    key: str           # merged | running | blocked | queued | none
    reason: str        # plain text for comments and the report
    status_line: str   # first body line
    pr: Optional[str] = None


def card_state(card: str, tasks_dir: str, jobs_dir: str, queued: Iterable[str]) -> CardState:
    """Factory record -> state, precedence merged > running > hold/failed > queued > none."""
    merged = os.path.join(jobs_dir, f"{card}.merged")
    if os.path.exists(merged):
        pr, when = _merged_info(merged)
        bits = " ".join(x for x in (pr or "", f"at {when}" if when else "") if x)
        return CardState("merged", f"merged {bits}".strip(), "Merged.", pr)
    rnd, st = _latest_round(jobs_dir, card)
    if rnd is not None and st.startswith("running"):
        return CardState("running", f"building, round {rnd}", f"Building, round {rnd}.")
    for ext, label in (("hold", "Held"), ("failed", "Failed")):
        p = os.path.join(tasks_dir, f"{card}.{ext}")
        if os.path.exists(p):
            why = _first_line(p) or f".{ext} marker"
            return CardState("blocked", f"{label.lower()}: {why}", f"{label}: {why.rstrip('.')}.")
    if card in set(queued):
        return CardState("queued", "queued", "Queued.")
    return CardState("none", "no factory record", "No factory record.")


def load_queue(path: str) -> List[str]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    entries = data.get("cards", []) if isinstance(data, dict) else []
    return [e["card"] for e in entries if isinstance(e, dict) and isinstance(e.get("card"), str)]


FALLBACK_DEFAULT_TARGET = "local-llm-software-factory"


def _targets_config() -> Tuple[Dict[str, Any], Optional[str]]:
    """(targets, default target) from config/targets.yaml.  Without PyYAML or a readable file,
    repo names still match board slugs and the factory repo still maps to the factory board."""
    try:
        from factory import targets as _targets
        from factory.kanban.target_merge import _config_path
        cfg = _targets._load(_config_path())
    except Exception:  # noqa: BLE001 - the host python3 may lack PyYAML
        cfg = {"targets": {}, "default": FALLBACK_DEFAULT_TARGET}
    return cfg.get("targets") or {}, cfg.get("default") or FALLBACK_DEFAULT_TARGET


def card_board(card: str, tasks_dir: str, jobs_dir: str, slugs: Iterable[str], factory_slug: str,
               targets: Optional[Tuple[Dict[str, Any], Optional[str]]] = None) -> Tuple[Optional[str], Optional[str]]:
    """(board slug, missing repo).  No repo record -> the factory board.  A repo with no board ->
    (None, repo)."""
    repo = card_repo(card, tasks_dir, jobs_dir)
    if not repo:
        return factory_slug, None
    tmap, default = targets if targets is not None else _targets_config()
    slug = repo_board(repo, tmap, default, set(slugs) | {factory_slug}, factory_slug)
    return (slug, None) if slug else (None, repo)


def discover_boards(boards_root: str) -> List[str]:
    return sorted(os.path.basename(os.path.dirname(p))
                  for p in glob.glob(os.path.join(boards_root, "*", "kanban.db")))


# --------------------------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------------------------
@dataclass
class Action:
    kind: str                     # create | edit | status | archive
    board: str
    card: str
    task_id: Optional[str] = None
    title: str = ""
    body: str = ""
    status: str = ""
    from_status: str = ""
    comment: str = ""

    def describe(self) -> str:
        if self.kind == "create":
            return f"{self.board}: create {self.card} [{self.status}] {self.title}"
        if self.kind == "status":
            return f"{self.board}: {self.card} {self.task_id} {self.from_status} -> {self.status} ({self.comment})"
        if self.kind == "archive":
            return f"{self.board}: archive {self.task_id} {self.title!r} ({self.comment})"
        return f"{self.board}: {self.card} {self.task_id} title/body updated"


@dataclass
class BoardPlan:
    board: str
    before: Dict[str, int] = field(default_factory=dict)
    actions: List[Action] = field(default_factory=list)
    unresolved: List[str] = field(default_factory=list)
    after: Dict[str, int] = field(default_factory=dict)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _tokens(text: str) -> set:
    return {t for t in _norm(text).split() if len(t) >= 3 and t not in _STOP and not t.isdigit()}


def _title_keys(card: str, md: str) -> set:
    head, _ = heading_and_summary(md)
    keys = {_norm(card), _norm(display_title(card, md))}
    if head:
        keys.add(_norm(head))
    return {k for k in keys if k}


def _counts(tasks: Iterable[Mapping[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for t in tasks:
        st = str(t.get("status") or "?")
        out[st] = out.get(st, 0) + 1
    return dict(sorted(out.items()))


def plan_board(board: str, tasks: List[Dict[str, Any]], cards: List[str], states: Dict[str, CardState],
               tasks_dir: str, skipped: Mapping[str, str], card_boards: Mapping[str, Optional[str]],
               queue: Sequence[str]) -> BoardPlan:
    """Plan the writes that make ``board`` reflect ``cards`` (already in creation order)."""
    plan = BoardPlan(board, before=_counts(tasks))
    md = {c: _read(os.path.join(tasks_dir, f"{c}.md")) for c in cards}
    live = [t for t in tasks if t.get("status") != "archived"]
    archived_ids = {card_id_from_task(t) for t in tasks if t.get("status") == "archived"}
    mapped: Dict[str, Dict[str, Any]] = {}
    unmapped: List[Dict[str, Any]] = []
    # 1. stored card id
    for t in live:
        cid = card_id_from_task(t)
        if cid and cid in md and cid not in mapped:
            mapped[cid] = t
            continue
        if cid and cid in skipped:
            plan.unresolved.append(f"task {t.get('id')} {t.get('title')!r}: card {cid} {skipped[cid]}; left as is")
            continue
        if cid and cid in card_boards and card_boards[cid] != board:
            plan.unresolved.append(f"task {t.get('id')} {t.get('title')!r}: card {cid} belongs to board "
                                   f"{card_boards[cid] or '(none)'}; left as is")
            continue
        t = dict(t)
        t["_cid"] = cid
        unmapped.append(t)
    # 2. title
    keys = {c: _title_keys(c, md[c]) for c in cards if c not in mapped}
    rest: List[Dict[str, Any]] = []
    for t in unmapped:
        tn = _norm(str(t.get("title") or ""))
        hits = [c for c, ks in keys.items() if c not in mapped and tn in ks]
        if len(hits) == 1 and not t.get("_cid"):
            mapped[hits[0]] = t
        else:
            rest.append(t)
    # 3. mapped tasks follow factory records; missing ones are created
    after = {str(t.get("id")): str(t.get("status")) for t in tasks}
    for c in cards:
        st = states[c]
        title = display_title(c, md[c])
        _, summary = heading_and_summary(md[c])
        body = card_body(c, status_line=st.status_line, summary=summary, pr=st.pr)
        target = TARGET[st.key]
        t = mapped.get(c)
        if t is None and c in archived_ids:
            plan.unresolved.append(f"card {c}: its task is archived; not recreated")
            continue
        if t is None:
            note = f"created by {ACTOR}: {st.reason}"
            plan.actions.append(Action("create", board, c, title=title, body=body, status=target, comment=note))
            after[f"new:{c}"] = target
            if st.key == "none":
                plan.unresolved.append(f"card {c}: no factory record; created in todo")
            continue
        tid, cur = str(t.get("id")), str(t.get("status") or "")
        if cur == "done" and target != "done":
            plan.unresolved.append(f"task {tid} {c}: done on the board but factory says {st.reason}; not reopened")
            continue
        if (t.get("title") or "") != title or (t.get("body") or "") != body:
            plan.actions.append(Action("edit", board, c, tid, title=title, body=body))
        if cur in ACCEPT[st.key]:
            continue
        plan.actions.append(Action("status", board, c, tid, status=target, from_status=cur,
                                   comment=f"status -> {target}: {st.reason}"))
        after[tid] = target
    # 4. unmapped tasks: archive only a clear match to exactly one merged card on this board
    merged = [c for c in cards if states[c].key == "merged"]
    for t in rest:
        tid, cur, ttl = str(t.get("id")), str(t.get("status") or ""), str(t.get("title") or "")
        if cur in CLOSED:
            continue
        cover = _covering_card(t, merged, md)
        if cover and cur != "running":
            plan.actions.append(Action("archive", board, cover, tid, title=ttl, from_status=cur,
                                       comment=f"archived by {ACTOR}: work covered by merged card {cover}"))
            after[tid] = "archived"
        else:
            plan.unresolved.append(f"task {tid} {ttl!r} [{cur}]: no factory card maps to it; left as is")
    plan.after = _counts({"status": s} for s in after.values())
    return plan


def _covering_card(task: Mapping[str, Any], merged: List[str], md: Mapping[str, str]) -> Optional[str]:
    """The single merged card whose title clearly covers this task's title, else None."""
    cid = task.get("_cid")
    if cid in merged:
        return cid  # a duplicate task naming a merged card
    toks = _tokens(str(task.get("title") or ""))
    if len(toks) < 2:
        return None
    hits = []
    for c in merged:
        head, _ = heading_and_summary(md[c])
        ctoks = _tokens(f"{c} {head}")
        if toks <= ctoks:
            hits.append(c)
    return hits[0] if len(hits) == 1 else None


# --------------------------------------------------------------------------------------------
# Board DB access (sqlite, schema-tolerant)
# --------------------------------------------------------------------------------------------
def read_tasks(db: str) -> List[Dict[str, Any]]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        con.row_factory = sqlite3.Row
        return [dict(r) for r in con.execute("SELECT * FROM tasks ORDER BY rowid")]
    finally:
        con.close()


def _columns(con: sqlite3.Connection, table: str) -> Dict[str, Tuple[bool, Any]]:
    """{column: (notnull, default)}; empty when the table is missing."""
    return {r[1]: (bool(r[3]), r[4]) for r in con.execute(f"PRAGMA table_info({table})")}  # noqa: S608 - fixed names


def backup_db(db: str, backups_dir: str, board: str, stamp: str) -> str:
    os.makedirs(backups_dir, exist_ok=True)
    dst = os.path.join(backups_dir, f"{board}.{stamp}.db")
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    out = sqlite3.connect(dst)
    try:
        with out:
            src.backup(out)
    finally:
        out.close()
        src.close()
    if os.path.getsize(dst) == 0:
        raise sqlite3.OperationalError("backup produced 0-byte file")
    prune_backups(backups_dir, board, BACKUP_KEEP)
    return dst


def prune_backups(backups_dir: str, board: str, keep: int = BACKUP_KEEP) -> None:
    """Keep the newest ``keep`` ``<board>.<timestamp>.db`` copies; only our own files are removed."""
    pat = re.compile(r"^" + re.escape(board) + r"\.\d{8}-\d{6}\.db$")
    own = sorted(f for f in os.listdir(backups_dir) if pat.match(f))
    for old in own[:-keep] if keep > 0 else []:
        os.remove(os.path.join(backups_dir, old))


def _event(con: sqlite3.Connection, cols: Dict[str, Any], tid: str, kind: str, payload: Dict[str, Any], now: int) -> None:
    if not cols:
        return
    row = {"task_id": tid, "kind": kind, "payload": json.dumps(payload), "created_at": now}
    row = {k: v for k, v in row.items() if k in cols}
    con.execute(f"INSERT INTO task_events ({','.join(row)}) VALUES ({','.join('?' * len(row))})",  # noqa: S608
                tuple(row.values()))


def _comment(con: sqlite3.Connection, ccols: Dict[str, Any], ecols: Dict[str, Any], tid: str, text: str, now: int) -> None:
    if ccols and "task_id" in ccols and "body" in ccols:
        row = {"task_id": tid, "author": ACTOR, "body": text, "created_at": now}
        row = {k: v for k, v in row.items() if k in ccols}
        con.execute(f"INSERT INTO task_comments ({','.join(row)}) VALUES ({','.join('?' * len(row))})",  # noqa: S608
                    tuple(row.values()))
    else:
        _event(con, ecols, tid, "commented", {"by": ACTOR, "body": text}, now)


def apply_actions(db: str, actions: List[Action], now: Optional[int] = None) -> List[str]:
    """Apply a board plan in one transaction; returns one log line per applied action."""
    now = int(now or time.time())
    done: List[str] = []
    con = sqlite3.connect(db, timeout=30)
    try:
        tcols = _columns(con, "tasks")
        ecols = _columns(con, "task_events")
        ccols = _columns(con, "task_comments")
        with con:
            for a in actions:
                if a.kind == "create":
                    tid = f"t_{uuid.uuid4().hex[:8]}"
                    row = {"id": tid, "title": a.title, "body": a.body, "status": a.status, "assignee": ASSIGNEE,
                           "created_by": ACTOR, "created_at": now, "priority": 0,
                           "idempotency_key": f"factory-card:{a.card}"}
                    row = {k: v for k, v in row.items() if k in tcols}
                    missing = [c for c, (nn, dflt) in tcols.items() if nn and dflt is None and c not in row]
                    if missing:
                        done.append(f"{a.board}: cannot create {a.card}: unknown required columns {missing}")
                        continue
                    con.execute(f"INSERT INTO tasks ({','.join(row)}) VALUES ({','.join('?' * len(row))})",  # noqa: S608
                                tuple(row.values()))
                    _event(con, ecols, tid, "created", {"by": ACTOR, "status": a.status}, now)
                    _comment(con, ccols, ecols, tid, a.comment, now)
                elif a.kind == "edit":
                    con.execute("UPDATE tasks SET title=?, body=? WHERE id=?", (a.title, a.body, a.task_id))
                elif a.kind in ("status", "archive"):
                    dest = "archived" if a.kind == "archive" else a.status
                    sets, args = ["status=?"], [dest]
                    if dest == "done" and "completed_at" in tcols:
                        sets.append("completed_at=?")
                        args.append(now)
                    if dest == "archived" and "archived_at" in tcols:
                        sets.append("archived_at=?")
                        args.append(now)
                    for c in ("claim_lock", "claim_expires", "worker_pid"):
                        if c in tcols:
                            sets.append(f"{c}=NULL")
                    n = con.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=? AND status=?",  # noqa: S608
                                    (*args, a.task_id, a.from_status)).rowcount
                    if n != 1:
                        done.append(f"{a.board}: {a.task_id} changed under us; skipped {a.kind}")
                        continue
                    _event(con, ecols, a.task_id, dest, {"by": ACTOR, "from": a.from_status}, now)
                    _comment(con, ccols, ecols, a.task_id, a.comment, now)
                done.append(a.describe())
    finally:
        con.close()
    return done


# --------------------------------------------------------------------------------------------
# Report and run
# --------------------------------------------------------------------------------------------
def render_report(plans: List[BoardPlan], skipped: Mapping[str, str], missing: Mapping[str, str],
                  mode: str) -> str:
    lines = ["# Kanban mirror report", "", f"Mode: {mode}", ""]
    for p in plans:
        lines.append(f"## Board {p.board}")
        lines.append(f"- before: {json.dumps(p.before, sort_keys=True)}")
        lines.append(f"- after: {json.dumps(p.after, sort_keys=True)}")
        arch = [a for a in p.actions if a.kind == "archive"]
        lines.append(f"- planned changes: {len(p.actions)} (archived: {len(arch)})")
        for a in p.actions:
            lines.append(f"  - {a.describe()}")
        lines.append(f"- unresolved: {len(p.unresolved)}")
        lines.extend(f"  - {u}" for u in p.unresolved)
        lines.append("")
    lines.append(f"## Cards on boards that do not exist: {len(missing)}")
    lines.extend(f"- {c}: repo {r}" for c, r in sorted(missing.items()))
    lines.append("")
    lines.append(f"## Superseded or older versions, not mirrored: {len(skipped)}")
    lines.extend(f"- {c}: {why}" for c, why in sorted(skipped.items()))
    lines.append("")
    return "\n".join(lines)


def _write_if_changed(path: str, text: str) -> bool:
    if _read(path, 1 << 22) == text:
        return False
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    return True


def _log(path: str, lines: Iterable[str]) -> None:
    lines = list(lines)
    if not lines:
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "a", encoding="utf-8") as f:
        for line in lines:
            f.write(f"{stamp} kanban-mirror {line}\n")


def factory_board_cards(paths: Paths, factory_slug: str) -> List[str]:
    """Cards the sync script's own factory-board loop should mirror (newest versions, factory repo)."""
    cards, _ = select_cards(list_cards(paths.tasks_dir), paths.tasks_dir)
    slugs = discover_boards(paths.boards_root)
    tcfg = _targets_config()
    return [c for c in cards
            if card_board(c, paths.tasks_dir, paths.jobs_dir, slugs, factory_slug, tcfg)[0] == factory_slug]


def build_plans(paths: Paths, factory_slug: str) -> Tuple[List[BoardPlan], Dict[str, str], Dict[str, str]]:
    all_cards = list_cards(paths.tasks_dir)
    cards, skipped = select_cards(all_cards, paths.tasks_dir)
    slugs = discover_boards(paths.boards_root)
    tcfg = _targets_config()
    boards_of: Dict[str, Optional[str]] = {}
    missing: Dict[str, str] = {}
    for c in all_cards:
        slug, repo = card_board(c, paths.tasks_dir, paths.jobs_dir, slugs, factory_slug, tcfg)
        boards_of[c] = slug
        if repo and c in cards:
            missing[c] = repo
    queue = load_queue(paths.queue_path)
    qpos = {c: i for i, c in enumerate(queue)}
    plans: List[BoardPlan] = []
    for board in slugs:
        if board in (factory_slug, "default") or is_lineage_board(board):
            continue
        mine = [c for c in cards if boards_of.get(c) == board]
        states = {c: card_state(c, paths.tasks_dir, paths.jobs_dir, queue) for c in mine}
        # creation order: queued cards in queue order, then the rest by id
        mine.sort(key=lambda c: (0, qpos[c], c) if states[c].key == "queued" and c in qpos else (1, 0, c))
        db = os.path.join(paths.boards_root, board, "kanban.db")
        try:
            tasks = read_tasks(db)
        except sqlite3.Error as e:
            p = BoardPlan(board)
            p.unresolved.append(f"board DB unreadable ({type(e).__name__}); skipped")
            plans.append(p)
            continue
        plans.append(plan_board(board, tasks, mine, states, paths.tasks_dir, skipped, boards_of, queue))
    return plans, skipped, missing


def run(paths: Paths, *, factory_slug: str = DEFAULT_FACTORY_BOARD, script_path: Optional[str] = None,
        dry_run: bool = False, out=None) -> int:
    """One mirror pass.  Returns the number of applied actions."""
    out = out or sys.stdout
    plans, skipped, missing = build_plans(paths, factory_slug)
    if dry_run:
        for p in plans:
            for a in p.actions:
                print(f"dry-run: {a.describe()}", file=out)
        return 0
    if not is_armed(paths.armed_marker, script_path):
        # First pass after install (or a changed script): report only, then arm.
        _write_if_changed(paths.report, render_report(plans, skipped, missing, "dry run (not armed yet)"))
        # Silent on purpose: factory-report.sh appends stdout to kanban-sync.log, which an
        # unarmed pass must leave byte-for-byte unchanged; the planned changes are in the report.
        if script_path:
            arm(paths.armed_marker, script_path)
        return 0
    applied = 0
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for p in plans:
        if not p.actions:
            continue
        db = os.path.join(paths.boards_root, p.board, "kanban.db")
        try:
            backup_db(db, paths.backups_dir, p.board, stamp)
        except (sqlite3.Error, OSError) as e:
            _log(paths.log, [f"{p.board}: backup failed ({type(e).__name__}: {e}); board not written"])
            continue
        lines = apply_actions(db, p.actions)
        applied += len(lines)
        _log(paths.log, lines)
    if applied or not os.path.exists(paths.report):
        _write_if_changed(paths.report, render_report(plans, skipped, missing, "write"))
    return applied


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m factory.kanban.mirror_boards")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="mirror every project board")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--script", help="installed sync script (its sha256 arms the first write)")
    r.add_argument("--factory-board", default=os.environ.get("FACTORY_KANBAN_BOARD") or DEFAULT_FACTORY_BOARD)
    sub.add_parser("rotate-log", help="rotate kanban-sync.log by size")
    f = sub.add_parser("factory-cards", help="cards the factory board loop mirrors")
    f.add_argument("--factory-board", default=os.environ.get("FACTORY_KANBAN_BOARD") or DEFAULT_FACTORY_BOARD)
    a = ap.parse_args(argv)
    paths = resolve_paths()
    if a.cmd == "rotate-log":
        rotate_log(paths.log, int(os.environ.get("FACTORY_KANBAN_SYNC_LOG_MAX") or LOG_MAX_BYTES))
        return 0
    if a.cmd == "factory-cards":
        print("\n".join(factory_board_cards(paths, a.factory_board)))
        return 0
    run(paths, factory_slug=a.factory_board, script_path=a.script, dry_run=a.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
