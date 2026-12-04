"""PersonalMemory — read-only adapter for the external personal KB directory.

Not on the factory build/ship path: flag personal_memory is off (factory-56a).
The KB directory ($KB_MEMORY_ROOT, default in factory/external_names.py) is
owned outside the factory.

Data Class P adapter. Engine: hermes, strands (local) ONLY — never agy/cloud.

Public API:
    PersonalMemory(root) -> instance
        .list_entries(subdir: str = "") -> list[str]
        .read_entry(relpath: str) -> str
        .search(query: str, limit: int = 20) -> list[str]

Guards:
    - Raises RuntimeError if personal_memory flag is not "readonly" (checked on every call).
    - Refuses engine "agy" or "cloud" at construction (PermissionError).
    - Resolves all paths under *root*; refuses escaping root or symlinks
      that escape root.
    - Logs never contain entry content (relpaths / counts only).
    - Search query text is NEVER logged.
    - Non-UTF-8 files are handled gracefully (errors="replace").
    - .git directories are skipped during listing.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import List

from factory import external_names
from factory.flags import get_flag

logger = logging.getLogger(__name__)

KB_ROOT_ENV = external_names.KB_ROOT_ENV
# The KB directory is external (not owned by the factory); see factory/external_names.py.
DEFAULT_ROOT = external_names.DEFAULT_KB_ROOT
FLAG_NAME = "personal_memory"
ALLOWED_VALUES = ("off", "readonly")


class PersonalMemoryError(RuntimeError):
    """Raised when PersonalMemory encounters a policy or IO violation."""
    pass


def _check_flag(flags_path: str | None = None) -> None:
    """Raise if the flag is not 'readonly'."""
    mode = get_flag(FLAG_NAME, default="off", allowed=ALLOWED_VALUES, path=flags_path)
    if mode == "off":
        raise RuntimeError(
            f"personal_memory flag is off (current value: '{mode}'); "
            "must be 'readonly' to use PersonalMemory."
        )


def _resolve_root(root: str | None = None) -> Path:
    """Return the resolved root path.

    Precedence: explicit *root* argument wins over the KB_MEMORY_ROOT env var
    (or its legacy name). Only falls back to env vars when root is None.
    """
    if root is not None:
        return Path(root).resolve()
    # Only check env var when no explicit root was provided
    return Path(external_names.kb_root_from_env(DEFAULT_ROOT)).resolve()


def _refuse_escape(path: Path, root: Path) -> None:
    """Refuse if *path* escapes *root*."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        raise PersonalMemoryError(
            f"Path {path} escapes root {root}; refused."
        )


def _resolve_safe(path: Path, root: Path) -> Path:
    """Resolve a path safely under root, refusing escapes and symlink escapes."""
    # Check for symlink escapes: if path itself is a symlink, resolve it
    # and check if the resolved target is still under root.
    if path.exists() and path.is_symlink():
        resolved_target = path.resolve()
        try:
            resolved_target.relative_to(root)
        except ValueError:
            raise PersonalMemoryError(
                f"Symlink at {path} resolves outside root {root}; refused."
            )
        return resolved_target
    
    # For non-existing paths, check the resolved components
    try:
        resolved = path.resolve()
    except (OSError, ValueError):
        raise PersonalMemoryError(f"Cannot resolve path {path}; refused.")
    
    try:
        resolved.relative_to(root)
    except ValueError:
        raise PersonalMemoryError(
            f"Path {path} resolves outside root {root}; refused."
        )
    return resolved


