"""garvis — Hermes MemoryProvider plugin (S6/M4).

Adapter between the Hermes memory-provider ABC
(``~/.hermes/hermes-agent/agent/memory_provider.py``, ``class MemoryProvider(ABC)``)
and the factory core ``factory.memory.provider.MemoryProvider``.

Install: ``ops/hermes/install-memory-provider.sh install`` copies this directory to
``$HERMES_HOME/plugins/garvis/``, sets ``memory.provider: garvis`` and writes the
GARVIS_* env block into ``$HERMES_HOME/.env`` (see README.md; rollback: ``uninstall``).
Hermes's loader (``plugins/memory/__init__.py``) calls ``register(ctx)``.

Lifecycle mapping (Hermes hook -> core):
    initialize(session_id)        -> on_session_start()   preferences pushed once
    system_prompt_block()         -> get_prompt_prefix()  frozen, byte-stable
    prefetch(query)               -> on_turn(query)       recall per turn
    on_session_switch(...)        -> reset_session() + on_session_start()
                                     (resumed / forked / new sessions)
    get_tool_schemas/handle_tool_call -> get_preferences, recall, remember, supersede
    on_memory_write(action, target, content, metadata)
                                  -> KBServer remember / supersede / request_delete
                                     (mirrors Hermes built-in + background-review
                                     memory writes, with provenance; removes only
                                     reach the KB approval queue)

Environment:
    GARVIS_FACTORY_ROOT  path to the local-llm-software-factory checkout
                         (added to sys.path so ``factory`` imports)
    GARVIS_KB_ROOT       KB root (default ~/code/garvis-memory)
    GARVIS_FLAGS_PATH    factory-flags.yaml (default: factory's own)
    GARVIS_EXTRA_SITE    os.pathsep-separated site-packages dirs APPENDED to
                         sys.path (Hermes's own packages always win). The
                         gateway runtime ships ruamel.yaml but not PyYAML,
                         which factory.flags imports; the installer points
                         this at the factory venv so ``yaml`` resolves.
    GARVIS_ACTIVITY_LOG  activity journal (factory-93; default
                         ``$HERMES_HOME/garvis-memory/activity.jsonl``)

Activity journal (factory-93): one JSON line per recall (which entries were
injected, by memory_type/filename), write (remember / supersede / mirrored
Hermes write, with the ``confirmed`` flag and status) and refusal (agent
context, reason). It never holds entry content or recall query text; it is
local only (dir 0700, file 0600) and rotates once at 2 MB. The
garvis-memory dashboard page (ops/hermes/plugins/garvis-memory-dashboard) reads it.
Journal failures are swallowed: they never break a recall or a write.

Class P: the core refuses any engine other than hermes/strands. Nothing here
talks to the network.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional

from agent.memory_provider import MemoryProvider as HermesMemoryProvider

logger = logging.getLogger(__name__)

PROVIDER_NAME = "garvis"
ENGINE = "hermes"
PREFETCH_LIMIT = 5

_TYPE_ENUM = ["policy", "preference", "fact", "episodic", "trace"]

GET_PREFERENCES_SCHEMA = {
    "name": "get_preferences",
    "description": "Return the user's current stored preferences (live read from the KB).",
    "parameters": {"type": "object", "properties": {}},
}

RECALL_SCHEMA = {
    "name": "recall",
    "description": "Exact recall from the user's memory KB: case-insensitive substring match, optionally filtered by type.",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Substring to match in entry content."},
            "memory_type": {"type": "string", "enum": _TYPE_ENUM},
            "limit": {"type": "integer", "description": "Max entries (default 20)."},
        },
    },
}

_WRITE_PROPS = {
    "memory_type": {"type": "string", "enum": _TYPE_ENUM},
    "filename": {"type": "string", "description": "Entry name without .md."},
    "content": {"type": "string", "description": "Markdown content."},
    "confirmed": {
        "type": "boolean",
        "description": (
            "Set true ONLY after showing the proposal to the user and they explicitly agreed. "
            "Without it the tool returns the proposal and saves nothing."
        ),
    },
}

REMEMBER_SCHEMA = {
    "name": "remember",
    "description": "Save a NEW memory entry. Confirm with the user before saving (two-step: call without confirmed, ask, then call with confirmed=true).",
    "parameters": {"type": "object", "properties": _WRITE_PROPS, "required": ["memory_type", "filename", "content"]},
}

SUPERSEDE_SCHEMA = {
    "name": "supersede",
    "description": "Replace an existing memory entry with a newer version. Same confirm-before-save rule as remember.",
    "parameters": {"type": "object", "properties": _WRITE_PROPS, "required": ["memory_type", "filename", "content"]},
}

TOOL_SCHEMAS = [GET_PREFERENCES_SCHEMA, RECALL_SCHEMA, REMEMBER_SCHEMA, SUPERSEDE_SCHEMA]

MIRROR_AUTHOR = "hermes-memory-write"
# Hermes built-in memory targets -> KB memory types
_TARGET_TYPES = {"memory": "fact", "user": "preference"}


def _mirror_name(target: str, content: str) -> str:
    digest = hashlib.sha256(" ".join(content.split()).encode("utf-8")).hexdigest()[:12]
    return f"hermes-{target}-{digest}"


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def mirror_confirm(proposal: Dict[str, Any]) -> bool:
    """Approve only mirrored Hermes memory writes that carry provenance."""
    prov = proposal.get("provenance") or {}
    return (
        proposal.get("memory_type") in _TARGET_TYPES.values()
        and prov.get("author") == MIRROR_AUTHOR
        and bool(prov.get("source"))
        and bool(prov.get("model"))
    )


def mirror_memory_write(
    server: Any,
    action: str,
    target: str,
    content: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Mirror one Hermes memory write into the KB through *server* (KBServer).

    add -> remember (exact duplicates skipped); replace -> supersede the entry
    mirrored from ``metadata["previous_content"]`` (or remember if unknown);
    remove -> request_delete (approval queue, never a hard delete).
    """
    meta = metadata or {}
    memory_type = _TARGET_TYPES.get(target)
    if memory_type is None:
        return {"status": "skipped", "reason": f"unknown target {target!r}"}
    source = _one_line(meta.get("write_origin") or meta.get("tool_name") or "hermes")
    prov = {
        "card": _one_line(meta.get("card")),
        "round": _one_line(meta.get("round")),
        "model": _one_line(meta.get("model") or ENGINE),
        "session_id": _one_line(meta.get("session_id")),
        "hermes_action": action,
    }
    previous = meta.get("previous_content") or meta.get("old_text") or ""

    def _exists(name: str) -> bool:
        return bool(server.recall(memory_type=memory_type, filename=name))

    if action == "add":
        name = _mirror_name(target, content)
        if _exists(name):
            return {"status": "skipped-duplicate", "filename": name}
        return server.remember(memory_type, name, content, provenance=prov,
                               author=MIRROR_AUTHOR, source=source,
                               confirm_callback=mirror_confirm)
    if action == "replace":
        old = _mirror_name(target, previous) if previous else ""
        if old and _exists(old):
            return server.supersede(memory_type, old, content, author=MIRROR_AUTHOR,
                                    source=source, provenance=prov,
                                    confirm_callback=mirror_confirm)
        name = _mirror_name(target, content)
        if _exists(name):
            return {"status": "skipped-duplicate", "filename": name}
        return server.remember(memory_type, name, content, provenance=prov,
                               author=MIRROR_AUTHOR, source=source,
                               confirm_callback=mirror_confirm)
    if action == "remove":
        name = _mirror_name(target, previous or content)
        if not _exists(name):
            return {"status": "skipped", "reason": "no mirrored entry", "filename": name}
        return server.request_delete(memory_type, name, "removed in Hermes memory",
                                     author=MIRROR_AUTHOR, source=source, provenance=prov)
    return {"status": "skipped", "reason": f"unknown action {action!r}"}


