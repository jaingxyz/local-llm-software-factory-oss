# factory-10-l0-decision-log
Decision + outcome learning log for L0 — plan v3 §12, L0.

## Flag
`learning_log` — values: `off` (default), `on`.  When off the learning
log is completely inert: no files are created, no data written, no
network calls.

## Data model
Every routing decision and its eventual outcome are appended as JSONL
rows to `state/learn/decisions.jsonl` (created under the flag `on`).

### Routing decision row
Keys: `row_type`, `id`, `ts`, `card`, `data_class`, `engine`,
`alternatives` (list), `confidence` (float 0.0-1.0),
`breaker_states` (dict engine→state), `flags_snapshot` (full flags).

### Outcome row
Keys: `row_type`, `id`, `decision_id` (links back to the
`RoutingDecision.id`), `ts`, `card`, `data_class`, `tests_rc`
(0=pass, non-zero=fail), `claude_verdict` (`APPROVE`, `CHANGES_REQUESTED`,
`NONE`), `provisional` (true when labelled by Grok only), `rounds`,
`wall_time_s`, `tokens`, `cost_usd`.

### Class-P redaction
When `data_class` is `"class-P"` or `"P"`, **routing_decision** rows
are redacted to contain **only** id-level fields (`row_type`, `id`,
`ts`, `card`, `data_class`) — never engine, confidence, or breaker
states.  Outcome rows for class-P keep all fields because every field
is numeric or enum (no prompt, code, or message content).

### Labeled set
`join_to_labeled(rows)` produces a labeled set from all rows, joining
routing decisions to outcomes.  **Only** outcomes where
`claude_verdict != 'NONE'` **AND** `provisional == False` (labelled by
Claude, not Grok-provisional) appear.  This is the canonical labeled
dataset for learning.

## Integration
- **Preflight** (factory/runner/hooks.py): on entry to the
  `preflight` phase, determines the card's data class from repos.yaml
  and records a full `routing_decision` row (card, data class, engine,
  alternatives, confidence, breaker_states, flags_snapshot), unless
  already recorded by Router. No-op when flag is off. Wrapped in try/except
  so a failure does not crash preflight.
- **Postflight** (factory/runner/hooks.py): after the stall
  postflight completes, records an `outcome` row (tests_rc, verdict,
  rounds, wall time). The call passes `--worktree "$WT"` and
  `--reviewer "$reviewer"` from the runner; callers must pass
  `--reviewer` for provisional labelling to work (false for Claude,
  true for Grok interim or missing/unknown reviewer). No-op when flag is off.
  The learning-log call is wrapped in its own separate try/except from the
  outer postflight handler, so a logging failure never throws away the
  real _postflight result. If `--worktree` is omitted, data class is
  recovered from the prior routing decision in outcomes.json.
- **Router** (factory/breaker/router.py): when `route()` or
  `route_coding()` is called with the learning_log flag on, the Router
  records a full `routing_decision` row (card, data_class, engine,
  alternatives, confidence, breaker_states, flags_snapshot).

## File layout
```
config/factory-flags.yaml   → learning_log: off  (new flag, line 19)
factory/learn/__init__.py   → public exports
factory/learn/decisions.py  → DecisionStore, helpers
factory/runner/hooks.py     → preflight/postflight hooks
factory/breaker/router.py   → Router learning-log integration
state/learn/decisions.jsonl → append-only JSONL (when on)
state/learn/outcomes.json   → bridge for preflight→postflight
tests/test_learn_decisions.py
docs/l0-decision-log.md     ← this file
```

## Test coverage
- Off flag => no file or directory written (tests for DecisionStore and Router).
- Schema validation for RoutingDecision and OutcomeRecord.
- join_to_labeled excludes provisional Grok labels.
- class-P redaction strips content-adjacent fields (includes `data_class="P"` variant).
- Clear + round-trip.
- Hooks integration: preflight and postflight record to learning log
  (Claude outcome, Grok provisional, no reviewer provisional, full path with labels,
  class-P redacted, class-P recovery when worktree omitted, no duplicate decision rows).
- Router integration: route() and route_coding() record decisions when on,
  honor custom flags_path kill switch, and no-op when off.
- Flag constants.

## When on — example decisions.jsonl
```jsonl
{"row_type":"routing_decision","id":"a1b2...","card":"I01","data_class":"","engine":"hermes","alternatives":["grok"],"confidence":1.0,"breaker_states":{"claude":"closed"}}
{"row_type":"outcome","id":"c3d4...","decision_id":"a1b2...","card":"I01","data_class":"","tests_rc":0,"claude_verdict":"APPROVE","provisional":false,"rounds":1,"wall_time_s":45.0}
```
