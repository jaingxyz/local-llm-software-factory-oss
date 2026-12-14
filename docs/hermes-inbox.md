# Hermes decision inbox (Card 29)

Grok Bot hands queue decisions to Hermes as small files in `~/.hermes/handoffs/inbox/`.
The 5-minute orchestrator tick (`factory.kanban.orchestrator.tick`, cron
`factory-kanban-orchestrator`, Card 28) picks them up, applies them, files them and
acknowledges back to Grok Bot through `factory-report.sh`.

Nothing in a decision file is ever executed. It is parsed with `yaml.safe_load` and only the
whitelisted actions below are accepted. The rest of the file is never acted on.

## Layout

```
~/.hermes/handoffs/inbox/
  <name>.yaml | .yml | .md     waiting decisions (dotfiles are in-progress writes and are skipped)
  processed/<name>             applied decisions (never deleted)
  rejected/<name>              invalid/unknown files (never deleted)
  rejected/<name>.reason       one-line reject reason
  state/queue.json             inbox queue (ordered cards; merged/superseded entries pruned)
  state/inbox.log              one line per processed/rejected file
~/.hermes/handoffs/tasks/hold-backup/<card>.hold.<YYYYmmdd-HHMMSS>   released .hold markers
```

Write files atomically (write `.name.part`, then rename), or use `factory-inbox.sh submit`.
If the same name is already in `processed/` or `rejected/`, the new copy gets a `.1`, `.2`, ... suffix.

## Schema

A YAML file, or a markdown file whose YAML is in front matter (`---` ... `---`) or in the first
` ```yaml ` fenced block.

| key | value | effect |
| :-- | :-- | :-- |
| `release` | card or list of cards | move `tasks/<card>.hold` to `tasks/hold-backup/` (if present), put the cards at the end of the queue in the given order, and move a card parked in board **Todo** to **Ready** |
| `order` | `sequential` \| `listed` (default `listed`) | `listed`: queue order only. `sequential`: each released card also waits until the one before it is merged (or superseded). Needs `release`. |
| `rebase_to` | `main` | base branch for the released cards. Only `main` is accepted, because `factory-job.sh` builds every round on `origin/main` (`FACTORY_BASE`) and retargets PRs to it. It is stored in the queue for the record only; it changes nothing today. Needs `release`. |
| `hold` | card or list of cards | write `tasks/<card>.hold` (if absent) and drop the cards from the queue. A running round is not killed. |
| `priority` | card or list of cards | move these cards to the head of the queue, in the given order |
| `note`, `from`, `id` | plain text | recorded only |

Card refs: `factory-20` resolves to `tasks/factory-20.md`, or else to the single
`tasks/factory-20-*.md`. Ranges: `factory-18a..18h` (letters, same number) and `factory-18..20`
(numbers). Ranges are capped at 26 cards and a file at 100 cards.

Example (`2026-10-29-release.yaml`):

```yaml
release: [factory-20, factory-18a..18h]
order: sequential
rebase_to: main
note: the maintainer approved in chat
```

### Rejects

A file is rejected **whole**, with nothing applied, when any of these is true:

- the extension is not `.yaml`, `.yml` or `.md`
- it is a symlink or other non-regular file, is not UTF-8, or is larger than 64 KB
- the YAML is invalid, or is not a mapping (YAML tags such as `!!python/...` count as invalid)
- it has an unknown key, or no action at all
- a card name is bad, unknown or ambiguous, or a range is bad
- `order` or `rebase_to` has a value outside the allowed ones, or is given without `release`
- the same card is both released/prioritised and held

The file goes to `rejected/` with a `.reason` file next to it.

## Tick behaviour

Each tick (only when `kanban_orchestrator=on`; the flag is unchanged by this card):

1. **Process the inbox.** Before card state is derived, each waiting file is handled in turn, oldest
   first: validate, apply, move to `processed/`. A file that fails validation goes to `rejected/` instead.
2. **Acknowledge.** Every processed or rejected file triggers
   `factory-report.sh factory-inbox inbox "<summary>"`. The summary starts with
   `accepted <file>: release=[...] order=... rebase_to=main; queue: ...` or with
   `rejected <file>: <reason> (moved to inbox/rejected/)`. If applying fails part-way (for example a
   hold rename hits an I/O error after the queue was saved), the file still goes to `rejected/`, but
   the ack starts with `partially applied <file>:` and lists what already changed. A `priority:` on a
   card that still has a `.hold` reorders it but adds `still held (priority does not release): ...`.
3. **Order.** The tick sorts eligible cards by the `Order:` metadata as before. Then cards in the
   inbox queue go first, in queue order. A `sequential` card whose predecessor is not yet merged is
   skipped this tick. Waiting cards are recorded in `inbox/state/waiting.json` and shown by
   `status` as `— waiting on <card> (<state>)`. When the predecessor is `held`, `blocked`, `stuck`
   or `failed_empty_round`, one `queue stalled: <card> waiting on <card> (<state>)` ack is sent
   (once per change, not every tick) so the wait is never silent.
   When `hold:` holds a card, the ack also names the queued cards and the `waiting.json` cards
   that depend on it (through a `Depends:` token, exact or prefix, or a sequential `after`):
   `held dependents (will not start until released): <card>, <card> depend on <held card>`.
   Their `Depends:` is unchanged; release the hold or edit the task header to unblock them.
4. **One local agent at a time.** The inbox never launches anything. Starting a card stays on the
   tick's existing path: at most one card per tick, and only when no `factory-job.sh`,
   `strands_session.py`, `hermes chat` or `agy` process and no other `fj-` cron is active.

Applying a decision is idempotent. Re-sending the same file gives the same queue: holds are not
re-moved and markers are not rewritten. If a crash hits between "apply" and "move", the next tick
re-applies the file safely. A lock (`state/.lock`) stops the tick and `factory-inbox.sh process`
from overlapping.

The eligibility rules still apply to queued cards. `.hold`, `.failed`, unmet `Depends:`, already
started, merged or superseded all keep a card from starting.

## Blocked queue instead of a silent batch-finished (factory-72)

RCA 17 Nov 2026: 55a was the queue head, but its `Depends:` still named the held 53b. The tick saw
no eligible card, wrote `jobs/kanban-batch-finished.flag` ("no eligible cards remaining") and then
said nothing for hours. The tick reads eligibility from the `tasks/<card>.md` header, not from the
queue, and the queue is not an override.

Now, when a tick finds no eligible card and no round is active, it checks every live card in
`inbox/state/queue.json` (`factory/kanban/held_dep_eligibility.py`). If any of them is blocked:

- it sends `factory-report.sh factory needs-action "queue blocked (no eligible card): queue head
  <card>: <reason>; <card>: <reason>; ..."` (the head first, then up to 3 more, then `+N more queued`);