# -- activity journal (factory-93) -------------------------------------------

ACTIVITY_MAX_BYTES = 2 * 1024 * 1024
ACTIVITY_MAX_REFS = 20
_KEEP_KEYS = {
    "event", "via", "session_id", "agent_context", "count", "refs", "action",
    "source", "write_origin", "memory_type", "filename", "confirmed", "status", "reason",
}


def activity_log_path(hermes_home: str = "") -> str:
    """Journal path: GARVIS_ACTIVITY_LOG, else <hermes_home>/garvis-memory/activity.jsonl."""
    explicit = os.environ.get("GARVIS_ACTIVITY_LOG")
    if explicit:
        return os.path.expanduser(explicit)
    home = hermes_home or os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    return os.path.join(home, "garvis-memory", "activity.jsonl")


def _entry_ref(entry: Dict[str, Any]) -> Dict[str, str]:
    mt = _one_line(entry.get("memory_type"))
    fn = _one_line(entry.get("filename"))
    if not fn and entry.get("file"):
        parts = str(entry["file"]).split("/")
        mt = mt or (parts[0] if len(parts) > 1 else "")
        fn = os.path.splitext(parts[-1])[0]
    return {"memory_type": mt, "filename": fn}


def record_activity(path: str, event: str, **fields: Any) -> None:
    """Append one journal line (best effort; never raises, never logs content)."""
    try:
        row: Dict[str, Any] = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event}
        for key, value in fields.items():
            if key not in _KEEP_KEYS or value is None:
                continue
            if key == "refs":
                row[key] = [_entry_ref(e) for e in list(value)[:ACTIVITY_MAX_REFS]]
            elif isinstance(value, (bool, int)):
                row[key] = value
            else:
                row[key] = _one_line(value)[:300]
        d = os.path.dirname(path)
        os.makedirs(d, mode=0o700, exist_ok=True)
        try:
            if os.path.getsize(path) > ACTIVITY_MAX_BYTES:
                os.replace(path, path + ".1")
        except OSError:
            pass
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(row, sort_keys=True) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except Exception as exc:  # journal must never break memory
        logger.debug("garvis: activity journal write failed: %s", type(exc).__name__)


