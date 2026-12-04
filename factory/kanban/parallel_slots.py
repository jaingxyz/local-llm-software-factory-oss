"""Second coding slot, flag-gated (factory-62, docs/parallel-slots.md).

Flag ``parallel_slots`` (config/factory-flags.yaml): ``off`` (default) | ``shadow`` | ``on``.

* ``off``: nothing here is called; the orchestrator's single-slot test is unchanged.
* ``shadow``: when the single-slot test defers, :func:`decide_second_slot` runs and
  the decision it *would* make is appended to ``state/controller/shadow.jsonl``
  (``row_type: "parallel_slots"``). The tick still defers.
* ``on``: same decision; if it allows, the tick starts that card in the second slot.

Rules for the second slot (``slots_total = 2``):

1. At most two rounds in flight. An agent running with no identifiable in-flight
   card, or any agent process (manual ``hermes chat``, a stray strands/agy session)
   that is not a child of a known ``factory-job.sh`` round, fails closed (no second slot).
2. Local-model engines (hermes/strands, and any engine we can't identify) are
   limited to two at once; cloud engines (agy, claude) don't count toward that.
   Every second-slot start must pass ``factory-memgate.sh <engine>`` (local or cloud
   thresholds), so a second *local* round runs only when the memory gate passes.
3. The candidate's dependency chain (task-md ``Depends on:`` and queue.json
   ``after``, followed transitively) must contain no in-flight and no unmerged
   card, and no in-flight card's chain may contain the candidate: strictly
   sequential chains never run in parallel.
4. Held cards (``<card>.hold``) are never picked.

CLI (slot-aware ``factory-wait-for-idle-then.sh``)::

    python -m factory.kanban.parallel_slots idle [--jobs-dir J] [--tasks-dir T] -- <cmd...>

rc 0 = a slot is free for the command's factory-job.sh round, 1 = busy, 2 = flag is
not ``on`` (the caller uses its single-slot idle check). Any crash => caller's legacy check.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from factory.flags import REPO_ROOT, get_flag

FLAG = "parallel_slots"
MODES = ("off", "shadow", "on")
SLOTS_TOTAL = 2
MAX_LOCAL = 2
LOCAL_ENGINES = ("hermes", "strands")
CLOUD_ENGINES = ("agy", "claude")
IN_FLIGHT_STATES = ("building", "running", "in-review")
DONE_STATES = ("merged", "superseded")
MEMGATE = os.path.expanduser("~/.hermes/bin/factory-memgate.sh")
# Overridable in tests; same file as shadow_hook (rows are tagged row_type=parallel_slots).
SHADOW_PATH = os.path.join(REPO_ROOT, "state", "controller", "shadow.jsonl")

_CRON_RE = re.compile(r"^fj-(.+)-r(\d+)$")

MemgateFn = Callable[[str], Tuple[bool, str]]


def slots_mode(flags_path: Optional[str] = None) -> str:
    """off | shadow | on; anything else (or missing) => off."""
    return get_flag(FLAG, "off", flags_path, MODES)


def is_local(engine: str) -> bool:
    """Local-model engine, or unknown (fail closed: counts against the local limit)."""
    return engine not in CLOUD_ENGINES


@dataclass
class SlotDecision:
    allow: bool
    reason: str
    card: Optional[str] = None
    engine: Optional[str] = None
    in_flight: Dict[str, str] = field(default_factory=dict)
    skipped: Dict[str, str] = field(default_factory=dict)

    @property
    def slots_used(self) -> int:
        return len(self.in_flight)


def run_memgate(engine: str, script: Optional[str] = None,
                runner: Optional[Callable[..., Any]] = None) -> Tuple[bool, str]:
    """Run ``factory-memgate.sh <engine>`` (read-only vm_stat). Missing/error => refuse."""
    script = script or MEMGATE
    cmd = [script, engine]
    try:
        if runner is not None:
            res = runner(cmd)
        else:
            if not os.access(script, os.X_OK):
                return False, f"memgate not found ({script})"
            res = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, timeout=30, check=False)
        out = ((getattr(res, "stdout", "") or "") + (getattr(res, "stderr", "") or "")).strip()
        return int(getattr(res, "returncode", 1)) == 0, out.splitlines()[-1] if out else ""
    except Exception as e:
        return False, f"memgate error: {type(e).__name__}"


def queue_after_map(inbox_dir: Optional[str]) -> Dict[str, str]:
    if not inbox_dir:
        return {}
    from factory.inbox.processor import load_queue
    return {e["card"]: e["after"] for e in load_queue(inbox_dir) if isinstance(e.get("after"), str) and e["after"]}


def _depends(card: str, tasks_dir: str, metadata_map: Optional[Dict[str, Any]]) -> List[str]:
    meta = (metadata_map or {}).get(card)
    if meta is None:
        from factory.kanban.cards import load_card_metadata
        meta = load_card_metadata(card, tasks_dir)
    return list(getattr(meta, "depends", None) or [])


def dependency_chain(card: str, tasks_dir: str, queue_after: Dict[str, str],
                     metadata_map: Optional[Dict[str, Any]] = None) -> Set[str]:
    """All cards ``card`` transitively waits on (task-md deps + queue.json ``after``)."""
    seen: Set[str] = set()
    todo = [card]
    while todo:
        c = todo.pop()
        nxt = _depends(c, tasks_dir, metadata_map)
        if c in queue_after:
            nxt.append(queue_after[c])
        for d in nxt:
            if d != card and d not in seen:
                seen.add(d)
                todo.append(d)
    return seen


def _same_card(a: str, b: str) -> bool:
    """Dependency names may be short prefixes (factory-46b vs factory-46b-s8-...)."""
    return a == b or a.startswith(f"{b}-") or b.startswith(f"{a}-")


def _is_done(card: str, merged_cards: Set[str], card_states: Dict[str, Tuple],
             jobs_dir: Optional[str]) -> bool:
    from factory.kanban.cards import is_dep_merged
    if is_dep_merged(card, merged_cards):
        return True
    if jobs_dir and os.path.exists(os.path.join(jobs_dir, f"{card}.merged")):
        return True
    return any(_same_card(card, c) and st[0] in DONE_STATES for c, st in card_states.items())


def _wrapper_engine(card: str, rn: str, scripts_dir: Optional[str]) -> str:
    if scripts_dir:
        for w in glob.glob(os.path.join(scripts_dir, f"fj-{card}-*-r{rn}.sh")):
            eng = os.path.basename(w)[len(f"fj-{card}-"):-len(f"-r{rn}.sh")]
            if eng:
                return eng
    return "unknown"


def in_flight_cards(card_states: Dict[str, Tuple], active_crons: Iterable[str],
                    scripts_dir: Optional[str] = None) -> Dict[str, str]:
    """card -> engine for every round running or scheduled (fj- cron)."""
    out: Dict[str, str] = {}
    for c, st in card_states.items():
        if st[0] in IN_FLIGHT_STATES:
            out[c] = (st[3] if len(st) > 3 and st[3] else "unknown")
    for name in active_crons or ():
        m = _CRON_RE.match(name)
        if not m:
            continue
        c, rn = m.group(1), m.group(2)
        if c not in out or out[c] == "unknown":
            st = card_states.get(c)
            eng = _wrapper_engine(c, rn, scripts_dir)
            out[c] = eng if eng != "unknown" else (st[3] if st and len(st) > 3 and st[3] else "unknown")
    return out


def _chain_blockers(card: str, in_flight: Dict[str, str], *, tasks_dir: str,
                    queue_after: Dict[str, str], merged_cards: Set[str],
                    card_states: Dict[str, Tuple], jobs_dir: Optional[str],
                    metadata_map: Optional[Dict[str, Any]]) -> List[str]:
    chain = dependency_chain(card, tasks_dir, queue_after, metadata_map)
    blockers = sorted(d for d in chain if any(_same_card(d, f) for f in in_flight)
                      or not _is_done(d, merged_cards, card_states, jobs_dir))
    # Reverse direction: an in-flight card waiting on the candidate.
    for f in in_flight:
        if any(_same_card(card, d) for d in dependency_chain(f, tasks_dir, queue_after, metadata_map)):
            blockers.append(f)
    return blockers


def check_candidate(card: str, engine: str, in_flight: Dict[str, str], *, tasks_dir: str,
                    queue_after: Dict[str, str], merged_cards: Set[str],
                    card_states: Dict[str, Tuple], memgate_fn: MemgateFn,
                    jobs_dir: Optional[str] = None,
                    metadata_map: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    """(ok, reason) for starting ``card`` on ``engine`` next to ``in_flight``."""
    if card in in_flight:
        return False, "already in flight"
    if os.path.exists(os.path.join(tasks_dir, f"{card}.hold")):
        return False, "held"
    blockers = _chain_blockers(card, in_flight, tasks_dir=tasks_dir, queue_after=queue_after,
                               merged_cards=merged_cards, card_states=card_states,
                               jobs_dir=jobs_dir, metadata_map=metadata_map)
    if blockers:
        return False, "dependency chain not clear: " + ",".join(blockers)
    local_used = sum(1 for e in in_flight.values() if is_local(e))
    if is_local(engine) and local_used >= MAX_LOCAL:
        return False, f"local-model limit {MAX_LOCAL} reached"
    ok, why = memgate_fn(engine)
    if not ok:
        return False, f"memgate refused engine={engine}" + (f": {why}" if why else "")
    return True, f"memgate ok engine={engine}" + (f": {why}" if why else "")


def decide_second_slot(
    eligible_cards: List[str],
    card_states: Dict[str, Tuple],
    active_crons: Iterable[str],
    merged_cards: Set[str],
    tasks_dir: str,
    engine_for: Callable[[str], str],
    agent_running: bool = False,
    jobs_dir: Optional[str] = None,
    scripts_dir: Optional[str] = None,
    inbox_dir: Optional[str] = None,
    metadata_map: Optional[Dict[str, Any]] = None,
    memgate_fn: Optional[MemgateFn] = None,
    ps_out: Optional[str] = None,
) -> SlotDecision:
    """Pick a card for the second slot, or say why not. Never raises (fails closed).

    ``ps_out`` is ``ps -eo pid,ppid,args`` text: live rounds join ``in_flight`` and any agent
    process outside a known round blocks the second slot. ``agent_running`` without it fails closed."""
    try:
        memgate_fn = memgate_fn or run_memgate
        in_flight = in_flight_cards(card_states, active_crons, scripts_dir)
        if ps_out is not None:
            for c, e in live_jobs(ps_out).items():
                if not any(_same_card(c, f) for f in in_flight):
                    in_flight[c] = e
        if not in_flight:
            why = "agent running but no in-flight card identified" if agent_running else "no round in flight"
            return SlotDecision(False, f"{why} (single-slot rule)")
        if ps_out is not None:
            stray = unattributed_agents(ps_out)
            if stray:
                return SlotDecision(False, f"agent running outside a known round ({stray[0]}) (single-slot rule)",
                                    in_flight=in_flight)
        elif agent_running:
            return SlotDecision(False, "agent running; process list unavailable (fail closed)", in_flight=in_flight)
        if len(in_flight) >= SLOTS_TOTAL:
            return SlotDecision(False, f"both slots busy ({','.join(sorted(in_flight))})", in_flight=in_flight)
        qa = queue_after_map(inbox_dir)
        skipped: Dict[str, str] = {}
        for c in eligible_cards:
            if c in in_flight:
                continue
            eng = engine_for(c)
            ok, why = check_candidate(c, eng, in_flight, tasks_dir=tasks_dir, queue_after=qa,
                                      merged_cards=merged_cards, card_states=card_states,
                                      memgate_fn=memgate_fn, jobs_dir=jobs_dir, metadata_map=metadata_map)
            if ok:
                return SlotDecision(True, f"second slot: {c} on {eng} ({why})", c, eng, in_flight, skipped)
            skipped[c] = why
        reason = "no card fits the second slot" + (
            ": " + "; ".join(f"{c}: {w}" for c, w in skipped.items()) if skipped else "")
        return SlotDecision(False, reason, in_flight=in_flight, skipped=skipped)
    except Exception as e:
        return SlotDecision(False, f"parallel_slots error: {type(e).__name__}: {e} (fail closed)")


def write_row(decision: SlotDecision, mode: str, path: Optional[str] = None,
              source: str = "orchestrator") -> None:
    """Append one ``row_type: parallel_slots`` row to state/controller/shadow.jsonl. Never raises."""
    row = {
        "row_type": "parallel_slots",
        "writer": "parallel_slots",
        "source": source,
        "mode": mode,
        "ts": time.time(),
        "decision": ("start-second" if decision.allow else "defer"),
        "would_start": decision.allow and mode == "shadow",
        "next_card": decision.card,
        "engine": decision.engine,
        "slots_total": SLOTS_TOTAL,
        "slots_used": decision.slots_used,
        "in_flight": decision.in_flight,
        "skipped": decision.skipped,
        "reason": decision.reason,
    }
    try:
        p = path or SHADOW_PATH
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except Exception:
        pass


# --- slot-aware idle check for factory-wait-for-idle-then.sh -------------------------

_JOB_RE = re.compile(r"(?:^|[/\s])factory-job\.sh\s+(\S+)\s+(\S+)(?:\s+(\d+))?")
_AGENT_RE = re.compile(r"factory-job\.sh|strands_session\.py|hermes chat|agy build|agy -p")
_PS_RE = re.compile(r"^\s*(\d+)\s+(\d+)\s+(.*)$")
# Lines that mention a round without being one: wait wrappers, this module's own idle check
# (its argv carries the factory-job.sh command), and pgrep/grep/ps themselves.
_NOISE_RE = re.compile(r"factory-wait-for-idle-then\.sh|factory\.kanban\.parallel_slots|^\S*\b(?:pgrep|grep|ps)\s")


def _ps_rows(ps_out: str) -> List[Tuple[Optional[int], Optional[int], str]]:
    """(pid, ppid, command) from ``ps -o pid,ppid,command`` text; plain ``command`` lines => (None, None, cmd)."""
    rows = []
    for line in (ps_out or "").splitlines():
        m = _PS_RE.match(line)
        if m:
            rows.append((int(m.group(1)), int(m.group(2)), m.group(3)))
        elif line.strip():
            rows.append((None, None, line.strip()))
    return rows


def _job_match(command: str):
    return None if _NOISE_RE.search(command) else _JOB_RE.search(command)


def live_jobs(ps_out: str) -> Dict[str, str]:
    """card -> engine for every live ``factory-job.sh <card> <engine> <round>`` process."""
    out: Dict[str, str] = {}
    for _, _, c in _ps_rows(ps_out):
        m = _job_match(c)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def live_job_rounds(ps_out: str, card: str) -> List[Optional[int]]:
    """Round numbers (None if not given) of live factory-job.sh processes for ``card``."""
    out: List[Optional[int]] = []
    for _, _, c in _ps_rows(ps_out):
        m = _job_match(c)
        if m and m.group(1) == card:
            out.append(int(m.group(3)) if m.group(3) else None)
    return out


def unattributed_agents(ps_out: str) -> List[str]:
    """Agent processes (hermes chat, strands, agy) with no live factory-job.sh ancestor, e.g. a
    manual ``hermes chat``. Needs pid/ppid columns; command-only lines can't be attributed and are skipped."""
    rows = _ps_rows(ps_out)
    parent = {pid: ppid for pid, ppid, _ in rows if pid is not None}
    command = {pid: c for pid, _, c in rows if pid is not None}
    out: List[str] = []
    for pid, ppid, c in rows:
        if pid is None or _NOISE_RE.search(c) or not _AGENT_RE.search(c) or _job_match(c):
            continue
        p, seen = ppid, set()
        while p in parent and p not in seen:
            seen.add(p)
            if _job_match(command.get(p, "")):
                break
            p = parent[p]
        else:
            out.append(f"pid {pid}: {c[:80]}")
    return out


