"""Hermes memory backfill (factory-83b): export built-in Hermes memories, import into the KB.

Hermes-owned tooling, not a factory-job dependency. The Hermes KB
memory-provider plugin only mirrors NEW Hermes memory writes
(``on_memory_write``). This module exports what Hermes already holds and
imports it into the external KB
through the KB single writer (``KBServer.remember``) with provenance
``source=hermes-backfill``.

Pipeline (``ops/hermes/memory-backfill.py run``):
    1. discover_sources()  — ``memories/MEMORY.md`` (-> fact), ``memories/USER.md``
       (-> preference), plus the same two built-in stores of every Hermes profile
       (``profiles/<name>/memories/``).
    2. export_snapshot()   — back up each source file, then write a timestamped
       snapshot ``<exports>/hermes-memory-<ts>.json`` (mode 0600). Source files are
       only ever read.
    3. import_snapshot()   — one ``remember`` per entry; exact duplicates (same
       name or same normalized content already in the KB) are skipped, so re-runs
       are no-ops. ``dry_run`` only reads the KB.
    4. verify_recall()     — a sample of imported entries must come back from the
       same call the plugin's ``prefetch`` makes (``MemoryProvider.on_turn``).
    5. rollback()          — ``KBServer.remove_by_source("hermes-backfill")``.

Class P content: the KB is itself a class-P store, so "class-P content" here
means content that must not be stored in memory at all — credentials, private
keys, government IDs, card numbers — and entries Hermes already blocked as threat
patterns. Those are refused at export (only their hash and reason are kept) and
re-checked at import; they are counted, never written.

Logs and reports carry counts, filenames and hashes only — never entry content.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

SOURCE = "hermes-backfill"
AUTHOR = "hermes-backfill"
ENTRY_DELIMITER = "\n§\n"  # Hermes tools/memory_tool_store.py
STORE_FILES = (("MEMORY.md", "memory"), ("USER.md", "user"))
TARGET_TYPES = {"memory": "fact", "user": "preference"}
PREFETCH_LIMIT = 5  # same limit the Hermes KB plugin's prefetch() uses
SNAPSHOT_VERSION = 1


# ---------------------------------------------------------------------------
# Parsing / naming
# ---------------------------------------------------------------------------

def parse_entries(raw: str) -> List[str]:
    """Hermes MemoryStore._parse_entries: split on the full delimiter, strip, drop empties."""
    raw = raw.replace("\r\n", "\n")
    return [e for e in (x.strip() for x in raw.split(ENTRY_DELIMITER)) if e]


def normalize(content: str) -> str:
    return " ".join(str(content).split())


def content_sha(content: str) -> str:
    return hashlib.sha256(normalize(content).encode("utf-8")).hexdigest()


def entry_name(target: str, content: str) -> str:
    """KB filename for a Hermes entry — identical to the plugin's ``_mirror_name``.

    Sharing the scheme means an entry already mirrored by ``on_memory_write`` is
    an exact duplicate here (and vice versa).
    """
    return f"hermes-{target}-{content_sha(content)[:12]}"


# ---------------------------------------------------------------------------
# Class P refusal
# ---------------------------------------------------------------------------

_CLASS_P_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("private-key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("aws-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("api-token", re.compile(
        r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}"
        r"|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35}"
        r"|hf_[A-Za-z0-9]{30,})")),
    ("credential", re.compile(
        r"(?i)\b(?:password|passwd|passcode|secret|api[_ -]?key|access[_ -]?token|auth[_ -]?token"
        r"|bearer)\b\s*(?:is\s*|[:=]\s*)[\"']?[^\s\"']{6,}")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("hermes-blocked", re.compile(r"^\[BLOCKED:")),
)

_CARD_RE = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def class_p_reason(content: str) -> Optional[str]:
    """Reason string if *content* must not be stored in memory, else None."""
    for reason, pattern in _CLASS_P_PATTERNS:
        if pattern.search(content):
            return reason
    for m in _CARD_RE.finditer(content):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            return "card-number"
    return None


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def default_hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()


def discover_sources(hermes_home: Path) -> List[Dict[str, Any]]:
    """Built-in Hermes memory stores: the root profile plus every named profile."""
    hermes_home = Path(hermes_home)
    dirs: List[Tuple[str, Path]] = [("memories", hermes_home / "memories")]
    profiles = hermes_home / "profiles"
    if profiles.is_dir():
        for p in sorted(profiles.iterdir()):
            if p.is_dir() and not p.is_symlink():
                dirs.append((f"profiles/{p.name}/memories", p / "memories"))
    out = []
    for label, d in dirs:
        for fname, target in STORE_FILES:
            path = d / fname
            if path.is_file():
                out.append({"store": f"{label}/{fname}", "target": target, "path": path})
    return out


def _utc_stamp(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions -- intended mode for a private dir or an executable the factory runs
    os.chmod(path, 0o700)
    return path


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def collect_entries(sources: Iterable[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, bytes]]:
    """Read every source (read-only) and return (entries, raw bytes per store)."""
    entries: List[Dict[str, Any]] = []
    raw_by_store: Dict[str, bytes] = {}
    for src in sources:
        raw = Path(src["path"]).read_bytes()
        raw_by_store[src["store"]] = raw
        text = raw.decode("utf-8", errors="replace")
        for content in parse_entries(text):
            sha = content_sha(content)
            item = {
                "store": src["store"],
                "target": src["target"],
                "memory_type": TARGET_TYPES[src["target"]],
                "filename": entry_name(src["target"], content),
                "sha256": sha,
            }
            reason = class_p_reason(content)
            if reason:
                item["refused"] = f"class-P:{reason}"
            else:
                item["content"] = content
            entries.append(item)
    return entries, raw_by_store


def export_snapshot(
    hermes_home: Path,
    exports_dir: Path,
    now: Optional[datetime] = None,
) -> Tuple[Path, Dict[str, Any]]:
    """Back up the source files, then write the timestamped export snapshot."""
    stamp = _utc_stamp(now)
    sources = discover_sources(hermes_home)
    entries, raw_by_store = collect_entries(sources)

    exports_dir = _private_dir(Path(exports_dir))
    base, n = stamp, 1
    while (exports_dir / f"hermes-memory-{stamp}.json").exists() or \
            (exports_dir / f"hermes-memory-{stamp}.sources").exists():
        n += 1
        stamp = f"{base}-{n}"  # never overwrite an earlier export
    backup_root = _private_dir(exports_dir / f"hermes-memory-{stamp}.sources")
    backups = []
    for src in sources:
        dest = backup_root / src["store"]
        _private_dir(dest.parent)
        raw = raw_by_store[src["store"]]
        _write_private(dest, raw)
        if dest.read_bytes() != raw:  # backup verified before anything else happens
            raise RuntimeError(f"backup verification failed for {src['store']}")
        backups.append({
            "store": src["store"],
            "source": str(src["path"]),
            "backup": str(dest),
            "sha256": hashlib.sha256(raw).hexdigest(),
        })

    snapshot = {
        "version": SNAPSHOT_VERSION,
        "export_id": stamp,
        "exported_at": (now or datetime.now(timezone.utc)).isoformat(),
        "hermes_home": str(hermes_home),
        "backups": backups,
        "entries": entries,
    }
    path = exports_dir / f"hermes-memory-{stamp}.json"
    _write_private(path, json.dumps(snapshot, indent=2, ensure_ascii=False).encode("utf-8"))
    logger.info("hermes backfill: exported %d entries from %d stores", len(entries), len(sources))
    return path, snapshot


def load_snapshot(path: Path) -> Dict[str, Any]:
    snap = json.loads(Path(path).read_text(encoding="utf-8"))
    if snap.get("version") != SNAPSHOT_VERSION or not isinstance(snap.get("entries"), list):
        raise ValueError(f"not a hermes backfill snapshot: {path}")
    return snap


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

def backfill_confirm(proposal: Dict[str, Any]) -> bool:
    """Approve only backfill writes of a Hermes-mapped type with backfill provenance."""
    prov = proposal.get("provenance") or {}
    return (
        proposal.get("action") == "remember"
        and proposal.get("memory_type") in TARGET_TYPES.values()
        and prov.get("author") == AUTHOR
        and prov.get("source") == SOURCE
        and bool(prov.get("export_id"))
    )


def _empty_counts() -> Dict[str, int]:
    return {"exported": 0, "imported": 0, "skipped_duplicate": 0,
            "refused_class_p": 0, "errors": 0}


def import_snapshot(
    server: Any,
    snapshot: Dict[str, Any],
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Write snapshot entries through *server* (KBServer). Idempotent.

    Returns {"counts": {...}, "by_store": {...}, "refused": {...},
             "imported": [{memory_type, filename, sha256}], "errors": [...]}.
    """
    counts = _empty_counts()
    by_store: Dict[str, Dict[str, int]] = {}
    refused: Dict[str, int] = {}
    imported: List[Dict[str, str]] = []
    errors: List[Dict[str, str]] = []
    export_id = str(snapshot.get("export_id") or "")

    # Normalized content already in the KB, per type (exact-duplicate check).
    existing: Dict[str, set] = {}
    for mtype in sorted(set(TARGET_TYPES.values())):
        existing[mtype] = {normalize(e.get("content", "")) for e in server.recall(memory_type=mtype)}
    seen_names: set = set()

    def bump(store: str, key: str) -> None:
        counts[key] += 1
        by_store.setdefault(store, _empty_counts())[key] += 1

    for item in snapshot.get("entries", []):
        store = str(item.get("store", "?"))
        bump(store, "exported")
        content = item.get("content")
        reason = item.get("refused")
        if not reason and content is None:
            reason = "class-P:no-content"
        if not reason:
            found = class_p_reason(content)
            reason = f"class-P:{found}" if found else None
        if reason:
            bump(store, "refused_class_p")
            refused[reason] = refused.get(reason, 0) + 1
            continue
        target = item.get("target")
        mtype = TARGET_TYPES.get(target or "")
        if mtype is None or item.get("memory_type") != mtype:
            bump(store, "errors")
            errors.append({"store": store, "sha256": str(item.get("sha256", "")),
                           "error": "unknown target/memory_type"})
            continue
        name = entry_name(target, content)
        norm = normalize(content)
        if (name in seen_names or norm in existing[mtype]
                or server.recall(memory_type=mtype, filename=name)):
            bump(store, "skipped_duplicate")
            continue
        seen_names.add(name)
        if dry_run:
            bump(store, "imported")
            continue
        try:
            server.remember(
                mtype, name, content,
                provenance={"export_id": export_id, "hermes_store": store,
                            "content_sha256": content_sha(content)},
                author=AUTHOR, source=SOURCE, confirm_callback=backfill_confirm,
            )
        except Exception as exc:
            bump(store, "errors")
            errors.append({"store": store, "filename": name,
                           "error": f"{type(exc).__name__}"})
            logger.warning("hermes backfill: %s/%s failed: %s", mtype, name, type(exc).__name__)
            continue
        existing[mtype].add(norm)
        bump(store, "imported")
        imported.append({"memory_type": mtype, "filename": name,
                         "sha256": content_sha(content)})

    return {"counts": counts, "by_store": by_store, "refused": refused,
            "imported": imported, "errors": errors}


