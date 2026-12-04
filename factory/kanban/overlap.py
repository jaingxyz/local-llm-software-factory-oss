"""Overlap during review (factory-84, docs/overlap-during-review.md).

Flag ``overlap`` (config/factory-flags.yaml): ``off`` (default) | ``shadow`` | ``on``.

While Claude reviews card X (read-only, often 10-20 min) the local Qwen on :8000 sits idle.
With the flag ``on`` the orchestrator tick may start ONE "overlap" round: the next eligible
queued card Y, built by the live local builder (``engine`` flag: hermes or strands; local, :8000) in its own worktree. When X's review lands
the overlap is paused so X's fix round or merge always goes first.

* ``off``: nothing here runs; no overlap starts and the job hooks are no-ops.
* ``shadow``: the tick logs the decision it would make (``row_type: "overlap"`` in
  ``state/controller/shadow.jsonl``); nothing starts.
* ``on``: the tick starts the allowed card on the live local builder and records it in ``<jobs>/overlap.json``.

Selection (:func:`decide_overlap`): kill switch off; no overlap already running (never two);
exactly one card in flight and it is in the Claude review phase (``<card>.r<N>.reviewing``
written by factory-job.sh); no agent outside a known round; when the overlap engine is
strands, strands must be healthy; candidate not the reviewed card, not depending on it
(transitively), not held/spend/cloud_cell/security, allowed for the live local builder
(``engine`` flag: hermes or strands; hermes is allowed even if the allowlist omits it when a local builder is named, unless
the allowlist names only strands), dependency chain clear and the memory gate passing for
that engine (the factory-62 :func:`parallel_slots.check_candidate`).

Pause/resume is a set of *holds* on the overlap (paused iff any hold exists):

* ``<card X>``: set by :func:`review_done` when X's verdict lands (``fix-round`` or
  ``merge-gate``). Released when X's next round enters review (:func:`review_start`), when X's
  merge gate ends (factory-merge-pr.sh), when X's round ends with nothing queued after it
  (:func:`round_end`), or after ``HOLD_MAX_S`` (safety net, :func:`enforce`).
* ``__guard__``: kill switch on or memory gate failing (:func:`enforce`); released when both clear.

Pausing (:func:`hold`): first a worktree checkpoint (``git stash create`` -> ref
``refs/factory/overlap/<card>-r<N>``; the worktree itself is never touched), then a safe-point
request: ``<wt>/.factory/overlap.pause``. The Strands engine's ``OverlapPauseHook`` sees it before
the next model call / tool call, writes its session messages to
``<wt>/.factory/overlap-checkpoint.json`` and ``overlap.paused`` (ack) and blocks until the file
is gone; factory-job.sh also waits before its test step. No ack within ``SAFE_WAIT_S`` =>
fallback SIGSTOP of the overlap's engine/pytest process subtree (SIGCONT on resume). Never kills.

Paused time is excluded from the job watchdog (``paused-s``) and the stall check
(:func:`paused_seconds_for`). Events go to ``$HERMES_HOME/state/overlap-events.jsonl``; the
overlap round's telemetry row carries ``overlap``, ``overlap_s``, ``overlap_paused_s`` and
``overlap_pauses`` (from ``<card>.r<N>.overlap.json``).
"""
from __future__ import annotations

import argparse
import contextlib
import glob
import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from factory.flags import get_flag, get_local_builder
from factory.kanban import parallel_slots as ps

FLAG = "overlap"
MODES = ("off", "shadow", "on")
ENGINE = "strands"  # historical default; live overlap uses overlap_engine()


def overlap_engine(flags_path: Optional[str] = None) -> str:
    """Local engine used for an overlap round: same as the live engine flag."""
    return get_local_builder(flags_path)
GUARD = "__guard__"
STATE_NAME = "overlap.json"
PAUSE_REL = os.path.join(".factory", "overlap.pause")
ACK_REL = os.path.join(".factory", "overlap.paused")
CHECKPOINT_REL = os.path.join(".factory", "overlap-checkpoint.json")
REVIEWERS_OK = ("claude",)


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
        return v if v >= 0 else default
    except ValueError:
        return default


SAFE_WAIT_S = _env_float("FACTORY_OVERLAP_SAFE_WAIT", 60.0)
HOLD_MAX_S = _env_float("FACTORY_OVERLAP_HOLD_MAX", 3 * 3600.0)
REGISTER_GRACE_S = 900.0

