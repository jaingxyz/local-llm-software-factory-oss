"""KB recall core (factory-147).

Reads through the existing ``factory/kb/client.py`` library path only, with no
new :8000 call.  Five parts:

  - Allowlist: keep only ``policy`` and ``fact`` entries with ``author:
    dreaming`` or learning-loop provenance.
  - Denials: drop ``preference``, ``episodic`` and ``trace`` entries; drop any
    entry whose author or source is ``hermes-backfill`` or ``hermes-memory-write``,
    or whose filename starts with ``hermes-``; drop anything the existing class-P
    content guards match.  Every drop gets a logged reason.
  - Budget: rank the kept entries and cap injected text at 800 tokens; keep the
    highest-ranked entries that fit; log truncated ids.
  - Timeout: if recall takes more than 3 seconds, return no recall text and log
    the timeout.
  - Mode: ``off`` returns immediately with no KB read and no artifact.  ``shadow``
    computes and writes the artifact but returns no text.  ``on`` returns the text.

The artifact is written to ``<jobs_dir>/<card>.r<N>.kb-recall.json`` (injected
jobs dir so tests can point it at a temp dir).  Fields: mode, whether injection
happened, considered/recalled/dropped (with reason)/truncated ids, type, name,
token counts and elapsed time.  No entry bodies.

Recalled text goes only into local hermes/strands coding prompts.  It never goes
to Claude, agy or a review prompt.
"""
from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Any, Dict, List, Optional

from factory.flags import factory_kb_recall_mode

logger = logging.getLogger(__name__)

ALLOWED_TYPES = ("policy", "fact")
DROP_TYPES = ("preference", "episodic", "trace")
BUDGET_TOKENS = 800
TIMEOUT_SECONDS = 3.0

# Entries whose author or source matches these are dropped entirely.
DENY_AUTHOR_SOURCE = ("hermes-backfill", "hermes-memory-write")

# Approximate tokens per whitespace-delimited word (documented heuristic).
_TOKEN_PER_WORD = 1.3


def _token_estimate(text: str) -> int:
    if not text.strip():
        return 0
    return max(1, int(round(max(len(text.split()) * _TOKEN_PER_WORD, len(text) / 4))))


def _is_learning_loop_provenance(prov: Dict[str, Any]) -> bool:
    author = str(prov.get("author", "") or "").lower()
    source = str(prov.get("source", "") or "").lower()
    if author == "dreaming":
        return True
    if author == "learning-loop" or source == "learning-loop":
        return True
    return False


def _class_p_reason(text: str, kb_root: str | Path) -> str:
    """Reuse the dreaming job's class-P content guards (patterns + private terms)."""
    from factory.memory.dreaming.job import _load_private_terms, privacy_reason

    return privacy_reason(text, _load_private_terms(Path(kb_root)))


def _entry_id(entry: Dict[str, Any]) -> str:
    prov = entry.get("provenance") or {}
    return str(prov.get("entry_id") or entry.get("filename") or "")


def _rank_key(entry: Dict[str, Any]) -> str:
    prov = entry.get("provenance") or {}
    return str(prov.get("timestamp", "") or "")


def _do_recall(
    kb_root: str | None,
    flags_path: str | None,
    engine: str,
) -> Dict[str, Any]:
    """Read the KB via KBClient and return the raw entry list."""
    from factory.kb.client import KBClient

    client = KBClient(kb_root=kb_root, engine=engine, flags_path=flags_path)
    entries = client.recall()
    return {"entries": entries, "client": client}


def _filter_entries(raw_entries: List[Dict[str, Any]], kb_root: str | Path) -> Dict[str, Any]:
    """Apply the allowlist/denial rules; return kept entries + drop log."""
    kept: List[Dict[str, Any]] = []
    dropped: List[Dict[str, str]] = []

    for entry in raw_entries:
        mtype = entry.get("memory_type", "")
        filename = entry.get("filename", "")
        content = entry.get("content", "")
        prov = entry.get("provenance") or {}
        author = str(prov.get("author", "") or "")
        source = str(prov.get("source", "") or "")

        reason = ""
        if mtype in DROP_TYPES:
            reason = f"type {mtype} is denied"
        elif mtype not in ALLOWED_TYPES:
            reason = f"type {mtype} is not allowlisted"
        elif author.lower() in DENY_AUTHOR_SOURCE or source.lower() in DENY_AUTHOR_SOURCE:
            reason = f"author/source {author or source} is denied"
        elif filename.startswith("hermes-"):
            reason = "filename starts with hermes-"
        elif not _is_learning_loop_provenance(prov):
            reason = "not dreaming/learning-loop provenance"
        else:
            p_reason = _class_p_reason(content, kb_root)
            if p_reason:
                reason = f"matches class-P content guard ({p_reason})"

        if reason:
            dropped.append({"id": _entry_id(entry), "type": mtype, "name": filename, "reason": reason})
            logger.info("kb_recall drop: %s (%s)", _entry_id(entry), reason)
            continue
        kept.append(entry)

    return {"kept": kept, "dropped": dropped}


