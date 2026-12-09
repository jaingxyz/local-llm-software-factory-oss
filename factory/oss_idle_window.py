"""Idle window for the daily OSS sync.

The factory can stay busy around the clock, so the nightly fresh-install e2e
(and with it the push to the public repo) is deferred every night. After a few
deferrals in a row the sync asks the factory for a gap, using only the sanctioned
inbox mechanism:

1. drop an inbox YAML that holds the queued cards that have not started
   (never the running card, never a card that is already held);
2. wait, bounded, for the running work to finish and merge;
3. run the normal sync (scanners and e2e are never bypassed);
4. drop inbox YAMLs that release exactly the cards this window held. A card
   is released only if its .hold marker names this window's hold file, so a
   hold the factory or the maintainer set is never removed. The window keeps a
   small state file; if the helper dies before releasing, the next sync run
   releases the leftover cards (same ownership rule).

This module changes the queue only through inbox YAML files. It never kills a
job and never touches :8000 or :18000.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

DEFAULT_INBOX = ".hermes/handoffs/inbox"
DEFAULT_TASKS = ".hermes/handoffs/tasks"
DEFAULT_LOCK = ".hermes/state/oss-sync-window.lock"
DEFAULT_LOG = ".hermes/state/oss-sync-window.log"
DEFAULT_WINDOW_STATE = ".hermes/state/oss-sync-window.json"
DEFAULT_JOBS = ".hermes/handoffs/jobs"

HOLD_AFTER_DEFERRALS = 2      # consecutive busy deferrals before asking for a gap
MAX_WAIT_MINUTES = 120        # give up waiting for the running work after this
POLL_SECONDS = 30
INBOX_ACCEPT_SECONDS = 600    # wait this long for the inbox to take our YAML
HOLD_MARK = "inbox decision "
_RUNNING = ("running", "started")


def _home(env: Optional[dict] = None) -> Path:
    return Path((env or os.environ).get("HOME") or str(Path.home()))


def inbox_dir(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_INBOX


def tasks_dir(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_TASKS


def jobs_path(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_JOBS


def lock_path(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_LOCK


def log_path(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_LOG


def window_state_path(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_WINDOW_STATE


def _int_env(name: str, default: int, env: Optional[dict] = None) -> int:
    raw = (env if env is not None else os.environ).get(name, "")
    try:
        return max(1, int(raw))
    except ValueError:
        return default


def hold_after_deferrals(env: Optional[dict] = None) -> int:
    return _int_env("OSS_SYNC_HOLD_AFTER_DEFERRALS", HOLD_AFTER_DEFERRALS, env)


def max_wait_minutes(env: Optional[dict] = None) -> int:
    return _int_env("OSS_SYNC_WINDOW_MAX_WAIT_MIN", MAX_WAIT_MINUTES, env)


def window_disabled(env: Optional[dict] = None) -> bool:
    raw = (env if env is not None else os.environ).get("OSS_SYNC_NO_WINDOW", "")
    return raw.strip().lower() in ("1", "true", "yes", "on")


def should_open_window(streak: int, env: Optional[dict] = None) -> bool:
    return not window_disabled(env) and streak >= hold_after_deferrals(env)


def _log(msg: str) -> None:
    # stdout only: the detached helper's stdout is already the window log file.
    print(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {msg}", flush=True)


@contextlib.contextmanager
def window_lock(env: Optional[dict] = None) -> Iterator[bool]:
    """Non-blocking exclusive lock; yields False when a window is already live."""
    p = lock_path(env)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def _read_queue(inbox: Path) -> list[dict]:
    try:
        data = json.loads((inbox / "state" / "queue.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    cards = data.get("cards") if isinstance(data, dict) else None
    return [c for c in (cards or []) if isinstance(c, dict) and c.get("card")]


def card_is_running(card: str, jobs_dir: Path) -> bool:
    """True when the card's newest round status says running/started."""
    try:
        files = sorted(jobs_dir.glob(f"{card}.r*.status"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return True  # fail closed: do not hold what we cannot read
    if not files:
        return False
    try:
        first = files[-1].read_text(encoding="utf-8").strip().split("\n")[0]
    except OSError:
        return True
    return first.startswith(_RUNNING)


def holdable_entries(inbox: Path, tasks: Path, jobs_dir: Path) -> tuple[list[dict], list[str]]:
    """Queue entries for cards that have not started and carry no hold, in queue order.

    A card with a ``jobs/<card>.started`` marker is mid-flight (between rounds,
    review, merge) and is left alone: holding it would drop its queue slot. A card
    queued behind a card that is held (or itself skipped) is already stalled, so it
    is left as it is rather than released later without its ``after`` link. A card
    whose spec is gone is left out too (the inbox would reject the whole hold).

    Returns (entries to hold, cards left stalled behind a held predecessor).
    """
    out: list[dict] = []
    seen: set[str] = set()
    skipped: set[str] = set()
    for entry in _read_queue(inbox):
        card = str(entry["card"])
        after = entry.get("after")
        if card in seen or (tasks / f"{card}.hold").exists():
            continue
        if (jobs_dir / f"{card}.started").exists() or card_is_running(card, jobs_dir):
            continue
        if not (tasks / f"{card}.md").is_file():
            skipped.add(card)  # the factory cannot start it either; do not wait on it
            continue
        if after and (str(after) in skipped or (tasks / f"{after}.hold").exists()):
            skipped.add(card)
            continue
        seen.add(card)
        out.append({"card": card,
                    "after": str(after) if after else None,
                    "order": str(entry.get("order") or "sequential"),
                    "rebase_to": str(entry.get("rebase_to") or "main")})
    return out, sorted(skipped)


def other_queued(inbox: Path, tasks: Path, held: list[str],
                 stalled: Optional[list[str]] = None) -> list[str]:
    """Queue entries that are not ours and not held: work still ahead of the sync.
    Cards stalled behind a held predecessor never run, so they are not waited on."""
    mine = set(held) | set(stalled or [])
    return [str(e["card"]) for e in _read_queue(inbox)
            if str(e["card"]) not in mine and not (tasks / f"{e['card']}.hold").exists()]


def _quote(text: str) -> str:
    return json.dumps(text)  # JSON strings are valid YAML scalars


def write_inbox_yaml(inbox: Path, name: str, key: str, cards: list[str], note: str,
                     extra: Optional[dict] = None) -> Path:
    """Write an inbox YAML atomically (temp name first, then rename)."""
    inbox.mkdir(parents=True, exist_ok=True)
    lines = [f"id: {name[:-5] if name.endswith('.yaml') else name}", "from: oss-sync",
             f"note: {_quote(note)}", f"{key}:"]
    lines += [f"  - {c}" for c in cards]
    for k, v in (extra or {}).items():
        lines.append(f"{k}: {v}")
    tmp = inbox / f".tmp-{name}"
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    final = inbox / name
    os.replace(tmp, final)
    return final


def wait_consumed(
    inbox: Path, name: str, timeout: float, poll: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Return accepted | rejected | timeout for an inbox file we dropped."""
    end = clock() + timeout
    while True:
        if not (inbox / name).exists():
            if list((inbox / "rejected").glob(f"*{name}")):
                return "rejected"
            return "accepted"
        if clock() >= end:
            return "timeout"
        sleep(poll)


def ours(tasks: Path, card: str, hold_name: str) -> bool:
    """True when the card's .hold marker was written by this window's hold file."""
    try:
        text = (tasks / f"{card}.hold").read_text(encoding="utf-8")
    except OSError:
        return False
    return f"{HOLD_MARK}{hold_name} " in text or text.rstrip().endswith(f"{HOLD_MARK}{hold_name}")


def release_groups(entries: list[dict], mine: list[str]) -> list[tuple[list[str], str, str]]:
    """Group the cards to release into runs, in the original queue order.

    A run continues while order and rebase_to are the same and, for a sequential
    run, each card was queued directly ``after`` the previous one. That rebuilds the
    chains as they were and never joins independent chains into one.
    """
    by_card = {e["card"]: e for e in entries}
    groups: list[tuple[list[str], str, str]] = []
    prev: Optional[dict] = None
    for e in entries:
        if e["card"] not in mine:
            prev = None
            continue
        same = (prev is not None and (prev["order"], prev["rebase_to"]) == (e["order"], e["rebase_to"])
                and (e["order"] != "sequential" or e.get("after") == prev["card"]))
        if same:
            groups[-1][0].append(e["card"])
        else:
            groups.append(([e["card"]], e["order"], e["rebase_to"]))
        prev = e
    for c in mine:  # defensive: a card missing from entries still gets released
        if c not in by_card:
            groups.append(([c], "listed", "main"))
    return groups


def unmerged_predecessors(entries: list[dict], mine: list[str], jobs_dir: Path) -> list[str]:
    """Released cards whose original ``after`` card (outside this release) has not merged.

    The inbox cannot recreate an ``after`` link for the first card of a run, so say so."""
    held = {e["card"] for e in entries}
    return [e["card"] for e in entries
            if e["card"] in mine and e.get("after") and e["after"] not in held
            and not (jobs_dir / f"{e['after']}.merged").exists()]


def _save_window_state(data: dict, env: Optional[dict] = None) -> None:
    p = window_state_path(env)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _load_window_state(env: Optional[dict] = None) -> dict:
    try:
        d = json.loads(window_state_path(env).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _do_release(
    hold_name: str, entries: list[dict], mine: list[str], stamp: str, inbox: Path,
    sleep: Callable[[float], None], clock: Callable[[], float],
    tasks: Optional[Path] = None,
) -> dict[str, Any]:
    files: list[str] = []
    results: list[str] = []
    tasks = tasks if tasks is not None else tasks_dir()
    # The inbox rejects a whole file when one card's spec is gone, so leave those out.
    mine = [c for c in mine if (tasks / f"{c}.md").is_file()]
    for i, (cards, order, rebase) in enumerate(release_groups(entries, mine), 1):
        name = f"{stamp}-release{i}-queue-after-oss-sync.yaml"
        write_inbox_yaml(
            inbox, name, "release", cards,
            "Release of the cards the OSS sync window held; the sync finished or gave up.",
            {"order": order, "rebase_to": rebase},
        )
        files.append(name)
        results.append(wait_consumed(inbox, name, INBOX_ACCEPT_SECONDS, sleep=sleep, clock=clock))
    return {"files": files, "results": results}


def recover_stale_window_locked(
    env: Optional[dict] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Optional[dict]:
    """Release cards a dead helper left held. Caller must hold the window lock.
    Only cards whose marker names the old hold file are released."""
    st = _load_window_state(env)
    if st.get("status") != "held" or not st.get("hold_file"):
        return None
    inbox, tasks = inbox_dir(env), tasks_dir(env)
    hold_name = str(st["hold_file"])
    pending_release = [f for f in inbox.glob("*-queue-after-oss-sync.yaml") if not f.name.startswith(".")]
    if (inbox / hold_name).exists() or pending_release:
        return None  # our hold or release is still waiting in the inbox; try again next run
    entries = st.get("entries") or []
    mine = [e["card"] for e in entries if ours(tasks, e["card"], hold_name)]
    info: dict[str, Any] = {"recovered": mine, "files": [], "results": []}
    if mine:
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
        info.update(_do_release(hold_name, entries, mine, stamp, inbox, sleep, clock, tasks))
        _log(f"window: recovered {len(mine)} card(s) a dead helper left held")
    ok = all(r == "accepted" for r in info["results"])
    st["status"] = "recovered" if ok else "held"
    _save_window_state(st, env)
    return info


def recover_stale_window(
    env: Optional[dict] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Optional[dict]:
    """Lock, then recover; does nothing while a live window owns the lock."""
    if _load_window_state(env).get("status") != "held":
        return None
    with window_lock(env) as free:
        if not free:
            return None
        return recover_stale_window_locked(env, sleep, clock)


def run_window(
    run_sync: Callable[[], int],
    is_busy: Callable[[], Optional[str]],
    env: Optional[dict] = None,
    jobs_dir: Optional[Path] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
) -> dict[str, Any]:
    """Hold queued cards, wait for idle, run the sync, release what we held."""
    inbox, tasks = inbox_dir(env), tasks_dir(env)
    jobs = jobs_dir if jobs_dir is not None else jobs_path(env)
    stamp = now().strftime("%Y%m%d-%H%M%S")
    hold_name = f"{stamp}-hold-queue-for-oss-sync.yaml"
    info: dict[str, Any] = {"held": [], "hold_file": None, "hold_result": None,
                            "release_files": [], "release_results": [],
                            "outcome": "not-run", "rc": None}
    if _load_window_state(env).get("status") == "held":
        # An earlier window's hold is unresolved (hold pending, or release not accepted).
        # Opening another one would overwrite the record of what to release.
        info["outcome"] = "previous-window-unresolved"
        _log("window: an earlier window is still unresolved; not opening another")
        return info
    entries, stalled = holdable_entries(inbox, tasks, jobs)
    cards = [e["card"] for e in entries]
    release_due = False
    try:
        if cards:
            info["hold_file"] = hold_name
            info["held"] = list(cards)
            _save_window_state({"status": "held", "hold_file": hold_name,
                                "entries": entries, "stamp": stamp}, env)
            write_inbox_yaml(
                inbox, hold_name, "hold", cards,
                "Temporary hold so no new factory job starts while the daily OSS sync "
                "runs its fresh-install e2e. The sync was deferred several nights in a "
                "row because the factory never went idle. Does not touch the running "
                "card or any other hold. Released by the sync itself afterwards.",
            )
            _log(f"window: asked the inbox to hold {len(cards)} queued card(s)")
            info["hold_result"] = wait_consumed(
                inbox, hold_name, INBOX_ACCEPT_SECONDS, sleep=sleep, clock=clock)
            if info["hold_result"] == "timeout":
                # The hold may still land later. Releasing blind could unhold a card the
                # factory held first, so leave it to recover_stale_window (ownership check).
                info["outcome"] = "hold-unconfirmed"
                _log("window: the inbox did not take the hold yet; leaving it to recovery")
                return info
            release_due = True  # accepted, or partially applied (markers may exist)
            if info["hold_result"] == "rejected":
                info["outcome"] = "hold-rejected"
                _log("window: hold was rejected or partially applied; not waiting")
                return info
        else:
            _log("window: nothing queued to hold; waiting for the running work to end")
        deadline = clock() + max_wait_minutes(env) * 60

        def blocker() -> Optional[str]:
            busy = is_busy()
            if busy:
                return busy
            ahead = other_queued(inbox, tasks, cards, stalled)
            return f"queued ahead of the sync: {', '.join(ahead[:3])}" if ahead else None

        wait_on = blocker()
        while wait_on:
            if clock() >= deadline:
                info["outcome"] = f"timeout: still busy ({wait_on})"
                _log(f"window: gave up waiting: {wait_on}")
                return info
            sleep(POLL_SECONDS)
            wait_on = blocker()
        _log("window: factory idle; running the sync")
        info["rc"] = run_sync()
        info["outcome"] = "ran"
        return info
    finally:
        if release_due:
            mine = [c for c in cards if ours(tasks, c, hold_name)]
            if mine:
                stamp2 = now().strftime("%Y%m%d-%H%M%S")
                r = _do_release(hold_name, entries, mine, stamp2, inbox, sleep, clock, tasks)
                warn = unmerged_predecessors(entries, mine, jobs)
                if warn:
                    info["unmerged_predecessors"] = warn
                    _log("window: released without their after link while the card they waited on is not merged: " + ", ".join(warn))
                info["release_files"], info["release_results"] = r["files"], r["results"]
                info["released"] = mine
                _log(f"window: released {len(mine)} card(s): {', '.join(r['files'])}")
            if all(x == "accepted" for x in info["release_results"]):
                _save_window_state({"status": "released", "hold_file": hold_name,
                                    "entries": entries, "stamp": stamp}, env)
