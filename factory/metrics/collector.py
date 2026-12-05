"""Live factory metrics collector (factory-58).

Reads only local records and writes one JSON snapshot that the Hermes
dashboard plugin (``ops/hermes/plugins/factory-metrics``) serves at
``/factory-metrics``.  Every number comes from a file listed below; a
missing or unparseable source is recorded under ``gaps`` and its figures are
left ``None``.  Nothing here calls the network or a paid API.

Sources (all overridable on :class:`Sources`):

* ``~/.hermes/handoffs/jobs``   ``<card>.rN.status`` / ``.tests.log`` / ``.prompt``
  and ``.review.md.<reviewer>``; ``req-*`` (human-requested reruns).
* ``~/.hermes/handoffs/tasks``  ``factory-*.md`` / ``.done`` / ``.failed`` /
  ``.hold`` / ``.hold-note`` and cap-raise backup markers.
* ``~/.hermes/kanban/boards/software-factory/kanban.db`` (opened ``mode=ro``).
* ``git`` history of the factory repo (merge commits + ``--shortstat``).
* ``/tmp/rapidmlx/serve.log`` (or ``$FACTORY_METRICS_SERVE_LOG``), parsed
  incrementally from a stored byte offset.
* ``bench/results/s0-slots-*.jsonl`` (24 Oct S0 bench) if present.
* ``$FACTORY_METRICS_HEALTH_LOG`` (optional) and ``<state>/breaker-events.jsonl``.
* factory-59 contract (:mod:`factory.metrics.api`): token summary and
  authorship survival.
* ``<state>/metrics/github-prs.json`` (optional cached PR file; never fetched).
* factory-82 tokens view (:mod:`factory.metrics.tokens_view`): ``<state>/engine-token-ledger.jsonl``
  plus real counts backfilled from ``<card>.rN.log`` / ``<card>.rN.claude.json``.

Outputs (``<state>`` = ``$FACTORY_METRICS_STATE_DIR`` or ``<repo>/state``,
``state/metrics/`` is gitignored):

* ``<state>/metrics/factory-metrics.json``        snapshot (kind ``factory.metrics_snapshot``)
* ``<state>/metrics/factory-metrics-cache.json``  incremental cache

CLI: ``python -m factory.metrics.collector refresh [--print]``.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Optional
from zoneinfo import ZoneInfo

from factory.flags import REPO_ROOT
from factory.metrics import token_ledger as _tl

SCHEMA_VERSION = 1
SNAPSHOT_FILENAME = "factory-metrics.json"
EVENTS_FILENAME = "factory-metrics-events.json"  # factory-89: per-event rows for time-window views
EVENTS_KIND = "factory.metrics_events"
CACHE_FILENAME = "factory-metrics-cache.json"
GITHUB_PRS_FILENAME = "github-prs.json"
TZ = ZoneInfo("America/Los_Angeles")
SAMPLE_CAP = 5000  # per model per metric; keeps the cache bounded

LOCAL_ENGINES = {"strands", "hermes", "qwen", "qwen_local", "local"}
SUBSCRIPTION_ENGINES = {"claude", "agy"}
CLOUD_MARKERS = ("cloud", "cursor", "managed", "gpu", "codex")

Runner = Callable[[list[str]], Any]


def _home(*p: str) -> str:
    return os.path.join(os.path.expanduser("~"), *p)


@dataclass
class Sources:
    jobs_dir: str = field(default_factory=lambda: _home(".hermes", "handoffs", "jobs"))
    tasks_dir: str = field(default_factory=lambda: _home(".hermes", "handoffs", "tasks"))
    kanban_db: str = field(default_factory=lambda: os.environ.get("FACTORY_KANBAN_DB") or _home(
        ".hermes", "kanban", "boards", "software-factory", "kanban.db"))
    repo_dir: str = REPO_ROOT
    git_ref: str = "main"
    serve_log: str = field(default_factory=lambda: os.environ.get(
        "FACTORY_METRICS_SERVE_LOG", "/tmp/rapidmlx/serve.log"))
    bench_glob: str = field(default_factory=lambda: os.path.join(REPO_ROOT, "bench", "results", "s0-slots-*.jsonl"))
    health_log: Optional[str] = field(default_factory=lambda: os.environ.get("FACTORY_METRICS_HEALTH_LOG") or None)
    # factory-92: Claude Code session transcripts (~/.claude/projects) for Claude token backfill
    claude_projects_dir: Optional[str] = field(default_factory=lambda: os.environ.get(
        "FACTORY_METRICS_CLAUDE_PROJECTS") or _home(".claude", "projects"))
    state_dir: Optional[str] = None  # default: token_ledger.state_dir() at call time

    def resolved_state_dir(self) -> str:
        return self.state_dir or _tl.state_dir()

    def metrics_dir(self) -> str:
        return os.path.join(self.resolved_state_dir(), "metrics")

    def snapshot_path(self) -> str:
        return os.path.join(self.metrics_dir(), SNAPSHOT_FILENAME)

    def events_path(self) -> str:
        return os.path.join(self.metrics_dir(), EVENTS_FILENAME)

    def cache_path(self) -> str:
        return os.path.join(self.metrics_dir(), CACHE_FILENAME)


# --------------------------------------------------------------------------- helpers

def _fmt_ts(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, TZ).isoformat(timespec="seconds")


def _median(vals: Iterable[float]) -> Optional[float]:
    v = [x for x in vals if x is not None]
    return round(statistics.median(v), 2) if v else None


def _rate(num: int, den: int) -> Optional[float]:
    return round(num / den, 3) if den else None


def _atomic_write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: str) -> Any:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


# --------------------------------------------------------------------------- parsers

_KV_RE = re.compile(r"(\w+)=(.*?)(?=\s+\w+=|\s+\(|$)")


def parse_status(text: str) -> dict[str, Any]:
    """Parse one ``<card>.rN.status`` line.

    ``done engine=strands tests=2 guest=skip review_route=... verdict=CHANGES REQUESTED``
    ``failed empty round engine=strands rc=5`` / ``aborted stalled`` / ``deferred: low memory``
    """
    line = (text.strip().splitlines() or [""])[0].strip()
    head = re.split(r"[\s:]", line, maxsplit=1)[0] if line else ""
    out: dict[str, Any] = {"state": head or "unknown", "raw": line}
    for k, v in _KV_RE.findall(line):
        out.setdefault(k, v.strip())
    rest = line[len(head):].strip(" :")
    out["reason"] = re.split(r"\s+\w+=", rest, maxsplit=1)[0].strip() if head in ("failed", "aborted", "deferred") else ""
    if "verdict" in out:
        v = re.sub(r"[^A-Z ]", "", out["verdict"].upper()).strip()
        out["verdict"] = v if v and v != "NONE" else None
    return out


_PYTEST_SUMMARY = re.compile(r"(?:(\d+) failed, )?(\d+) passed(?:, (\d+) skipped)?")


def parse_tests_log(text: str) -> Optional[dict[str, int]]:
    """Last pytest summary line in a tests.log, or None."""
    last = None
    for m in _PYTEST_SUMMARY.finditer(text):
        last = m
    if not last:
        return None
    return {"failed": int(last.group(1) or 0), "passed": int(last.group(2)),
            "skipped": int(last.group(3) or 0)}


def classify_engine(engine: Optional[str]) -> str:
    e = (engine or "").lower()
    if any(m in e for m in CLOUD_MARKERS):
        return "paid_cloud"
    if e in LOCAL_ENGINES:
        return "local"
    if e in SUBSCRIPTION_ENGINES:
        return "subscription"
    return "unknown"


def classify_reviewer(route: Optional[str], review_suffixes: Iterable[str]) -> Optional[str]:
    r = (route or "").lower()
    for name in ("claude", "grok", "agy", "cursor", "hermes"):
        if name in r:
            return name
    sfx = sorted(s for s in review_suffixes if s)
    return sfx[0] if sfx else (route or None)


# --------------------------------------------------------------------------- jobs

_ROUND_FILE = re.compile(r"^(?P<card>.+)\.r(?P<n>\d+)\.(?P<kind>status|tests\.log|prompt|review\.md(?:\.(?P<rv>[a-z]+))?)$")


def scan_jobs(jobs_dir: str, cache: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per (card, round) with a status file.  Parsed file contents are cached by
    (mtime, size) so unchanged files are not re-read."""
    file_cache: dict[str, Any] = cache.setdefault("files", {})
    seen: set[str] = set()
    rounds: dict[tuple[str, int], dict[str, Any]] = {}
    try:
        names = os.listdir(jobs_dir)
    except OSError:
        return []
    for name in names:
        m = _ROUND_FILE.match(name)
        if not m:
            continue
        card, n, kind = m.group("card"), int(m.group("n")), m.group("kind")
        path = os.path.join(jobs_dir, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        row = rounds.setdefault((card, n), {"card": card, "round": n, "reviews": []})
        if kind.startswith("review.md"):
            row["reviews"].append(m.group("rv") or "")
            continue
        if kind == "prompt":
            row["started"] = st.st_mtime
            continue
        key = f"{name}"
        seen.add(key)
        ent = file_cache.get(key)
        if not ent or ent.get("mtime") != st.st_mtime or ent.get("size") != st.st_size:
            try:
                with open(path, errors="replace") as f:
                    text = f.read()
            except OSError:
                continue
            parsed = parse_status(text) if kind == "status" else parse_tests_log(text)
            ent = {"mtime": st.st_mtime, "size": st.st_size, "parsed": parsed}
            file_cache[key] = ent
        if kind == "status":
            row["status"] = ent["parsed"]
            row["ended"] = ent["mtime"]
        else:
            row["tests"] = ent["parsed"]
            row["tests_mtime"] = ent["mtime"]
    for stale in set(file_cache) - seen:
        file_cache.pop(stale, None)

    out = []
    for (card, n), row in sorted(rounds.items()):
        st = row.get("status")
        if not st:
            continue
        started, ended = row.get("started"), row.get("ended")
        wall = ended - started if started and ended and ended > started else None
        out.append({
            "card": card, "round": n, "state": st["state"], "reason": st.get("reason", ""),
            "engine": st.get("engine") or "unknown", "verdict": st.get("verdict"),
            "reviewer": classify_reviewer(st.get("review_route"), row["reviews"]) if st.get("verdict") else None,
            "tests": row.get("tests"), "tests_mtime": row.get("tests_mtime"),
            "started": started, "ended": ended, "wall_s": wall,
        })
    return out


def publish_view(jobs_dir: str) -> dict[str, Any]:
    """factory-94: GitHub status + pending-publish cards (jobs/github-status.json, jobs/*.pending-publish)."""
    from factory.publish import github as _gh, markers as _pm

    st = _gh.read_status(jobs_dir) if os.path.isdir(jobs_dir) else {}
    pending = [{k: d.get(k) for k in ("card", "round", "stage", "kind", "created_iso", "attempts",
                                      "last_attempt_iso", "last_error", "pr")}
               for d in _pm.queue_order(_pm.list_all(jobs_dir), [])] if os.path.isdir(jobs_dir) else []
    state = st.get("state") or "unknown"
    return {
        "github": {"state": state, "kind": st.get("kind"), "since": st.get("since_iso"),
                   "last_seen": st.get("last_seen_iso"), "last_ok": st.get("last_ok_iso"),
                   "reason": st.get("reason"), "notified": st.get("notified"),
                   "fix": _gh.fix_hint(st.get("kind")) if state == "down" else None,
                   "last_outage": st.get("last_outage")},
        "pending": pending,
    }


def count_requests(jobs_dir: str) -> int:
    """Human-requested reruns: ``req-*.pid`` / ``req-*.detached.log`` (one per request)."""
    return len(request_times(jobs_dir))


def request_times(jobs_dir: str) -> dict[str, float]:
    """Request id -> earliest mtime of its ``req-*.pid`` / ``.detached.log`` (factory-89 windowing)."""
    out: dict[str, float] = {}
    for p in glob.glob(os.path.join(jobs_dir, "req-*")):
        if not re.search(r"\.(pid|detached\.log)$", p):
            continue
        rid = re.sub(r"\.(pid|detached\.log)$", "", os.path.basename(p))
        try:
            mt = os.path.getmtime(p)
        except OSError:
            mt = None
        prev = out.get(rid)
        out[rid] = mt if prev is None else (prev if mt is None else min(prev, mt))
    return out


# --------------------------------------------------------------------------- tasks / kanban

def scan_tasks(tasks_dir: str) -> dict[str, Any]:
    cards: dict[str, dict[str, bool]] = {}
    cap_raises = 0
    cap_raise_times: list[Optional[float]] = []
    try:
        names = os.listdir(tasks_dir)
    except OSError:
        return {"cards": {}, "cap_raises": None, "present": False}
    for name in names:
        if not name.startswith("factory-"):
            continue
        if "cap-raise" in name or "bak-before-cap" in name:
            cap_raises += 1
            try:
                cap_raise_times.append(os.path.getmtime(os.path.join(tasks_dir, name)))
            except OSError:
                cap_raise_times.append(None)
            continue
        m = re.fullmatch(r"(factory-[^.]+)\.(md|done|failed|hold|hold-note)", name)
        if not m:
            continue
        c = cards.setdefault(m.group(1), {})
        c[{"md": "spec", "hold-note": "hold"}.get(m.group(2), m.group(2))] = True
    return {"cards": cards, "cap_raises": cap_raises, "cap_raise_times": cap_raise_times, "present": True}


def read_kanban(db_path: str) -> Optional[dict[str, Any]]:
    """Read-only: status counts and title -> status for the software-factory board."""
    if not os.path.exists(db_path):
        return None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            rows = con.execute("SELECT title, status FROM tasks").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return {"counts": dict(Counter(s for _, s in rows)), "by_title": {t: s for t, s in rows}}


# --------------------------------------------------------------------------- git

_MERGE_RE = re.compile(r"Merge pull request #(\d+) from (\S+)")
_SHORTSTAT = re.compile(r"(?:(\d+) insertions?\(\+\))?(?:, )?(?:(\d+) deletions?\(-\))?\s*$")


def parse_shortstat(text: str) -> Optional[tuple[int, int]]:
    text = text.strip()
    if "changed" not in text:
        return None
    add = re.search(r"(\d+) insertions?\(\+\)", text)
    rem = re.search(r"(\d+) deletions?\(-\)", text)
    return (int(add.group(1)) if add else 0, int(rem.group(1)) if rem else 0)


def git_merges(repo: str, ref: str, runner: Runner, cache: dict[str, Any]) -> Optional[list[dict[str, Any]]]:
    """PR merge commits on ``ref`` with shortstat; shortstat cached per sha."""
    try:
        res = runner(["git", "-C", repo, "log", "--merges", "--first-parent", "--format=%H%x09%ct%x09%s", ref])
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(res, "returncode", 1) != 0:
        return None
    stats: dict[str, Any] = cache.setdefault("shortstat", {})
    out = []
    for line in (res.stdout or "").splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        sha, ct, subj = parts
        m = _MERGE_RE.search(subj)
        if not m:
            continue
        branch = m.group(2).split("/", 1)[1] if "/" in m.group(2) else m.group(2)
        card = branch[len("card/"):] if branch.startswith("card/") else None
        if sha not in stats:
            try:
                r = runner(["git", "-C", repo, "diff", "--shortstat", f"{sha}^1", sha])
                ss = parse_shortstat(r.stdout or "") if getattr(r, "returncode", 1) == 0 else None
            except (OSError, subprocess.SubprocessError):
                ss = None
            stats[sha] = list(ss) if ss else None
        ss = stats.get(sha)
        out.append({"sha": sha, "ts": int(ct), "pr": int(m.group(1)), "branch": branch, "card": card,
                    "added": ss[0] if ss else None, "removed": ss[1] if ss else None})
    return out


def repo_web_url(repo: str, runner: Runner) -> Optional[str]:
    try:
        r = runner(["git", "-C", repo, "config", "--get", "remote.origin.url"])
    except (OSError, subprocess.SubprocessError):
        return None
    url = (getattr(r, "stdout", "") or "").strip()
    m = re.match(r"(?:git@github\.com:|https://github\.com/)([^/]+/[^/]+?)(?:\.git)?$", url)
    return f"https://github.com/{m.group(1)}" if m else None


# --------------------------------------------------------------------------- serve.log (incremental)

_COMPLETION = re.compile(r"Chat completion(?: \(stream\))?: (\d+) tokens in ([\d.]+)s \(([\d.]+) tok/s\)")
_TTFT = re.compile(r"first token after ([\d.]+)s")
_MODEL = re.compile(r"Resolved alias profile for '([^']+)'|Model '([^']+)' (?:auto-|loaded)")
_START = re.compile(r"Resolved alias profile for '")
_OOM = re.compile(r"out of memory|\bOOM\b|Killed: ?9|kIOGPUCommandBufferCallbackErrorOutOfMemory", re.I)
# One Metal OOM writes ~5 lines (scheduler error, traceback, abort warnings); count the scheduler line.
_SERVE_OOM_EVENT = re.compile(r"Error in batch generation step: .*(?:Insufficient Memory|OutOfMemory)|Killed: ?9", re.I)


def _new_serve_state() -> dict[str, Any]:
    return {"inode": None, "offset": 0, "model": None, "models": {}, "starts": 0, "ooms": 0, "lines": 0}


def parse_serve_log(path: str, state: Optional[dict[str, Any]]) -> tuple[dict[str, Any], int]:
    """Resume parsing ``path`` from ``state['offset']``.  Returns (state, bytes_read).

    Only whole lines are consumed.  If the file was replaced (inode change) or truncated
    (size < offset), parsing restarts at 0; aggregates from the old file are kept, so the
    history survives a server restart that rewrites the log.
    """
    state = dict(state) if state else _new_serve_state()
    st = os.stat(path)
    if state.get("inode") != st.st_ino or st.st_size < state.get("offset", 0):
        state["offset"] = 0
        state["inode"] = st.st_ino
    with open(path, "rb") as f:
        f.seek(state["offset"])
        chunk = f.read()
    end = chunk.rfind(b"\n")
    if end < 0:
        return state, 0
    chunk = chunk[:end + 1]
    models: dict[str, Any] = state.setdefault("models", {})

    def bucket(name: Optional[str]) -> dict[str, Any]:
        return models.setdefault(name or "unknown", {"tok_s": [], "ttft_s": [], "completions": 0, "tokens": 0})

    for raw in chunk.decode("utf-8", "replace").splitlines():
        state["lines"] = state.get("lines", 0) + 1
        mm = _MODEL.search(raw)
        if mm:
            if _START.search(raw):
                state["starts"] = state.get("starts", 0) + 1
            state["model"] = mm.group(1) or mm.group(2)
            continue
        m = _COMPLETION.search(raw)
        if m:
            b = bucket(state.get("model"))
            b["completions"] += 1
            b["tokens"] += int(m.group(1))
            b["tok_s"].append(float(m.group(3)))
            continue
        m = _TTFT.search(raw)
        if m:
            bucket(state.get("model"))["ttft_s"].append(float(m.group(1)))
            continue
        if _SERVE_OOM_EVENT.search(raw):
            state["ooms"] = state.get("ooms", 0) + 1
    for b in models.values():
        b["tok_s"] = b["tok_s"][-SAMPLE_CAP:]
        b["ttft_s"] = b["ttft_s"][-SAMPLE_CAP:]
    state["offset"] += len(chunk)
    return state, len(chunk)


def read_bench(pattern: str) -> Optional[list[dict[str, Any]]]:
    rows = []
    for p in sorted(glob.glob(pattern)):
        try:
            with open(p) as f:
                for line in f:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if d.get("type") == "meta" or "n_agents" not in d:
                        continue
                    rows.append({"file": os.path.basename(p), "n_agents": d.get("n_agents"),
                                 "context_cap": d.get("context_cap"), "mean_ttft_s": d.get("mean_ttft_s"),
                                 "mean_agent_decode_tok_s": d.get("mean_agent_decode_tok_s"),
                                 "peak_used_gib": d.get("peak_used_gib"), "aborted": d.get("aborted")})
        except OSError:
            continue
    return rows or None


def count_health(health_log: Optional[str], breaker_events: str) -> dict[str, Any]:
    out: dict[str, Any] = {"health_log_ooms": None, "health_log_restarts": None, "breaker_oom_events": None}
    if health_log and os.path.exists(health_log):
        ooms = restarts = 0
        with open(health_log, errors="replace") as f:
            for line in f:
                if _OOM.search(line):
                    ooms += 1
                if re.search(r"restart", line, re.I):
                    restarts += 1
        out["health_log_ooms"], out["health_log_restarts"] = ooms, restarts
    if os.path.exists(breaker_events):
        n = 0
        with open(breaker_events, errors="replace") as f:
            for line in f:
                if "oom" in line.lower():
                    n += 1
        out["breaker_oom_events"] = n
    return out


# --------------------------------------------------------------------------- metrics

def engine_stats(rounds: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per builder engine: rounds, reviewed rounds, approvals, approval rate, median wall-clock.

    approval_rate = approvals / reviewed rounds (rounds with any verdict).  Empty/failed
    rounds count in ``rounds`` and ``failed`` but not in the denominator.
    """
    by: dict[str, dict[str, Any]] = defaultdict(lambda: {"rounds": 0, "reviewed": 0, "approvals": 0,
                                                       "failed": 0, "walls": []})
    for r in rounds:
        e = by[r["engine"]]
        e["rounds"] += 1
        if r["verdict"]:
            e["reviewed"] += 1
            if r["verdict"] == "APPROVE":
                e["approvals"] += 1
        if r["state"] != "done":
            e["failed"] += 1
        if r["wall_s"]:
            e["walls"].append(r["wall_s"])
    out = {}
    for name, e in sorted(by.items()):
        walls = e.pop("walls")
        out[name] = {**e, "approval_rate": _rate(e["approvals"], e["reviewed"]),
                     "median_wall_min": _median(w / 60 for w in walls), "class": classify_engine(name)}
    return out


def _week(ts: float) -> str:
    d = datetime.fromtimestamp(ts, TZ).date()
    return (d - timedelta(days=d.weekday())).isoformat()


def _card_state(card: str, tasks: dict[str, Any], merged: set[str], last: Optional[dict[str, Any]]) -> str:
    t = tasks.get(card, {})
    if card in merged:
        return "merged"
    if t.get("done"):
        return "done"
    if t.get("hold"):
        return "held"
    if t.get("failed"):
        return "failed"
    if last is not None:
        return "in_progress"
    return "queued"


def round_ts(r: dict[str, Any]) -> Optional[float]:
    """When a round counts as activity for time windows (factory-89): its end (``.status``
    mtime), or its start when it has no end."""
    return r.get("ended") or r.get("started")


def in_window(ts: Optional[float], window: Optional[tuple[Optional[float], Optional[float]]]) -> bool:
    """Half-open ``[from, to)``; ``None`` bounds are open; no window means everything."""
    if window is None:
        return True
    if ts is None:
        return False
    lo, hi = window
    return (lo is None or ts >= lo) and (hi is None or ts < hi)


def compute(rounds: list[dict[str, Any]], tasks: dict[str, Any], kanban: Optional[dict[str, Any]],
            merges: Optional[list[dict[str, Any]]], serve: Optional[dict[str, Any]],
            bench: Optional[list[dict[str, Any]]], health: dict[str, Any], requests: int,
            gh_prs: Optional[dict[int, dict[str, Any]]], token: Optional[dict[str, Any]],
            authorship: Optional[dict[str, Any]], repo_url: Optional[str],
            gaps: list[dict[str, str]], now: float,
            window: Optional[tuple[Optional[float], Optional[float]]] = None) -> dict[str, Any]:
    """The snapshot.  With ``window=(from_ts, to_ts)`` (factory-89) every count, rate, chart and
    engine/review/intervention figure uses only rounds (by :func:`round_ts`) and merges inside
    the window; card states (in progress / held / queued) stay "as of now" from all records, and
    the card table lists only cards with a round or merge in the window.  ``window=None`` gives
    the all-time snapshot, byte-for-byte what it was before factory-89."""
    by_card: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rounds:
        by_card[r["card"]].append(r)
    merge_by_card = {m["card"]: m for m in (merges or []) if m["card"]}
    merged = set(merge_by_card) if merges is not None else set()
    if window is None:
        w_rounds, w_merges = rounds, merges
    else:
        w_rounds = [r for r in rounds if in_window(round_ts(r), window)]
        w_merges = None if merges is None else [m for m in merges if in_window(m["ts"], window)]
    w_by_card: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in w_rounds:
        w_by_card[r["card"]].append(r)
    w_merge_by_card = {m["card"]: m for m in (w_merges or []) if m["card"]}
    w_merged = set(w_merge_by_card) if w_merges is not None else set()

    # --- card table
    all_cards = sorted(set(by_card) | set(tasks.get("cards", {})) | merged)
    table, states = [], Counter()
    rounds_per_card: list[int] = []
    first_round_reviewed = first_round_approved = 0
    start_to_merge_h: list[float] = []
    for card in all_cards:
        rs = sorted(by_card.get(card, []), key=lambda r: r["round"])
        last = rs[-1] if rs else None
        state = _card_state(card, tasks.get("cards", {}), merged, last)
        states[state] += 1  # as of now, whatever the window
        if window is not None and card not in w_by_card and card not in w_merge_by_card:
            continue
        wrs = rs if window is None else sorted(w_by_card.get(card, []), key=lambda r: r["round"])
        mg = merge_by_card.get(card)
        r1 = next((r for r in wrs if r["round"] == 1), None)
        if r1 and r1["verdict"]:
            first_round_reviewed += 1
            first_round_approved += r1["verdict"] == "APPROVE"
        starts = [r["started"] for r in rs if r.get("started")]
        ttm = None
        if mg and starts and mg["ts"] > min(starts):
            ttm = round((mg["ts"] - min(starts)) / 3600, 1)
            if card in w_merged:
                start_to_merge_h.append(ttm)
        if card in w_merged and rs:
            rounds_per_card.append(max(r["round"] for r in rs))
        pr = mg["pr"] if mg else None
        gh = (gh_prs or {}).get(pr) if pr else None
        added = gh.get("additions") if gh else (mg or {}).get("added")
        removed = gh.get("deletions") if gh else (mg or {}).get("removed")
        verdict_last = next((r["verdict"] for r in reversed(rs) if r["verdict"]), None)
        row = {
            "card": card, "state": state, "pr": pr,
            "pr_url": f"{repo_url}/pull/{pr}" if pr and repo_url else None,
            "rounds": max((r["round"] for r in rs), default=0),
            "engine": last["engine"] if last else None,
            "engines": sorted({r["engine"] for r in rs}),
            "verdict": verdict_last, "time_to_merge_h": ttm,
            "merged_at": _fmt_ts(mg["ts"]) if mg else None,
            "lines_added": added, "lines_removed": removed,
        }
        if window is not None:
            row["rounds_in_window"] = len(wrs)
            row["merged_in_window"] = card in w_merged
        table.append(row)

    # --- weekly merges and timeline
    merges_per_week = Counter(_week(m["ts"]) for m in (w_merges or []))
    first_ts = min([r["started"] for r in w_rounds if r.get("started")] + [m["ts"] for m in (w_merges or [])],
                   default=None)

    # --- tests growth: max passed per LA day
    tests_by_day: dict[str, int] = {}
    for r in w_rounds:
        if r["tests"] and r.get("tests_mtime"):
            day = datetime.fromtimestamp(r["tests_mtime"], TZ).date().isoformat()
            tests_by_day[day] = max(tests_by_day.get(day, 0), r["tests"]["passed"])

    # --- reviews
    reviews: dict[str, Counter] = defaultdict(Counter)
    for r in w_rounds:
        if r["verdict"]:
            reviews[r["reviewer"] or "unknown"][r["verdict"]] += 1

    # --- interventions
    reasons = Counter()
    for r in w_rounds:
        if r["state"] in ("failed", "aborted"):
            reason = r["reason"] or r["state"]
            key = ("empty_round" if "empty" in reason else "watchdog" if "watchdog" in reason
                   else "stalled" if "stall" in reason else reason.split()[0] if reason else r["state"])
            reasons[key] += 1
        elif r["state"] in ("stopped_by_user", "deferred"):
            reasons[r["state"]] += 1
    non_card_prs = [m for m in (w_merges or []) if not m["card"]]

    # --- cost
    cost = Counter(classify_engine(r["engine"]) for r in w_rounds)

    # --- wall-clock
    walls = [r["wall_s"] / 60 for r in w_rounds if r["wall_s"]]

    # --- models
    models: dict[str, Any] = {}
    if serve:
        for name, b in sorted(serve.get("models", {}).items()):
            models[name] = {"completions": b["completions"], "tokens": b["tokens"],
                            "median_tok_s": _median(b["tok_s"]), "median_ttft_s": _median(b["ttft_s"]),
                            "samples": len(b["tok_s"])}

    merged_rows = [t for t in table if t["card"] in w_merged]
    lines_rows = [t for t in (table if window is None else merged_rows) if t["lines_added"] is not None]
    if window is None:
        merged_rows = [t for t in table if t["state"] == "merged"]
    headline = {
        "first_activity": _fmt_ts(first_ts),
        "merged_prs": len(w_merges) if w_merges is not None else None,
        "cards_merged": (states.get("merged", 0) if window is None else len(w_merged)) if merges is not None else None,
        "cards_in_progress": states.get("in_progress", 0),
        "cards_held": states.get("held", 0),
        "cards_queued": states.get("queued", 0),
        "rounds_total": len(w_rounds),
        "avg_rounds_per_merged_card": round(statistics.mean(rounds_per_card), 2) if rounds_per_card else None,
        "first_round_approval_rate": _rate(first_round_approved, first_round_reviewed),
        "median_start_to_merge_h": _median(start_to_merge_h),
        "median_round_wall_min": _median(walls),
        "latest_tests_passed": tests_by_day[max(tests_by_day)] if tests_by_day else None,
    }
    if window is not None:
        headline["approvals"] = sum(1 for r in w_rounds if r["verdict"] == "APPROVE")
        headline["reviewed_rounds"] = sum(1 for r in w_rounds if r["verdict"])
        headline["empty_rounds"] = reasons.get("empty_round", 0)
        headline["failed_rounds"] = sum(1 for r in w_rounds if r["state"] != "done")
    return {
        "kind": "factory.metrics_snapshot", "schema": SCHEMA_VERSION,
        "generated_at": _fmt_ts(now), "timezone": "America/Los_Angeles",
        "headline": headline,
        "cards": {"states": dict(states), "kanban_counts": (kanban or {}).get("counts"), "table": table},
        "rounds": {"distribution": dict(Counter(rounds_per_card)),
                   "avg_per_merged_card": headline["avg_rounds_per_merged_card"],
                   "first_round": {"reviewed": first_round_reviewed, "approved": first_round_approved,
                                   "rate": headline["first_round_approval_rate"]}},
        "merges_per_week": [{"week": w, "merges": n} for w, n in sorted(merges_per_week.items())],
        "tests_growth": [{"date": d, "passed": n} for d, n in sorted(tests_by_day.items())],
        "reviews": {k: dict(v) for k, v in sorted(reviews.items())},
        "engines": engine_stats(w_rounds),
        "interventions": {
            "round_failures": dict(reasons),
            "cap_raises": tasks.get("cap_raises"),
            "human_requested_reruns": requests,
            "non_card_pr_merges": [{"pr": m["pr"], "branch": m["branch"]} for m in non_card_prs],
            "cloud_assist_prs": sum(1 for m in non_card_prs if any(c in m["branch"] for c in CLOUD_MARKERS)),
        },
        "cost": {"runs_by_class": dict(cost), "local_zero_dollar_runs": cost.get("local", 0),
                 "subscription_runs": cost.get("subscription", 0), "paid_cloud_runs": cost.get("paid_cloud", 0),
                 "dollars": None,
                 "note": "Counts of rounds per engine class; no dollar record exists locally."},
        "lines": {"merged_prs_with_shortstat": len(lines_rows), "merged_cards": len(merged_rows),
                  "total_added": sum(t["lines_added"] for t in lines_rows) if lines_rows else None,
                  "total_removed": sum(t["lines_removed"] or 0 for t in lines_rows) if lines_rows else None,
                  "median_added": _median(t["lines_added"] for t in lines_rows)},
        "models": {"serve_log": models, "serve_starts": (serve or {}).get("starts"),
                   "serve_ooms": (serve or {}).get("ooms"), "bench_s0": bench, **health},
        "tokens": {"summary": token, "authorship": authorship},
        "gaps": gaps,
    }


# --------------------------------------------------------------------------- refresh

MEMORY_EVENT_KINDS = ("queued", "admitted", "refused", "oom", "degrade", "checkpoint", "pause", "resume",
                      "deferred", "abandoned", "probe-failed", "shadow-queue", "shadow-refuse")


def memory_view(state_dir: str, now: float, hours: float = 24.0, recent: int = 25) -> dict[str, Any]:
    """factory-91 memory admission/degrade, as of now: headroom, in-flight/queued requests,
    pause state, per-kind event counts for the last *hours* and the most recent events."""
    from factory.runner import memory_admission as ma
    from factory.runner import memory_degrade as md
    adm = ma.read_state(state_dir)
    pause = md.PauseStore(state_dir).load()
    rows = ma.EventLog(state_dir).read(since=now - hours * 3600)
    counts = {k: 0 for k in MEMORY_EVENT_KINDS}
    for r in rows:
        k = r.get("kind")
        if k in counts:
            counts[k] += 1
    keep = ("ts", "kind", "engine", "card", "round", "reason", "action", "headroom_mb", "need_mb",
            "prompt_tokens", "new_prompt_tokens", "waited_s", "status", "sha", "next_round")
    last = [dict({k: r.get(k) for k in keep if r.get(k) is not None}, time=_fmt_ts(r.get("ts")))
            for r in sorted(rows, key=lambda r: r.get("ts", 0))[-recent:]][::-1]
    mem = (adm or {}).get("memory") or {}
    return {
        "as_of": _fmt_ts((adm or {}).get("ts")) if adm else None,
        "mode": (adm or {}).get("mode"),
        "headroom_mb": mem.get("headroom_mb"), "available_mb": mem.get("available_mb"),
        "metal_headroom_mb": mem.get("metal_headroom_mb"), "free_pct": mem.get("free_pct"),
        "swap_used_mb": mem.get("swap_used_mb"),
        "in_flight": (adm or {}).get("in_flight"), "queued": (adm or {}).get("queued"),
        "big_in_flight": (adm or {}).get("big_in_flight"),
        "paused": bool(pause.get("paused")), "paused_since": _fmt_ts(pause.get("since")),
        "pause_reason": pause.get("reason") or None,
        "pending": [{"card": p.get("card"), "round": p.get("round"), "engine": p.get("engine"),
                     "kind": p.get("kind")} for p in pause.get("pending") or []],
        "window_hours": hours, "counts": counts, "recent": last,
    }


def refresh(sources: Optional[Sources] = None, runner: Optional[Runner] = None,
            now: Optional[float] = None, write: bool = True) -> dict[str, Any]:
    """Collect from all sources, update the incremental cache, write the snapshot."""
    src = sources or Sources()
    runner = runner or _default_runner
    now = time.time() if now is None else now
    cache_path = src.cache_path()
    cache = _read_json(cache_path) or {}
    if cache.get("schema") != SCHEMA_VERSION:
        cache = {"schema": SCHEMA_VERSION}
    gaps: list[dict[str, str]] = []

    def gap(source: str, detail: str) -> None:
        gaps.append({"source": source, "detail": detail})

    if os.path.isdir(src.jobs_dir):
        rounds = scan_jobs(src.jobs_dir, cache.setdefault("jobs", {}))
        req_times = request_times(src.jobs_dir)
        requests = len(req_times)
        if not any(r.get("started") for r in rounds):
            gap("jobs", "no .prompt files: round start times and wall-clock unavailable")
    else:
        rounds, requests, req_times = [], 0, {}
        gap("jobs", f"missing {src.jobs_dir}: rounds, engines, reviews, tests unavailable")

    tasks = scan_tasks(src.tasks_dir)
    if not tasks["present"]:
        gap("tasks", f"missing {src.tasks_dir}: held/queued/done states unavailable")

    kanban = read_kanban(src.kanban_db)
    if kanban is None:
        gap("kanban", f"board DB not readable at {src.kanban_db}")

    merges = git_merges(src.repo_dir, src.git_ref, runner, cache.setdefault("git", {}))
    if merges is None:
        gap("git", f"git log failed for {src.repo_dir} {src.git_ref}: merges, lines, time-to-merge unavailable")
    elif any(m["added"] is None for m in merges):
        gap("git", f"{sum(m['added'] is None for m in merges)} merge(s) without shortstat")
    repo_url = repo_web_url(src.repo_dir, runner)

    serve = None
    if os.path.exists(src.serve_log):
        try:
            serve, _ = parse_serve_log(src.serve_log, cache.get("serve"))
            cache["serve"] = serve
        except OSError as e:
            gap("serve_log", f"unreadable {src.serve_log}: {e}")
    elif cache.get("serve"):
        serve = cache["serve"]
        gap("serve_log", f"{src.serve_log} gone; showing cached figures up to the last read")
    else:
        gap("serve_log", f"missing {src.serve_log}: tok/s and TTFT unavailable")
    if serve is not None:
        if not serve.get("models"):
            gap("serve_log", "no completion lines matched in serve.log")
        known = " ".join(serve.get("models", {}))
        for size in ("27B", "4B"):
            if not re.search(rf"(?<![\d.]){size}(?![a-z])", known, re.I):
                gap("serve_log", f"no {size} model in serve.log (logs for that model are gone)")

    bench = read_bench(src.bench_glob)
    if bench is None:
        gap("bench_s0", f"no S0 bench file matching {src.bench_glob}")
    health = count_health(src.health_log, os.path.join(src.resolved_state_dir(), "breaker-events.jsonl"))
    if health["health_log_ooms"] is None:
        gap("health_log", "no health log configured/found (set FACTORY_METRICS_HEALTH_LOG); "
                          "OOM/restart counts come from serve.log and breaker events only")

    gh_raw = _read_json(os.path.join(src.metrics_dir(), GITHUB_PRS_FILENAME))
    gh_prs = None
    if isinstance(gh_raw, list):
        gh_prs = {int(p["number"]): p for p in gh_raw if isinstance(p, dict) and "number" in p}
    else:
        gap("github_prs", "no cached GitHub PR file; lines come from git shortstat")

    # factory-59 contract (factory/metrics/api.py): read its JSON files directly
    token = _read_json(os.path.join(src.metrics_dir(), _tl.SUMMARY_FILENAME))
    au_doc = _read_json(os.path.join(src.metrics_dir(), "authorship-survival.json"))
    authorship = au_doc.get("summary") if isinstance(au_doc, dict) else None
    if token is None:
        gap("token_ledger", "no factory-59 token summary (state/metrics/token-summary.json)")
    if authorship is None:
        gap("authorship", "no factory-59 authorship survival (state/metrics/authorship-survival.json)")

    base_gaps = [dict(g) for g in gaps]
    snap = compute(rounds, tasks, kanban, merges, serve, bench, health, requests, gh_prs, token,
                   authorship, repo_url, gaps, now)
    # factory-82 tokens view: ledger rows (+ rows backfilled from job logs) per card/round/engine/role
    try:
        from factory.metrics import tokens_view
        serve_tokens = sum(b.get("tokens", 0) for b in (serve or {}).get("models", {}).values()) or None
        ledger_path = os.path.join(src.resolved_state_dir(), _tl.LEDGER_FILENAME)
        token_rows, live_rows, ledger_stats = tokens_view.collect_rows(
            ledger_path, src.jobs_dir, rounds, cache=cache.setdefault("token_backfill", {}),
            claude_projects_dir=src.claude_projects_dir)
        token_events = {"ledger_path": ledger_path, "live_rows": live_rows, "stats": ledger_stats,
                        "serve_tokens": serve_tokens, "jobs_dir": src.jobs_dir,
                        "claude_projects_dir": src.claude_projects_dir,
                        "rows": [asdict(e) for e in token_rows]}
        view = tokens_view.finish(tokens_view.build(token_rows, rounds, snap["cards"]["table"], serve_tokens),
                                  ledger_path, live_rows, ledger_stats, src.jobs_dir, src.claude_projects_dir)
        snap["tokens"]["view"] = view
        snap["gaps"].extend(view["gaps"])
    except Exception as e:  # noqa: BLE001 - one bad source must not blank the whole tab
        snap["tokens"]["view"] = None
        token_events = {"error": f"{type(e).__name__}: {e}"}
        snap["gaps"].append({"source": "tokens", "detail": f"tokens view failed: {type(e).__name__}: {e}"})
    try:
        snap["publish"] = publish_view(src.jobs_dir)
    except Exception as e:  # noqa: BLE001 - one bad source must not blank the whole tab
        snap["publish"] = None
        snap["gaps"].append({"source": "publish", "detail": f"publish view failed: {type(e).__name__}: {e}"})
    try:
        snap["memory"] = memory_view(src.resolved_state_dir(), now)
        if snap["memory"]["as_of"] is None:
            snap["gaps"].append({"source": "memory", "detail": "no memory admission state yet "
                                 "(token proxy :18000 not restarted with factory-91, or no local request since)"})
    except Exception as e:  # noqa: BLE001 - one bad source must not blank the whole tab
        snap["memory"] = None
        snap["gaps"].append({"source": "memory", "detail": f"memory view failed: {type(e).__name__}: {e}"})
    # factory-98 LoRA: serving state, pair gate, weekly cron, runs, evals, promotion/rollback history
    try:
        from factory.metrics import lora_view
        snap["lora"], lora_gaps = lora_view.lora_view(runner=runner)
        snap["gaps"].extend(lora_gaps)
    except Exception as e:  # noqa: BLE001 - one bad source must not blank the whole tab
        snap["lora"] = None
        snap["gaps"].append({"source": "lora", "detail": f"lora view failed: {type(e).__name__}: {e}"})
    # Lessons and delivery impact: KB recall artifacts, dreaming lesson counts, cohort delivery metrics
    try:
        from factory.metrics import lessons_view
        lesson_events = lessons_view.collect(src.jobs_dir)
        snap["lessons"] = lessons_view.from_events(lesson_events, rounds, snap["cards"]["table"])
        snap["gaps"].extend(snap["lessons"]["gaps"])
    except Exception as e:  # noqa: BLE001 - one bad source must not blank the whole tab
        lesson_events = None
        snap["lessons"] = None
        snap["gaps"].append({"source": "lessons", "detail": f"lessons view failed: {type(e).__name__}: {e}"})
    snap["sources"] = {"jobs_dir": src.jobs_dir, "tasks_dir": src.tasks_dir, "kanban_db": src.kanban_db,
                       "repo_dir": src.repo_dir, "git_ref": src.git_ref, "serve_log": src.serve_log,
                       "serve_log_offset": (serve or {}).get("offset"), "bench_glob": src.bench_glob,
                       "health_log": src.health_log, "claude_projects_dir": src.claude_projects_dir}
    if write:
        _atomic_write_json(cache_path, cache)
        _atomic_write_json(src.snapshot_path(), snap)
        # factory-89: the per-event rows behind the snapshot, so a time-window view
        # (factory/metrics/window.py) filters these instead of re-parsing logs per request.
        _atomic_write_json(src.events_path(), {
            "kind": EVENTS_KIND, "schema": SCHEMA_VERSION, "generated_ts": now,
            "rounds": rounds, "merges": merges, "tasks": tasks, "kanban": kanban, "serve": serve,
            "bench": bench, "health": health, "request_times": sorted(t for t in req_times.values() if t),
            "requests_undated": sum(1 for t in req_times.values() if not t),
            "gh_prs": list((gh_prs or {}).values()) if gh_prs is not None else None,
            "token": token, "authorship": authorship, "repo_url": repo_url,
            "gaps": base_gaps, "tokens": token_events, "sources": snap["sources"],
            "publish": snap.get("publish"), "memory": snap.get("memory"), "lora": snap.get("lora"),
            "lora_gaps": [g for g in snap["gaps"] if g["source"].startswith("lora")],
            "lessons": lesson_events})
    return snap


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m factory.metrics.collector")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("refresh", help="collect and write the snapshot")
    r.add_argument("--print", action="store_true", help="print the snapshot JSON")
    r.add_argument("--serve-log")
    r.add_argument("--state-dir")
    args = p.parse_args(argv)
    # factory-99: no refresh while weekly LoRA training runs (it loads a second 35B copy beside :8000).
    try:
        from factory.runner import lora_pause
        held = lora_pause.TrainingPause().held()
    except Exception:  # noqa: BLE001 - a broken pause file never stops the dashboard
        held = None
    if held:
        print(f"factory-metrics: refresh paused ({lora_pause.describe(held)}); snapshot unchanged")
        return 0
    src = Sources()
    if args.serve_log:
        src.serve_log = args.serve_log
    if args.state_dir:
        src.state_dir = args.state_dir
    snap = refresh(src)
    if args.print:
        json.dump(snap, sys.stdout, indent=1)
        print()
    else:
        print(f"factory-metrics: wrote {src.snapshot_path()} ({len(snap['gaps'])} gaps)")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