KillFn = Callable[[int, int], None]
MemgateFn = ps.MemgateFn


def overlap_mode(flags_path: Optional[str] = None) -> str:
    """off | shadow | on; anything else (or missing) => off."""
    return get_flag(FLAG, "off", flags_path, MODES)


def kill_switch_on(flags_path: Optional[str] = None) -> bool:
    try:
        from factory.s0.killswitch import is_killed
        return bool(is_killed(flags_path=flags_path))
    except Exception:
        return True  # fail closed: no overlap


# --- state -------------------------------------------------------------------------------

def state_path(jobs_dir: str) -> str:
    return os.path.join(jobs_dir, STATE_NAME)


@contextlib.contextmanager
def _locked(jobs_dir: str):
    os.makedirs(jobs_dir, exist_ok=True)
    fh = open(state_path(jobs_dir) + ".lock", "a")
    try:
        try:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX)
        except Exception:
            pass
        yield
    finally:
        fh.close()


def load_state(jobs_dir: str) -> Optional[Dict[str, Any]]:
    try:
        with open(state_path(jobs_dir), encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) and st.get("card") else None
    except (OSError, ValueError):
        return None


def save_state(jobs_dir: str, st: Dict[str, Any]) -> None:
    p = state_path(jobs_dir)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(st, f, sort_keys=True)
    os.replace(p + ".tmp", p)