- it does **not** write `kanban-batch-finished.flag`, and it removes a stale one;
- the tick returns `{"status": "idle", "reason": <summary>, "queue_blocked": [{card, reason}, ...]}`
  and writes the same reason to the controller shadow record.

The reasons are the same as the idle-queue watchdog's (`card_idle_reason`, below): `held dependency X
(.hold marker)`, `unmet dependency X (<state>)`, `phantom dependency token X`, `held (.hold marker)`,
`blocked (.failed marker)`, `stale fj- wrapper ...`, `start marker jobs/<card>.started present but no
round status`, `sequential: waiting on X (<state>)`, and so on. A card that is eligible but parked on
the board reads `board status todo (move the card to Ready to start)`. With `kanban_claim_lane: on`,
any column other than Ready gets the same message.

**Dedupe:** the last summary is kept in `jobs/kanban-queue-blocked.json`, and the report is sent again
only when the summary changes. The file is removed when a card becomes eligible, when a round is
active, or when no queued card is blocked. With an empty queue, or a queue that holds only merged or
superseded cards, `batch-finished` works as before.

This event goes through the normal autonomy policy and does not ping by itself. The ping for a
queue that stays stuck is still the watchdog's `factory queue idle ...` (`queue_stalled`), which
fires after 15 minutes of no activity. Nothing here unholds, starts or edits a card, and no flag
changed.

## Idle-queue watchdog (factory-74)

The tick only speaks when something changes, so a queue that cannot move can stay silent for hours
(RCA 17 Nov 2026: 55a waited on a held 53b, and 67 waited on a phantom `card-64` `Depends:` token).
`factory/kanban/idle_watchdog.py` is a separate, read-only check. The Hermes cron
`factory-idle-watchdog` (every 5 min, `--no-agent`, `scripts/factory-idle-watchdog.sh`) runs it. It
needs no flag, and `ops/install.sh` creates it if it doesn't already exist.

It posts one Grok Bot check-in webhook (board `software-factory`, feature
`factory-idle-watchdog`, status `queue idle/blocked`) when all of these hold. This path does
**not** go through `factory-report.sh`, whose `FACTORY_REPORT_GATE=stuck-or-idle` can swallow the
ping (the 2 Dec 2026 silent-idle gap: the hourly check-in saw a still-fresh job log while
`factory-job.sh` was exiting, then the queue sat idle with cards waiting and no webhook).

1. `inbox/state/queue.json` has a card that is not merged or superseded.
2. No `factory-job.sh`, `factory-run-round.sh`, `strands_session.py`, `hermes chat`, `hermes-coder`
   or `agy` process is running. If `pgrep` fails, the watchdog stays quiet (fails closed).
3. The newest activity is more than 15 minutes old. Activity means a `jobs/*.started`,
   `jobs/*.rN.status` or `jobs/*.merged` mtime, or the newest merge commit on main.
4. At least one queued card is eligible, or blocked for a concrete reason.

The summary names the real queue head and the measured idle time. Tests must mock the webhook
(or pass a temp env file); under pytest the helper refuses to post to the live
`~/.hermes/secrets/grokbot-webhook.env`.

The summary looks like this:

```
factory queue idle for 45 min (nothing running); queue head factory-67-x: phantom dependency token card-64 (no tasks/card-64.md and not merged); factory-68-y: eligible to start but not started
```

It names the queue head first and then up to three more cards. Possible reasons:

- `eligible to start but not started`
- `held (.hold marker)`
- `blocked (.failed marker)`
- `phantom dependency token X`
- `held dependency X (.hold marker)`
- `unmet dependency X (<state>)`
- `dependency X has a .merged marker but no merge commit on main`
- `dependency X is superseded`
- `sequential: waiting on X (<state>)`
- `stale fj- wrapper ...`
- `start marker jobs/<card>.started present but no round status`
- `round cap reached (rN of cap C)`
- `round status says building (rN) but no factory process is running`
- `<state>: <description>`

The autonomy policy pings this summary as `queue_stalled` (`docs/autonomy-policy.md`). The inbox's
own `queue stalled: ...` ack is still suppressed.

**Dedupe:** one ping per idle episode. The marker `jobs/.idle-watchdog.json` stores the activity
time the ping was sent for. The marker is cleared in three cases, after which the next idle episode
can ping again:

- the queue empties;
- a factory process is seen running;
- any newer activity appears, including a new round of the same card or a merge.

The watchdog never starts, kills or edits a card. It never writes markers other than its own, and
it never touches the board DB or flags.

Check it by hand with `python -m factory.kanban.idle_watchdog`. It prints the summary only when it
pings. Rollback: cancel the Hermes cron `factory-idle-watchdog`, then delete
`~/.hermes/scripts/factory-idle-watchdog.sh` and `jobs/.idle-watchdog.json`.

## Dependency auditor (factory-76)

Every orchestrator tick also runs `factory/queue/dep_audit.py` (not a separate cron), just before it picks the
next eligible card. It builds on the factory-72 signal (`held_dep_eligibility.classify_dep`). For every card in
`queue.json` / `waiting.json`, and every card with a `.hold` marker, it finds these problems:

| kind | meaning |
| :-- | :-- |
| `phantom` | the token has no `tasks/<token>.md` and is not merged |
| `alias_merged` | prose shorthand such as `card-64` whose real card (`factory-64-*`) is already merged (the 67 case) |
| `held` / `failed` / `stalled` | the dependency has a `.hold` marker / an active `.failed` marker / a stuck, empty-round or board-held round |
| `orphan` | the dependency is unmerged and is not queued or running, so nothing will ever build it |
| `superseded` | the dependency is superseded, not merged |
| `merged_unrecognized` | the dependency has a `.merged`/`.done` marker but no merge commit naming it on main, and the merged set in use is git-only (since factory-96 the tick's merged set also counts `direct/` PR merges that name the card, `jobs/<card>.merged` and `tasks/<card>.done`, so the 46d case no longer blocks the tick; this kind only fires for callers that pass a git-only set) |
| `cycle` | the cards depend on each other (the 58 <-> 59 case) |

It also flags **stale holds**: a hold placed by an inbox decision that a *later* accepted decision released (from
`inbox/state/inbox.log`). It proposes a queue order with in-flight cards first, then dependencies before their
dependents (otherwise the queue order is kept). Everything is written to `jobs/dep-audit.json`.

What happens next depends on the `dep_auditor` flag (`off`|`shadow`|`on`). It is deliberately not in
`config/factory-flags.yaml` yet, and a missing key reads as `off`. Adding it, with the maintainer's approval, also means
updating the docs flags table and the breaker config hash, as with any new flag:

* `off` (today): only the read-only audit above. There is no LLM call and nothing is edited.
* `shadow`: the Hermes LLM pass also judges "is this dependency truly needed?". It reads the card's text and
  can read the repo (read-only `claude -p` tools in the repo). Verdicts are cached per card text in
  `jobs/dep-audit-verdicts.json`, with at most 2 calls per tick. The planned actions go to `jobs/dep-audit.json`,
  and nothing is changed. The judge is a cloud model, so:
  * a finding on a **Data class: P** card, or on a dependency that is class P, is never sent to it unless that task
    file has a `Cloud coding override: the maintainer …` line. It becomes a `needs-action` blocker ("decide by hand")
    instead;
  * the judge is skipped (the finding stays `pending_judgment`, nothing cached) while the kill switch is on or
    the Claude circuit breaker is open or half-open, the same gates the other cloud paths use.
* `on`: the planned actions are applied, at most 3 changes per tick:
  * **Not needed**: the task file is backed up to `~/.hermes/backups/dep-audit/<card>.md.<ts>` and only that
    token is removed from the header `Depends` line. The reason is logged. Rollback is the one `cp` command
    printed in the report. `alias_merged` tokens are dropped without an LLM call.
  * **Needed and held**: a `release` decision file is dropped into this inbox (validated first, the same as
    `factory-inbox.sh submit`). This only happens for holds that an inbox decision placed. A hold whose text, or
    whose originating decision's note, mentions spend, cloud_cell, chotu, security or card sizing is never
    released unless a `handoffs/approvals/<card>*` file has an `approved_by:` line and a structured
    `categories: [spend, security]` (or `approves: all`) line naming every category. Free text such as
    "approved_by: the maintainer, all tests green" approves nothing. A hold placed by an inbox decision whose hold text
    and decision note (including a processed copy renamed `<name>.<n>` on a name clash) name none of those
    categories is treated as **releasable**; put the reason in the decision's `note:` if a hold must stay put.
  * **Needed and failed/stalled**: a `fix_round` request for round N+1 goes to `handoffs/requests/`, but only
    when N+1 is within the card's `Round cap:`. The auditor never raises caps itself; a card at its cap gets a blocker, and the factory-80 auto cap policy (`docs/auto-cap-raise.md`) raises it or holds it for re-scope.
    The request's `engine` comes from the dependency's `Engine allowlist:` (claude first, then strands; no
    allowlist means claude). A class P dependency without a cloud override, or one that allows neither engine,
    gets a blocker instead, because `fix_round` requests only offer cloud reviewers. A dependency held on the
    board (`board-held`) gets a blocker asking for it to be moved back to Ready.
  * **Anything else** (phantom, superseded, orphan, a needed cycle, a protected or hand-written hold): one
    `needs-action` blocker report per problem.
  * `queue.json` is re-sequenced to the proposed order, under the inbox lock.
  * When something changed, a report is written to `~/.hermes/handoffs/reports/<ts>-dep-audit.md` and one line
    is appended to `~/.hermes/skills/software-factory/software-factory-ops/references/lessons-learned.md`
    (`factory-report.sh factory-dep-auditor dep-audit …`).

Hard limits in every mode: a card in flight (building, running, in review, or with an `fj-` cron) is never edited
and never gets a fix round, and a running round is never interrupted. The auditor never flips a flag, never raises
a cap, never edits `factory-job.sh`, and never deletes a hold (the inbox moves holds to `tasks/hold-backup/`). The
whole audit is wrapped so that an error cannot break the tick. Rollback: set `dep_auditor: off` (or remove the key). Restore
any edited card with the `cp` line from its report.

## `ops/hermes/factory-inbox.sh`

```
factory-inbox.sh validate <file>   # schema + card check, prints "valid" or "invalid: <reason>" (rc 1)
factory-inbox.sh submit <file>     # validate, then copy atomically into the inbox as <ts>-<name>
factory-inbox.sh process           # process now instead of waiting for the tick (sends acks)
factory-inbox.sh status            # waiting files, the queue, sequential cards still waiting, and the run line
```

It runs `python -m factory.inbox` with `~/.venvs/factory/bin/python` (override with `PY=`). This
card does not add it to `ops/install.sh`, so run it from the repo
(`~/code/local-llm-software-factory/ops/hermes/factory-inbox.sh`) or copy it to `~/.hermes/bin/`.

## Undo

- Released hold: move `tasks/hold-backup/<card>.hold.<ts>` back to `tasks/<card>.hold`, or send a
  `hold:` decision.
- Queue: send `hold:` or `priority:` decisions. You can also edit `inbox/state/queue.json` by
  hand; `{"cards": []}` clears it.
- Turning the feature off: `kanban_orchestrator=off` stops the tick, and with it inbox processing.
