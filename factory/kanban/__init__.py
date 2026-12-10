"""factory.kanban — board-driven factory orchestrator.

Integrates with Hermes kanban board `software-factory` to orchestrate factory cards.

The heavy names (board, engine choice, the orchestrator) load lazily (PEP 562),
so a light submodule such as ``factory.kanban.probes`` or
``factory.kanban.controller_tick`` does not pull in the whole dispatcher
(factory-96).
"""
from typing import TYPE_CHECKING

from factory.kanban.cards import (
    CardMetadata,
    parse_card_metadata,
    derive_card_state,
    map_card_state_to_column,
    is_card_eligible,
)

if TYPE_CHECKING:
    from factory.kanban.board import KanbanBoard
    from factory.kanban.engine_choice import choose_engine
    from factory.kanban.orchestrator import is_kanban_orchestrator_enabled, tick

_LAZY = {
    "KanbanBoard": ("factory.kanban.board", "KanbanBoard"),
    "choose_engine": ("factory.kanban.engine_choice", "choose_engine"),
    "tick": ("factory.kanban.orchestrator", "tick"),
    "is_kanban_orchestrator_enabled": ("factory.kanban.orchestrator", "is_kanban_orchestrator_enabled"),
}


def __getattr__(name):
    if name in _LAZY:
        import importlib

        module, attr = _LAZY[name]
        value = getattr(importlib.import_module(module), attr)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "KanbanBoard",
    "CardMetadata",
    "parse_card_metadata",
    "derive_card_state",
    "map_card_state_to_column",
    "is_card_eligible",
    "choose_engine",
    "tick",
    "is_kanban_orchestrator_enabled",
]
