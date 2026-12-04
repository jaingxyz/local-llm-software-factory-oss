"""garvis-memory dashboard plugin — backend routes, mounted at /api/plugins/garvis-memory/ (factory-93).

Read-only view of the garvis memory KB (Markdown, ``~/code/garvis-memory``) and of the
garvis provider's activity journal (recalls, writes, refusals; written by
``ops/hermes/memory-provider/__init__.py``). Nothing here edits, deletes or commits.

Self-contained on purpose (stdlib + fastapi only, nothing from the factory repo), so it
loads in the dashboard's own Python. Auth is the dashboard's: every ``/api/*`` route needs
the session token (loopback) or session cookie (gated bind); no route here is public.

Every filesystem path comes from config, never from the request: ``garvis-memory.json`` in
the plugin root (written by ``ops/hermes/install-garvis-memory-plugin.sh``), env overrides:

* ``kb_root``          / ``GARVIS_KB_ROOT``       KB root (default ~/code/garvis-memory)
* ``flags_path``       / ``GARVIS_FLAGS_PATH``    factory-flags.yaml (flag mode)
* ``activity_log``     / ``GARVIS_ACTIVITY_LOG``  provider journal (default $HERMES_HOME/garvis-memory/activity.jsonl)
* ``hermes_home``      / ``HERMES_HOME``          for config.yaml (memory.provider) and plugins/garvis
* ``shared_authors``                              authors counted as trusted/shared (default ["dreaming"]);
                                                  every other entry counts as class P

The ``/file`` route only serves ``.md`` files that resolve inside the KB root. Data is
class P: shown only on this local, authenticated dashboard; nothing leaves the machine.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from fastapi import APIRouter

router = APIRouter()

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = PLUGIN_ROOT / "garvis-memory.json"
MEMORY_TYPES = ("policy", "preference", "fact", "episodic", "trace")
DEFAULT_SHARED_AUTHORS = ("dreaming",)
TZ_NAME = "America/Los_Angeles"
MAX_FILE_BYTES = 256 * 1024
MAX_JOURNAL_BYTES = 4 * 1024 * 1024
SEARCH_LIMIT = 50
_VERSION_RE = re.compile(r"^(.+)_v(\d+)$")

try:  # zoneinfo needs tzdata on some hosts; fall back to a fixed-rule PT
    from zoneinfo import ZoneInfo

    _PT = ZoneInfo(TZ_NAME)
except Exception:  # pragma: no cover - exercised only without tz database
    _PT = None


# --------------------------------------------------------------------------- config


def load_config() -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    try:
        with open(CONFIG_FILE) as f:
            d = json.load(f)
        if isinstance(d, dict):
            cfg.update(d)
    except (OSError, ValueError):
        pass
    for key, env in (("kb_root", "GARVIS_KB_ROOT"), ("flags_path", "GARVIS_FLAGS_PATH"),
                     ("activity_log", "GARVIS_ACTIVITY_LOG"), ("hermes_home", "HERMES_HOME")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    cfg.setdefault("hermes_home", os.path.expanduser("~/.hermes"))
    cfg.setdefault("kb_root", os.path.expanduser("~/code/garvis-memory"))
    cfg.setdefault("activity_log", os.path.join(cfg["hermes_home"], "garvis-memory", "activity.jsonl"))
    authors = cfg.get("shared_authors")
    cfg["shared_authors"] = [str(a) for a in authors] if isinstance(authors, list) else list(DEFAULT_SHARED_AUTHORS)
    for key in ("kb_root", "flags_path", "activity_log", "hermes_home"):
        if cfg.get(key):
            cfg[key] = os.path.expanduser(str(cfg[key]))
    return cfg


# --------------------------------------------------------------------------- time


def pt_time(value: Any) -> Optional[dict[str, str]]:
    """Epoch seconds or ISO-8601 -> {"iso": UTC ISO, "pt": "YYYY-MM-DD HH:MM PST|PDT"}."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        else:
            s = str(value).strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    utc = dt.astimezone(timezone.utc)
    if _PT is not None:
        local = utc.astimezone(_PT)
        label = local.tzname() or "PT"
    else:  # pragma: no cover
        local, label = utc, "UTC"
    return {"iso": utc.strftime("%Y-%m-%dT%H:%M:%SZ"), "pt": local.strftime("%Y-%m-%d %H:%M ") + label}


def _epoch(value: Any) -> float:
    t = pt_time(value)
    if not t:
        return 0.0
    return datetime.fromisoformat(t["iso"].replace("Z", "+00:00")).timestamp()


