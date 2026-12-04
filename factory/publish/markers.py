"""Durable ``<jobs>/<card>.pending-publish`` markers (factory-94).

Written when a GitHub step for a card (visibility check, push, PR lookup/create, merge) fails as
``github-unavailable``.  The card's commits stay on its local ``card/<card>`` branch.  While the marker
exists the orchestrator does not run factory-merge-pr.sh for the card (the publish retrier owns it);
the retrier removes it once the card is published (pushed + PR) and, for approved cards, merged or
refused by the merge gate.  Cards depending on it wait as usual: they need it merged in git log.

The marker is JSON; ``created`` is kept across rewrites so the earliest failure orders the queue
when the inbox queue does not list the card.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional

from factory.publish.github import redact

SUFFIX = ".pending-publish"
STAGES = ("visibility", "push", "pr", "merge")
PUBLISH_LOG = "publish-retry.log"


def marker_path(jobs_dir: str, card: str) -> str:
    return os.path.join(jobs_dir, f"{card}{SUFFIX}")


def exists(jobs_dir: str, card: str) -> bool:
    return os.path.exists(marker_path(jobs_dir, card))


def read(jobs_dir: str, card: str) -> Optional[Dict[str, Any]]:
    p = marker_path(jobs_dir, card)
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            d.setdefault("card", card)
            return d
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        pass
    # Unreadable/legacy marker: still pending (fail safe), minimal record.
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return None
    return {"card": card, "created": mt, "stage": "unknown"}


def _write(jobs_dir: str, card: str, d: Dict[str, Any]) -> None:
    os.makedirs(jobs_dir, exist_ok=True)
    p = marker_path(jobs_dir, card)
    tmp = f"{p}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, p)


def write(jobs_dir: str, card: str, stage: str, kind: Optional[str], reason: str,
          round_num: Optional[int] = None, source: str = "", now: Optional[float] = None) -> Dict[str, Any]:
    """Create or refresh the marker (idempotent; ``created`` and ``attempts`` survive)."""
    now = time.time() if now is None else now
    d = read(jobs_dir, card) or {}
    d.update({
        "card": card,
        "stage": stage,
        "kind": kind or "unknown",
        "reason": redact(reason),
        "source": source,
        "updated": now,
        "updated_iso": time.strftime("%F %T", time.localtime(now)),
    })
    d.setdefault("created", now)
    d.setdefault("created_iso", time.strftime("%F %T", time.localtime(d["created"])))
    d.setdefault("attempts", 0)
    if round_num is not None:
        d["round"] = int(round_num)
    _write(jobs_dir, card, d)
    log(jobs_dir, f"{card} pending-publish stage={stage} kind={d['kind']} source={source}")
    return d


def note_attempt(jobs_dir: str, card: str, error: str = "", now: Optional[float] = None) -> None:
    d = read(jobs_dir, card)
    if d is None:
        return
    now = time.time() if now is None else now
    d["attempts"] = int(d.get("attempts", 0) or 0) + 1
    d["last_attempt"] = now
    d["last_attempt_iso"] = time.strftime("%F %T", time.localtime(now))
    if error:
        d["last_error"] = redact(error)
    _write(jobs_dir, card, d)


def set_field(jobs_dir: str, card: str, key: str, value: Any) -> None:
    d = read(jobs_dir, card)
    if d is not None:
        d[key] = value
        _write(jobs_dir, card, d)


def remove(jobs_dir: str, card: str, why: str) -> bool:
    try:
        os.remove(marker_path(jobs_dir, card))
    except FileNotFoundError:
        return False
    log(jobs_dir, f"{card} pending-publish cleared: {why}")
    return True


def list_all(jobs_dir: str) -> List[Dict[str, Any]]:
    try:
        names = sorted(os.listdir(jobs_dir))
    except OSError:
        return []
    out = []
    for n in names:
        if n.endswith(SUFFIX):
            d = read(jobs_dir, n[: -len(SUFFIX)])
            if d is not None:
                out.append(d)
    return out


def queue_order(pending: List[Dict[str, Any]], queue_cards: List[str]) -> List[Dict[str, Any]]:
    """Inbox queue order first (cards listed in queue.json), then oldest marker first."""
    pos = {c: i for i, c in enumerate(queue_cards)}
    big = len(pos)
    return sorted(pending, key=lambda d: (pos.get(d["card"], big), float(d.get("created", 0) or 0), d["card"]))


def log(jobs_dir: str, line: str) -> None:
    try:
        os.makedirs(jobs_dir, exist_ok=True)
        with open(os.path.join(jobs_dir, PUBLISH_LOG), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%F %T')} {redact(line, 500)}\n")
    except OSError:
        pass