def read_ps(runner: Optional[Callable[[List[str]], Any]] = None) -> Optional[str]:
    """``ps -axo pid,ppid,command`` text, or None on any error (callers fail closed)."""
    cmd = ["ps", "-axo", "pid=,ppid=,command="]
    try:
        res = runner(cmd) if runner is not None else subprocess.run(
            cmd, capture_output=True, text=True, check=False)
        if int(getattr(res, "returncode", 1)) != 0:
            return None
        return getattr(res, "stdout", "") or ""
    except Exception:
        return None


def running_rounds(jobs_dir: str, ps_out: str = "") -> Dict[str, str]:
    """card -> engine for rounds whose status is running (or mid-round failed engine=)
    plus live factory-job.sh processes (wait wrappers excluded)."""
    out: Dict[str, str] = live_jobs(ps_out)
    for f in glob.glob(os.path.join(jobs_dir, "*.r*.status")):
        st = _first_line(f)
        if st is None or not st.startswith(("running", "failed engine=")):
            continue
        card = re.sub(r"\.r\d+\.status$", "", os.path.basename(f))
        if card in out:
            continue
        eng = "unknown"
        try:
            with open(f[: -len(".status")] + ".log", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    m = re.search(r"\bengine=(\S+)", line)
                    if m and line.startswith("==="):
                        eng = m.group(1)
        except OSError:
            pass
        out[card] = eng
    return out


def _first_line(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.readline()
    except OSError:
        return None


def own_card_busy(card: str, rnd: Optional[int], jobs_dir: str, ps_out: str) -> Optional[str]:
    """Why ``card`` itself is still mid-round, else None. A requeued round r(n+1) must wait for
    r(n) to finish (review, commit, push and fin() all run in the same worktree). Live
    factory-job.sh for the card => busy. A running status => busy, unless it is from an
    earlier round with no live process (stale: that round crashed without fin())."""
    rounds = live_job_rounds(ps_out, card)
    if rounds:
        r = rounds[0]
        return f"{card} r{r if r is not None else '?'} factory-job.sh still running"
    for f in glob.glob(os.path.join(jobs_dir, f"{glob.escape(card)}.r*.status")):
        m = re.search(r"\.r(\d+)\.status$", f)
        if not m or os.path.basename(f) != f"{card}.r{m.group(1)}.status":
            continue
        st = _first_line(f) or ""
        if not st.startswith(("running", "failed engine=")):
            continue
        k = int(m.group(1))
        if rnd is None or k >= rnd:
            return f"{card} r{k} status {st.split()[0] if st.split() else st!r}"
    return None


def parse_job_cmd(cmd: List[str]) -> Tuple[Optional[str], Optional[str]]:
    """(card, engine) of a ``factory-job.sh <card> <engine> <round>`` command, else (None, None)."""
    for i, a in enumerate(cmd):
        if a.endswith("factory-job.sh") and i + 2 < len(cmd):
            return cmd[i + 1], cmd[i + 2]
    return None, None


def parse_job_round(cmd: List[str]) -> Optional[int]:
    for i, a in enumerate(cmd):
        if a.endswith("factory-job.sh") and i + 3 < len(cmd) and cmd[i + 3].isdigit():
            return int(cmd[i + 3])
    return None


WAIT_LOG_EVERY_S = 1800


def _log_due(key: str, sig: str, shadow_path: Optional[str], now: Optional[float] = None) -> bool:
    """Rate limit for wait-wrapper rows: log when this command's decision changes, else at most
    once per WAIT_LOG_EVERY_S. State lives next to shadow.jsonl. Errors => log."""
    now = time.time() if now is None else now
    p = (shadow_path or SHADOW_PATH) + ".wait-state.json"
    try:
        with open(p, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            state = {}
    except Exception:
        state = {}
    prev = state.get(key)
    if isinstance(prev, dict) and prev.get("sig") == sig and now - float(prev.get("ts", 0)) < WAIT_LOG_EVERY_S:
        return False
    state[key] = {"sig": sig, "ts": now}
    # Drop entries no wrapper has refreshed for a day.
    state = {k: v for k, v in state.items() if isinstance(v, dict) and now - float(v.get("ts", 0)) < 86400}
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(state, f, sort_keys=True)
        os.replace(p + ".tmp", p)
    except Exception:
        pass
    return True


def idle_check(cmd: List[str], jobs_dir: str, tasks_dir: str, inbox_dir: Optional[str] = None,
               flags_path: Optional[str] = None, ps_out: Optional[str] = None,
               merged_cards: Optional[Set[str]] = None,
               memgate_fn: Optional[MemgateFn] = None,
               shadow_path: Optional[str] = None) -> int:
    """0 free, 1 busy, 2 flag not on (caller keeps its single-slot check)."""
    mode = slots_mode(flags_path)
    if mode == "off":
        return 2
    if ps_out is None:
        ps_out = read_ps()
        if ps_out is None:
            return 1 if mode == "on" else 2
    card, engine = parse_job_cmd(cmd)
    running = running_rounds(jobs_dir, ps_out)
    own = own_card_busy(card, parse_job_round(cmd), jobs_dir, ps_out) if card else None
    if card:
        # The own card's earlier rounds are judged by own_card_busy (stale statuses ignored there).
        running.pop(card, None)
    stray = unattributed_agents(ps_out) if running else []
    if own:
        dec = SlotDecision(False, f"same card still running: {own}", card, engine, running)
    elif not running:
        dec = SlotDecision(True, "no round running", card, engine)
    elif not card:
        dec = SlotDecision(False, "command is not a factory-job.sh round", in_flight=running)
    elif stray:
        # This would be the second round; a manual/stray agent already makes it a third.
        dec = SlotDecision(False, f"agent running outside a known round ({stray[0]})", card, engine, running)
    else:
        if merged_cards is None:
            from factory.kanban.cards import get_merged_cards_from_git
            merged_cards = get_merged_cards_from_git(REPO_ROOT)
        if len(running) >= SLOTS_TOTAL:
            dec = SlotDecision(False, f"both slots busy ({','.join(sorted(running))})", card, engine, running)
        else:
            ok, why = check_candidate(card, engine or "unknown", running, tasks_dir=tasks_dir,
                                      queue_after=queue_after_map(inbox_dir), merged_cards=merged_cards,
                                      card_states={}, memgate_fn=memgate_fn or run_memgate,
                                      jobs_dir=jobs_dir)
            dec = SlotDecision(ok, why, card, engine, running)
    if (running or own) and _log_due(" ".join(cmd), f"{dec.allow}|{dec.reason}", shadow_path):
        write_row(dec, mode, shadow_path, source="wait-for-idle")
    if mode != "on":
        return 2
    return 0 if dec.allow else 1


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd: List[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, cmd = argv[:i], argv[i + 1:]
    hh = os.path.expanduser("~/.hermes/handoffs")
    ap = argparse.ArgumentParser(description="parallel_slots (factory-62)")
    ap.add_argument("action", choices=("idle", "mode"))
    ap.add_argument("--jobs-dir", default=os.path.join(hh, "jobs"))
    ap.add_argument("--tasks-dir", default=os.path.join(hh, "tasks"))
    ap.add_argument("--inbox-dir", default=os.path.join(hh, "inbox"))
    ap.add_argument("--flags-path", default=None)
    a = ap.parse_args(argv)
    if a.action == "mode":
        print(slots_mode(a.flags_path))
        return 0
    return idle_check(cmd, a.jobs_dir, a.tasks_dir, a.inbox_dir, a.flags_path)


if __name__ == "__main__":
    sys.exit(main())