def clear_state(jobs_dir: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(state_path(jobs_dir))


def is_paused(st: Optional[Dict[str, Any]]) -> bool:
    return bool(st and st.get("holds"))


def paused_between(intervals: Iterable, a: float, b: float) -> float:
    """Seconds of the pause intervals ([start, end|None], None = still paused) inside [a, b]."""
    tot = 0.0
    for iv in intervals or ():
        s, e = float(iv[0]), (b if iv[1] is None else float(iv[1]))
        lo, hi = max(s, a), min(e, b)
        if hi > lo:
            tot += hi - lo
    return tot


def paused_seconds_for(jobs_dir: Optional[str], card: str, rnd: Optional[int],
                       since: float, now: Optional[float] = None) -> float:
    """Paused seconds of ``card`` (when it is the overlap round) between ``since`` and now. 0 otherwise."""
    if not jobs_dir:
        return 0.0
    st = load_state(jobs_dir)
    if not st or st.get("card") != card or (rnd is not None and st.get("round") != rnd):
        return 0.0
    return paused_between(st.get("intervals"), since, time.time() if now is None else now)


def events_path() -> str:
    from factory.selftune.paths import hermes_home
    return str(hermes_home() / "state" / "overlap-events.jsonl")


def log_event(event: str, st: Optional[Dict[str, Any]], path: Optional[str] = None, **extra: Any) -> None:
    """One line in overlap-events.jsonl (numbers/labels only). Never raises."""
    row = {"v": 1, "ts": time.time(), "event": event,
           "card": (st or {}).get("card"), "round": (st or {}).get("round"),
           "for_card": (st or {}).get("for_card")}
    row.update(extra)
    try:
        p = path or events_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except Exception:
        pass


# --- selection ---------------------------------------------------------------------------

_HEADER_EXCL = (
    ("spend", re.compile(r"(?im)^\s*(?:spend|budget|cloud spend)\s*:\s*(?!\s*(?:\$?0(?:\.0+)?|none|no)\b)\S")),
    ("cloud_cell", re.compile(r"(?i)\bcloud[_ -]cell\b")),
    ("security", re.compile(r"(?i)\bsecurity\b")),
)


def _card_header(card: str, tasks_dir: str) -> str:
    """Title + header lines (up to the first ``## `` section): the place a card declares itself."""
    try:
        with open(os.path.join(tasks_dir, f"{card}.md"), encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return ""
    out = []
    for i, line in enumerate(text.splitlines()):
        if i > 0 and line.startswith("## "):
            break
        out.append(line)
    return "\n".join(out)


def card_exclusion(card: str, tasks_dir: str, metadata: Any = None,
                   flags_path: Optional[str] = None) -> Optional[str]:
    """Why ``card`` may never be an overlap round, else None (held / spend / cloud_cell /
    security / local builder not allowed)."""
    if os.path.exists(os.path.join(tasks_dir, f"{card}.hold")):
        return "held"
    for name in ("spend", "cloud_cell", "security"):
        if os.path.exists(os.path.join(tasks_dir, f"{card}.{name}")):
            return name
    head = _card_header(card, tasks_dir)
    for name, rx in _HEADER_EXCL:
        if rx.search(head):
            return name
    allow = list(getattr(metadata, "engine_allowlist", None) or [])
    engine = overlap_engine(flags_path)
    if allow:
        clean = ["agy" if e == "antigravity" else str(e).lower() for e in allow]
        if engine == "hermes":
            if clean and all(e == "strands" for e in clean):
                return "allowlist names only strands"
            if clean and not any(e in ("hermes", "strands") for e in clean):
                return "allowlist names no local builder"
        elif engine not in clean:
            return f"{engine} not in engine allowlist"
    return None


_REVIEW_RE = re.compile(r"^(?P<card>.+)\.r(?P<round>\d+)\.reviewing$")


def reviewing_cards(jobs_dir: str) -> List[Tuple[str, int, str]]:
    """(card, round, reviewer) for every live round in its review phase."""
    out = []
    for f in glob.glob(os.path.join(jobs_dir, "*.r*.reviewing")):
        m = _REVIEW_RE.match(os.path.basename(f))
        if not m:
            continue
        st = ps._first_line(f[: -len(".reviewing")] + ".status") or ""
        if not st.startswith(("running", "failed engine=")):
            continue  # round already finished: stale marker
        reviewer = "unknown"
        txt = ps._first_line(f) or ""
        mm = re.search(r"reviewer=(\S+)", txt)
        if mm:
            reviewer = mm.group(1)
        out.append((m.group("card"), int(m.group("round")), reviewer))
    return sorted(out)


@dataclass
class OverlapDecision:
    allow: bool
    reason: str
    card: Optional[str] = None
    for_card: Optional[str] = None
    for_round: Optional[int] = None
    in_flight: Dict[str, str] = field(default_factory=dict)
    skipped: Dict[str, str] = field(default_factory=dict)
    engine: Optional[str] = None


def _live(st: Dict[str, Any], ps_out: Optional[str], now: float) -> bool:
    """Is the recorded overlap round still alive? Unknown => alive (fail closed: no second overlap)."""
    pid = st.get("job_pid")
    if pid:
        if ps_out is None:
            return True
        return any(p == pid for p, _, _ in ps._ps_rows(ps_out))
    return now - float(st.get("started", now)) < REGISTER_GRACE_S


def decide_overlap(
    eligible_cards: List[str],
    card_states: Dict[str, Tuple],
    active_crons: Iterable[str],
    merged_cards: Set[str],
    tasks_dir: str,
    jobs_dir: str,
    *,
    scripts_dir: Optional[str] = None,
    inbox_dir: Optional[str] = None,
    metadata_map: Optional[Dict[str, Any]] = None,
    memgate_fn: Optional[MemgateFn] = None,
    ps_out: Optional[str] = None,
    flags_path: Optional[str] = None,
    killed: Optional[bool] = None,
    strands_broken: bool = False,
    now: Optional[float] = None,
) -> OverlapDecision:
    """Pick the overlap card, or say why not. Never raises (fails closed)."""
    try:
        now = time.time() if now is None else now
        if killed if killed is not None else kill_switch_on(flags_path):
            return OverlapDecision(False, "kill switch on (no overlap)")
        cur = load_state(jobs_dir)
        if cur and _live(cur, ps_out, now):
            return OverlapDecision(False, f"overlap already running ({cur['card']} r{cur.get('round')})")
        if ps_out is None:
            return OverlapDecision(False, "process list unavailable (fail closed)")
        rev = [r for r in reviewing_cards(jobs_dir) if r[2] in REVIEWERS_OK]
        if not rev:
            return OverlapDecision(False, "no card in the Claude review phase")
        x, xr, _ = rev[0]
        in_flight = ps.in_flight_cards(card_states, active_crons, scripts_dir)
        for c, e in ps.live_jobs(ps_out).items():
            if not any(ps._same_card(c, f) for f in in_flight):
                in_flight[c] = e
        others = sorted(c for c in in_flight if not ps._same_card(c, x))
        if others:
            return OverlapDecision(False, f"other rounds in flight ({','.join(others)})",
                                   for_card=x, for_round=xr, in_flight=in_flight)
        stray = ps.unattributed_agents(ps_out)
        if stray:
            return OverlapDecision(False, f"agent running outside a known round ({stray[0]})",
                                   for_card=x, for_round=xr, in_flight=in_flight)
        eng = overlap_engine(flags_path)
        if strands_broken and eng == "strands":
            return OverlapDecision(False, "strands unhealthy (overlap is local strands only)",
                                   for_card=x, for_round=xr, in_flight=in_flight)
        in_flight.setdefault(x, "claude")
        qa = ps.queue_after_map(inbox_dir)
        memgate_fn = memgate_fn or ps.run_memgate
        skipped: Dict[str, str] = {}
        for c in eligible_cards:
            if ps._same_card(c, x):
                continue
            meta = (metadata_map or {}).get(c)
            why = card_exclusion(c, tasks_dir, meta, flags_path=flags_path)
            if why is None:
                chain = ps.dependency_chain(c, tasks_dir, qa, metadata_map)
                if any(ps._same_card(d, x) for d in chain):
                    why = f"depends on the card under review ({x})"
            if why is None:
                ok, why2 = ps.check_candidate(c, eng, in_flight, tasks_dir=tasks_dir, queue_after=qa,
                                              merged_cards=merged_cards, card_states=card_states,
                                              memgate_fn=memgate_fn, jobs_dir=jobs_dir,
                                              metadata_map=metadata_map)
                if ok:
                    return OverlapDecision(True, f"overlap: {c} on {eng} while {x} r{xr} is in Claude review ({why2})",
                                           c, x, xr, in_flight, skipped, engine=eng)
                why = why2
            skipped[c] = why
        reason = "no card fits the overlap" + (
            ": " + "; ".join(f"{c}: {w}" for c, w in skipped.items()) if skipped else "")
        return OverlapDecision(False, reason, for_card=x, for_round=xr, in_flight=in_flight, skipped=skipped)
    except Exception as e:
        return OverlapDecision(False, f"overlap error: {type(e).__name__}: {e} (fail closed)")


def write_row(decision: OverlapDecision, mode: str, path: Optional[str] = None) -> None:
    """Append one ``row_type: overlap`` row to state/controller/shadow.jsonl. Never raises."""
    row = {"row_type": "overlap", "writer": "overlap", "mode": mode, "ts": time.time(),
           "decision": "start-overlap" if decision.allow else "no-overlap",
           "would_start": decision.allow and mode == "shadow",
           "next_card": decision.card, "engine": (decision.engine or (overlap_engine() if decision.allow else None)),
           "for_card": decision.for_card, "for_round": decision.for_round,
           "in_flight": decision.in_flight, "skipped": decision.skipped, "reason": decision.reason}
    try:
        p = path or ps.SHADOW_PATH  # same file as parallel_slots (tests repoint it)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except Exception:
        pass


# --- lifecycle ---------------------------------------------------------------------------

def begin(jobs_dir: str, decision: OverlapDecision, rnd: int, now: Optional[float] = None,
          worktree: Optional[str] = None) -> bool:
    """Record the overlap about to be launched. False if one already exists (never two)."""
    now = time.time() if now is None else now
    with _locked(jobs_dir):
        if load_state(jobs_dir):
            return False
        st = {"card": decision.card, "round": int(rnd), "engine": decision.engine or overlap_engine(), "for_card": decision.for_card,
              "for_round": decision.for_round, "started": now, "job_pid": None, "wd_pid": None,
              "worktree": worktree or os.path.expanduser(f"~/code/factory-wt/{decision.card}"),
              "holds": {}, "intervals": [], "pause_mode": None, "stopped": [], "pauses": 0}
        save_state(jobs_dir, st)
    log_event("start", st, reason=decision.reason)
    return True


def abandon(jobs_dir: str, card: str) -> None:
    """Launch failed: forget the overlap record."""
    with _locked(jobs_dir):
        st = load_state(jobs_dir)
        if st and st.get("card") == card and not st.get("job_pid"):
            clear_state(jobs_dir)
            log_event("abandon", st)


def is_overlap(jobs_dir: str, card: str, rnd: int) -> bool:
    st = load_state(jobs_dir)
    return bool(st and st.get("card") == card and int(st.get("round", -1)) == int(rnd))


def register(jobs_dir: str, card: str, rnd: int, job_pid: int, wd_pid: Optional[int] = None,
             worktree: Optional[str] = None) -> bool:
    with _locked(jobs_dir):
        st = load_state(jobs_dir)
        if not st or st.get("card") != card or int(st.get("round", -1)) != int(rnd):
            return False
        st["job_pid"], st["wd_pid"] = int(job_pid), (int(wd_pid) if wd_pid else None)
        if worktree:
            st["worktree"] = worktree
        save_state(jobs_dir, st)
    return True


_TARGET_RE = re.compile(r"strands_session\.py|factory\.runner\.scope|\bpytest\b|hermes chat")
_SKIP_RE = re.compile(r"wired_sampler|factory\.kanban\.overlap")


def pause_targets(ps_out: str, job_pid: Optional[int], wd_pid: Optional[int] = None) -> List[int]:
    """PIDs to SIGSTOP: engine/pytest processes under the overlap job (and their children),
    never the job shell, its watchdog subtree or the memory sampler."""
    if not job_pid or not ps_out:
        return []
    rows = [(p, pp, c) for p, pp, c in ps._ps_rows(ps_out) if p is not None]
    kids: Dict[int, List[int]] = {}
    cmd = {}
    for p, pp, c in rows:
        kids.setdefault(pp, []).append(p)
        cmd[p] = c

    out: List[int] = []

    def walk(p: int, take: bool) -> None:
        for k in kids.get(p, []):
            if k == wd_pid or _SKIP_RE.search(cmd.get(k, "")):
                continue
            t = take or bool(_TARGET_RE.search(cmd.get(k, "")))
            if t:
                out.append(k)
            walk(k, t)

    walk(int(job_pid), False)
    return out


def _signal_all(pids: Iterable[int], sig: int, kill_fn: Optional[KillFn]) -> List[int]:
    done = []
    for p in pids:
        try:
            (kill_fn or os.kill)(int(p), sig)
            done.append(int(p))
        except Exception:
            pass
    return done


def _checkpoint_worktree(st: Dict[str, Any], git_runner: Optional[Callable[[List[str]], Any]] = None) -> Dict[str, Any]:
    """Snapshot uncommitted worktree changes into a ref without touching the worktree."""
    wt = st.get("worktree")
    run = git_runner or (lambda c: subprocess.run(c, capture_output=True, text=True, check=False, timeout=60))
    out: Dict[str, Any] = {"ts": time.time()}
    try:
        if not wt or not os.path.isdir(wt):
            return out
        head = run(["git", "-C", wt, "rev-parse", "HEAD"])
        out["head"] = (getattr(head, "stdout", "") or "").strip() or None
        sc = run(["git", "-C", wt, "stash", "create", f"factory-84 overlap checkpoint {st.get('card')}"])
        sha = (getattr(sc, "stdout", "") or "").strip()
        if sha:
            ref = f"refs/factory/overlap/{st.get('card')}-r{st.get('round')}"
            run(["git", "-C", wt, "update-ref", ref, sha])
            out["stash"], out["ref"] = sha, ref
    except Exception as e:
        out["error"] = type(e).__name__
    return out


def _write_pause_file(wt: Optional[str], holders: List[str]) -> bool:
    if not wt or not os.path.isdir(wt):
        return False
    try:
        p = os.path.join(wt, PAUSE_REL)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "holders": holders}) + "\n")
        return True
    except OSError:
        return False


