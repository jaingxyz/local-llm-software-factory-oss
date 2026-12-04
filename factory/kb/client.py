"""factory.kb.client — Read-only KB client for local workers.

Provides read-only access to the git-backed Markdown knowledge base for
local engines (strands, hermes).  Cloud engines (agy, cloud) are refused
KB access entirely.

Read-only operations exposed:
  - get_preferences()  — latest preference entries
  - recall(...)         — retrieve memory entries (filter by type/filename/query)
  - list_types()        — list configured memory types
  - read_all_entries()  — alias for recall()

Design:
  - Personal memory is class P: local engines only (strands, hermes).
  - No personal data committed to this repo.
  - Feature flag: worker_kb (off by default). Rollback: flag off.

Usage:
    from factory.kb.client import KBClient
    client = KBClient(engine="strands")
    prefs = client.get_preferences()
    entries = client.recall(memory_type="fact")
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List

from factory.flags import get_flag
from factory.kb.server import (
    MEMORY_TYPES,
    _resolve_root,
)

logger = logging.getLogger(__name__)

# Feature flag for worker KB read access
WORKER_KB_FLAG = "worker_kb"
ALLOWED_WORKER_VALUES = ("off", "on")


def _is_worker_kb_enabled(flags_path: str | None = None) -> bool:
    """Return True if the worker_kb flag is 'on'."""
    return get_flag(
        WORKER_KB_FLAG,
        default="off",
        allowed=ALLOWED_WORKER_VALUES,
        path=flags_path,
    ) == "on"


class KBClient:
    """Read-only KB client for local workers.

    Wraps a KBServer instance but only exposes read-only operations.
    Cloud engines (agy, cloud) are refused KB access entirely.

    Args:
        kb_root: Path to the KB repository root.
            Defaults to $KB_MEMORY_ROOT, else the external KB directory.
        engine: The engine requesting access. "agy" or "cloud"
            raises PermissionError immediately. Local engines
            ('hermes', 'strands') are allowed.
        flags_path: Optional path to a factory-flags.yaml file.

    Raises:
        PermissionError: if engine is not local ('hermes', 'strands').
        RuntimeError: if worker_kb flag is off.
        Note: When the factory-job path runs without a KB directory present
            (memory_provider=builtin, personal_memory=off), the KB root may
            not exist — this is a soft skip, never a hard failure for
            class-O card shipping (factory-56a).
    """

    # Engines allowed to read from the KB
    _LOCAL_ENGINES = frozenset(("hermes", "strands"))

    def __init__(
        self,
        kb_root: str | None = None,
        engine: str = "hermes",
        flags_path: str | None = None,
    ) -> None:
        # Feature flag check — worker_kb must be 'on'
        if not _is_worker_kb_enabled(flags_path=flags_path):
            raise RuntimeError(
                f"worker_kb flag is off (current value: '{get_flag(WORKER_KB_FLAG, default='off', path=flags_path)}'); "
                "KB read access is disabled. Set worker_kb: on in factory-flags.yaml."
            )

        # Engine guard: refuse non-local engines
        if engine not in self._LOCAL_ENGINES:
            raise PermissionError(
                f"KBClient refuses engine '{engine}'; "
                "only local engines (hermes, strands) are allowed."
            )

        # Resolve root
        self._root: Path = _resolve_root(kb_root)
        self._flags_path = flags_path
        self._engine = engine

        # Verify root exists and is a directory.
        # When the factory-job path runs without a KB directory present
        # (memory_provider=builtin, personal_memory=off), the KB root may
        # not exist — this is a soft skip, never a hard failure for
        # class-O card shipping (factory-56a).
        self._root_exists: bool = self._root.exists() and self._root.is_dir()
        if not self._root_exists:
            logger.warning(
                "KBClient: root %s does not exist or is not a directory; "
                "KB reads return empty results for this run (factory-56a: "
                "factory build/ship does not require the KB directory).",
                self._root,
            )

    @property
    def root(self) -> Path:
        """Return the resolved KB root path."""
        return self._root

    @property
    def engine(self) -> str:
        """Return the engine name."""
        return self._engine

    # ------------------------------------------------------------------
    # Read-only MCP tools
    # ------------------------------------------------------------------

    def get_preferences(self) -> List[Dict[str, Any]]:
        """Return current preference entries (read-only).

        Only returns the latest (non-superseded) version of each
        preference entry.  Superseded versions are excluded.

        Returns:
            List of dicts, each with 'filename', 'content', 'provenance'.
        """
        # Build a temporary read-only KBServer (no write operations)
        # We bypass the flag check in KBServer by using the internal
        # read functions directly.
        pref_dir = self._root / "preference"
        results: List[Dict[str, Any]] = []

        if not self._root_exists or not pref_dir.exists():
            return results

        from factory.kb.server import _read_entry, _split_version

        # Collect all preference files grouped by base filename
        base_files: Dict[str, List[Path]] = {}
        for filepath in sorted(pref_dir.glob("*.md")):
            stem = filepath.stem
            versioned = _split_version(stem)
            if versioned:
                base, _ = versioned
                base_files.setdefault(base, []).append(filepath)
            else:
                base_files.setdefault(stem, []).append(filepath)

        for base_name, files in base_files.items():
            if len(files) == 1:
                filepath = files[0]
                entry = _read_entry(filepath)
                if entry.get("content"):
                    results.append({
                        "filename": filepath.stem,
                        "content": entry["content"].strip(),
                        "provenance": entry.get("provenance", {}),
                    })
            else:
                versioned_files = [f for f in files if _split_version(f.stem)]
                if versioned_files:
                    latest = max(versioned_files, key=lambda f: _split_version(f.stem)[1])
                else:
                    latest = files[0]
                entry = _read_entry(latest)
                if entry.get("content"):
                    results.append({
                        "filename": latest.stem,
                        "content": entry["content"].strip(),
                        "provenance": entry.get("provenance", {}),
                    })

        return results

    def recall(
        self,
        memory_type: str | None = None,
        filename: str | None = None,
        query: str | None = None,
    ) -> List[Dict[str, Any]]:
        """Retrieve memory entries (read-only).

        Args:
            memory_type: Filter by memory type (policy, preference, fact,
                episodic, trace). None = all types.
            filename: Filter by exact filename (without .md). None = all.
            query: Case-insensitive substring search in content. None = no filter.

        Returns:
            List of dicts with 'memory_type', 'filename', 'content',
            'provenance'.  Only the latest (non-superseded) version of
            each entry is returned.
        """
        from factory.kb.server import _read_entry, _split_version

        results: List[Dict[str, Any]] = []
        if not self._root_exists:
            return results  # factory-56a: missing KB root => empty reads
        types = (memory_type,) if memory_type else MEMORY_TYPES

        for mtype in types:
            type_dir = self._root / mtype
            if not type_dir.exists():
                continue

            # Group files by base name to filter superseded versions
            base_files: Dict[str, List[Path]] = {}
            for filepath in sorted(type_dir.glob("*.md")):
                stem = filepath.stem
                versioned = _split_version(stem)
                if versioned:
                    base, _ = versioned
                    base_files.setdefault(base, []).append(filepath)
                else:
                    base_files.setdefault(stem, []).append(filepath)

            for base_name, files in base_files.items():
                if len(files) == 1:
                    current = files[0]
                else:
                    versioned_files = [f for f in files if _split_version(f.stem)]
                    if versioned_files:
                        current = max(versioned_files, key=lambda f: _split_version(f.stem)[1])
                    else:
                        current = files[0]

                # Apply filename filter against the base name
                if filename:
                    current_versioned = _split_version(current.stem)
                    current_base = current_versioned[0] if current_versioned else current.stem
                    if current_base != filename:
                        continue

                entry = _read_entry(current)
                content = entry.get("content", "").strip()
                if not content:
                    continue

                # Apply query filter
                if query and query.lower() not in content.lower():
                    continue

                results.append({
                    "memory_type": mtype,
                    "filename": current.stem,
                    "content": content,
                    "provenance": entry.get("provenance", {}),
                })

        return results

    def list_types(self) -> List[str]:
        """Return the list of configured memory types."""
        return list(MEMORY_TYPES)

    def read_all_entries(
        self,
        memory_type: str | None = None,
    ) -> List[Dict[str, Any]]:
        """Read entries (latest version only) for a given memory type.

        This is an alias for ``recall()`` — only the latest
        (non-superseded) version of each entry is returned.

        Args:
            memory_type: Filter by memory type. None = all types.

        Returns:
            List of dicts with 'memory_type', 'filename', 'content',
            'provenance'.  Only the latest version of each entry.
        """
        return self.recall(memory_type=memory_type)


def get_preferences_readonly(
    kb_root: str | None = None,
    engine: str = "hermes",
    flags_path: str | None = None,
) -> List[Dict[str, Any]]:
    """Convenience function: read preferences via a read-only KBClient.

    Args:
        kb_root: Path to the KB repository root.
        engine: The engine requesting access.
        flags_path: Optional path to factory-flags.yaml.

    Returns:
        List of preference entries.

    Raises:
        PermissionError: if engine is not local.
        RuntimeError: if worker_kb flag is off.
    """
    client = KBClient(kb_root=kb_root, engine=engine, flags_path=flags_path)
    return client.get_preferences()


def recall_readonly(
    kb_root: str | None = None,
    engine: str = "hermes",
    memory_type: str | None = None,
    filename: str | None = None,
    query: str | None = None,
    flags_path: str | None = None,
) -> List[Dict[str, Any]]:
    """Convenience function: recall entries via a read-only KBClient.

    Args:
        kb_root: Path to the KB repository root.
        engine: The engine requesting access.
        memory_type: Filter by memory type.
        filename: Filter by filename.
        query: Case-insensitive substring search.
        flags_path: Optional path to factory-flags.yaml.

    Returns:
        List of memory entries.

    Raises:
        PermissionError: if engine is not local.
        RuntimeError: if worker_kb flag is off.
    """
    client = KBClient(kb_root=kb_root, engine=engine, flags_path=flags_path)
    return client.recall(
        memory_type=memory_type,
        filename=filename,
        query=query,
    )
