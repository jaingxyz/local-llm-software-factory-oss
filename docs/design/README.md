# Design Documentation

Design docs for the local-llm-software-factory. These explain *how* and *why* the factory works, grounded in the actual code.

## Documents

- **[Software Factory Design](factory-design.md) — the primary design document.** A standalone description of the factory as it is designed today: purpose and goals, the high-level picture, then a breakdown by area (work items, engines, review and merge, safety, learning, observability, stall escalation) and operating principles. Start here; the other docs below give module-level detail.
- [Architecture](architecture.md) — Full module breakdown (factory/s0, breaker, decider, engine, kanban, learn, model, runner, inbox), directory tree, how modules connect
- [Card Lifecycle](card-lifecycle.md) — States (queued, building, in-review, approved, changes-requested, merged, held, stuck), markers (.hold/.failed), round lifecycle, fix round flow, card eligibility rules
- [Review and Merge](review-and-merge.md) — Claude review flow, PR lifecycle, circuit breaker (Claude unavailable → Grok interim → wait), review queue (enqueue/drain), factory-merge-pr.sh steps, safety guarantees (no force-push, no history rewrite, no branch delete)
- [Flags and Kill Switch](flags-and-kill-switch.md) — All 21 feature flags from config/factory-flags.yaml listed with values, defaults, and descriptions. Kill switch (three triggers, fail-closed behavior). Cost caps (all $0, all paid paths disabled). How to change flags.
- [Data Classes and Local-Only](data-classes-and-local-only.md) — repos.yaml classification (class-P repos/paths listed). Class-P enforcement (only hermes/strands allowed, agy refused, Claude review via local CLI only). Code vs data distinction. How class-P is detected (_get_data_class, is_class_p).
- [Observability](observability.md) — Logs and status files (jobs/*.status, *.log, *.review.md). factory-report.sh. Langfuse (local-only, spool file). Learning log (L0, decisions.jsonl, outcomes.json). Stall detection. Learning loop (advisor, lessons, history, card memory). Kanban mirror.
- [Round Model Record](round-model-record.md) — factory-128: coder/reviewer model id + version and the Rapid-MLX runtime version on every round's status line, Langfuse metadata, breaker `round_outcome` event and telemetry row; backfill of past Hermes rounds at the Qwen → Inkling cutover.
- [Software Factory Design (Consolidated, Nov 2026)](factory-design-consolidated.md) — **Superseded** as the primary design description by [factory-design.md](factory-design.md). Kept as a historical record of decisions and the earlier stage map. **Section 5, Current plan, is the living work-plan tracker** (goal, done, next, milestone, parked). Every merge updates that section or carries a `Plan update: none` exemption; a `Design impact: none` line also covers the plan when no design file changed (factory-97).

## How to use these docs

[factory-design.md](factory-design.md) is intentionally implementation-neutral: it names components by role and carries no paths, ports or flag names. The module-level docs below are the ones that cite code.

Each design doc is grounded in the actual code:
- File paths cite specific modules (e.g., `factory/s0/killswitch.py`)
- Flag values and defaults match `config/factory-flags.yaml` exactly
- Behavior descriptions match the actual code, not the plan

Where the plan and code disagree, the code is the source of truth — discrepancies are noted inline.