def _ack_seen(wt: Optional[str], since: float) -> bool:
    try:
        return bool(wt) and os.path.getmtime(os.path.join(wt, ACK_REL)) >= since - 1
    except OSError:
        return False


def hold(jobs_dir: str, holder: str, reason: str, rnd: Optional[int] = None, *,
         ps_out: Optional[str] = None, wait_s: Optional[float] = None,
         kill_fn: Optional[KillFn] = None, sleep_fn: Callable[[float], None] = time.sleep,
         git_runner: Optional[Callable[[List[str]], Any]] = None,
         now_fn: Callable[[], float] = time.time) -> str:
    """Add a hold; pause the overlap if it was running. Returns none|held|paused-safe|paused-sigstop|paused-soft."""
    with _locked(jobs_dir):
        st = load_state(jobs_dir)
        if not st:
            return "none"
        if holder != GUARD and ps._same_card(holder, st["card"]):
            return "none"  # the overlap card never holds itself
        was = is_paused(st)
        st.setdefault("holds", {})[holder] = {"reason": reason, "round": rnd, "ts": now_fn()}
        if was:
            save_state(jobs_dir, st)
            return "held"
        t0 = now_fn()
        st.setdefault("intervals", []).append([t0, None])
        st["pauses"] = int(st.get("pauses", 0)) + 1
        st["pause_mode"] = "requested"
        st["checkpoint"] = _checkpoint_worktree(st, git_runner)
        _write_pause_file(st.get("worktree"), sorted(st["holds"]))
        save_state(jobs_dir, st)
    wt = st.get("worktree")
    wait_s = SAFE_WAIT_S if wait_s is None else wait_s
    mode = None
    in_engine = bool(st.get("job_pid")) and _engine_phase(jobs_dir, st)
    if in_engine:
        deadline = now_fn() + wait_s
        while True:
            if _ack_seen(wt, t0):
                mode = "safe"
                break
            if now_fn() >= deadline:
                break
            sleep_fn(min(2.0, max(0.0, deadline - now_fn())))
    stopped: List[int] = []
    if mode is None:
        if ps_out is None:
            ps_out = ps.read_ps()
        targets = pause_targets(ps_out or "", st.get("job_pid"), st.get("wd_pid"))
        stopped = _signal_all(targets, signal.SIGSTOP, kill_fn)
        mode = "sigstop" if stopped else "soft"
    with _locked(jobs_dir):
        cur = load_state(jobs_dir)
        if not cur or cur.get("card") != st["card"] or not is_paused(cur):
            _signal_all(stopped, signal.SIGCONT, kill_fn)  # released while we were pausing
            return "none"
        cur["pause_mode"] = mode
        cur["stopped"] = sorted(set(cur.get("stopped") or []) | set(stopped))
        save_state(jobs_dir, cur)
    log_event("pause", cur, holder=holder, reason=reason, mode=mode, stopped=len(stopped),
              checkpoint=(cur.get("checkpoint") or {}).get("ref"))
    return f"paused-{mode}"