# --------------------------------------------------------------------------- KB


def _parse_entry(text: str) -> tuple[dict[str, str], str]:
    """Split ``---\\n- key: value\\n---\\n`` provenance from the body (KB writer format)."""
    meta: dict[str, str] = {}
    body = text
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            for line in text[4:end].splitlines():
                line = line.strip()
                if line.startswith("- ") and ": " in line:
                    k, v = line[2:].split(": ", 1)
                    meta[k.strip()] = v.strip()
            body = text[end + 5:]
    return meta, body


def _kb_root(cfg: dict[str, Any]) -> Optional[Path]:
    root = cfg.get("kb_root")
    if not root:
        return None
    p = Path(root).expanduser()
    try:
        p = p.resolve()
    except OSError:
        return None
    return p if p.is_dir() else None


def _iter_md(root: Path):
    """Markdown files under root (no hidden dirs, no symlinks leaving root)."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fn in sorted(filenames):
            if not fn.endswith(".md") or fn.startswith("."):
                continue
            p = Path(dirpath) / fn
            try:
                p.resolve().relative_to(root)
            except (OSError, ValueError):
                continue
            yield p


def scan_kb(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    root = _kb_root(cfg)
    if root is None:
        return []
    shared = set(cfg.get("shared_authors") or ())
    out: list[dict[str, Any]] = []
    for p in _iter_md(root):
        rel = p.relative_to(root).as_posix()
        parts = rel.split("/")
        kind = parts[0] if len(parts) > 1 and parts[0] in MEMORY_TYPES else "other"
        try:
            st = p.stat()
            text = p.read_text(encoding="utf-8", errors="replace") if st.st_size <= MAX_FILE_BYTES else ""
        except OSError:
            continue
        meta, body = _parse_entry(text)
        stem = p.stem
        m = _VERSION_RE.match(stem)
        author = meta.get("author") or "unknown"
        ts = meta.get("timestamp") or ""
        out.append({
            "path": rel, "memory_type": kind, "name": m.group(1) if m else stem,
            "version": int(m.group(2)) if m else 1, "author": author,
            "trust": "shared" if author in shared else "class_p",
            "ts_epoch": _epoch(ts) or st.st_mtime, "body": body,
        })
    return out


def _memories(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Entries in the five memory-type dirs (other KB Markdown, e.g. reports/, is not memory)."""
    return [e for e in entries if e["memory_type"] in MEMORY_TYPES]


def _counts(entries: list[dict[str, Any]]) -> dict[str, Any]:
    by_kind = {t: 0 for t in MEMORY_TYPES}
    by_author: dict[str, int] = {}
    by_trust = {"shared": 0, "class_p": 0}
    latest: dict[tuple[str, str], int] = {}
    other = len(entries) - len(_memories(entries))
    entries = _memories(entries)
    for e in entries:
        by_kind[e["memory_type"]] += 1
        by_author[e["author"]] = by_author.get(e["author"], 0) + 1
        by_trust[e["trust"]] += 1
        key = (e["memory_type"], e["name"])
        latest[key] = max(latest.get(key, 0), e["version"])
    superseded = sum(1 for e in entries if e["version"] < latest[(e["memory_type"], e["name"])])
    return {"total": len(entries), "current": len(entries) - superseded, "superseded_versions": superseded,
            "by_kind": by_kind, "by_source": dict(sorted(by_author.items(), key=lambda kv: -kv[1])),
            "by_trust": by_trust, "other_markdown_files": other}


def _entry_view(e: dict[str, Any], root: Path) -> dict[str, Any]:
    abs_path = str(root / e["path"])
    return {"path": e["path"], "abs_path": abs_path, "file_url": "file://" + quote(abs_path),
            "memory_type": e["memory_type"], "name": e["name"], "version": e["version"],
            "author": e["author"], "trust": e["trust"], "time": pt_time(e["ts_epoch"])}


# --------------------------------------------------------------------------- provider status


def _flag(flags_path: Optional[str], key: str) -> Optional[str]:
    if not flags_path:
        return None
    try:
        with open(flags_path, encoding="utf-8") as f:
            for line in f:
                if line.startswith(key + ":"):
                    return line.split(":", 1)[1].split("#", 1)[0].strip().strip("'\"")
    except OSError:
        return None
    return None


