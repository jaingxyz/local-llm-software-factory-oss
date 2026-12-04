"""Decision + outcome learning log for L0 — plan v3 §12, L0.

Flag: learning_log  off|on (default off).
When on, appends to state/learn/decisions.jsonl (append-only JSONL).
"""
from .decisions import (
    DecisionStore,
    RoutingDecision,
    OutcomeRecord,
    join_to_labeled,
    FLAG_NAME,
    OFF,
    is_on_learning_log,
    record_routing_decision,
    record_outcome,
)

__all__ = [
    "DecisionStore",
    "RoutingDecision",
    "OutcomeRecord",
    "join_to_labeled",
    "FLAG_NAME",
    "OFF",
    "is_on_learning_log",
    "record_routing_decision",
    "record_outcome",
]