def _engine_phase(jobs_dir: str, st: Dict[str, Any]) -> bool:
    return os.path.exists(os.path.join(jobs_dir, f"{st['card']}.r{st['round']}.phase"))


def _resume_locked(jobs_dir: str, st: Dict[str, Any], kill_fn: Optional[KillFn], now: float) -> None:
    for iv in st.get("intervals") or []:
        if iv[1] is None:
            iv[1] = now
    _signal_all(st.get("stopped") or [], signal.SIGCONT, kill_fn)
    st["stopped"], st["pause_mode"] = [], None
    wt = st.get("worktree")
    if wt:
        with contextlib.suppress(OSError):
            os.remove(os.path.join(wt, PAUSE_REL))


def release(jobs_dir: str, holder: str, *, kill_fn: Optional[KillFn] = None,
            reason: str = "", now_fn: Callable[[], float] = time.time) -> str:
    """Drop ``holder``'s hold; resume the overlap when no hold is left. none|held|resumed."""
    with _locked(jobs_dir):
        st = load_state(jobs_dir)
        if not st or holder not in (st.get("holds") or {}):
            return "none"
        st["holds"].pop(holder, None)
        if st["holds"]:
            save_state(jobs_dir, st)
            return "held"
        t = now_fn()
        _resume_locked(jobs_dir, st, kill_fn, t)
        save_state(jobs_dir, st)
    log_event("resume", st, holder=holder, reason=reason,
              paused_s=round(paused_between(st.get("intervals"), 0, t), 1))
    return "resumed"