def _hermes_memory_provider(hermes_home: str) -> Optional[str]:
    """``memory.provider`` from $HERMES_HOME/config.yaml (line scan; reads only that key)."""
    try:
        with open(os.path.join(hermes_home, "config.yaml"), encoding="utf-8") as f:
            in_memory = False
            for line in f:
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                if not line[0].isspace():
                    in_memory = line.rstrip().startswith("memory:")
                    continue
                if in_memory:
                    m = re.match(r"^\s+provider:\s*([^#\s]+)", line)
                    if m and len(line) - len(line.lstrip()) <= 4:
                        return m.group(1).strip("'\"")
    except OSError:
        return None
    return None


def provider_status(cfg: dict[str, Any]) -> dict[str, Any]:
    hh = cfg.get("hermes_home") or ""
    root = _kb_root(cfg)
    installed = os.path.isfile(os.path.join(hh, "plugins", "garvis", "__init__.py"))
    selected = _hermes_memory_provider(hh)
    flags = {k: _flag(cfg.get("flags_path"), k) for k in ("memory_provider", "kb_mcp", "personal_memory")}
    reasons = []
    if not installed:
        reasons.append("provider plugin not installed in $HERMES_HOME/plugins/garvis")
    if selected != "garvis":
        reasons.append(f"Hermes memory.provider is {selected or 'unset'}, not garvis")
    if flags["memory_provider"] not in (None, "kb", "garvis"):  # factory-56b: "kb" (older value still read)
        reasons.append(f"factory flag memory_provider={flags['memory_provider']}")
    if root is None:
        reasons.append("KB root missing")
    return {
        "available": not reasons, "reasons": reasons, "plugin_installed": installed,
        "hermes_memory_provider": selected, "kb_root": cfg.get("kb_root"), "kb_root_exists": root is not None,
        "kb_is_git": bool(root and (root / ".git").exists()), "flags": flags,
        "flags_path": cfg.get("flags_path"), "activity_log": cfg.get("activity_log"),
        "activity_log_exists": os.path.isfile(cfg.get("activity_log") or ""),
        "shared_authors": cfg.get("shared_authors"),
    }


# --------------------------------------------------------------------------- activity journal


