"""factory.kb — Git-backed Markdown knowledge-base with five memory types.

Memory types: policy, preference, fact, episodic, trace.
Operations: get_preferences, recall, remember, supersede.

Design:
  - The file is the transaction unit; a git commit is the transaction.
  - Personal memory is class P: local engines only (strands, hermes).
  - No personal data committed to this repo.
  - Concurrent writes are serialized via file-level locking.
  - Every fact has provenance (author, timestamp, source).
  - remember() requires explicit confirmation before persisting.
  - supersede() keeps full history (never deletes old versions).

Feature flag: kb_mcp (off by default). Rollback: flag off; KB repo stays local untouched.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from factory import external_names
from factory.flags import get_flag

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MEMORY_TYPES = ("policy", "preference", "fact", "episodic", "trace")
FLAG_NAME = "kb_mcp"
ALLOWED_VALUES = ("off", "on")
DEFAULT_ROOT_ENV = external_names.KB_ROOT_ENV
# External KB directory (not owned by the factory); see factory/external_names.py.
DEFAULT_ROOT = external_names.DEFAULT_KB_ROOT

# Provenance keys stored in every entry
PROVENANCE_KEYS = ("author", "timestamp", "source", "entry_id")

# Filename validation: only alphanumeric, underscore, hyphen (no _vN suffix — that's handled by _split_version)
_FILENAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")

_VERSION_RE = re.compile(r"^(.+)_v(\d+)$")


def _split_version(stem: str) -> tuple[str, int] | None:
    """Split a versioned stem like 'capital_v3' into ('capital', 3).

    Returns None if the stem does not match the versioned pattern.
    """
    m = _VERSION_RE.match(stem)
    if m:
        return m.group(1), int(m.group(2))
    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _check_flag(flags_path: str | None = None) -> None:
    """Raise if the kb_mcp flag is not 'on'."""
    mode = get_flag(FLAG_NAME, default="off", allowed=ALLOWED_VALUES, path=flags_path)
    if mode == "off":
        raise RuntimeError(
            f"kb_mcp flag is off (current value: '{mode}'); "
            "must be 'on' to use KB server."
        )


def _resolve_root(root: str | None = None) -> Path:
    """Return the resolved KB root path."""
    if root is not None:
        return Path(root).resolve()
    env_root = os.environ.get(DEFAULT_ROOT_ENV)
    if env_root:
        return Path(env_root).resolve()
    return Path(DEFAULT_ROOT).resolve()


def _now_iso() -> str:
    """Return current UTC time in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _generate_entry_id(content: str, timestamp: str | None = None) -> str:
    """Generate a deterministic entry ID from content + optional timestamp.

    Using content alone is weak (same content → same ID).  Including a
    timestamp makes each entry unique even when content is identical.
    """
    if timestamp:
        raw = f"{content}\x00{timestamp}"
    else:
        raw = content
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _sanitize_provenance_value(value: str) -> str:
    """Reject or sanitize provenance values containing newlines.

    A newline in a provenance value could inject fake frontmatter keys
    or terminate the header early.  We reject such values.
    """
    if "\n" in value or "\r" in value:
        raise ValueError(
            f"Provenance value contains newlines: {value!r}. "
            "Newlines are not allowed in provenance fields."
        )
    return value


def _build_provenance(
    author: str = "user", source: str = "manual"
) -> Dict[str, str]:
    """Build a provenance dict for a new entry."""
    return {
        "author": _sanitize_provenance_value(author),
        "timestamp": _now_iso(),
        "source": _sanitize_provenance_value(source),
        "entry_id": "",  # filled in after content is finalized
    }


def _merge_extra_provenance(
    prov: Dict[str, str], provenance: Dict[str, str] | None
) -> None:
    """Merge caller-supplied provenance keys into *prov*.

    Values must be newline-free; timestamp, author and source are managed
    by the server and cannot be overridden.
    """
    if not provenance:
        return
    for key, val in provenance.items():
        if isinstance(val, str):
            _sanitize_provenance_value(val)  # raises if invalid
        if key in ("timestamp", "author", "source"):
            raise ValueError(
                f"Provenance key '{key}' is managed by the server; "
                "do not override it."
            )
    prov.update({k: str(v) for k, v in provenance.items()})


def _validate_filename(filename: str) -> str:
    """Validate and return a safe filename.

    Only alphanumeric, underscore, and hyphen are allowed.  This
    prevents path traversal and ensures clean filenames.
    """
    if not filename:
        raise ValueError("filename must not be empty")
    if not _FILENAME_RE.match(filename):
        raise ValueError(
            f"Invalid filename '{filename}'; must match "
            r"[A-Za-z0-9_-]+"
        )
    return filename


