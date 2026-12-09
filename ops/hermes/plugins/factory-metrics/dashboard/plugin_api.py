"""Factory metrics dashboard plugin — backend routes, mounted at /api/plugins/factory-metrics/.

Serves the snapshot written by the factory collector
(``python -m factory.metrics.collector refresh`` in local-llm-software-factory).
This file is self-contained on purpose: it imports nothing from the factory repo,
so it loads in the dashboard's own Python (cwd ``/``) without any sys.path setup.

Auth is the dashboard's: every ``/api/*`` route, including these, needs the session
token (loopback) or session cookie (gated bind); unauthenticated calls get 401 from
the host middleware.  No route here is public.

Config (``factory-metrics.json`` in the plugin root, written by
``ops/hermes/install-factory-metrics-plugin.sh``; env vars override):

* ``snapshot_path`` / ``FACTORY_METRICS_SNAPSHOT``   snapshot JSON to serve
* ``repo_dir``      / ``FACTORY_METRICS_REPO``       factory checkout (for refresh)
* ``python``        / ``FACTORY_METRICS_PYTHON``     factory venv python (for refresh)
* ``state_dir``     / ``FACTORY_METRICS_STATE_DIR``  passed through to the collector
* ``refresh_after_s``                                stale age that triggers a background refresh (300)

A stale snapshot is served immediately and a single background refresh is started
(local files only; no network).  This is the "light local timer": the page polls,
the collector runs at most once at a time.

Time windows (factory-89): ``GET /snapshot?range=1h|6h|24h|7d|30d|all`` and/or
``?from=<ISO-8601>&to=<ISO-8601>`` (no offset = America/Los_Angeles).  No parameters
(or ``range=all``) serves the all-time snapshot exactly as before.  A window runs
``python -m factory.metrics.window`` with the factory python; it filters the
per-event rows the collector wrote to ``factory-metrics-events.json`` (no log
re-parsing).  Results are cached per window until the events file changes
(windows that end "now" for at most ``WINDOW_TTL_S``).  Bad parameters get 400.

Board filter (factory-157): ``?board=<slug>`` (with or without a window) narrows the
view to one Kanban board through the same CLI (``--board``); no ``board`` or
``board=all`` is All boards.  An unknown or archived slug gets 400.  Every response
carries ``boards`` (slug, name) and ``board`` (the current selection) for the selector.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query

router = APIRouter()

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = PLUGIN_ROOT / "factory-metrics.json"
DEFAULT_REFRESH_AFTER_S = 300
EVENTS_FILENAME = "factory-metrics-events.json"
RANGES = ("1h", "6h", "24h", "7d", "30d", "all")
WINDOW_TTL_S = 60
WINDOW_TIMEOUT_S = 60
WINDOW_CACHE_MAX = 32
_TIME_RE = re.compile(r"^[0-9][0-9T:+\-. Zz]{0,63}$")
_BOARD_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

_window_lock = threading.Lock()
_window_cache: dict[tuple[str, str, str, str], tuple[float, float, dict[str, Any]]] = {}

_lock = threading.Lock()
_proc: Optional[subprocess.Popen] = None
_last_start = 0.0


def load_config() -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    try:
        with open(CONFIG_FILE) as f:
            d = json.load(f)
        if isinstance(d, dict):
            cfg.update(d)
    except (OSError, ValueError):
        pass
    for key, env in (("snapshot_path", "FACTORY_METRICS_SNAPSHOT"), ("repo_dir", "FACTORY_METRICS_REPO"),
                     ("python", "FACTORY_METRICS_PYTHON"), ("state_dir", "FACTORY_METRICS_STATE_DIR")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    if not cfg.get("snapshot_path"):
        base = cfg.get("state_dir") or (os.path.join(cfg["repo_dir"], "state") if cfg.get("repo_dir") else None)
        if base:
            cfg["snapshot_path"] = os.path.join(base, "metrics", "factory-metrics.json")
    return cfg


def _refreshing() -> bool:
    return _proc is not None and _proc.poll() is None


def start_refresh(cfg: dict[str, Any]) -> tuple[bool, str]:
    """Start one background collector run; (started, reason)."""
    global _proc, _last_start
    py, repo = cfg.get("python"), cfg.get("repo_dir")
    if not py or not repo or not os.path.exists(py) or not os.path.isdir(repo):
        return False, "refresh not configured (python/repo_dir)"
    with _lock:
        if _refreshing():
            return False, "already running"
        if time.time() - _last_start < 30:
            return False, "throttled"
        env = dict(os.environ)
        if cfg.get("state_dir"):
            env["FACTORY_METRICS_STATE_DIR"] = cfg["state_dir"]
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        _proc = subprocess.Popen([py, "-m", "factory.metrics.collector", "refresh"], cwd=repo, env=env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _last_start = time.time()
    return True, "started"


def read_snapshot(cfg: dict[str, Any]) -> tuple[Optional[dict[str, Any]], Optional[float]]:
    path = cfg.get("snapshot_path")
    if not path:
        return None, None
    try:
        age = time.time() - os.path.getmtime(path)
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None, None
    return (d if isinstance(d, dict) else None), age


def events_path(cfg: dict[str, Any]) -> Optional[str]:
    if cfg.get("events_path"):
        return cfg["events_path"]
    snap = cfg.get("snapshot_path")
    return os.path.join(os.path.dirname(snap), EVENTS_FILENAME) if snap else None


def window_params(range_: Optional[str], from_: Optional[str], to: Optional[str],
                  board: Optional[str] = None) -> Optional[tuple[str, str, str, str]]:
    """Normalised (range, from, to, board), or None for the all-time All-boards snapshot.
    Cheap syntax checks here (HTTPException 400); the collector's window module does the
    full validation (including unknown or archived boards)."""
    r = (range_ or "").strip().lower()
    f, t = (from_ or "").strip(), (to or "").strip()
    b = (board or "").strip().lower()
    if r and r not in RANGES:
        raise HTTPException(status_code=400, detail=f"invalid range: use one of {', '.join(RANGES)}")
    for name, v in (("from", f), ("to", t)):
        if v and not _TIME_RE.match(v):
            raise HTTPException(status_code=400, detail=f"invalid {name}: expected an ISO-8601 date-time")
    if r == "all" and (f or t):
        raise HTTPException(status_code=400, detail="range=all cannot be combined with from/to")
    if b == "all":
        b = ""
    if b and not _BOARD_RE.match(b):
        raise HTTPException(status_code=400, detail="invalid board: use all or a board slug")
    if not f and not t and r in ("", "all"):
        if not b:
            return None
        r = ""
    return r, f, t, b


def check_board(snap: Optional[dict[str, Any]], board: str) -> None:
    """400 for a slug the snapshot's board list does not carry (unknown or archived).
    Skipped when the snapshot has no board list yet; the window CLI checks again."""
    boards = (snap or {}).get("boards")
    if board and isinstance(boards, list) and board not in {x.get("slug") for x in boards if isinstance(x, dict)}:
        raise HTTPException(status_code=400, detail=f"unknown or archived board {board!r}")


def run_window(cfg: dict[str, Any], key: tuple[str, str, str, str]) -> tuple[Optional[dict[str, Any]], str]:
    """Windowed snapshot via the factory venv; (view or None, cache/miss reason)."""
    py, repo, ev = cfg.get("python"), cfg.get("repo_dir"), events_path(cfg)
    if not py or not repo or not os.path.exists(py) or not os.path.isdir(repo):
        return None, "time windows need python/repo_dir in the plugin config"
    try:
        ev_mtime = os.path.getmtime(ev) if ev else None
    except OSError:
        ev_mtime = None
    if ev_mtime is None:
        return None, f"no events file yet at {ev}: wait for the background refresh"
    r, f, t, b = key
    ends_now = bool(r or f) and not t and not (r and f)  # the window's end moves with the clock
    with _window_lock:  # held only for cache reads/writes, never across the subprocess
        hit = _window_cache.get(key)
    if hit and hit[0] == ev_mtime and (not ends_now or time.time() - hit[1] < WINDOW_TTL_S):
        return hit[2], "hit"
    cmd = [py, "-m", "factory.metrics.window", "--events", ev]
    for flag, v in (("--range", r), ("--from", f), ("--to", t), ("--board", b)):
        if v:
            cmd += [flag, v]
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        res = subprocess.run(cmd, cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, timeout=WINDOW_TIMEOUT_S)
        out = json.loads(res.stdout or "null")
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return None, f"window run failed: {type(e).__name__}"
    if res.returncode == 2 and isinstance(out, dict):
        raise HTTPException(status_code=400, detail=str(out.get("error") or "invalid window"))
    if res.returncode != 0 or not isinstance(out, dict):
        detail = out.get("error") if isinstance(out, dict) else f"exit {res.returncode}"
        return None, f"window run failed: {detail}"
    with _window_lock:
        if key not in _window_cache and len(_window_cache) >= WINDOW_CACHE_MAX:
            _window_cache.pop(min(_window_cache, key=lambda k: _window_cache[k][1]))
        _window_cache[key] = (ev_mtime, time.time(), out)
    return out, "miss"


@router.get("/snapshot")
def snapshot(range: Optional[str] = Query(None), from_: Optional[str] = Query(None, alias="from"),
             to: Optional[str] = Query(None), board: Optional[str] = Query(None)) -> dict[str, Any]:
    key = window_params(range, from_, to, board)
    cfg = load_config()
    snap, age = read_snapshot(cfg)
    if key is not None:
        check_board(snap, key[3])
    refresh_after = float(cfg.get("refresh_after_s") or DEFAULT_REFRESH_AFTER_S)
    refresh = (False, "fresh")
    if snap is None or age is None or age > refresh_after:
        refresh = start_refresh(cfg)
    meta = {"snapshot_path": cfg.get("snapshot_path"), "age_s": round(age, 1) if age is not None else None,
            "refresh": refresh[1], "refreshing": _refreshing()}
    if key is not None:
        view, why = run_window(cfg, key)
        meta["window_cache"] = why
        if view is None:
            windowed = bool(key[0] or key[1] or key[2])
            return {"status": "missing", "_served": meta,
                    "window": {"range": key[0] or "custom"} if windowed else None,
                    "boards": (snap or {}).get("boards"), "board": {"selected": key[3] or "all", "slug": key[3] or None},
                    "gaps": [{"source": "window", "detail": why}]}
        return {**view, "status": "ok", "_served": meta}
    if snap is None:
        return {"status": "missing", "_served": meta,
                "gaps": [{"source": "snapshot", "detail": "no snapshot yet: run `python -m factory.metrics.collector "
                          "refresh` in the factory repo, or wait for the background refresh"}]}
    return {**snap, "status": "ok", "_served": meta}


@router.post("/refresh")
def refresh() -> dict[str, Any]:
    started, reason = start_refresh(load_config())
    return {"started": started, "reason": reason}


@router.get("/health")
def health() -> dict[str, Any]:
    cfg = load_config()
    _, age = read_snapshot(cfg)
    return {"ok": True, "configured": bool(cfg.get("snapshot_path")), "age_s": age, "refreshing": _refreshing()}