def read_activity(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Journal rows oldest -> newest (rotated ``.1`` first); bad lines skipped."""
    path = cfg.get("activity_log")
    rows: list[dict[str, Any]] = []
    if not path:
        return rows
    for p in (path + ".1", path):
        try:
            with open(p, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - MAX_JOURNAL_BYTES))
                data = f.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        lines = data.splitlines()
        if size > MAX_JOURNAL_BYTES and lines:
            lines = lines[1:]  # first line may be partial
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("event") in ("recall", "write", "refusal"):
                rows.append(row)
    return rows


def _row_view(row: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in row.items() if k != "ts"}
    out["time"] = pt_time(row.get("ts"))
    return out


def summarize_activity(rows: list[dict[str, Any]], limit: int = 50) -> dict[str, Any]:
    writes = [_row_view(r) for r in rows if r["event"] == "write"]
    refusals = [_row_view(r) for r in rows if r["event"] == "refusal"]
    sessions: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r["event"] != "recall":
            continue
        sid = str(r.get("session_id") or "(none)")
        s = sessions.setdefault(sid, {"session_id": sid, "events": 0, "injected": 0, "memories": {},
                                      "first": r.get("ts"), "last": r.get("ts")})
        s["events"] += 1
        s["injected"] += int(r.get("count") or 0)
        s["last"] = r.get("ts")
        s["agent_context"] = r.get("agent_context")
        for ref in r.get("refs") or []:
            if isinstance(ref, dict):
                label = "/".join(x for x in (ref.get("memory_type"), ref.get("filename")) if x)
                if label:
                    m = s["memories"].setdefault(label, {"memory": label, "times": 0, "via": []})
                    m["times"] += 1
                    if r.get("via") and r["via"] not in m["via"]:
                        m["via"].append(r["via"])
    recalls = []
    for s in sorted(sessions.values(), key=lambda s: str(s["last"] or ""), reverse=True)[:limit]:
        recalls.append({**s, "first": pt_time(s["first"]), "last": pt_time(s["last"]),
                        "memories": sorted(s["memories"].values(), key=lambda m: -m["times"])})
    last_write = next((w for w in reversed(writes) if w.get("status") in ("saved", "superseded", "queued")), None)
    return {"writes": list(reversed(writes))[:limit], "refusals": list(reversed(refusals))[:limit],
            "recalls": recalls, "totals": {"writes": len(writes), "refusals": len(refusals),
                                           "recall_events": sum(1 for r in rows if r["event"] == "recall"),
                                           "sessions": len(sessions)},
            "last_journal_write": last_write}


# --------------------------------------------------------------------------- views (pure; routes wrap them)


def overview(cfg: Optional[dict[str, Any]] = None, limit: int = 50) -> dict[str, Any]:
    cfg = cfg or load_config()
    limit = max(1, min(int(limit or 50), 200))
    entries = scan_kb(cfg)
    root = _kb_root(cfg)
    recent = sorted(_memories(entries), key=lambda e: e["ts_epoch"], reverse=True)[:limit]
    last = recent[0] if recent else None
    return {
        "status": "ok", "generated": pt_time(time.time()), "timezone": TZ_NAME,
        "provider": provider_status(cfg), "counts": _counts(entries),
        "last_write": _entry_view(last, root) if (last and root) else None,
        "recent_kb_changes": [_entry_view(e, root) for e in recent] if root else [],
        "activity": summarize_activity(read_activity(cfg), limit),
    }


def search(q: str, cfg: Optional[dict[str, Any]] = None, limit: int = SEARCH_LIMIT) -> dict[str, Any]:
    cfg = cfg or load_config()
    q = (q or "").strip()
    if not q:
        return {"status": "ok", "query": "", "total": 0, "results": []}
    if len(q) > 200:
        return {"status": "error", "message": "query too long (max 200 characters)"}
    root = _kb_root(cfg)
    if root is None:
        return {"status": "error", "message": "KB root missing"}
    limit = max(1, min(int(limit or SEARCH_LIMIT), 200))
    needle = q.lower()
    hits = []
    for e in scan_kb(cfg):
        in_title = needle in e["name"].lower() or needle in e["path"].lower()
        idx = e["body"].lower().find(needle)
        if not in_title and idx < 0:
            continue
        if idx >= 0:
            a, b = max(0, idx - 80), min(len(e["body"]), idx + len(q) + 80)
            snippet = ("…" if a else "") + " ".join(e["body"][a:b].split()) + ("…" if b < len(e["body"]) else "")
        else:
            snippet = " ".join(e["body"][:160].split())
        hits.append((0 if in_title else 1, -e["ts_epoch"], {**_entry_view(e, root), "snippet": snippet,
                                                            "match": "title" if in_title else "body"}))
    hits.sort(key=lambda h: (h[0], h[1]))
    return {"status": "ok", "query": q, "total": len(hits), "results": [h[2] for h in hits[:limit]]}


def read_file(path: str, cfg: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    cfg = cfg or load_config()
    root = _kb_root(cfg)
    if root is None:
        return {"status": "error", "message": "KB root missing"}
    rel = (path or "").strip()
    if not rel or rel.startswith(("/", "~")) or "\x00" in rel or not rel.endswith(".md"):
        return {"status": "error", "message": "invalid path"}
    try:
        p = (root / rel).resolve()
        p.relative_to(root)
    except (OSError, ValueError):
        return {"status": "error", "message": "invalid path"}
    if any(part.startswith(".") for part in p.relative_to(root).parts):
        return {"status": "error", "message": "invalid path"}
    if not p.is_file():
        return {"status": "error", "message": "not found"}
    if p.stat().st_size > MAX_FILE_BYTES:
        return {"status": "error", "message": "file too large to show"}
    meta, body = _parse_entry(p.read_text(encoding="utf-8", errors="replace"))
    abs_path = str(p)
    return {"status": "ok", "path": p.relative_to(root).as_posix(), "abs_path": abs_path,
            "file_url": "file://" + quote(abs_path), "provenance": meta, "content": body,
            "time": pt_time(_epoch(meta.get("timestamp")) or p.stat().st_mtime)}


# --------------------------------------------------------------------------- routes (GET only)


@router.get("/overview")
def overview_route(limit: int = 50) -> dict[str, Any]:
    return overview(limit=limit)


@router.get("/search")
def search_route(q: str = "", limit: int = SEARCH_LIMIT) -> dict[str, Any]:
    return search(q, limit=limit)


@router.get("/file")
def file_route(path: str = "") -> dict[str, Any]:
    return read_file(path)


@router.get("/health")
def health() -> dict[str, Any]:
    cfg = load_config()
    return {"ok": True, "kb_root_exists": _kb_root(cfg) is not None,
            "activity_log_exists": os.path.isfile(cfg.get("activity_log") or "")}
