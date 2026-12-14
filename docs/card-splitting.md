# Card splitting rule (plan v3 Step 0)

**Rule.** Every card must be expected to finish *well under* the 45-minute local cap on
Qwen3.6-35B-A3B (one slot). Before dispatch the planner runs the size check:

    python -m factory.s0.cardsize tasks/<card>.md   # prints JSON; exit 3 => split

A card is flagged **SPLIT** when any of these holds (thresholds are module constants in `factory/s0/cardsize.py`, overridable via `estimate()` arguments):

| Check | Threshold |
|---|---|
| Estimated minutes | > 60% of cap (27 min) |
| Files/paths named | > 4 |
| Acceptance bullets | > 6 |

Estimate = 8 + 4·files + 3·bullets + 6·concern groups (ui, api, db, tests, auth, infra, docs) + words/150.
Note: the bullet regex matches any markdown list item (including context bullets); keep context in paragraphs, not bullets. Common concerns like `tests` and `docs` match almost every card (+12 min), which is intentionally accounted for in the baseline calibration.

**How to split.** One concern per card; each card leaves the repo green (tests pass) and
names at most 4 files and 6 acceptance bullets; order cards so later ones depend only on
merged earlier ones; carry shared context in a short "Context" paragraph, not in bullets.

**Status.** Advisory only: the check does not block dispatch on its own (no pipeline change yet).
Success metric (proposed): under-cap rate and Claude pass rate on the next 10 cards vs the
Oct 24 benchmark. The heuristic is replaced by the decider in S5.

## Intake step (factory-133 / 134 / 135)

The intake step sits ahead of the card sizing review gate in the kanban orchestrator
(`factory/kanban/orchestrator.py`), on round 1, before the card is launched. It is gated
by the `card_intake_plan` flag (`off` | `shadow` | `on`, default `on`; missing key or bad
value reads as `on`; rollback = set it to `off`). The orchestrator hook reads the flag
with a default of `off` (opt-in), while the `factory/s0/card_intake_plan.py` and
`factory/s0/intake_plan_apply.py` modules read it with the default of `on`.

Order per card:

1. A frontier model (Claude, or agy as the alternative) breaks down oversized cards. The
   local model never breaks cards down.
2. Hermes (the local model) writes the plan for each resulting task.
3. Claude grills that plan until it approves (bounded by the plan round cap, below).
4. Only then does execution start.

**Plan round cap.** Plan rounds have their own cap, separate from the build `Round cap: N`
line (which limits build rounds only). The default is `DEFAULT_PLAN_ROUND_CAP = 6` in
`factory/s0/intake_plan_apply.py`, the same for every board and project. A card may set its
own with a `Plan round cap: N` line in its header (before the first `## ` heading). Rounds
still stop early on approval; at the cap the card is held with "round cap (N) reached; not
approved", N being the plan cap. A `raise_cap` request also raises the plan cap: an existing
`Plan round cap:` line goes up by one, and a raise above 6 on a card without one writes
`Plan round cap: <to_cap>`. The orchestrator stale-lock window
(`scripts/factory-kanban-orchestrator.sh`, 60 minutes) covers 6 rounds of a local plan write
(`PLAN_WRITER_TIMEOUT_S`, 300 s) plus a Claude grill (120 s), 42 minutes in all.

**What it does.** On `shadow` or `on`, the intake helper loads the card text, gathers
approved lessons used today, KB recall when `worker_kb` is on, and the Hermes
coding-learnings section, runs the size estimate, and appends one JSON line to
`state/intake-plan.jsonl`. `factory/s0/intake_plan_apply.py` then applies a frontier
`VERDICT: SPLIT` at intake:

- Caps: one level only (no split of a split child, no nested child split); at most 5
  children (`MAX_CHILDREN = 5`); each child's own spec must pass `cardsize.estimate`.
- Refuse-and-log rule: any failure (unparseable children, > 5 children, unsafe/duplicate/
  existing ids, nested split, a child failing the size check, missing parent file, or a
  failed inbox apply) refuses the whole split, writes one JSON line to
  `state/intake-plan-apply.jsonl`, and leaves the parent and the inbox queue unchanged.
- Decision log: every decision appends one JSON line to `state/intake-plan-apply.jsonl`
  (`state/intake-plan.jsonl` for the gather-and-log step).
- Flag: `card_intake_plan` (default on; set it to `off` to roll back). `shadow` logs only —
  no files written, no queue changes, no gate; `on` writes the child cards under `tasks/`
  (each copying the parent's header constraints and its `Engine:` line verbatim) and hands
  one inbox `apply_decision` (release children, hold parent) to the inbox helper — the only
  queue write. A parent `.hold` marker is copied to each child.
- Orchestrator hook (factory-135-c): on `on`, launch only when the plan gate returns
  `execution_allowed: true`; hold the card when the plan reaches the plan round cap; defer (no
  hold) on infrastructure or availability reasons. On `shadow`, never gates, but still
  skips the older card sizing review gate. On `off`, the older sizing-review gate still runs.
- The Hermes kanban auto-decomposer stays `false` (`kanban.auto_decompose: false` in
  `~/.hermes/config.yaml`); the intake step replaces it and the older sizing-review gate is
  skipped when this flag is on or shadow.