def _env_off() -> bool:
    """Plugin-local off switch: GARVIS_MEMORY_DISABLED truthy disables the plugin."""
    return os.environ.get("GARVIS_MEMORY_DISABLED", "").strip().lower() in ("1", "true", "yes", "on")


def _flag_mode(flags_path: str, key: str = "memory_provider") -> str:
    """Read one top-level scalar from factory-flags.yaml without importing yaml."""
    try:
        with open(flags_path, encoding="utf-8") as f:
            for line in f:
                if line.startswith(key + ":"):
                    return line.split(":", 1)[1].split("#", 1)[0].strip().strip("'\"")
    except OSError:
        return ""
    return ""


def _ensure_factory_importable() -> None:
    root = os.environ.get("GARVIS_FACTORY_ROOT")
    if root and root not in sys.path:
        sys.path.insert(0, root)
    for extra in os.environ.get("GARVIS_EXTRA_SITE", "").split(os.pathsep):
        if extra and extra not in sys.path and os.path.isdir(extra):
            sys.path.append(extra)  # last: never shadows the host runtime


def _format_entry(entry: Dict[str, Any]) -> str:
    label = "/".join(x for x in (entry.get("memory_type", ""), entry.get("filename", "")) if x)
    content = str(entry.get("content", "")).strip()
    return f"- [{label}] {content}" if label else f"- {content}"



DASHBOARD_PORT_ENV = "HERMES_DASHBOARD_PORT"
DEFAULT_DASHBOARD_PORT = "9120"


def dashboard_port() -> str:
    """Stand-alone dashboard port (default 9120). 9119 is the Hermes web app, not this."""
    return (os.environ.get(DASHBOARD_PORT_ENV) or "").strip() or DEFAULT_DASHBOARD_PORT


def dashboard_url(path: str = "") -> str:
    """URL on the stand-alone dashboard, e.g. dashboard_url('/garvis-memory')."""
    if path and not path.startswith("/"):
        path = "/" + path
    return f"http://127.0.0.1:{dashboard_port()}{path}"



