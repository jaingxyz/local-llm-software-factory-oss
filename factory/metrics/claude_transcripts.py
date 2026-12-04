"""Claude Code session transcripts as a token source (factory-92).

Every ``claude`` run (``claude -p`` builder or reviewer, or an interactive
session) writes a transcript to ``~/.claude/projects/<encoded cwd>/<session>.jsonl``
where ``<encoded cwd>`` is the working directory with every non-alphanumeric
character replaced by ``-``.  Factory rounds run Claude with the card worktree
(``…/factory-wt/<card>``) as cwd, so each card has its own project directory.

Each assistant record carries the API ``message.usage`` block
(``input_tokens``, ``output_tokens``, ``cache_read_input_tokens``,
``cache_creation_input_tokens``).  A message that streams several content
blocks is written once per block with the same ``message.id`` and the same
usage, so usage is de-duplicated by message id (the last record wins).
Real counts only: a session without usage records yields no row.

Attribution to (card, round, role):

* card: the path component of the record ``cwd`` that names a known card
  (the project dir name must also end with ``-<card>``);
* reviewer: the first user prompt starts ``READ-ONLY code review (round N)``
  (the factory-job.sh reviewer prompt), so the round is read from the prompt;
* builder: the first user prompt equals a round's ``<card>.rN.prompt``
  (``claude -p "$(cat $P)"``); when several rounds share a prompt the latest
  round started before the session wins;
* anything else in the card's worktree (an interactive session) is role
  ``interactive`` and goes to the round whose [start, end] window holds the
  session start, or to no round (card-level) when none does.

Only ids, numbers and a hash of the prompt head are kept; prompt text and
completions are never stored in the cache or the view.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Iterable, Optional

from factory.metrics import token_ledger as _tl

PROMPT_HEAD = 4000
REVIEW_PROMPT_RE = re.compile(r"^READ-ONLY code review \(round (\d+)\)")
WINDOW_SLACK_S = 300


def default_projects_dir() -> str:
    return os.environ.get("FACTORY_METRICS_CLAUDE_PROJECTS") or os.path.join(
        os.path.expanduser("~"), ".claude", "projects")


def prompt_key(text: str) -> str:
    """Hash of the normalised prompt head (the CLI drops trailing newlines from $(cat P))."""
    return hashlib.sha256((text or "").strip()[:PROMPT_HEAD].encode("utf-8", "replace")).hexdigest()[:24]


def _ts(v: Any) -> Optional[float]:
    if not isinstance(v, str) or not v:
        return None
    from datetime import datetime
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _nonneg(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _user_text(msg: Any) -> Optional[str]:
    if not isinstance(msg, dict):
        return None
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = [b.get("text") for b in c if isinstance(b, dict) and b.get("type") == "text"
                 and isinstance(b.get("text"), str)]
        return "\n".join(parts) if parts else None
    return None


def parse_transcript(lines: Iterable[str]) -> dict[str, Any]:
    """Per-session summary of one transcript file.

    ``{"sessions": {sid: {"cwd", "first_ts", "prompt_key", "review_round", "tot": [in, out, cache_read,
    cache_creation], "messages": n, "models": {model: output}}}}`` with usage de-duplicated by message id.
    A file normally holds one session; subagent files carry their parent's ``sessionId`` and are merged
    by the caller.
    """
    sessions: dict[str, dict[str, Any]] = {}
    for i, line in enumerate(lines):
        if '"usage"' not in line and '"user"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        sid = d.get("sessionId")
        if not isinstance(sid, str) or not sid:
            continue
        s = sessions.setdefault(sid, {"cwd": None, "first_ts": None, "prompt_key": None, "review_round": None,
                                      "usage": {}, "msg_model": {}, "models": {}})
        ts = _ts(d.get("timestamp"))
        if ts is not None and (s["first_ts"] is None or ts < s["first_ts"]):
            s["first_ts"] = ts
        if s["cwd"] is None and isinstance(d.get("cwd"), str):
            s["cwd"] = d["cwd"]
        msg = d.get("message")
        if d.get("type") == "user" and s["prompt_key"] is None and not d.get("isSidechain"):
            text = _user_text(msg)
            if text is not None:
                s["prompt_key"] = prompt_key(text)
                m = REVIEW_PROMPT_RE.match(text.lstrip())
                s["review_round"] = int(m.group(1)) if m else None
        if d.get("type") != "assistant" or not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
            continue
        u = msg["usage"]
        mid = msg.get("id") or d.get("requestId") or f"line{i}"
        s["usage"][str(mid)] = [_nonneg(u.get("input_tokens")), _nonneg(u.get("output_tokens")),
                                _nonneg(u.get("cache_read_input_tokens")),
                                _nonneg(u.get("cache_creation_input_tokens"))]
        model = msg.get("model")
        s["msg_model"][str(mid)] = model if isinstance(model, str) and model and not model.startswith("<") else None
    for s in sessions.values():  # cache totals only (message ids never repeat across files)
        usage = s.pop("usage")
        for mid, model in s.pop("msg_model").items():
            if model:
                s["models"][model] = s["models"].get(model, 0) + usage[mid][1]
        s["tot"] = [sum(u[i] for u in usage.values()) for i in range(4)]
        s["messages"] = len(usage)
    return {"sessions": sessions}


def _card_dirs(projects_dir: str, cards: set[str]) -> list[tuple[str, str]]:
    try:
        names = os.listdir(projects_dir)
    except OSError:
        return []
    out = []
    for name in sorted(names):
        for card in cards:
            if name.endswith("-" + re.sub(r"[^A-Za-z0-9]", "-", card)):
                out.append((card, os.path.join(projects_dir, name)))
    return out


def _files(project_dir: str) -> list[str]:
    out = []
    for root, _dirs, files in os.walk(project_dir):
        out.extend(os.path.join(root, f) for f in files if f.endswith(".jsonl"))
    return sorted(out)


def scan(projects_dir: str, cards: Iterable[str], cache: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    """Sessions with usage in the card worktrees' project dirs: one dict per (card, session).

    Parsed files are cached by (mtime, size) in *cache* (same pattern as the job-log backfill).
    """
    cache = cache if cache is not None else {}
    files_cache: dict[str, Any] = cache.setdefault("files", {})
    seen: set[str] = set()
    cards = {c for c in cards if c}
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for card, pdir in _card_dirs(projects_dir, cards):
        for path in _files(pdir):
            try:
                st = os.stat(path)
            except OSError:
                continue
            seen.add(path)
            ent = files_cache.get(path)
            if not ent or ent.get("mtime") != st.st_mtime or ent.get("size") != st.st_size:
                try:
                    with open(path, errors="replace") as f:
                        parsed = parse_transcript(f)
                except OSError:
                    continue
                ent = {"mtime": st.st_mtime, "size": st.st_size, "parsed": parsed}
                files_cache[path] = ent
            for sid, s in ent["parsed"]["sessions"].items():
                cwd = s.get("cwd") or ""
                if cwd and card not in cwd.split(os.sep):
                    continue  # project dir name collision; the cwd names another worktree
                m = merged.setdefault((card, sid), {"card": card, "session": sid, "first_ts": None,
                                                    "prompt_key": None, "review_round": None,
                                                    "tot": [0, 0, 0, 0], "messages": 0, "models": {}})
                if s["first_ts"] is not None and (m["first_ts"] is None or s["first_ts"] < m["first_ts"]):
                    m["first_ts"] = s["first_ts"]
                if s["prompt_key"] and not m["prompt_key"]:
                    m["prompt_key"], m["review_round"] = s["prompt_key"], s["review_round"]
                m["tot"] = [x + y for x, y in zip(m["tot"], s["tot"])]
                m["messages"] += s["messages"]
                for k, v in s["models"].items():
                    m["models"][k] = m["models"].get(k, 0) + v
    for stale in set(files_cache) - seen:
        files_cache.pop(stale, None)
    out = []
    for m in merged.values():
        if not m["messages"]:
            continue
        tot = m["tot"]
        out.append({"card": m["card"], "session": m["session"], "first_ts": m["first_ts"],
                    "prompt_key": m["prompt_key"], "review_round": m["review_round"],
                    "input": tot[0], "output": tot[1], "cache_read": tot[2], "cache_creation": tot[3],
                    "messages": m["messages"],
                    "model": max(m["models"], key=m["models"].get)[:96] if m["models"] else None})
    return sorted(out, key=lambda s: (s["card"], s["first_ts"] or 0, s["session"]))


def attribute(session: dict[str, Any], rounds: list[dict[str, Any]]) -> tuple[Optional[int], str]:
    """(round, role) for one scanned session.  *rounds*: this card's rounds with ``round``,
    ``started``/``ended`` (epoch s, may be None) and ``prompt_key`` (may be None)."""
    if session.get("review_round") is not None:
        return session["review_round"], "reviewer"
    ts = session.get("first_ts")
    pk = session.get("prompt_key")
    same = [r for r in rounds if pk and r.get("prompt_key") == pk]
    if same:
        before = [r for r in same if r.get("started") is not None and ts is not None
                  and r["started"] <= ts + WINDOW_SLACK_S]
        pick = max(before, key=lambda r: r["started"]) if before else min(
            same, key=lambda r: (r.get("started") is None, r.get("started") or 0, r["round"]))
        return pick["round"], "builder"
    if ts is not None:
        inside = [r for r in rounds if r.get("started") is not None and r.get("ended") is not None
                  and r["started"] - WINDOW_SLACK_S <= ts <= r["ended"] + WINDOW_SLACK_S]
        if inside:
            return max(inside, key=lambda r: r["started"])["round"], "interactive"
    return None, "interactive"


def entries(sessions: list[dict[str, Any]], rounds_by_card: dict[str, list[dict[str, Any]]]) -> list[_tl.LedgerEntry]:
    """Backfilled ledger rows (one per session) for the tokens view."""
    from datetime import datetime, timezone
    out = []
    for s in sessions:
        rnd, role = attribute(s, rounds_by_card.get(s["card"], []))
        ts = (datetime.fromtimestamp(s["first_ts"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
              if s.get("first_ts") is not None else "")
        out.append(_tl.LedgerEntry(
            engine="claude", card=s["card"], round=rnd, role=role, model_host="cloud",
            prompt_tokens=s["input"], completion_tokens=s["output"], cache_read_tokens=s["cache_read"],
            cache_creation_tokens=s["cache_creation"], model=s.get("model"),
            tokens_source="claude_transcript", backfilled=True, ts=ts, id=f"backfill:transcript:{s['session']}"))
    return out