def _ensure_under_root(filepath: Path, root: Path) -> None:
    """Ensure the resolved path stays under root."""
    try:
        filepath.relative_to(root)
    except ValueError:
        raise ValueError(
            f"Resolved path {filepath} is outside KB root {root}. "
            "Write denied."
        )


def _write_entry(
    kb_root: Path,
    memory_type: str,
    filename: str,
    content: str,
    provenance: Dict[str, str],
    flags_path: str | None = None,
    exclusive: bool = False,
) -> Path:
    """Write a single memory entry file.

    Args:
        kb_root: Root of the KB repository.
        memory_type: One of policy, preference, fact, episodic, trace.
        filename: The filename (without extension) for the entry.
        content: The markdown content of the entry.
        provenance: Dict with author, timestamp, source, entry_id.
        flags_path: Optional path to factory-flags.yaml.
        exclusive: If True, use O_EXCL to fail if file already exists.

    Returns:
        Path to the written file.

    Raises:
        ValueError: if memory_type or filename is invalid.
        RuntimeError: if kb_mcp flag is off.
        FileExistsError: if exclusive=True and file already exists.
    """
    if memory_type not in MEMORY_TYPES:
        raise ValueError(
            f"Invalid memory_type '{memory_type}'; must be one of {MEMORY_TYPES}"
        )

    _check_flag(flags_path=flags_path)

    # Validate filename
    safe_name = _validate_filename(filename)

    type_dir = kb_root / memory_type
    type_dir.mkdir(parents=True, exist_ok=True)

    filepath = type_dir / f"{safe_name}.md"

    # Ensure the resolved path is under root
    _ensure_under_root(filepath, kb_root.resolve())

    # Build the markdown file with provenance header
    provenance["entry_id"] = _generate_entry_id(
        content, provenance.get("timestamp")
    )
    provenance_lines = [
        f"- {k}: {v}" for k, v in provenance.items()
    ]
    header = (
        "---\n"
        + "\n".join(provenance_lines)
        + "\n---\n"
    )
    file_content = header + content

    # Write with exclusive flag if requested
    fd = os.open(
        str(filepath),
        os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else 0),
        0o644,
    )
    try:
        os.write(fd, file_content.encode("utf-8"))
    finally:
        os.close(fd)

    logger.info("Wrote entry %s -> %s", memory_type, filepath)
    return filepath


def _read_entry(filepath: Path) -> Dict[str, Any]:
    """Read a single entry file and return its parsed content."""
    if not filepath.exists():
        return {}
    text = filepath.read_text(encoding="utf-8")
    return _parse_entry_text(text)


def _parse_entry_text(text: str) -> Dict[str, Any]:
    """Parse a markdown entry with YAML-like frontmatter."""
    result: Dict[str, Any] = {"content": text, "provenance": {}}

    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            header_text = text[4:end]
            result["content"] = text[end + 5:]
            for line in header_text.strip().split("\n"):
                line = line.strip()
                if line.startswith("- "):
                    kv = line[2:]
                    if ": " in kv:
                        key, val = kv.split(": ", 1)
                        result["provenance"][key] = val

    return result


def _is_own_git_repo(kb_root: Path) -> bool:
    """True if *kb_root* is itself the top level of a git work tree.

    A KB root nested inside some other repository is treated as "not a
    git repo" so that we never stage files into the enclosing repo.
    """
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(kb_root),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return False
    return Path(proc.stdout.strip()).resolve() == kb_root.resolve()


def _commit_file(kb_root: Path, filepath: Path, message: str) -> None:
    """Stage exactly *filepath* and commit it inside the KB repo.

    Called inside the write lock so that each write+commit is atomic
    from the perspective of concurrent writers.  The file is the
    transaction unit and the commit is the transaction: if the commit
    fails, the file is unstaged and removed so that no uncommitted
    entry is left behind, and the error is re-raised.

    If the KB root is not its own git repository, the commit is skipped
    (the file write is still persisted).
    """
    if not _is_own_git_repo(kb_root):
        logger.info("KB root %s is not a git repo; skipping commit", kb_root)
        return
    rel = str(filepath.relative_to(kb_root))
    try:
        subprocess.run(
            ["git", "add", "--", rel],
            cwd=str(kb_root),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", message, "--", rel],
            cwd=str(kb_root),
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or b"").decode("utf-8", errors="replace")
        logger.warning("Git commit failed for %s: %s", rel, stderr)
        subprocess.run(
            ["git", "rm", "--cached", "-q", "--ignore-unmatch", "--", rel],
            cwd=str(kb_root),
            capture_output=True,
        )
        try:
            filepath.unlink()
        except FileNotFoundError:
            pass
        raise