def review_start(jobs_dir: str, card: str, rnd: int, **kw: Any) -> str:
    """Card ``card`` round ``rnd`` enters review: its earlier hold (fix round done) is released."""
    st = load_state(jobs_dir)
    h = ((st or {}).get("holds") or {}).get(card)
    if h is None:
        return "none"
    return release(jobs_dir, card, reason=f"{card} r{rnd} reached review", **kw)


def review_done(jobs_dir: str, card: str, rnd: int, verdict: str, tests_rc: Optional[int] = None,
                **kw: Any) -> str:
    """The review of ``card`` landed (or the round was empty): pause the overlap so the fix
    round / merge gate goes first."""
    st = load_state(jobs_dir)
    if not st or ps._same_card(card, st["card"]):
        return "none"
    v = (verdict or "").upper()
    reason = "merge-gate" if v == "APPROVE" and (tests_rc in (None, 0)) else (
        "fix-round (empty round)" if v == "EMPTY" else "fix-round")
    return hold(jobs_dir, card, reason, rnd, **kw)


def _next_round_queued(card: str, rnd: int, scripts_dir: Optional[str]) -> bool:
    return bool(scripts_dir) and bool(glob.glob(os.path.join(scripts_dir, f"fj-{glob.escape(card)}-*-r{rnd + 1}.sh")))