class PersonalMemory:
    """Read-only adapter for an external personal KB directory.

    Args:
        root: Path to the KB root directory.
            Defaults to $KB_MEMORY_ROOT, else external_names.DEFAULT_KB_ROOT.
        engine: The engine requesting access. "agy" or "cloud"
            raises PermissionError immediately. Local engines
            ('hermes', 'strands') are allowed.
        flags_path: Optional path to a factory-flags.yaml file.
            Used by tests to override the repo flag.

    Raises:
        RuntimeError: if personal_memory flag is not 'readonly'.
        PermissionError: if engine is not local ('hermes', 'strands').
    """

    def __init__(
        self,
        root: str | None = None,
        engine: str = "hermes",
        flags_path: str | None = None,
    ) -> None:
        # Engine guard: refuse non-local engines
        local_engines = ("hermes", "strands")
        if engine not in local_engines:
            raise PermissionError(
                f"PersonalMemory refuses engine '{engine}'; "
                "only local engines (hermes, strands) are allowed."
            )

        # Check the flag — must be 'readonly'
        _check_flag(flags_path=flags_path)

        # Resolve root
        self._root: Path = _resolve_root(root)
        # Store flags_path for per-call checks
        self._flags_path = flags_path
        
        # Verify root exists and is a directory
        if not self._root.exists():
            raise PersonalMemoryError(
                f"PersonalMemory root {self._root} does not exist."
            )
        if not self._root.is_dir():
            raise PersonalMemoryError(
                f"PersonalMemory root {self._root} is not a directory."
            )

    @property
    def root(self) -> Path:
        """Return the resolved root path."""
        return self._root

    def list_entries(self, subdir: str = "") -> List[str]:
        """List all files (recursively) under *subdir* relative to root.

        Args:
            subdir: A subdirectory name relative to root.

        Returns:
            A list of relative paths (using '/' separators) for all files
            found under root/subdir.

        Raises:
            PersonalMemoryError: if subdir escapes root.
            RuntimeError: if personal_memory flag is not 'readonly'.
        """
        # Per-call flag check (readonly guard on every call)
        _check_flag(flags_path=self._flags_path)
        relative = Path(subdir)
        resolved = self._root / relative

        # Safety: refuse escaping root
        _refuse_escape(resolved, self._root)

        # Safety: resolve symlinks (if any exist in subdir components)
        resolved = _resolve_safe(resolved, self._root)

        if not resolved.exists():
            logger.info("list_entries: subdir %s not found", subdir)
            return []

        files: List[str] = []
        for entry in sorted(resolved.rglob("*")):
            # Skip .git directories entirely (skip files inside .git too)
            if entry.is_dir() and entry.name == ".git":
                continue
            if entry.is_file():
                try:
                    rel = entry.relative_to(self._root)
                except ValueError:
                    continue
                # Skip any file under a .git directory
                parts = rel.parts
                if ".git" in parts:
                    continue
                files.append(str(rel))

        logger.info("list_entries: found %d files in %s", len(files), subdir)
        return files

    def read_entry(self, relpath: str) -> str:
        """Read and return the contents of a single entry.

        Args:
            relpath: A relative path (relative to root) to a file.

        Returns:
            The file's text content.

        Raises:
            PersonalMemoryError: if path escapes root, is a symlink escaping
                root, or is a directory.
            RuntimeError: if personal_memory flag is not 'readonly'.
        """
        # Per-call flag check (readonly guard on every call)
        _check_flag(flags_path=self._flags_path)
        resolved = self._root / relpath

        # Safety: refuse escaping root
        _refuse_escape(resolved, self._root)

        # Safety: resolve symlinks (if any)
        resolved = _resolve_safe(resolved, self._root)

        if not resolved.exists():
            raise PersonalMemoryError(
                f"Entry {relpath} does not exist under root."
            )

        if resolved.is_dir():
            raise PersonalMemoryError(
                f"Entry {relpath} is a directory; read_entry requires a file."
            )

        # Read-only: open files 'r' only; never write/rename/delete
        # Handle non-UTF-8 gracefully: replace undecodable bytes instead of crashing
        content = resolved.read_text(encoding="utf-8", errors="replace")
        logger.info("read_entry: read %d bytes from %s", len(content), relpath)
        return content

    def search(
        self, query: str, limit: int = 20
    ) -> List[str]:
        """Search entry contents for *query*, returning matching relpaths.

        Args:
            query: Case-insensitive search string.
            limit: Maximum number of matching relpaths to return (default 20).

        Returns:
            A list of relative paths (using '/' separators) for files
            whose content contains *query* (case-insensitive).

        Raises:
            PersonalMemoryError: if a path escapes root.
            RuntimeError: if personal_memory flag is not 'readonly'.
        """
        # Per-call flag check (readonly guard on every call)
        _check_flag(flags_path=self._flags_path)
        # Gather all files (same as list_entries but with filtering)
        entries = self.list_entries("")
        matches: List[str] = []

        for relpath in entries:
            if len(matches) >= limit:
                break
            try:
                content = self.read_entry(relpath)
            except PersonalMemoryError:
                # Could be a file that just got removed; skip silently
                continue
            if query.lower() in content.lower():
                matches.append(relpath)

        # Log count only — NEVER the query text
        logger.info("search: found %d matches", len(matches))
        return matches
