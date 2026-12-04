"""MemoryProvider — Hermes memory plugin (S6/M4).

Integrates the KB (knowledge-base) and PersonalMemory adapters into a single
MemoryProvider core.  Hermes does not call this class directly: the Hermes
plugin adapter in ``ops/hermes/memory-provider/__init__.py`` subclasses the
Hermes ``agent.memory_provider.MemoryProvider`` ABC and delegates here.

Public API:
    MemoryProvider(kb_root, flags_path, engine) -> instance
        .on_session_start()  — push preferences once per session (frozen)
        .reset_session()     — forget the frozen session (resume/fork/new)
        .on_turn(query)      — recall per turn
        .recall(query, memory_type, limit) — recall memory entries (exact retrieval)
        .get_preferences()   — return current user preferences (live read)
        .get_prompt_prefix() — byte-stable prefix frozen for the session
        .remember(...)        — store a new memory entry (with confirmation)
        .supersede(...)       — replace an existing entry (with confirmation)

Feature flag: memory_provider (default: "builtin").  Values:
    - "kb"       — use the KB + PersonalMemory plugin (default: off).  The
                   older value (external_names.LEGACY_MEMORY_PROVIDER_VALUE)
                   is read as "kb".
    - "builtin"  — plugin not used at all (Hermes's built-in memory).
                   Factory build/ship runs with builtin (factory-56a).

Personal data: class P — local engines only (strands, hermes).
No personal data is committed to this repository.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from factory import external_names
from factory.flags import get_flag

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

FLAG_NAME = "memory_provider"
KB_MODE = "kb"
ALLOWED_VALUES = ("builtin", KB_MODE)
DEFAULT_VALUE = "builtin"
# Values accepted when reading the flag (older value maps to "kb").
_READ_VALUES = ALLOWED_VALUES + (external_names.LEGACY_MEMORY_PROVIDER_VALUE,)

MEMORY_TYPES = ("policy", "preference", "fact", "episodic", "trace")

# ---------------------------------------------------------------------------
# MemoryProvider
# ---------------------------------------------------------------------------


def _gm_entry(relpath: str, content: str) -> Dict[str, Any]:
    """Shape a PersonalMemory file like a KBServer entry."""
    parts = relpath.split("/")
    return {
        "file": relpath,
        "memory_type": parts[0] if len(parts) > 1 else "",
        "filename": Path(parts[-1]).stem,
        "content": content,
    }


class MemoryProviderError(RuntimeError):
    """Raised when MemoryProvider encounters a policy or configuration violation."""
    pass


class MemoryProvider:
    """Hermes memory plugin — wraps KB server and PersonalMemory.

    Args:
        kb_root: Path to the KB repo root (default: the external KB directory
            ``~/code/<external_names.KB_DIRNAME>``).
        flags_path: Optional path to a factory-flags.yaml file.
        engine: The engine requesting access. Only 'hermes' and 'strands'
            are permitted (class P guard).

    Raises:
        MemoryProviderError: in kb mode, if the KB root does not exist
            or neither KBServer nor PersonalMemory can be initialized.
        PermissionError: if engine is not local ('hermes', 'strands').
    """

    # -----------------------------------------------------------------------
    # Session lifecycle helpers
    # -----------------------------------------------------------------------

    def __init__(
        self,
        kb_root: str | None = None,
        flags_path: str | None = None,
        engine: str = "hermes",
    ) -> None:
        # Engine guard: refuse non-local engines
        local_engines = ("hermes", "strands")
        if engine not in local_engines:
            raise PermissionError(
                f"MemoryProvider refuses engine '{engine}'; "
                "only local engines (hermes, strands) are allowed."
            )

        # Check the feature flag
        mode = get_flag(
            FLAG_NAME,
            default=DEFAULT_VALUE,
            allowed=_READ_VALUES,
            path=flags_path,
        )
        if mode == external_names.LEGACY_MEMORY_PROVIDER_VALUE:
            mode = KB_MODE

        self._mode: str = mode
        self._flags_path: str | None = flags_path
        self._engine: str = engine
        self._session_prefs: List[Dict[str, Any]] | None = None
        self._session_started: bool = False
        self._kb_server = None  # type: ignore[assignment]
        self._personal_memory = None  # type: ignore[assignment]
        self._kb_root: Path | None = None

        # In 'builtin' mode, the plugin is not used at all (Hermes's built-in memory).
        # The constructor succeeds but all operations are no-ops.
        if mode == "builtin":
            return

        # --- kb mode: initialize KB server and/or PersonalMemory ---
        self._kb_root = self._resolve_kb_root(kb_root)

        # Try KBServer first (if kb_mcp flag is on)
        try:
            from factory.kb.server import KBServer
            self._kb_server = KBServer(
                kb_root=str(self._kb_root),
                engine=engine,
                flags_path=flags_path,
            )
        except (RuntimeError, PermissionError):
            # KB server unavailable — fall back to PersonalMemory
            self._kb_server = None

        # If KB server is not available, try PersonalMemory
        if self._kb_server is None:
            try:
                from factory.memory.personal_memory import PersonalMemory
                self._personal_memory = PersonalMemory(
                    root=str(self._kb_root),
                    engine=engine,
                    flags_path=flags_path,
                )
            except Exception:
                # Both KB server and PersonalMemory failed
                raise MemoryProviderError("KB server init failed")
            logger.warning(
                "MemoryProvider: KB server unavailable (kb_mcp off?); using "
                "read-only PersonalMemory fallback — remember/supersede disabled, "
                "check_promotion() is False"
            )

    @property
    def mode(self) -> str:
        """Return the current memory_provider mode."""
        return self._mode

    @property
    def kb_root(self) -> Path | None:
        """Return the resolved KB root path."""
        return self._kb_root

    def _resolve_kb_root(self, kb_root: str | None) -> Path:
        """Resolve the KB root path and verify it exists.

        Args:
            kb_root: Optional path string to the KB root.

        Returns:
            The resolved Path.

        Raises:
            MemoryProviderError: if the root does not exist.
        """
        if kb_root is not None:
            resolved = Path(kb_root).resolve()
        else:
            # External KB directory name (not owned by the factory).
            resolved = Path.home() / "code" / external_names.KB_DIRNAME
        if not resolved.exists():
            raise MemoryProviderError(
                f"KB root {resolved} does not exist."
            )
        return resolved

    # -----------------------------------------------------------------------
    # Public API — preferences
    # -----------------------------------------------------------------------

    def get_preferences(self) -> List[Dict[str, Any]]:
        """Return current user preferences (read-only).

        In 'builtin' mode (plugin not used), returns an empty list.
        In 'kb' mode, delegates to the KB server's ``get_preferences``
        when available, otherwise falls back to PersonalMemory's
        ``list_entries("preference")``.

        Returns:
            A list of preference entries (dicts with frontmatter + content).
        """
        if self._mode == "builtin":
            return []
        if self._kb_server is not None:
            return self._kb_server.get_preferences()
        # Fallback: list preference files from PersonalMemory
        if self._personal_memory is not None:
            files = self._personal_memory.list_entries("preference")
            results: List[Dict[str, Any]] = []
            for f in files:
                try:
                    content = self._personal_memory.read_entry(f)
                    results.append(_gm_entry(f, content))
                except Exception:
                    continue
            return results
        return []

    def push_preferences(self) -> int:
        """Deprecated alias for :meth:`on_session_start` (idempotent).

        Kept for callers of the earlier API; it never re-reads preferences
        once the session is started, so it cannot change the frozen prefix.
        """
        return self.on_session_start()

    def _push_preferences(self) -> int:
        """Read preferences from disk and freeze them for the session."""
        if self._mode == "builtin":
            return 0
        prefs = self.get_preferences()
        # Store preferences at session start for byte-stable prefix
        self._session_prefs = prefs
        logger.info("MemoryProvider: pushed %d preferences", len(prefs))
        return len(prefs)

    # -----------------------------------------------------------------------
    # Public API — recall
    # -----------------------------------------------------------------------

    def recall(
        self,
        query: str = "",
        memory_type: str = "",
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Retrieve memory entries (exact retrieval).

        Args:
            query: Substring to match in file content (case-insensitive).
            memory_type: Filter by memory type (policy, preference, fact,
                episodic, trace).
            limit: Maximum number of entries to return.

        Returns:
            A list of memory entries (dicts with frontmatter + content).
        """
        if self._mode == "builtin":
            return []
        if self._kb_server is not None:
            # KBServer.recall signature: (memory_type, filename, query)
            # No limit parameter — apply limit manually
            results = self._kb_server.recall(
                memory_type=memory_type if memory_type else None,
                filename=None,
                query=query if query else None,
            )
            return results[:limit]
        # Fallback: PersonalMemory — filter by top-level type dir, then query,
        # and only then apply the limit.
        if self._personal_memory is not None:
            files = self._personal_memory.list_entries(memory_type or "")
            needle = query.lower()
            results: List[Dict[str, Any]] = []
            for f in files:
                if len(results) >= limit:
                    break
                try:
                    content = self._personal_memory.read_entry(f)
                except Exception:
                    continue
                if needle and needle not in content.lower():
                    continue
                results.append(_gm_entry(f, content))
            return results
        return []

    # -----------------------------------------------------------------------
    # Public API — remember (with confirmation)
    # -----------------------------------------------------------------------

    def remember(
        self,
        memory_type: str,
        filename: str,
        content: str,
        confirm_callback: Callable | None = None,
    ) -> Dict[str, Any]:
        """Store a new memory entry (requires confirmation).

        Args:
            memory_type: One of policy, preference, fact, episodic, trace.
            filename: The filename for the entry (without .md extension).
            content: The entry content.
            confirm_callback: Optional confirmation callback.  If provided
                and it returns False, the save is refused.

        Returns:
            A dict with the result of the operation.

        Raises:
            ValueError: if memory_type or filename is invalid.
            FileNotFoundError: if entry already exists.
            RuntimeError: if kb_mcp flag is off.
            ConfirmationError: if confirmation is declined or not available.
            MemoryProviderError: if in 'builtin' mode (plugin not used).
        """
        if self._mode == "builtin":
            raise MemoryProviderError(
                "MemoryProvider in 'builtin' mode: remember() is not available."
            )
        if self._kb_server is not None:
            return self._kb_server.remember(
                memory_type=memory_type,
                filename=filename,
                content=content,
                confirm_callback=confirm_callback,
            )
        raise MemoryProviderError(
            "MemoryProvider: remember() requires KB server (kb mode)."
        )

    # -----------------------------------------------------------------------
    # Public API — supersede (with confirmation)
    # -----------------------------------------------------------------------

    def supersede(
        self,
        memory_type: str,
        filename: str,
        content: str,
        confirm_callback: Callable | None = None,
    ) -> Dict[str, Any]:
        """Replace an existing entry with a newer version (with confirmation).

        Args:
            memory_type: One of policy, preference, fact, episodic, trace.
            filename: The base filename (without .md) of the entry to supersede.
            content: The new entry content.
            confirm_callback: Optional confirmation callback.

        Returns:
            A dict with the result of the operation.

        Raises:
            MemoryProviderError: if memory_type is invalid or confirmation
                is declined.
            ValueError: if memory_type or filename is invalid.
            FileNotFoundError: if no existing entry found.
            RuntimeError: if kb_mcp flag is off.
            ConfirmationError: if confirmation is declined or not available.
        """
        if self._mode == "builtin":
            raise MemoryProviderError(
                "MemoryProvider in 'builtin' mode: supersede() is not available."
            )
        if self._kb_server is not None:
            return self._kb_server.supersede(
                memory_type=memory_type,
                filename=filename,
                new_content=content,
                confirm_callback=confirm_callback,
            )
        raise MemoryProviderError(
            "MemoryProvider: supersede() requires KB server (kb mode)."
        )

    # -----------------------------------------------------------------------
    # Session lifecycle helpers
    # -----------------------------------------------------------------------

    def on_session_start(self) -> int:
        """Called at session start (new, resumed, forked).

        Pushes preferences once per session.  Returns the count of
        preference entries.  Caches preferences for byte-stable prefix.
        Only pushes preferences on the first call per session — subsequent
        calls return 0 (no re-push).
        """
        if self._session_started:
            return 0
        self._session_started = True
        return self._push_preferences()

    def reset_session(self) -> None:
        """Forget the frozen session state.

        Called when Hermes switches to a different session in-process
        (/resume, /branch, /new).  The next :meth:`on_session_start`
        re-reads preferences, so the new session sees current preferences
        and its own prefix is then frozen.
        """
        self._session_started = False
        self._session_prefs = None

    def on_turn(self, query: str = "", limit: int = 20) -> List[Dict[str, Any]]:
        """Called per turn to recall memory entries.

        Args:
            query: Query string for recall.
            limit: Maximum number of entries to return.

        Returns:
            A list of memory entries.
        """
        if self._mode == "builtin":
            return []
        return self.recall(query=query, limit=limit)

    def get_prompt_prefix(self) -> str:
        """Return a byte-stable prompt prefix for the current session.

        The prefix is captured once at session start (via on_session_start) and frozen.  Subsequent calls return the same bytes
        regardless of disk changes, ensuring byte-stability within a session.

        Returns:
            A string containing the prompt prefix.
        """
        if self._mode == "builtin":
            return ""
        # Use cached session prefs (frozen at session start)
        prefs = self._session_prefs
        if prefs is None:
            # Cache on first read before session start (fixes byte-stability gap)
            prefs = self.get_preferences()
            self._session_prefs = prefs
        if not prefs:
            return ""
        # Sort by filename for determinism (KB entries use 'filename' key)
        sorted_prefs = sorted(prefs, key=lambda p: p.get("filename", p.get("file", "")))
        lines: List[str] = ["## User Preferences"]
        for p in sorted_prefs:
            content = p.get("content", "")
            if content:
                lines.append(content.strip())
        return "\n".join(lines) + "\n"

    def check_promotion(self) -> bool:
        """Check whether the memory provider is ready for production use.

        Returns:
            True if the provider is configured and operational, False
            otherwise.  In 'kb' mode (the plugin), the KB server
            must be available.  In 'builtin' mode (plugin not used),
            always returns False (the plugin is not active).
        """
        if self._mode == "kb":
            # The plugin requires a working KB server
            return self._kb_server is not None
        # 'builtin' mode: plugin is not used, always False
        return False
