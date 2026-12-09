---
name: local-factory
description: >
  Default skill for a fresh local-llm-software-factory / Hermes setup.
  Use this skill on every factory build, plan, review, queue change, model
  switch, status report, card finish, plan update, skill promotion, or rollback — even
  if the request does not name the skill. It encodes the standing factory
  rules (inbox-only queue changes, Hermes with Claude fallback and Claude review, $0 caps,
  host safety, model switches, records, and card size) and a versioned
  Learned section that may improve through the promote loop.
metadata:
  version: "3"
---

# Local factory

This skill is installed with the factory-builder profile by `ops/install.sh`
(`python -m factory.runner.hermes_builder install`). It never overwrites
`~/.hermes/config.yaml`. Re-running install is idempotent and backs up any
file it replaces under `~/.hermes/backups/`.

It follows the Agent Skills layout: this file stays concise; read the
linked reference only when that work is in front of you.

- Per-card sequence (frontier split, Hermes plan, Claude grill, then execute): [references/workflow.md](references/workflow.md)
- Model switch (separate LaunchAgent, verify, rollback): [references/model-switch.md](references/model-switch.md)
- Versioning, canary, promote, rollback, and the feature flag: [references/versioning.md](references/versioning.md)
- Operator wrappers: `scripts/status` and `scripts/rollback` (they call
  `python -m factory.learn.local_factory_skill`)

## Core rules (protected)

Do not edit this section. Promoted versions may change only the Learned
section below. A candidate that alters these rules is rejected.

### Queue

- Change the queue only through real inbox keys: `release`, `hold`, `order`,
  `rebase_to`, and `priority`, via `ops/hermes/factory-inbox.sh`. Free-text
  notes are ignored and do not change the queue.
- Before claiming a queue change happened, confirm it went through one of
  those keys and confirm the effect in `~/.hermes/handoffs/inbox/state/queue.json`.

### Engine and caps

- Default engine is Hermes, with fallback to Claude:
  `Engine: hermes (fallback: claude)`. Claude reviews every round. The factory
  does not drive agy unless the maintainer sets `escalation_engine: agy`.
- Escalate to Claude after 2 failed local rounds
  (`escalate_after_one_round` stays off unless the maintainer flips it).
- Never go past a card's round cap without the maintainer.
- Keep cost caps at $0. Paid or cloud steps need the maintainer's approval.
- the maintainer's held cards stay held.

### Review findings

- When the same trivial review finding repeats 2 or more rounds, put the
  exact fix into that card's task file (back up the task file first).
- When blocked, apply the fix directly as a reviewed change.

### Host safety

- Never kill port 8000 mid-round.
- Never host two models at once.
- Never delete Hermes config or model files.
- Back up every edit (`<file>.bak-before-<why>-<YYYYmmdd-HHMMSS>`, under
  `~/.hermes/backups/` when the file is outside the repo).
- Keep memory gating: at least 12 GB or 25% free before a local-model round.
- Watch out for stacked PRs merging unapproved parent work. Do not merge a
  child that would land unapproved parent commits.

### Model switches

