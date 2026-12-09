"""Plain-language titles and bodies for factory kanban cards.

This is the machine side of the readable-card standard in the local-factory
skill. Intake and planning write a plain title and a short Goal (or a heading
``card-id — summary``). The kanban mirror copies those onto the board the
dashboard actually shows: the card face uses ``title`` and the first lines of
``body`` (or ``latest_summary``). Lineage boards are out of scope.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional

DEFAULT_REPO_URL = "https://github.com/jaingxyz/local-llm-software-factory"
ENGINE_NAMES = {"hermes": "Hermes", "claude": "Claude", "agy": "agy"}
_STUB_TITLES = {"card", "task", "wip", "untitled"}
_CARD_ID = re.compile(r"factory-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")


def is_lineage_board(name: str) -> bool:
    """Lineage boards are a separate workstream and must not be mirrored."""
    return bool(name) and str(name).startswith("lineage-")


def engine_label(engine: str) -> str:
    if not engine or engine == "?":
        return ""
    return ENGINE_NAMES.get(engine.lower(), engine)


def _first_sentences(text: str, max_sentences: int = 3, max_chars: int = 400) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    if not text:
        return ""
    parts = re.split(r"(?<=[.!?])\s+", text)
    out: list[str] = []
    for part in parts:
        if not part:
            continue
        out.append(part)
        joined = " ".join(out)
        if len(out) >= max_sentences or len(joined) >= max_chars:
            break
    return " ".join(out)[:max_chars].rstrip()


def _section(markdown: str, name: str) -> str:
    m = re.search(rf"^## {re.escape(name)}\s*\n(.*?)(?=\n## |\Z)", markdown or "", re.S | re.M)
    if not m:
        return ""
    return _first_sentences(m.group(1))


def heading_and_summary(task_markdown: str) -> tuple[str, str]:
    """Return (plain title, 1–3 sentence summary) from a card's task file.

    Prefers a heading of the form ``card-id — summary``, then a Goal /
    Description / Summary section. Generic stub headings such as ``# card``
    are ignored so tests and unfinished drafts keep the card id as the title.
    """
    md = task_markdown or ""
    title_text = ""
    first = md.splitlines()[0] if md.splitlines() else ""
    m = re.match(r"^#\s+(.+?)\s*$", first)
    if m:
        head = m.group(1).strip()
        m2 = re.match(r"^(\S+)\s+[—–-]\s+(.+)$", head)
        if m2:
            title_text = m2.group(2).strip()
        elif head.lower() not in _STUB_TITLES and not re.fullmatch(_CARD_ID, head):
            title_text = head
    goal = _section(md, "Goal") or _section(md, "Description") or _section(md, "Summary")
    summary = goal or title_text
    title = title_text or (goal.split(".")[0].strip() if goal else "")
    return title.strip(), summary.strip()


def display_title(card_id: str, task_markdown: str = "") -> str:
    """Plain-language title with the card id in parentheses, or the id alone."""
    title, _ = heading_and_summary(task_markdown)
    title = re.sub(r"\s+", " ", title).strip()
    title = re.sub(rf"\s*\({re.escape(card_id)}\)\s*$", "", title)
    if not title or title == card_id:
        return card_id
    return f"{title} ({card_id})"


def _round_and_engine(desc: str, engine: str, round_num: Optional[int]) -> tuple[str, Optional[int]]:
    if not engine:
        m = re.search(r"engine=(\w+)", desc or "")
        if m:
            engine = m.group(1)
    if round_num is None:
        m = re.search(r"\br(\d+)\b", desc or "")
        if m:
            round_num = int(m.group(1))
    return engine, round_num


def plain_status(key: str, desc: str = "", engine: str = "", round_num: Optional[int] = None) -> str:
    """One plain-language status line for the card face and body."""
    engine, round_num = _round_and_engine(desc, engine, round_num)
    who = engine_label(engine)
    rnd = f" round {round_num}" if round_num is not None else ""
    key = (key or "").strip()

    if key == "building":
        return f"Building on {who or 'Hermes'}{rnd}."
    if key == "in-review":
        if who and round_num is not None:
            return f"In review after {who} round {round_num}."
        return "In review."
    if key == "approved":
        after = f" after {who}{rnd}" if who or rnd else ""
        return f"Approved{after}; waiting to merge."
    if key == "changes-requested":
        extra = ""
        m = re.search(r"fix round r(\d+)", desc or "")
        if m:
            extra = f" A fix round ({m.group(1)}) is next."
        elif "no more auto rounds" in (desc or ""):
            extra = " No more automatic rounds are left."
        on = f" on {who}{rnd}" if who or rnd else ""
        return f"Changes requested{on}.{extra}"
    if key == "merged":
        return "Merged."
    if key == "superseded":
        return "Superseded by a later card."
    if key == "held":
        why = ""
        m = re.search(r"last round r(\d+)", desc or "")
        if m:
            why = f" Last finished round was {m.group(1)}."
        return f"Held.{why}"
    if key == "queued":
        if "waiting on" in (desc or ""):
            wait = re.search(r"waiting on (\S+)", desc)
            who_wait = wait.group(1).rstrip(".,;") if wait else "a predecessor"
            return f"Queued, waiting on {who_wait}."
        if "stalled" in (desc or "").lower():
            return "Queued, but the queue is stalled: nothing is runnable or building."
        return "Queued."
    if key in ("blocked", "stuck"):
        why = re.sub(r"^blocked/stuck\s*", "", desc or "")
        why = re.sub(r"\((?:\.failed marker|\.hold marker)\)", "", why).strip(" ;")
        label = "Failed" if key == "blocked" or "fail" in why.lower() else "Stuck"
        return f"{label}: {why}." if why else f"{label}."
    if desc:
        text = desc.strip()
        if text and not text.endswith("."):
            text += "."
        return text[:1].upper() + text[1:] if text else key
    return (key or "unknown").replace("-", " ").capitalize() + "."


def repo_url_from_task(task_markdown: str, default: str = DEFAULT_REPO_URL) -> str:
    m = re.search(r"^Repo:\s*(\S+)", task_markdown or "", re.M)
    if not m:
        return default
    val = m.group(1).rstrip(".,;")
    if val.startswith("http://") or val.startswith("https://"):
        return val.rstrip("/")
    if "/" in val:
        return f"https://github.com/{val}"
    if val in {"local-llm-software-factory", "factory"}:
        return default
    return default


def pr_url(repo_url: str, number: Optional[int] = None, desc: str = "") -> Optional[str]:
    if number:
        return f"{repo_url.rstrip('/')}/pull/{int(number)}"
    m = re.search(r"https://github.com/[^/\s]+/[^/\s]+/pull/\d+", desc or "")
    if m:
        return m.group(0)
    m = re.search(r"PR #(\d+)", desc or "")
    if m:
        return f"{repo_url.rstrip('/')}/pull/{m.group(1)}"
    return None


def card_body(
    card_id: str,
    *,
    status_line: str,
    summary: str = "",
    pr: Optional[str] = None,
) -> str:
    """Body shown on the dashboard card face (first two lines) and in the drawer.

    Status (and the PR link, when present) come first so the clamped preview
    on the board is useful even before someone opens the card.
    """
    lines = [f"Status: {status_line}"]
    if pr:
        lines.append(f"PR: {pr}")
    lines.append("")
    if summary:
        lines.append(summary.strip())
        lines.append("")
    lines.append(f"Card: {card_id}")
    return "\n".join(lines)


def card_id_from_task(task: Mapping[str, Any]) -> Optional[str]:
    """Recover the factory card id from a kanban task, even after a title change."""
    if not task:
        return None
    key = str(task.get("idempotency_key") or "")
    if key.startswith("factory-card:"):
        cid = key.split(":", 1)[1].strip()
        if re.fullmatch(_CARD_ID, cid):
            return cid
    body = str(task.get("body") or "")
    m = re.search(r"handoffs/tasks/(factory-[A-Za-z0-9][\w-]*)\.md", body)
    if m:
        return m.group(1)
    m = re.search(r"(?i)(?:Factory card|Card id|Card)\s*:\s*(factory-[A-Za-z0-9][\w-]*)", body)
    if m:
        cid = m.group(1)
        return cid[:-3] if cid.endswith(".md") else cid
    title = str(task.get("title") or "")
    if re.fullmatch(_CARD_ID, title):
        return title
    m = re.search(rf"\(({_CARD_ID.pattern})\)\s*$", title)
    if m:
        return m.group(1)
    return None


def _title_confidence(title: str, card_id: str) -> int:
    """Lower is better: exact slug, then slug in parentheses, then body-only."""
    if title == card_id:
        return 0
    if title.endswith(f"({card_id})"):
        return 1
    return 2


def index_by_card_id(tasks: Iterable[Mapping[str, Any]]) -> dict[str, dict]:
    """Map factory card id -> task, preferring an exact or parenthesized title."""
    out: dict[str, dict] = {}
    best: dict[str, int] = {}
    for raw in tasks:
        if not isinstance(raw, Mapping):
            continue
        if raw.get("status") == "archived":
            continue
        task = dict(raw)
        cid = card_id_from_task(task)
        if not cid:
            continue
        conf = _title_confidence(str(task.get("title") or ""), cid)
        if cid not in out or conf < best[cid]:
            out[cid] = task
            best[cid] = conf
    return out