# ---------------------------------------------------------------------------
# File-level lock for concurrent write serialization
# ---------------------------------------------------------------------------

class _FileLock:
    """File-based lock for serializing concurrent writes.

    Uses fcntl.flock for POSIX file locking.  The threading.Lock is
    held for the entire critical section (acquire through release),
    so concurrent threads cannot interleave their writes.  Each
    acquire/release cycle opens and closes its own file handle,
    so concurrent processes do not interfere with each other's
    handles.
    """

    def __init__(self, kb_root: Path) -> None:
        self._kb_root = kb_root
        self._lock_path = kb_root / ".kb_lock"
        self._thread_lock = threading.Lock()
        self._lock_file: Optional[object] = None
        self._lock_fd: Optional[int] = None

    def acquire(self) -> None:
        """Acquire the lock (blocking).

        Opens a dedicated file handle for this acquire call, applies
        fcntl.flock, and holds the threading.Lock for the entire
        critical section until release() is called.  This ensures
        that concurrent threads cannot interleave their writes.
        """
        self._thread_lock.acquire()
        try:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            self._lock_file = open(self._lock_path, "w")
            self._lock_fd = self._lock_file.fileno()
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX)
        except Exception:
            self._thread_lock.release()
            raise

    def release(self) -> None:
        """Release the lock, closing this call's file handle."""
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            except Exception:
                pass
            self._lock_fd = None
        if self._lock_file is not None:
            try:
                self._lock_file.close()
            except Exception:
                pass
            self._lock_file = None
        self._thread_lock.release()


# ---------------------------------------------------------------------------
# KB Server class
# ---------------------------------------------------------------------------

