"""factory.memory.dreaming — nightly local dreaming job.

Exports:
    DreamingJob — the nightly dreaming job class.
    DreamingReport — report dataclass.
    busy_reasons / is_idle — idle gate (orchestrator tick checks + round locks).
    is_local_endpoint / resolve_local_endpoint — class-P loopback endpoint check.
    collect_inputs — the day's review/fix/round-note inputs.
    export_review_fix_dataset — dataset export (idempotent, outside the repo).
    dreaming_confirm — confirmation policy for unattended KB writes.
"""
from __future__ import annotations

from factory.memory.dreaming.job import (
    DreamingJob,
    DreamingReport,
    busy_reasons,
    collect_inputs,
    dreaming_confirm,
    export_review_fix_dataset,
    is_idle,
    is_local_endpoint,
    resolve_local_endpoint,
)

__all__ = [
    "DreamingJob",
    "DreamingReport",
    "busy_reasons",
    "collect_inputs",
    "dreaming_confirm",
    "export_review_fix_dataset",
    "is_idle",
    "is_local_endpoint",
    "resolve_local_endpoint",
]
