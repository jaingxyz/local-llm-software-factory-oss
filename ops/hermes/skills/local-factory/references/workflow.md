# Per-card sequence

Read this when breaking a card down, writing or grilling a plan, or
starting execution. The Core rules in `SKILL.md` still apply, including
the $0 cap and the round cap.

This is the order for every new card. Do not skip ahead to coding.

## 1. Frontier model breaks the work down

Card breakdown is done by a frontier model: Claude, with agy as an
alternative, on the $0 path. Not by the local model.

The frontier model sees the card text, gathered lessons (when the
planning step is present), and the size estimate from
`python -m factory.s0.cardsize`. It either accepts the card as in-size
or proposes a split. The local model must not invent its own breakdown.

Use the factory's existing $0 Claude path (native first, then the
secret-file fallback). agy is the alternative when that is the chosen
frontier caller. Stay inside the kill switch and the Claude circuit
breaker; if those gates forbid a call, skip the breakdown, log why, and
do not treat the card as split.

## 2. Hermes writes the plan

For each resulting task (the original card if it was in-size, or each
child after a split), the local model (Hermes) writes the plan from the
task text and the gathered lessons. The plan is a proposed approach, not
execution.

## 3. Claude grills the plan

Claude grills that plan, challenging assumptions, scope, tests and
risks. Hermes revises the plan until Claude approves, within the card's
round cap. Never go past that cap without the maintainer.

If Claude is unavailable, the kill switch is on, or the breaker is
open, log the skip and do not treat the plan as approved.

## 4. Execution starts only after approval

Do not start coding, run the suite, or open a merge until Claude has
approved the plan (or the planning step is not yet in the tree and is
skipped safely).

## 5. Then the existing sequence continues

Once the plan is approved, the rest of the path is unchanged: write the
code, run the checks, have Claude review the code, iterate within the
round cap, and merge only after approval.

## 6. Update the Current plan before the merge

In the same PR, update the Current plan section in
`docs/design/factory-design-consolidated.md`: move the finished item to
Done, or add a Done line (`python -m factory.docs.cli plan-update --item
"<plain summary>"` can add the bullet). If the work does not change the
plan, put `Plan update: none — <reason>` in a commit message or the PR
body. A valid `Design impact: none — <reason>` line already covers the
plan when the PR touches no `docs/design/` file. The design-impact gate
refuses the merge if this is missing.

## Planning step (when present)

When the planning step exists in this checkout, it is ON, not shadow,
and it follows this sequence (lessons, frontier split, Hermes plan,
Claude grill, then execute). If that step is not in the tree yet, skip
it safely; do not fail install or a round because it is missing.