class GarvisMemoryProvider(HermesMemoryProvider):
    """Hermes MemoryProvider backed by the factory KB core."""

    def __init__(
        self,
        kb_root: Optional[str] = None,
        flags_path: Optional[str] = None,
        core_factory: Any = None,
        hermes_home: Optional[str] = None,
    ) -> None:
        self._kb_root = kb_root if kb_root is not None else os.environ.get("GARVIS_KB_ROOT")
        self._flags_path = flags_path if flags_path is not None else os.environ.get("GARVIS_FLAGS_PATH")
        self._hermes_home = hermes_home or os.environ.get("HERMES_HOME") or ""
        self._core_factory = core_factory
        self._core: Any = None
        self._session_id = ""
        self._writes_allowed = False
        self._unavailable = ""
        self._last_recall_count = 0
        self._kb_server: Any = None
        self._agent_context = "primary"

    # -- required ------------------------------------------------------------

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    def _make_core(self) -> Any:
        if self._core_factory is not None:
            return self._core_factory()
        _ensure_factory_importable()
        from factory.memory.provider import MemoryProvider as Core
        return Core(kb_root=self._kb_root, flags_path=self._flags_path, engine=ENGINE)

    def _hermes_memory_provider(self) -> str:
        """``memory.provider`` from $HERMES_HOME/config.yaml (line scan; reads only that key)."""
        home = self._hermes_home or os.path.expanduser("~/.hermes")
        try:
            with open(os.path.join(home, "config.yaml"), encoding="utf-8") as f:
                in_memory = False
                for line in f:
                    if not line.strip() or line.lstrip().startswith("#"):
                        continue
                    if not line[0].isspace():
                        in_memory = line.rstrip().startswith("memory:")
                        continue
                    if in_memory:
                        m = re.match(r"^\s+provider:\s*([^#\s]+)", line)
                        if m and len(line) - len(line.lstrip()) <= 4:
                            return m.group(1).strip("'\"")
        except OSError:
            return ""
        return ""

    def is_available(self) -> bool:
        """Local checks only: Hermes memory.provider is garvis, factory imports, KB root exists."""
        if _env_off():
            self._unavailable = "disabled by GARVIS_MEMORY_DISABLED"
            return False
        selected = self._hermes_memory_provider()
        if selected != PROVIDER_NAME:
            self._unavailable = f"Hermes memory.provider is {selected or 'unset'}, not garvis"
            return False
        root = self._kb_root or os.environ.get("GARVIS_KB_ROOT")
        if not root or not os.path.isdir(os.path.expanduser(root)):
            self._unavailable = f"KB root {root or '(unset)'} does not exist"
            return False
        try:
            _ensure_factory_importable()
            import factory.memory.provider  # noqa: F401
        except Exception as exc:  # import error
            self._unavailable = f"factory unavailable: {exc}"
            return False
        self._unavailable = ""
        return True

    def unavailable_reason(self) -> str:
        return self._unavailable

    def initialize(self, session_id: str, **kwargs) -> None:
        if self._core is None:
            try:
                self._core = self._make_core()
            except Exception as exc:
                self._core = None
                self._unavailable = f"core init failed: {exc}"
                return
        self._session_id = session_id
        self._hermes_home = str(kwargs.get("hermes_home") or self._hermes_home or "")
        # Hermes contract: skip writes for cron/subagent/flush contexts.
        ctx = kwargs.get("agent_context")
        self._agent_context = ctx if isinstance(ctx, str) and ctx.strip() else "primary"
        self._writes_allowed = self._agent_context == "primary"
        self._core.reset_session()
        n = self._core.on_session_start()
        logger.info("garvis: session started, %d preferences frozen", n)
        self._journal_session_start(n)

    # -- activity journal ------------------------------------------------------

    def _journal(self, event: str, **fields: Any) -> None:
        fields.setdefault("session_id", self._session_id)
        fields.setdefault("agent_context", self._agent_context)
        record_activity(activity_log_path(self._hermes_home), event, **fields)

    def _journal_session_start(self, count: int) -> None:
        prefs = getattr(self._core, "_session_prefs", None)
        # KBServer.get_preferences entries carry no memory_type: they are all preferences
        refs = [{**e, "memory_type": e.get("memory_type") or "preference"}
                for e in (prefs if isinstance(prefs, list) else []) if isinstance(e, dict)]
        self._journal("recall", via="session_start", count=int(count or 0), refs=refs)

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return list(TOOL_SCHEMAS)

    # -- per session / per turn ------------------------------------------------

    def system_prompt_block(self) -> str:
        if self._core is None:
            return ""
        return self._core.get_prompt_prefix()

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        if self._core is None or not (query or "").strip():
            self._last_recall_count = 0
            return ""
        entries = self._core.on_turn(query=query, limit=PREFETCH_LIMIT)
        self._last_recall_count = len(entries)
        if not entries:
            return ""
        self._journal("recall", via="prefetch", session_id=session_id or self._session_id,
                      count=len(entries), refs=entries)
        return "## Recalled memory\n" + "\n".join(_format_entry(e) for e in entries) + "\n"

    def recall_status(self):
        if not self._last_recall_count:
            return None
        from agent.memory_provider import RecallStatus
        return RecallStatus(provider_label=PROVIDER_NAME, count=self._last_recall_count)

    def on_session_switch(
        self, new_session_id: str, *, parent_session_id: str = "", reset: bool = False,
        rewound: bool = False, **kwargs,
    ) -> None:
        """Resumed / forked / new session: re-push preferences for that session."""
        if self._core is None:
            return
        if rewound and new_session_id == self._session_id:
            return  # same session, truncated transcript: keep the frozen prefix
        self._session_id = new_session_id
        self._core.reset_session()
        self._journal_session_start(self._core.on_session_start())

    # -- memory-write mirror -------------------------------------------------

    def _writer(self) -> Any:
        """The KB single writer (KBServer); created lazily."""
        if self._kb_server is None:
            _ensure_factory_importable()
            from factory.kb.server import KBServer
            self._kb_server = KBServer(kb_root=self._kb_root, engine=ENGINE,
                                       flags_path=self._flags_path)
        return self._kb_server

    # -- memory-write mirror -------------------------------------------------

    def on_memory_write(self, action: str, target: str, content: str,
                        metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Hermes hook: mirror built-in / background-review memory writes into garvis.

        Never raises (a failing mirror must not break Hermes's own write).
        Returns the mirror result dict so callers (and tests) can inspect it.
        """
        meta = metadata or {}
        base = {
            "action": f"mirror-{action}", "source": "mirror",
            "memory_type": _TARGET_TYPES.get(target, target),
            "write_origin": meta.get("write_origin") or meta.get("tool_name") or "",
            "session_id": meta.get("session_id") or self._session_id,
        }
        try:
            result = mirror_memory_write(self._writer(), action, target, content, metadata)
        except Exception as exc:
            logger.warning("garvis: on_memory_write %s/%s failed: %s", action, target, exc)
            result = {"status": "error", "reason": f"mirror failed: {type(exc).__name__}: {exc}"}
        status = str(result.get("status", ""))
        name = result.get("filename") or os.path.splitext(os.path.basename(str(result.get("path") or "")))[0]
        if status == "error":
            self._journal("refusal", reason=result.get("reason"), filename=name, **base)
        else:
            # Mirrors are auto-approved by mirror_confirm (provenance check), not by the user.
            self._journal("write", status=status, filename=name, confirmed=False,
                          reason=result.get("reason"), **base)
        return result

    # -- dashboard / Plugins page (factory-93): read-only status fields ----------

    def get_config_schema(self) -> List[Dict[str, Any]]:
        """Read-only status for the dashboard Plugins page (no required fields, no secrets).

        Values are the live resolved settings, shown as each field's default.
        :meth:`save_config` writes nothing; configuration stays with the installer
        (``ops/hermes/install-memory-provider.sh``) and ``$HERMES_HOME/.env``.
        """
        kb_root = self._kb_root or os.path.expanduser("~/code/garvis-memory")
        flags = self._flags_path or os.path.join(
            os.environ.get("GARVIS_FACTORY_ROOT", ""), "config", "factory-flags.yaml")
        if self._unavailable:
            status = self._unavailable
        elif self._core is not None:
            status = "available"
        else:
            status = "not checked yet (is_available runs when Hermes starts a session)"
        ro = " (read-only; set by ops/hermes/install-memory-provider.sh)"
        return [
            {"key": "status", "label": "Status", "description": "Provider availability" + ro,
             "default": status},
            {"key": "kb_root", "label": "KB root", "description": "Markdown KB (GARVIS_KB_ROOT)" + ro,
             "default": kb_root + ("" if os.path.isdir(kb_root) else " (missing)")},
            {"key": "flag_mode", "label": "Flag memory_provider",
             "description": "factory-flags.yaml memory_provider / kb_mcp" + ro,
             "default": f"memory_provider={_flag_mode(flags) or '?'} kb_mcp={_flag_mode(flags, 'kb_mcp') or '?'}"},
            {"key": "activity_log", "label": "Activity journal",
             "description": "Recalls, writes and refusals (no content)" + ro,
             "default": activity_log_path(self._hermes_home)},
            {"key": "dashboard", "label": "Dashboard page",
             "description": "Read-only garvis memory page", "default": "/garvis-memory",
             "url": dashboard_url("/garvis-memory")},
        ]

    def save_config(self, values: Dict[str, Any], hermes_home: str) -> None:
        """Read-only: the Plugins page cannot change garvis settings (writes nothing)."""
        logger.info("garvis: save_config ignored (read-only status fields)")

    # -- tools -----------------------------------------------------------------

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        try:
            return json.dumps(self._dispatch(tool_name, args or {}), default=str)
        except Exception as exc:
            return json.dumps({"error": f"{type(exc).__name__}: {exc}"})

    def _dispatch(self, tool_name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if self._core is None:
            return {"error": "garvis provider not initialized"}
        if tool_name == "get_preferences":
            return {"preferences": self._core.get_preferences()}
        if tool_name == "recall":
            entries = self._core.recall(
                query=args.get("query", "") or "",
                memory_type=args.get("memory_type", "") or "",
                limit=int(args.get("limit", 20) or 20),
            )
            return {"entries": entries}
        if tool_name in ("remember", "supersede"):
            confirmed = args.get("confirmed") is True
            jfields = {"action": tool_name, "source": "tool", "confirmed": confirmed,
                       "memory_type": args.get("memory_type", ""), "filename": args.get("filename", "")}
            if not self._writes_allowed:
                reason = f"writes disabled in non-primary agent context ({self._agent_context})"
                self._journal("refusal", reason=reason, **jfields)
                return {"error": "writes disabled in non-primary agent context"}
            proposal = {
                "action": tool_name,
                "memory_type": args.get("memory_type", ""),
                "filename": args.get("filename", ""),
                "content": args.get("content", ""),
            }
            if not confirmed:
                self._journal("write", status="confirmation_required", **jfields)
                return {
                    "status": "confirmation_required",
                    "proposal": proposal,
                    "instructions": "Show this to the user; call again with confirmed=true only if they agree.",
                }
            fn = self._core.remember if tool_name == "remember" else self._core.supersede
            try:
                result = fn(
                    memory_type=proposal["memory_type"],
                    filename=proposal["filename"],
                    content=proposal["content"],
                    confirm_callback=lambda _p: True,
                )
            except Exception as exc:
                # e.g. class-P engine guard (PermissionError), kb_mcp off, bad name, exists
                self._journal("refusal", reason=f"{type(exc).__name__}: {exc}", **jfields)
                raise
            status = str(result.get("status", "")) if isinstance(result, dict) else ""
            self._journal("write", status=status, **jfields)
            return result
        raise NotImplementedError(f"Provider {self.name} does not handle tool {tool_name}")


def register(ctx) -> None:
    """Hermes plugin entry point (``plugins/memory/__init__.py:_load_provider_from_dir``)."""
    ctx.register_memory_provider(GarvisMemoryProvider())