# ---------------------------------------------------------------------------
# Verify (recall through the prefetch path)
# ---------------------------------------------------------------------------

def _query_for(content: str, max_len: int = 80) -> str:
    """A verbatim slice of the stored content (recall is a substring match)."""
    first = next((ln.strip() for ln in content.strip().splitlines() if ln.strip()), "")
    return first[:max_len]


def verify_recall(
    on_turn: Callable[..., List[Dict[str, Any]]],
    server: Any,
    imported: List[Dict[str, str]],
    sample: int = 5,
) -> Dict[str, Any]:
    """Check that a sample of imported entries is returned by the plugin's prefetch.

    *on_turn* is ``factory.memory.provider.MemoryProvider.on_turn`` — the call the
    plugin's ``prefetch(query)`` makes. A hit is the entry itself (or one with the
    same normalized content) within the first PREFETCH_LIMIT results.
    """
    picked = imported[:max(0, sample)]
    hits, missed = 0, []
    for rec in picked:
        stored = server.recall(memory_type=rec["memory_type"], filename=rec["filename"])
        if not stored:
            missed.append(rec["filename"])
            continue
        content = stored[0]["content"]
        results = on_turn(query=_query_for(content), limit=PREFETCH_LIMIT)
        ok = any(r.get("filename") == rec["filename"]
                 or normalize(r.get("content", "")) == normalize(content)
                 for r in results)
        if ok:
            hits += 1
        else:
            missed.append(rec["filename"])
    return {"sampled": len(picked), "hits": hits, "missed": missed,
            "ok": len(picked) == hits}


# ---------------------------------------------------------------------------
# Report / rollback
# ---------------------------------------------------------------------------

def write_report(path: Path, report: Dict[str, Any]) -> Path:
    path = Path(path)
    _private_dir(path.parent)
    _write_private(path, json.dumps(report, indent=2, sort_keys=True).encode("utf-8"))
    return path


def rollback(server: Any, *, dry_run: bool = False) -> Dict[str, Any]:
    """Remove only the entries with provenance source=hermes-backfill."""
    return server.remove_by_source(SOURCE, dry_run=dry_run)


def source_hashes(sources: List[Dict[str, Any]]) -> Dict[str, str]:
    """sha256 per source file (used to assert the built-in stores stayed untouched)."""
    return {s["store"]: hashlib.sha256(Path(s["path"]).read_bytes()).hexdigest() for s in sources}


__all__ = [
    "SOURCE", "AUTHOR", "parse_entries", "entry_name", "class_p_reason",
    "discover_sources", "collect_entries", "export_snapshot", "load_snapshot",
    "import_snapshot", "verify_recall", "write_report", "rollback",
    "backfill_confirm", "source_hashes",
]