def _budget_and_rank(kept: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Rank by timestamp desc and keep entries that fit the 800-token budget."""
    kept_sorted = sorted(kept, key=_rank_key, reverse=True)
    recalled: List[Dict[str, Any]] = []
    truncated: List[str] = []
    budget_used = 0
    for entry in kept_sorted:
        tokens = _token_estimate(entry.get("content", ""))
        if budget_used + tokens > BUDGET_TOKENS:
            truncated.append(_entry_id(entry))
            logger.info("kb_recall truncated: %s", _entry_id(entry))
            continue
        budget_used += tokens
        recalled.append({**entry, "tokens": tokens})
    return {"recalled": recalled, "truncated": truncated, "token_count": budget_used}


def _artifact_path(jobs_dir: Path, card: str, round_num: int) -> Path:
    return Path(jobs_dir) / f"{card}.r{round_num}.kb-recall.json"


def recall_kb(
    card: str,
    round_num: int,
    jobs_dir: str | Path,
    flags_path: str | None = None,
    kb_root: str | None = None,
    engine: str = "hermes",
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Run the recall core.  Returns a dict with the artifact data.

    ``now`` is injectable for tests (monotonic clock); defaults to time.monotonic.
    """
    jobs_dir = Path(jobs_dir)
    mode = factory_kb_recall_mode(flags_path) if flags_path else factory_kb_recall_mode()
    clock = now or time.monotonic
    start = clock()

    if mode == "off":
        return {
            "mode": "off",
            "injection_happened": False,
            "considered": 0,
            "recalled": [],
            "dropped": [],
            "truncated": [],
            "token_count": 0,
            "elapsed_seconds": 0.0,
            "timeout": False,
            "text": "",
            "artifact_path": None,
            "entry_texts": [],
        }

    result: Dict[str, Any] = {
        "mode": mode,
        "injection_happened": False,
        "considered": 0,
        "recalled": [],
        "dropped": [],
        "truncated": [],
        "token_count": 0,
        "elapsed_seconds": 0.0,
        "timeout": False,
        "text": "",
        "artifact_path": None,
        "entry_texts": [],
    }

    try:
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            future = executor.submit(_do_recall, kb_root, flags_path, engine)
            try:
                raw = future.result(timeout=TIMEOUT_SECONDS)
            except FuturesTimeoutError:
                result["timeout"] = True
                result["elapsed_seconds"] = clock() - start
                logger.warning("kb_recall: timeout after %.2fs; returning no text", result["elapsed_seconds"])
                _write_artifact(jobs_dir, card, round_num, result, mode)
                return result
        finally:
            executor.shutdown(wait=False)

        client = raw.get("client")
        resolved_root = str(client.root) if client is not None else (kb_root or ".")
        result["considered"] = len(raw["entries"])
        filtered = _filter_entries(raw["entries"], resolved_root)
        result["dropped"] = filtered["dropped"]
        budgeted = _budget_and_rank(filtered["kept"])
        result["recalled"] = [
            {"id": _entry_id(e), "type": e.get("memory_type"), "name": e.get("filename"),
             "tokens": e.get("tokens", 0)}
            for e in budgeted["recalled"]
        ]
        result["truncated"] = budgeted["truncated"]
        result["token_count"] = budgeted["token_count"]
        result["entry_texts"] = [e.get("content", "").strip() for e in budgeted["recalled"]]
        result["entry_texts"] = [t for t in result["entry_texts"] if t]
    except Exception as exc:
        logger.warning("kb_recall: recall failed (%s); returning no text", exc)
        result["error"] = type(exc).__name__  # lets the leak check fail closed
        result["elapsed_seconds"] = clock() - start
        _write_artifact(jobs_dir, card, round_num, result, mode)
        return result

    elapsed = clock() - start
    result["elapsed_seconds"] = elapsed

    if elapsed > TIMEOUT_SECONDS:
        logger.warning("kb_recall: timeout after %.2fs; returning no text", elapsed)
        result["timeout"] = True
        result["text"] = ""
        result["recalled"] = []
        result["entry_texts"] = []
        result["token_count"] = 0
        _write_artifact(jobs_dir, card, round_num, result, mode)
        return result

    if mode == "on":
        result["text"] = "\n\n".join(result["entry_texts"])
        result["injection_happened"] = bool(result["text"])
    else:
        # shadow: compute + write artifact, return no text
        result["text"] = ""
        result["injection_happened"] = False

    _write_artifact(jobs_dir, card, round_num, result, mode)
    return result


def _write_artifact(
    jobs_dir: Path, card: str, round_num: int, result: Dict[str, Any], mode: str
) -> None:
    artifact = {
        "mode": mode,
        "injection_happened": bool(result.get("injection_happened")),
        "considered": result.get("considered", 0),
        "recalled": result.get("recalled", []),
        "dropped": result.get("dropped", []),
        "truncated": result.get("truncated", []),
        "token_count": result.get("token_count", 0),
        "elapsed_seconds": result.get("elapsed_seconds", 0.0),
        "timeout": bool(result.get("timeout")),
    }
    jobs_dir = Path(jobs_dir)
    jobs_dir.mkdir(parents=True, exist_ok=True)
    path = _artifact_path(jobs_dir, card, round_num)
    path.write_text(json.dumps(artifact, indent=2), encoding="utf-8")
    result["artifact_path"] = str(path)


def recall_texts(
    card: str,
    round_num: int,
    jobs_dir: str | Path,
    flags_path: str | None = None,
    kb_root: str | None = None,
    engine: str = "hermes",
    now: Optional[float] = None,
) -> List[str]:
    """Return the recalled entry texts for a round (empty list when off/shadow/timeout)."""
    result = recall_kb(
        card=card,
        round_num=round_num,
        jobs_dir=jobs_dir,
        flags_path=flags_path,
        kb_root=kb_root,
        engine=engine,
        now=now,
    )
    if result.get("mode") != "on":
        return []
    if result.get("timeout"):
        return []
    return list(result.get("entry_texts") or [])