def round_end(jobs_dir: str, card: str, rnd: int, status: str = "", scripts_dir: Optional[str] = None,
              *, kill_fn: Optional[KillFn] = None, now_fn: Callable[[], float] = time.time) -> str:
    """A round of ``card`` ended (fin()). Overlap round => summary + state cleared.
    Holder round => keep the hold while a fix round is queued or a merge is pending, else release."""
    st = load_state(jobs_dir)
    if not st:
        return "none"
    if st.get("card") == card and int(st.get("round", -1)) == int(rnd):
        with _locked(jobs_dir):
            st = load_state(jobs_dir) or st
            t = now_fn()
            _resume_locked(jobs_dir, st, kill_fn, t)  # never leave stopped processes behind
            paused = paused_between(st.get("intervals"), float(st.get("started", t)), t)
            summ = {"overlap": True, "for_card": st.get("for_card"),
                    "overlap_s": round(max(0.0, t - float(st.get("started", t)) - paused), 1),
                    "overlap_paused_s": round(paused, 1), "overlap_pauses": int(st.get("pauses", 0)),
                    "checkpoint": (st.get("checkpoint") or {}).get("ref")}
            with contextlib.suppress(OSError):
                with open(os.path.join(jobs_dir, f"{card}.r{rnd}.overlap.json"), "w", encoding="utf-8") as f:
                    json.dump(summ, f, sort_keys=True)
            clear_state(jobs_dir)
        log_event("end", st, status=(status or "").split(" ")[0], **{k: summ[k] for k in
                  ("overlap_s", "overlap_paused_s", "overlap_pauses")})
        return "ended"
    h = (st.get("holds") or {}).get(card)
    if h is None:
        return "none"
    if _next_round_queued(card, rnd, scripts_dir):
        return "kept: fix round queued"
    if re.search(r"(^| )verdict=APPROVE( |$)", status or "") and re.search(r"(^| )tests=0( |$)", status or ""):
        return "kept: merge pending"
    return release(jobs_dir, card, reason=f"{card} r{rnd} ended with nothing queued", kill_fn=kill_fn)


def enforce(jobs_dir: str, *, flags_path: Optional[str] = None, memgate_fn: Optional[MemgateFn] = None,
            killed: Optional[bool] = None, ps_out: Optional[str] = None, kill_fn: Optional[KillFn] = None,
            now: Optional[float] = None, **kw: Any) -> str:
    """Periodic guard (orchestrator tick + the overlap round's watchdog): stale record => cleared;
    kill switch on or memgate failing => paused (guard hold); both clear => guard released;
    a card hold older than HOLD_MAX_S => released."""
    st = load_state(jobs_dir)
    if not st:
        return "none"
    now = time.time() if now is None else now
    if ps_out is None:
        ps_out = ps.read_ps()
    if st.get("job_pid") and ps_out is not None and not _live(st, ps_out, now):
        round_end(jobs_dir, st["card"], int(st["round"]), "gone", kill_fn=kill_fn)
        return "cleared: overlap job gone"
    if not st.get("job_pid") and not _live(st, ps_out, now):
        abandon(jobs_dir, st["card"])
        return "cleared: never registered"
    for h, info in list((st.get("holds") or {}).items()):
        if h != GUARD and now - float((info or {}).get("ts", now)) > HOLD_MAX_S:
            release(jobs_dir, h, reason="hold timeout", kill_fn=kill_fn)
    is_killed = killed if killed is not None else kill_switch_on(flags_path)
    why = "kill switch on" if is_killed else None
    if why is None:
        ok, msg = (memgate_fn or ps.run_memgate)(overlap_engine(flags_path))
        if not ok:
            why = "memory gate failing" + (f": {msg}" if msg else "")
    if why:
        return "guard: " + hold(jobs_dir, GUARD, why, ps_out=ps_out, kill_fn=kill_fn, **kw)
    if GUARD in ((load_state(jobs_dir) or {}).get("holds") or {}):
        return "guard: " + release(jobs_dir, GUARD, reason="kill switch off and memory gate ok", kill_fn=kill_fn)
    return "ok"


