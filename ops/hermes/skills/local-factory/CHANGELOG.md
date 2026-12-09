# local-factory skill changelog

## Readable board cards — 2026-12-06

Cards on the Hermes kanban board must be human-readable: a plain-language
title, a 1–3 sentence summary of what and why, a plain status line, and the
PR link when there is one. The card id stays in the heading or in
parentheses. `factory-kanban-sync` mirrors that standard onto every factory
board except lineage boards. Packaged version stays v3.


## Routing update — 2026-12-04

Default escalation and automatic empty-round fallback now use Claude, not agy.
New cards and timeout-split children use `Engine: hermes (fallback: claude).`.
Hermes stays the default builder and Claude stays the reviewer. The factory
does not drive agy unless the `escalation_engine` flag is set to `agy`.
Packaged version stays v3; Core engine-and-caps rules and the Learned
timeout-split lines are updated to match.

## v3 — 2026-12-03

Packaged baseline update (reviewed source PR, not an auto-promote). Engine
routing: new cards use `Engine: hermes (fallback: agy).`; failed local rounds
escalate to agy, Claude stays the reviewer and becomes the final fallback coder
(only if agy errors or is unavailable). The Learned section's timeout-split and
empty-round rules follow the same routing.

## Learned update — 2026-12-01

The Learned section now records timeout-split rules: save parent uncommitted work
to a WIP branch and start children from it; children use
`Engine: hermes (fallback: claude).`; an empty round queues a capped Claude
fallback; refuse a split that names a missing file path unless it is marked new.
Core rules are unchanged. Packaged version stays v2.

## v2 — 2026-11-30

Packaged baseline update (reviewed source PR, not an auto-promote). Adds
the plan-tracker Core rule: every card ready to merge updates the Current
plan section in `docs/design/factory-design-consolidated.md`, or carries
`Plan update: none — <reason>`. `scripts/status` and `scripts/rollback`
now resolve the factory checkout and `~/.venvs/factory/bin/python` (or
`FACTORY_PYTHON` / `FACTORY_ROOT`) so they work outside the repo and do
not pick up system python3.

Auto-promote still may change only the Learned section; Core stays
protected relative to this baseline. Rollback to v1 is unchanged.

## v1 — 2026-11-30

Initial default skill, installed with the factory-builder profile. Core
rules cover queue inbox keys, engine and $0 caps, review-finding handling,
host safety, model switches, records and status, coding discipline, card
size, and optional planning / model-choice settings. The Learned section
starts empty and is the only section later versions may change.

The packaged tree follows the Agent Skills format: `name` + `description`
frontmatter, a concise `SKILL.md`, procedures in `references/`, and
operator wrappers in `scripts/`. Each `versions/vN/` snapshot includes
those bundled files. A later pass on 2026-11-30 reshaped v1 into this
layout without changing the standing rules or Learned semantics.

The Core rules also encode the per-card sequence (frontier model splits,
local model plans, Claude grills, then execute), with detail in
`references/workflow.md`.

If a live install is already past packaged v1, install will not downgrade it, so this in-place reshape of v1 (bundled references, scripts, and the per-card Core rules) only reaches a fresh host or one still on v1.
