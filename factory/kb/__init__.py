"""factory.kb — Git-backed Markdown knowledge-base with five memory types.

Memory types: policy, preference, fact, episodic, trace.
MCP tools: get_preferences, recall, remember, supersede.

Feature flag: kb_mcp (off by default). Rollback: flag off; KB repo stays local untouched.
"""
from __future__ import annotations

from factory.kb.server import (
    KBServer,
    ConfirmationError,
    MEMORY_TYPES,
)
from factory.kb.client import (
    KBClient,
    get_preferences_readonly,
    recall_readonly,
)
from factory.kb.skill_scan import (
    scan_skills_for_class_p,
    scan_and_refuse_if_class_p,
    is_cloud_engine,
    check_engine_kb_access,
)

__all__ = [
    "KBServer",
    "ConfirmationError",
    "MEMORY_TYPES",
    "KBClient",
    "get_preferences_readonly",
    "recall_readonly",
    "scan_skills_for_class_p",
    "scan_and_refuse_if_class_p",
    "is_cloud_engine",
    "check_engine_kb_access",
]