- Use a separate LaunchAgent label for the new model (do not overwrite the
  running service's plist).
- Verify `GET /v1/models` and a chat completion on port 8000 before releasing
  a factory hold.
- Keep a rollback script.

Read [references/model-switch.md](references/model-switch.md) before starting
a switch; it has the boot-out, wait, bootstrap, verify, and rollback order.

### Records and status

- Record the coder and reviewer model and version on every round (and the
  local serving runtime version when the coder or reviewer is local). If
  those fields are not in the tree yet, skip them safely; do not invent values.
- Status messages are plain language with no card numbers. No state-change pings.
- Every card that is ready to merge updates the Current plan section in
  `docs/design/factory-design-consolidated.md` in the same PR: move the
  finished item to Done, or add a Done line. The design-impact gate requires
  that section change, or a line `Plan update: none — <reason>` in a commit
  message or the PR body. A valid `Design impact: none — <reason>` line also
  covers the plan when the PR touches no `docs/design/` file. Use
  `python -m factory.docs.cli plan-update --item "<plain summary>"` when
  that helper fits.

### Coding discipline

- Test first.
- Debug systematically: reproduce, isolate, fix, re-run the failing test.
- Verify before done: run the tests you touched and confirm they pass; do
  not claim done on an unrun suite.

### Card size

- Split work with `python -m factory.s0.cardsize`.
- At most 4 files and 6 bullets, one concern per card.

### Readable board cards

When creating or splitting a card, give it a plain-language title (what it
does and why) and a 1–3 sentence Goal, or a heading of the form
`card-id — short summary`. Keep the card id in the heading. The kanban
mirror (`factory-kanban-sync`) applies this on every factory board except
lineage boards: it sets a plain title with the card id in parentheses, and
writes a body that starts with `Status:` (queued, building on Hermes or
Claude round N, in review, merged, held and why, or failed and why), then
the summary, then `PR:` when a pull request exists, then `Card: <id>`. The
dashboard card face shows the title and the first lines of that body.

### Per-card sequence

- Card breakdown is done by a frontier model: Claude, with agy as an alternative, on the $0 path. Not by the local model.
- For each resulting task, the local model (Hermes) writes the plan.
- Claude grills that plan, challenging assumptions, scope, tests and risks.
  The local model revises it until Claude approves, within a round cap.
- Only then does execution start.
- From there the existing sequence continues: code, tests, Claude code
  review, iterate, merge.

Read [references/workflow.md](references/workflow.md) for the full order
and for how this meets the planning step when that step is present.

### Planning (when present)

- When the planning step exists in this checkout, it is ON, not shadow,
  and it follows the per-card sequence above: pull past lessons, have a
  frontier model split oversized cards, have Hermes write the plan, and
  have Claude grill that plan before execution starts.
- If that step is not in the tree yet, skip it safely; do not fail install
  or a round because it is missing.

### Model choice (when present)

- Use the installer-chosen model: `FACTORY_MODEL_ID` and
  `FACTORY_MODEL_CONTEXT` when set, otherwise what port 8000 serves.
- If the installer model-choice step is not in the tree yet, skip it safely
  and keep the existing served-model resolution.

## Learned

### Timeout splits and empty rounds

- When a timeout-split creates child cards, first save the parent's uncommitted work
  on a WIP branch (`wip/timeout-split/<parent>-rN`) and start each child worktree from
  that branch (the child's `Base:` line). Do not start children from a clean main if
  the parent left uncommitted work.
- Child cards use `Engine: hermes (fallback: claude).` so an empty or failed Hermes
  round can fall back to Claude. The parent timeout or stall itself still goes
  through the split path, not a cloud takeover of the parent.
- An empty round (exit 0, no new commits, no worktree diff) must queue a Claude
  fallback instead of only writing a failed marker. At most one automatic
  empty-round cloud fallback per card, and never past the card's round cap.
- Before accepting a split, check that file paths named in each child's scope and
  tests exist in the WIP worktree, unless the line clearly marks the path as new
  (Add, Create, New…). If a required path is missing, ask Claude once to mark it as
  new or correct it, then check again. A split that is still refused keeps its proposal
  (marked refused, with the reasons) and must not dead-end the parent: queue one more
  parent round on Hermes from the WIP branch within the round cap, or hold the parent
  at the cap. The orchestrator resolves the card's worktree from its Repo: line; if no
  worktree is found, skip the path check instead of refusing. A refused split is not
  re-run for the same round unless the card text or worktree changed.

The learning loop may draft a candidate that edits
only this section. Core rules above stay protected. A candidate is auto-promoted
only after lint/tests, a Claude review on the existing $0 review path, and a
metrics gate (first-round approval rate and rounds per card over the next K
cards are no worse than the current version, using per-round model and version
records when those fields exist). Rollback is
`python -m factory.learn.local_factory_skill rollback [vN]`, and a metrics
regression after promotion rolls back automatically. The feature flag
`local_factory_skill_promote` defaults to on; set it to off to disable
drafting and promotion. Details are in [references/versioning.md](references/versioning.md).