def wait_while_paused(jobs_dir: str, card: str, rnd: int, poll_s: float = 5.0,
                      max_s: float = 6 * 3600.0, sleep_fn: Callable[[float], None] = time.sleep,
                      now_fn: Callable[[], float] = time.time) -> float:
    """Shell safe point (before the overlap round's test step): block while paused. Returns seconds waited."""
    t0 = now_fn()
    while now_fn() - t0 < max_s:
        st = load_state(jobs_dir)
        if not st or st.get("card") != card or int(st.get("round", -1)) != int(rnd) or not is_paused(st):
            break
        sleep_fn(poll_s)
    return now_fn() - t0


# --- CLI -----------------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    hh = os.path.expanduser("~/.hermes")
    ap = argparse.ArgumentParser(description="overlap during review (factory-84)")
    ap.add_argument("action", choices=("mode", "is-overlap", "register", "paused-s", "review-start",
                                       "review-done", "round-end", "pause", "release", "enforce",
                                       "wait-resume", "status"))
    ap.add_argument("--card")
    ap.add_argument("--round", type=int)
    ap.add_argument("--verdict", default="")
    ap.add_argument("--tests-rc", type=int, default=None)
    ap.add_argument("--status", default="")
    ap.add_argument("--holder")
    ap.add_argument("--reason", default="manual")
    ap.add_argument("--pid", type=int)
    ap.add_argument("--wd-pid", type=int)
    ap.add_argument("--worktree")
    ap.add_argument("--since", type=float, default=0.0)
    ap.add_argument("--jobs-dir", default=os.path.join(hh, "handoffs", "jobs"))
    ap.add_argument("--tasks-dir", default=os.path.join(hh, "handoffs", "tasks"))
    ap.add_argument("--scripts-dir", default=os.path.join(hh, "scripts"))
    ap.add_argument("--flags-path", default=None)
    try:
        a = ap.parse_args(argv)
    except SystemExit:
        return 2
    J = a.jobs_dir
    try:
        if a.action == "mode":
            print(overlap_mode(a.flags_path))
            return 0
        if a.action == "status":
            print(json.dumps(load_state(J) or {}, sort_keys=True))
            return 0
        if a.action == "is-overlap":
            return 0 if is_overlap(J, a.card, a.round) else 1
        if a.action == "paused-s":
            print(int(paused_seconds_for(J, a.card, a.round, a.since)))
            return 0
        if a.action == "wait-resume":
            w = wait_while_paused(J, a.card, a.round)
            if w >= 1:
                print(f"OVERLAP resumed after {int(w)}s paused")
            return 0
        # Everything below changes state: only with the flag not off (a running overlap is
        # still paused/ended when the flag goes off later).
        if a.action == "register":
            return 0 if register(J, a.card, a.round, a.pid, a.wd_pid, a.worktree) else 1
        if a.action == "review-start":
            out = review_start(J, a.card, a.round)
        elif a.action == "review-done":
            out = review_done(J, a.card, a.round, a.verdict, a.tests_rc)
        elif a.action == "round-end":
            out = round_end(J, a.card, a.round, a.status, a.scripts_dir)
        elif a.action == "pause":
            out = hold(J, a.holder or a.card, a.reason, a.round)
        elif a.action == "release":
            out = release(J, a.holder or a.card, reason=a.reason)
        else:
            out = enforce(J, flags_path=a.flags_path)
        if out != "none":
            print(f"OVERLAP {a.action} {a.card or a.holder or ''}: {out}")
        return 0
    except Exception as e:
        print(f"overlap {a.action} error: {type(e).__name__}: {e}", file=sys.stderr)
        return 0 if a.action not in ("is-overlap",) else 1


if __name__ == "__main__":
    sys.exit(main())