class KBServer:
    """Git-backed Markdown knowledge-base server.

    Provides MCP-compatible tools for managing a personal knowledge base
    stored as git-backed Markdown files.

    Args:
        kb_root: Path to the KB repository root.
            Defaults to $KB_MEMORY_ROOT, else the external KB directory.
        engine: The engine requesting access. "agy" or "cloud"
            raises PermissionError immediately. Local engines
            ('hermes', 'strands') are allowed.
        flags_path: Optional path to a factory-flags.yaml file.
            Used by tests to override the repo flag.
        confirm_callback: Optional callable that receives a proposal
            dict and returns True (confirm) or False (decline).  If
            None, remember/supersede will refuse to save without an
            explicit confirmation token.

    Raises:
        PermissionError: if engine is not local ('hermes', 'strands').
        RuntimeError: if kb_mcp flag is not 'on'.
        Note: When the factory-job path runs without a KB directory present
            (memory_provider=builtin, personal_memory=off), the KB root may
            not exist — this is a soft skip, never a hard failure for
            class-O card shipping (factory-56a).
    """

    def __init__(
        self,
        kb_root: str | None = None,
        engine: str = "hermes",
        flags_path: str | None = None,
        confirm_callback: Callable[[Dict[str, Any]], bool] | None = None,
    ) -> None:
        # Engine guard: refuse non-local engines
        local_engines = ("hermes", "strands")
        if engine not in local_engines:
            raise PermissionError(
                f"KBServer refuses engine '{engine}'; "
                "only local engines (hermes, strands) are allowed."
            )

        # Check the flag — must be 'on'
        _check_flag(flags_path=flags_path)

        # Resolve root
        self._root: Path = _resolve_root(kb_root)
        self._flags_path = flags_path
        self._lock = _FileLock(self._root)
        self._confirm_callback = confirm_callback

        # Verify root exists and is a directory.
        # When the factory-job path runs without a KB directory present
        # (memory_provider=builtin, personal_memory=off), the KB root may
        # not exist — this is a soft skip, never a hard failure for
        # class-O card shipping (factory-56a).
        self._root_exists: bool = self._root.exists() and self._root.is_dir()
        if not self._root_exists:
            logger.warning(
                "KBServer: root %s does not exist or is not a directory; "
                "KB writes are refused and reads return empty for this run "
                "(factory-56a: factory build/ship does not require "
                "the KB directory).",
                self._root,
            )

    def _require_root(self) -> None:
        """Refuse a write when the KB root is missing (factory-56a).

        Called before any lock/mkdir so a missing root never causes a
        stray KB directory tree to be created.
        """
        if not self._root_exists:
            raise RuntimeError(
                f"KB root {self._root} does not exist; "
                "write operations are disabled (factory-56a: factory build/ship "
                "does not require the KB directory)."
            )

    @property
    def root(self) -> Path:
        """Return the resolved KB root path."""
        return self._root

    # ------------------------------------------------------------------
    # Internal: confirmation
    # ------------------------------------------------------------------

    def _prompt_confirm(
        self,
        action: str,
        memory_type: str,
        filename: str,
        content: str,
        provenance: Dict[str, str],
        callback: Callable[[Dict[str, Any]], bool] | None = None,
    ) -> bool:
        """Prompt for confirmation before saving.

        The per-call *callback* takes precedence over the instance
        confirm_callback.  The chosen callback is called with the
        proposal dict (action, memory_type, filename, content,
        provenance).  If no callback is available, the save is
        refused — the caller must supply a callback or use a
        two-step confirm-token workflow.

        Returns:
            True if the user confirms, False otherwise.

        Raises:
            ConfirmationError: if no callback is available (refuse to save).
        """
        proposal = {
            "action": action,
            "memory_type": memory_type,
            "filename": filename,
            "content": content,
            "provenance": provenance,
        }

        cb = callback if callback is not None else self._confirm_callback
        if cb is None:
            # No callback means we refuse to save — the caller must
            # provide a confirmation mechanism.
            raise ConfirmationError(
                f"No confirmation callback provided for "
                f"{memory_type}/{filename}. "
                "Provide a confirm_callback or use a confirm-token workflow."
            )

        try:
            return bool(cb(proposal))
        except Exception:
            logger.exception("Confirmation callback raised")
            raise

    # ------------------------------------------------------------------
    # MCP Tool: get_preferences
    # ------------------------------------------------------------------

    def get_preferences(self) -> List[Dict[str, Any]]:
        """Return current preference entries (read-only).

        Only returns the latest (non-superseded) version of each
        preference entry.  Superseded versions are excluded.

        Returns:
            List of dicts, each with 'filename', 'content', 'provenance'.
        """
        _check_flag(flags_path=self._flags_path)
        pref_dir = self._root / "preference"
        results: List[Dict[str, Any]] = []

        if not pref_dir.exists():
            return results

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
                # Single file — no supersede history
                filepath = files[0]
                entry = _read_entry(filepath)
                if entry.get("content"):
                    results.append({
                        "filename": filepath.stem,
                        "content": entry["content"].strip(),
                        "provenance": entry.get("provenance", {}),
                    })
            else:
                # Multiple files: pick the latest versioned one
                # (highest _vN number), or the base file if no versions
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

        logger.info("get_preferences: returned %d entries", len(results))
        return results

    # ------------------------------------------------------------------
    # MCP Tool: recall
    # ------------------------------------------------------------------

    def recall(
        self,
        memory_type: str | None = None,
        filename: str | None = None,
        query: str | None = None,
    ) -> List[Dict[str, Any]]:
        """Retrieve memory entries.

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
        _check_flag(flags_path=self._flags_path)
        results: List[Dict[str, Any]] = []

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
                # Determine the "current" file (latest version or base)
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
                    # Match against base name (not versioned stem)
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

        logger.info("recall: returned %d entries", len(results))
        return results

    # ------------------------------------------------------------------
    # MCP Tool: remember (with confirmation)
    # ------------------------------------------------------------------

    def remember(
        self,
        memory_type: str,
        filename: str,
        content: str,
        provenance: Dict[str, str] | None = None,
        author: str = "user",
        source: str = "manual",
        *,
        confirm_callback: Callable[[Dict[str, Any]], bool] | None = None,
    ) -> Dict[str, Any]:
        """Store a new memory entry (requires confirmation).

        This method ALWAYS requires confirmation.  There is no bypass.
        If no confirmation callback is configured, the save is refused
        and a ConfirmationError is raised.

        If the target file already exists, remember() refuses to
        overwrite it — use supersede() instead.

        Args:
            memory_type: One of policy, preference, fact, episodic, trace.
            filename: The filename (without extension) for the entry.
            content: The markdown content of the entry.
            provenance: Optional override provenance dict.
            author: Author name for provenance (default "user").
            source: Source for provenance (default "manual").
            confirm_callback: Optional per-call confirmation callback;
                overrides the instance callback for this call only.

        Returns:
            Dict with 'status', 'filename', 'memory_type', 'path',
            'provenance'.

        Raises:
            ValueError: if memory_type or filename is invalid.
            RuntimeError: if kb_mcp flag is off.
            ConfirmationError: if confirmation is declined or not available.
            FileExistsError: if the target file already exists.
        """
        if memory_type not in MEMORY_TYPES:
            raise ValueError(
                f"Invalid memory_type '{memory_type}'; must be one of {MEMORY_TYPES}"
            )

        # Validate filename
        safe_name = _validate_filename(filename)

        # Reject filenames that look like versioned names (e.g. capital_v1)
        if _split_version(safe_name) is not None:
            raise ValueError(
                f"Filename '{safe_name}' collides with version namespace. "
                "Use the base name (without _vN suffix) instead."
            )

        # Build provenance
        prov = _build_provenance(author=author, source=source)
        _merge_extra_provenance(prov, provenance)

        # Confirmation step — ALWAYS required, no bypass
        confirmation = self._prompt_confirm(
            action="remember",
            memory_type=memory_type,
            filename=safe_name,
            content=content,
            provenance=prov,
            callback=confirm_callback,
        )
        if not confirmation:
            raise ConfirmationError(
                f"User declined to save memory entry "
                f"{memory_type}/{safe_name}."
            )

        # Check if file already exists — refuse to overwrite
        type_dir = self._root / memory_type
        target_path = type_dir / f"{safe_name}.md"
        if target_path.exists():
            raise FileExistsError(
                f"File {target_path} already exists. "
                f"Use supersede() to update it."
            )

        # When KB root does not exist (factory-56a: builtin mode, no KB dir),
        # refuse writes — do not create a stray KB directory tree.
        self._require_root()

        # Acquire lock for serialized write + commit
        self._lock.acquire()
        try:
            filepath = _write_entry(
                kb_root=self._root,
                memory_type=memory_type,
                filename=safe_name,
                content=content,
                provenance=prov,
                flags_path=self._flags_path,
                exclusive=True,
            )
            # Git commit: the commit is the transaction
            _commit_file(
                self._root,
                filepath,
                f"S6/M3: remember {memory_type}/{safe_name}",
            )
            return {
                "status": "saved",
                "filename": safe_name,
                "memory_type": memory_type,
                "path": str(filepath),
                "provenance": prov,
            }
        finally:
            self._lock.release()

    # ------------------------------------------------------------------
    # MCP Tool: supersede
    # ------------------------------------------------------------------

    def supersede(
        self,
        memory_type: str,
        filename: str,
        new_content: str,
        author: str = "user",
        source: str = "manual",
        *,
        confirm_callback: Callable[[Dict[str, Any]], bool] | None = None,
        provenance: Dict[str, str] | None = None,
    ) -> Dict[str, Any]:
        """Replace an existing entry with a newer version.

        The old version is preserved (never deleted) — history is kept.
        The new content is saved as a new file with a version suffix.

        This method ALWAYS requires confirmation.  There is no bypass.

        Args:
            memory_type: One of policy, preference, fact, episodic, trace.
            filename: The base filename (without .md) of the entry to supersede.
            new_content: The new markdown content.
            author: Author name for provenance (default "user").
            source: Source for provenance (default "manual").
            confirm_callback: Optional per-call confirmation callback;
                overrides the instance callback for this call only.
            provenance: Optional extra provenance keys for the new version
                (e.g. card, round, model, superseded_by).

        Returns:
            Dict with 'status', 'old_path', 'new_path', 'provenance'.

        Raises:
            ValueError: if memory_type or filename is invalid.
            FileNotFoundError: if no existing entry found.
            RuntimeError: if kb_mcp flag is off.
            ConfirmationError: if confirmation is declined or not available.
        """
        if memory_type not in MEMORY_TYPES:
            raise ValueError(
                f"Invalid memory_type '{memory_type}'; must be one of {MEMORY_TYPES}"
            )

        # Validate filename — reject versioned names (e.g. capital_v1)
        safe_name = _validate_filename(filename)

        # Reject filenames that look like versioned names
        if _split_version(safe_name) is not None:
            raise ValueError(
                f"Filename '{safe_name}' collides with version namespace. "
                "Use the base name (without _vN suffix) instead."
            )

        type_dir = self._root / memory_type
        if not type_dir.exists():
            raise FileNotFoundError(
                f"No {memory_type} directory found at {type_dir}"
            )

        # Find the existing entry (the base, non-versioned file)
        existing = type_dir / f"{safe_name}.md"
        if not existing.exists():
            raise FileNotFoundError(
                f"No existing entry found for {memory_type}/{safe_name}.md"
            )

        # Build provenance for the new version
        prov = _build_provenance(author=author, source=source)
        _merge_extra_provenance(prov, provenance)

        # Confirmation step — ALWAYS required, no bypass
        confirmation = self._prompt_confirm(
            action="supersede",
            memory_type=memory_type,
            filename=safe_name,
            content=new_content,
            provenance=prov,
            callback=confirm_callback,
        )
        if not confirmation:
            raise ConfirmationError(
                f"User declined to supersede {memory_type}/{safe_name}."
            )

        # When KB root does not exist (factory-56a: builtin mode, no KB dir),
        # refuse writes — do not create a stray KB directory tree.
        self._require_root()

        # Acquire lock for serialized write + commit
        self._lock.acquire()
        try:
            # Read existing entry ID inside the lock (read-only, no write)
            existing_text = existing.read_text(encoding="utf-8")
            existing_parsed = _parse_entry_text(existing_text)
            existing_prov = existing_parsed.get("provenance", {})
            existing_id = existing_prov.get("entry_id", "")

            # Find the latest versioned file to chain provenance
            latest_versioned = None
            latest_version_num = 0
            for vf in type_dir.glob(f"{safe_name}_v*.md"):
                sv = _split_version(vf.stem)
                if sv and sv[1] > latest_version_num:
                    latest_version_num = sv[1]
                    latest_versioned = vf

            # If there's a previous versioned file, chain to its entry_id
            if latest_versioned is not None:
                prev_text = latest_versioned.read_text(encoding="utf-8")
                prev_parsed = _parse_entry_text(prev_text)
                prev_id = prev_parsed.get("provenance", {}).get("entry_id", "")
                if prev_id:
                    prov["supersedes"] = prev_id
                else:
                    prov["supersedes"] = existing_id
            else:
                prov["supersedes"] = existing_id

            # Pick version_num with O_EXCL and retry to avoid collisions
            version_num = 1
            if latest_versioned is not None:
                version_num = latest_version_num + 1
            filepath: Optional[Path] = None
            while filepath is None:
                new_filename = f"{safe_name}_v{version_num}"
                new_path = type_dir / f"{new_filename}.md"
                try:
                    filepath = _write_entry(
                        kb_root=self._root,
                        memory_type=memory_type,
                        filename=new_filename,
                        content=new_content,
                        provenance=prov,
                        flags_path=self._flags_path,
                        exclusive=True,
                    )
                except FileExistsError:
                    version_num += 1
            # Git commit: the commit is the transaction
            _commit_file(
                self._root,
                filepath,
                f"S6/M3: supersede {memory_type}/{safe_name} -> {filepath.stem}",
            )
            return {
                "status": "superseded",
                "old_path": str(existing),
                "new_path": str(filepath),
                "provenance": prov,
            }
        finally:
            self._lock.release()

    # ------------------------------------------------------------------
    # MCP Tool: request_delete (approval queue; never a hard delete)
    # ------------------------------------------------------------------

    def request_delete(
        self,
        memory_type: str,
        filename: str,
        reason: str,
        author: str = "user",
        source: str = "manual",
        provenance: Dict[str, str] | None = None,
    ) -> Dict[str, Any]:
        """Queue a delete request for human approval.

        The entry itself is never touched: a JSON request is written to
        ``approval_queue/`` under the write lock and committed like any
        other write.  Approving (actually removing) is a manual step.

        Returns:
            Dict with 'status' ('queued'), 'path', 'request'.
        """
        _check_flag(flags_path=self._flags_path)
        if memory_type not in MEMORY_TYPES:
            raise ValueError(
                f"Invalid memory_type '{memory_type}'; must be one of {MEMORY_TYPES}"
            )
        safe_name = _validate_filename(filename)
        prov = _build_provenance(author=author, source=source)
        _merge_extra_provenance(prov, provenance)
        prov["entry_id"] = _generate_entry_id(
            f"delete:{memory_type}/{safe_name}", prov["timestamp"]
        )
        request = {
            "action": "delete",
            "memory_type": memory_type,
            "filename": safe_name,
            "reason": _sanitize_provenance_value(str(reason)),
            "provenance": prov,
        }
        self._require_root()
        queue_dir = self._root / "approval_queue"
        self._lock.acquire()
        try:
            queue_dir.mkdir(parents=True, exist_ok=True)
            path = queue_dir / f"delete-{memory_type}-{safe_name}-{prov['entry_id']}.json"
            _ensure_under_root(path, self._root.resolve())
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                os.write(fd, json.dumps(request, indent=2).encode("utf-8"))
            finally:
                os.close(fd)
            _commit_file(
                self._root, path,
                f"S6/M3: request delete {memory_type}/{safe_name} (approval queue)",
            )
        finally:
            self._lock.release()
        return {"status": "queued", "path": str(path), "request": request}

    # ------------------------------------------------------------------
    # Bulk rollback: remove entries by provenance source
    # ------------------------------------------------------------------

    def remove_by_source(self, source: str, *, dry_run: bool = False) -> Dict[str, Any]:
        """Remove every entry file whose provenance ``source`` equals *source*.

        Used to roll back a bulk import (e.g. ``hermes-backfill``).  Only
        files whose frontmatter ``source`` matches exactly are touched;
        everything else (including later versions written by another
        source) stays.  Under the write lock, the removal is one git
        commit; if the commit fails every removed file is restored.

        Returns:
            Dict with 'status' ('dry-run' | 'removed' | 'nothing'),
            'removed' (KB-relative paths, sorted).
        """
        _check_flag(flags_path=self._flags_path)
        source = (source or "").strip()
        if not source or source in ("manual", "user"):
            raise ValueError(f"refusing bulk removal for source {source!r}")
        _sanitize_provenance_value(source)
        self._require_root()

        self._lock.acquire()
        try:
            matches: List[Path] = []
            for mtype in MEMORY_TYPES:
                type_dir = self._root / mtype
                if not type_dir.is_dir():
                    continue
                for filepath in sorted(type_dir.glob("*.md")):
                    if filepath.is_symlink():
                        continue
                    _ensure_under_root(filepath.resolve(), self._root.resolve())
                    prov = _read_entry(filepath).get("provenance", {})
                    if prov.get("source") == source:
                        matches.append(filepath)
            rels = [str(p.relative_to(self._root)) for p in matches]
            if dry_run or not matches:
                return {"status": "dry-run" if dry_run else "nothing", "removed": rels}

            git = _is_own_git_repo(self._root)
            tracked: List[str] = []
            if git:
                proc = subprocess.run(
                    ["git", "ls-files", "--", *rels], cwd=str(self._root),
                    capture_output=True, text=True, check=True,
                )
                tracked = [line for line in proc.stdout.splitlines() if line]
            saved = {p: p.read_bytes() for p in matches}
            try:
                for p in matches:
                    p.unlink()
                if tracked:
                    subprocess.run(
                        ["git", "rm", "-q", "--cached", "--", *tracked],
                        cwd=str(self._root), check=True, capture_output=True,
                    )
                    subprocess.run(
                        ["git", "commit", "-m",
                         f"S6/M3: remove {len(rels)} entries with source={source}",
                         "--", *tracked],
                        cwd=str(self._root), check=True, capture_output=True,
                    )
            except Exception:
                if tracked:
                    subprocess.run(["git", "reset", "-q", "--", *tracked],
                                   cwd=str(self._root), capture_output=True)
                for p, data in saved.items():
                    p.write_bytes(data)
                raise
            logger.info("remove_by_source: removed %d entries (source=%s)", len(rels), source)
            return {"status": "removed", "removed": rels}
        finally:
            self._lock.release()

    def list_types(self) -> List[str]:
        """Return the list of configured memory types."""
        return list(MEMORY_TYPES)


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------

class ConfirmationError(RuntimeError):
    """Raised when the user declines to confirm a remember/supersede operation."""
    pass


# ---------------------------------------------------------------------------
# MCP stdio server entrypoint
# ---------------------------------------------------------------------------

FLAGS_PATH_ENV = "KB_FLAGS_PATH"


def _one_time_confirm(
    action: str, proposal: Dict[str, Any]
) -> Callable[[Dict[str, Any]], bool]:
    """Build a callback that approves exactly the proposal behind a token."""
    def _cb(p: Dict[str, Any]) -> bool:
        return (
            p.get("action") == action
            and p["memory_type"] == proposal["memory_type"]
            and p["filename"] == proposal["filename"]
            and p["content"] == proposal["content"]
        )
    return _cb


def _mcp_stdio_server() -> None:
    """Minimal MCP stdio server for the KB server.

    Reads JSON-RPC requests from stdin, dispatches to KBServer methods,
    and writes JSON-RPC responses to stdout.

    Server setup (KB root, flags file) comes only from the server's own
    environment — ``KB_MEMORY_ROOT`` and ``KB_FLAGS_PATH`` — never from
    client requests.  ``remember`` and ``supersede`` are two-step: a call
    with ``"propose": true`` returns a one-time token (TTL 5 min); a
    second call with ``{"token": ...}`` confirms and saves exactly the
    proposed entry.

    Usage:
        python -m factory.kb.server
    """
    import uuid

    def _send_response(id: int | None, result: Any) -> None:
        resp = {"jsonrpc": "2.0", "result": result}
        if id is not None:
            resp["id"] = id
        print(json.dumps(resp), flush=True)

    def _send_error(id: int | None, code: int, message: str) -> None:
        err = {"jsonrpc": "2.0", "error": {"code": code, "message": message}}
        if id is not None:
            err["id"] = id
        print(json.dumps(err), flush=True)

    kb_server: Optional[KBServer] = None
    # token -> (action, proposal, expiry)
    _pending: Dict[str, tuple[str, Dict[str, Any], float]] = {}
    _TOKEN_TTL = 300  # 5 minutes

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            _send_error(None, -32700, "Parse error")
            continue

        method = request.get("method", "")
        params = request.get("params", {}) or {}
        req_id = request.get("id")

        # Lazy init of KBServer — setup comes from server env, never the client
        if kb_server is None:
            try:
                kb_server = KBServer(
                    kb_root=None,  # KB_MEMORY_ROOT or default
                    engine="hermes",
                    flags_path=os.environ.get(FLAGS_PATH_ENV) or None,
                )
            except (RuntimeError, PermissionError) as exc:
                _send_error(req_id, -32603, str(exc))
                continue

        try:
            if method == "get_preferences":
                _send_response(req_id, kb_server.get_preferences())
            elif method == "recall":
                result = kb_server.recall(
                    memory_type=params.get("memory_type"),
                    filename=params.get("filename"),
                    query=params.get("query"),
                )
                _send_response(req_id, result)
            elif method in ("remember", "supersede"):
                content_key = "content" if method == "remember" else "new_content"
                if params.get("propose") is True:
                    proposal = {
                        "memory_type": params["memory_type"],
                        "filename": params["filename"],
                        "content": params[content_key],
                        "author": params.get("author", "user"),
                        "source": params.get("source", "manual"),
                    }
                    token = str(uuid.uuid4())
                    _pending[token] = (method, proposal, time.time() + _TOKEN_TTL)
                    _send_response(req_id, {"token": token, "proposal": proposal})
                    continue

                token = params.get("token")
                entry = _pending.pop(token, None) if isinstance(token, str) else None
                if entry is None or entry[0] != method:
                    if entry is not None:
                        _pending[token] = entry  # wrong method; leave it intact
                    _send_error(req_id, -32603, "Invalid or expired confirmation token")
                    continue
                _, proposal, expires = entry
                if time.time() > expires:
                    _send_error(req_id, -32603, "Token expired")
                    continue
                cb = _one_time_confirm(method, proposal)
                if method == "remember":
                    result = kb_server.remember(
                        memory_type=proposal["memory_type"],
                        filename=proposal["filename"],
                        content=proposal["content"],
                        author=proposal["author"],
                        source=proposal["source"],
                        confirm_callback=cb,
                    )
                else:
                    result = kb_server.supersede(
                        memory_type=proposal["memory_type"],
                        filename=proposal["filename"],
                        new_content=proposal["content"],
                        author=proposal["author"],
                        source=proposal["source"],
                        confirm_callback=cb,
                    )
                _send_response(req_id, result)
            elif method == "request_delete":
                _send_response(req_id, kb_server.request_delete(
                    memory_type=params["memory_type"],
                    filename=params["filename"],
                    reason=params.get("reason", ""),
                    author=params.get("author", "user"),
                    source=params.get("source", "manual"),
                ))
            elif method == "list_types":
                _send_response(req_id, kb_server.list_types())
            else:
                _send_error(req_id, -32601, f"Method not found: {method}")
        except ConfirmationError as exc:
            _send_error(req_id, -32603, str(exc))
        except (ValueError, FileNotFoundError, KeyError) as exc:
            _send_error(req_id, -32602, str(exc))
        except Exception as exc:
            _send_error(req_id, -32603, str(exc))


if __name__ == "__main__":
    _mcp_stdio_server()
