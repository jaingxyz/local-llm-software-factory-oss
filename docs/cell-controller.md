# Cell Controller — Shadow Hook

## Overview

As of the 2026-11-24 factory-65 cutover the live `controller` flag is `rust`
(rollback: `controller: rust-shadow` or `launchd`).  The **dispatcher
slot-decision shadow hook** (`factory/kanban/shadow_hook.py`) still records
every Python `tick()` slot decision to a JSONL log in both `rust-shadow` and
`rust` modes so `divergence_report` keeps working.  In `rust-shadow` the hook is
a **read-only mirror** and never changes the dispatcher's behaviour.  In `rust`
the Rust slot gate is the live pre-`start_round` gate (see *Live Rust slot
gate*).

## JSONL Schema

One JSON object per line in `state/controller/shadow.jsonl`::

    {
      "tick_id": <int>,
      "slots_total": <int>,
      "slots_used": <int>,
      "slots_free": <int>,
      "next_card": "<card id or null>",
      "status": "<decision status string>",
      "reason": "<decision reason string>",
      "inputs_hash": "<sha256 hex of canonical input snapshot>",
      "breaker_states": {"<engine>": "<breaker state>"},
      "burst_status": "<refuse: reason>"
    }

### Field descriptions

| Field          | Type   | Description                                                        |
|----------------|--------|--------------------------------------------------------------------|
| `tick_id`      | int    | Line count of log + 1 (see *tick_id: known limitation*).           |
| `slots_total`  | int    | Total slots available (fixed at 1 for single-agent).               |
| `slots_used`   | int    | Other `fj-*` crons, or ≥1 if a local agent is running (see below). |
| `slots_free`   | int    | `slots_total - slots_used` (can be 0 or negative).                 |
| `next_card`    | str\|null | Selected next card ID, or `null` when idle/error.               |
| `status`       | str    | Decision status: `started`, `idle`, `held`, `error`, `fallback`,   |
|                |        | `recovered`, `running`, `disabled`.                                |
| `reason`       | str    | Human-readable reason for the decision.                            |
| `inputs_hash`  | str    | SHA-256 hex of the canonical input snapshot (flags + state).       |
| `breaker_states` | object | Engine → breaker state, read-only mirror (see *Breaker state mirror*). |
| `burst_status` | str | Rust rows only: burst decision, for observability (see *Burst stub*). |

## Input Inventory

### Accepted file formats

- **queue.json**: `{"cards":[{"card":"...","after":"...","order":"...","rebase_to":"...","source":"...","ts":"..."},...]}` (legacy `id` key also accepted via serde alias).
- **waiting.json**: `{"<card>":{"after":"...","after_state":"..."},...}` (legacy `{"cards":[...]}` form also tolerated).
- Missing, empty or invalid files are a clean no-op; unknown extra fields and malformed individual entries are ignored.
- **Eligibility** (factory-96): the Rust start pick is the dispatcher's start pick; see *Start pick parity* below.  `waiting.json` is an output of the Python tick and is not read for the pick (only hashed).

Every input the dispatcher reads when deciding what occupies the single local
slot.  Refs are `orchestrator.py:<line>` (= `factory/kanban/orchestrator.py`
after the 42b patch) unless another file is named.  `tick()` takes every
path/runner as a parameter, so tests can inject them.

### Config

| # | Input | Where | Notes |
|---|-------|-------|-------|
| C1 | `kanban_orchestrator` flag | `orchestrator.py:410` → `config/factory-flags.yaml:33` | off → `disabled` return (`:417`) |
| C2 | `controller` flag | `factory/flags.py:60` (`get_controller_mode`) → `config/factory-flags.yaml:29` | gates this hook only; no dispatcher effect |
| C3 | `auto_stall_recovery` flag | `orchestrator.py:612` → `config/factory-flags.yaml:32` | enables the auto-recovery path |
| C4 | `tasks_dir` / `jobs_dir` / `scripts_dir` defaults | `orchestrator.py:418-420` | `~/.hermes/handoffs/{tasks,jobs}`, `~/.hermes/scripts` |
| C5 | `changes_requested_timeout_s` | `tick()` arg, used at `orchestrator.py:824-825` | default 300 s |
| C6 | `repos.yaml` (via `repos_yaml_path`) | `orchestrator.py:929-936` (`choose_engine`) | engine choice only, not slot occupancy |

### Live state read every tick

| # | Input | Where | Notes |
|---|-------|-------|-------|
| S1 | inbox decision files | `orchestrator.py:427-429` (`process_inbox`) | applied before card state is derived |
| S2 | active cron names | `orchestrator.py:435` (`get_active_cron_names`, def `:168`) | `None` → fail closed, `error` return (`:443`) |
| S3 | merged cards | `get_merged_cards_from_git` (`cards.py`): `git log --merges main` (`card/` merges and `direct/` merges that name the card) plus `jobs/<card>.merged` / `tasks/<card>.done` (factory-96) | an override still adds the markers |
| S4 | board tasks + initial statuses | `orchestrator.py:451`, `:453-455` | |
| S5 | card spec files `factory-*.md` | `orchestrator.py:458-463` | `.claude-review.md` excluded |
| S6 | card metadata (`Order`, deps, data class, allowlist) | `orchestrator.py:469` (`load_card_metadata`, `factory/kanban/cards.py:161`) | |
| S7 | stale `.failed` markers | `orchestrator.py:473` (`clear_stale_failed_marker`, `cards.py:316`) | |
| S8 | derived card state `(state_key, desc, rn, eng)` | `orchestrator.py:485` (`derive_card_state`, `cards.py:332`) | reads `jobs/<c>.r<N>.status`, `.failed`, merges |
| S9 | board column preservation (`todo`, `blocked`+`.failed`) | `orchestrator.py:504-509` | |

### Fallback / auto-recovery path (`orchestrator.py:528-852`)

Can return before ready-card selection with `fallback` (`:665`) or
`recovered` (`:764`); both emit a shadow record.

| # | Input | Where |
|---|-------|-------|
| F1 | `already_blocked` (initial `blocked` + `tasks/<c>.failed`) | `orchestrator.py:531-533` |
| F2 | round status file `jobs/<c>.r<rn>.status` | `orchestrator.py:613-620` |
| F3 | next round already queued | `orchestrator.py:622` (`coder_fallback.is_round_queued`) |
| F4 | coder-fallback trigger: `eng == claude`, OOM round, headroom abort | `orchestrator.py:629-630` |
| F5 | other `fj-` cron / local agent (lazy) | `orchestrator.py:631`, `:636` |
| F6 | `coder_fallback.decide` plan (`defer`/apply/`needs-action`/`blocked`) | `orchestrator.py:632-639`, `:641`, `:666` |
| F7 | retry cap | `orchestrator.py:686` (`auto_recovery.check_retry_cap`) |
| F8 | `auto_recovery.decide` plan + already-launched check | `orchestrator.py:714`, `:724` |
| F9 | slot test for auto-recovery: `is_local_agent_running()` / other `fj-` cron | `orchestrator.py:725-726` |
| F10 | changes-requested next-round evidence (cron, wrapper script, status file) + timeout | `orchestrator.py:813-852` |

### Ready-card selection and the slot test

| # | Input | Where |
|---|-------|-------|
| R1 | only `queued` cards are candidates | `orchestrator.py:856-859` |
| R2 | card already has an `fj-<card>-` cron | `orchestrator.py:862` |
| R3 | eligibility: `.hold`, `.failed`, board column, merged, deps, wrapper/state | `orchestrator.py:865-868` (`is_card_eligible`, `cards.py:222`) |
| R4 | ordering by `Order` then card id | `orchestrator.py:871` |
| R5 | inbox queue order / sequential gating | `orchestrator.py:874-879` (`inbox_hook.order_eligible`) |
| R6 | no eligible card → `idle` (+ batch-finished flag, or a `queue blocked` needs-action when an inbox-queued card is blocked: factory-72) | `orchestrator.py:882-905` |
| R7 | next card | `orchestrator.py:907` (`eligible_cards[0]`) |
| R8 | **slot test** (non-rust modes): other `fj-` cron | `orchestrator.py:949` |
| R9 | **slot test** (non-rust modes): `is_local_agent_running()` (pgrep/ps, fails closed; probed once per tick at `:912`) | `orchestrator.py:950` (def `:83`) → `running` return (`:960`) |
| R10 | **Rust slot gate** (factory-44b, controller=`rust` only): replaces R8/R9.  Calls the Rust binary; defers when `slots_free <= 0`, status is `disabled`/`error…`, or the binary is missing/fails (fail closed) | `orchestrator.py:914-945` (`rust_slot.check_slot`, `slot_is_free`) |
| R11 | engine choice (data class, allowlist, strands health, repos.yaml) | `orchestrator.py:962-974` |
| R12 | card sizing review | `orchestrator.py:976-988` → `held` return |
| R13 | `start_round` success | `orchestrator.py:990-1007` → `error` or `started` (`:1046`) |

## Slot Counting

The dispatcher's slot test is `is_local_agent_running() or has_other_cron`
(`orchestrator.py:910-912`), where `has_other_cron` means any `fj-*` cron other
than the next card's own.  The hook mirrors it:

* `slots_used` = number of `fj-*` crons, excluding `fj-<next_card>-*`;
* if the dispatcher found a running local agent (`agent_running=True`, passed
  only on the `running` path, the one place `tick()` evaluates it for the next
  card), `slots_used` is at least 1.  It is not added on top, because the agent
  is normally that cron's own process.

`slots_free = slots_total - slots_used` goes negative when several `fj-*`
crons are live at once (over-subscription).  The Rust binary computes
`slots_free` as a signed number (can be negative); the dispatcher gates on
``slots_free <= 0`` (fail-closed).

## Live Rust slot gate (factory-44b)

When controller=`rust`, the Rust binary is the **sole** pre-`start_round` slot
gate: `tick()` runs `factory-cell-controller --dry-run` (path override:
`CELL_CONTROLLER_BIN`) with the active crons, agent probe and inbox queue, and
skips the Python slot test (R8/R9).  It runs before the sizing review.

* **Fail closed:** a missing binary, non-zero exit, bad JSON, timeout,
  `slots_free <= 0`, or a `disabled`/`error…` status all defer the tick (no
  `start_round`).
* Python keeps inbox, fallback, recovery, engine choice, sizing and
  `start_round`.
* **Rollback:** set `controller: rust-shadow` (Rust observes only, Python slot
  test is authoritative again) or `controller: launchd` (no Rust gate or Rust shadow writes) in
  `config/factory-flags.yaml`.  No restart is needed; the next tick re-reads
  the flag.

## Live Rust next_card authority (factory-45a)

When controller=`rust`, the card Rust selects is the card started.  `tick()`
sends no `--next-card` (the binary would echo it) and passes the inbox
`queue.json`/`waiting.json`, so `select_next_card` decides.  A pick that differs
from the dispatcher's `eligible_cards[0]` is logged to stderr as a divergence.

* **Fail closed:** no `start_round` when Rust returns no card, or a card outside
  `eligible_cards` (Python keeps that veto).  The tick defers as `idle` (no
  Rust pick), `running` (the pick is in flight) or `error` (anything else).
* **Same pick** (factory-96): `tick()` passes `--jobs-dir`, `--scripts-dir` and
  its own merged set (`--merged-cards`), and Rust runs the same selection (see
  *Start pick parity*), so the two picks only differ on what Rust cannot see:
  the board column (`todo` / `blocked`, claim-lane Ready).  Task files with no
  queue entry are candidates after the queue cards, as in Python.  If Python
  finds no eligible card the tick returns idle without consulting Rust.
* **Rollback:** set `controller: rust-shadow`.  Python's `eligible_cards[0]` and
  slot test are authoritative again from the next tick; Rust is compare-only.

## Breaker state mirror (factory-45c)

The breaker stays in Python: `factory/breaker/` owns every write, and routing
and pause/resume notifications are unchanged.  The controller only reports what
it sees, as the first step of moving breaker state under S7.

* **Source:** `state/engine_health.json`, or `--engine-health PATH`.  Missing,
  empty or invalid = `{}`.  A record with no `state` is `closed`, as in
  `Breaker.get_state`; any other bad record is skipped with a warning.
* **Rust:** `breaker_states` (engine → state, sorted by engine) is always in the
  tick JSON and the shadow row, and is part of `inputs_hash`.  No slot, card or
  budget decision reads it.
* **Python:** `shadow_hook` writes the same field from the same file on its own
  rows.  It is not added to the Python `inputs_hash`.
* **`rust_slot`:** the file lives in the repo, not the inbox, so `inbox_dir` does
  not move it and `tick()` uses the binary's default.  Isolated callers pass
  `engine_health_path` (sent as `--engine-health`).  The helpers ignore the
  field in the result.
* **`divergence_report`:** see *Divergence report*.  A mismatch is not a
  divergence, because the two writers read the file at different moments.
* **Rollback:** ignore the field.  Nothing reads it for a decision, so there is
  no flag to change and no data to clean up.

## tick_id: known limitation

`tick_id` is the log's line count + 1.  It re-reads the whole file every tick,
it is not safe with more than one writer, and it restarts at 1 if the log is
rotated or deleted.  That is acceptable for one launchd-driven dispatcher in
shadow mode.  A Rust consumer that needs a stable key should use
`(tick_id, inputs_hash)` and not assume global uniqueness.

## Output Path

Records are written to `state/controller/shadow.jsonl` (relative to `REPO_ROOT`),
independent of the learning-log `state_dir`.  The directory is git-ignored
(runtime output).

## Gating

The Python shadow hook (`factory/kanban/shadow_hook.py`) appends a JSONL
record when the controller flag is `rust-shadow`, `rust`, or `on` (which
maps to `rust`); it is a no-op for `launchd` and `off`.  The Rust binary
appends in both `rust-shadow` and `rust` modes, so the two gates are now
identical in `rust` mode.

## Safety

The whole hook body, including the flag gate, is wrapped in a fail-safe
`try/except`.  Any error (flag parsing, permissions, read-only filesystem,
serialization) is silently ignored.
The dispatcher's outcome is never affected.

## Rust controller core (factory-42c, 44a)

`controller/` builds `factory-cell-controller`, a read-only Rust mirror of the
slot math (`cargo test` in `controller/`).  It reads `state/queue.json`,
`state/waiting.json`, `state/tasks/` (`factory-*.md` specs, `*.hold`,
`*.failed`, `*.done`), optional `--jobs-dir` markers and `--scripts-dir`
wrappers, `git log --merges main` in `--repo-root` (or `--merged-cards`),
`config/factory-flags.yaml`,
`config/cost-caps.yaml` and `state/engine_health.json` (missing/empty = clean
no-op, except that the budget gate below refuses paid engines) and never writes anything the dispatcher
reads.  Card 44a enables `rust` mode (maps `on` →
`rust`), so the binary appends to `shadow.jsonl` when the flag is `on` or
`rust`.

* **Gating** differs from the Python hook: the Rust binary appends to
  `shadow.jsonl` in both `rust-shadow` and `rust` modes (`--dry-run`
  suppresses the write).  In `launchd` mode the result is printed without
  recording.
* **Rows** use the schema above plus `"writer": "rust"`, so Rust rows can be
  told apart from Python rows (which have no `writer` key) in the shared log.
* **`inputs_hash`** is SHA-256 of a Rust-side canonical snapshot (compact
  JSON, sorted keys: active crons, agent_running, breaker_states, caps,
  controller, flags, hold ids, next_card, queue card names in order, reason, status, waiting
  ids, writer).  Since 42c1 the queue part is card names only (previously
  `[id, state]` pairs), so `inputs_hash` differs from pre-42c1 rows for
  identical inputs, and since 45c `breaker_states` is included, so it differs
  from pre-45c rows too, even with an empty map.  It is *not* byte-compatible with the Python snapshot, which
  covers merged cards and derived card states the Rust core does not see;
  pair Rust and Python rows by `tick_id`, not by hash.
* **Eligibility** (factory-95, factory-96): the start pick equals the Python
  tick's; see *Start pick parity*.  `specs`, `failed`, `jobs_started`, `merged`
  and `wrappers` are part of `inputs_hash`.
* **Slots:** an active `fj-` cron for another card or `--agent-running true`
  makes `slots_used >= 1`, `slots_free <= 0`; the status is then `running`
  (or `idle` with no pick), never `started`.  The Python idle shadow row now
  passes `agent_running` too (when it records), so both writers count a
  running factory-job the same way.
* **Status** is taken from `--status` when given, otherwise derived:
  `disabled` (`kanban_orchestrator: off`), `idle` (no ready card that is not
  held/waiting), `running` (card selected, `slots_free <= 0`) or `started`
  (card selected, slot free — the decision only; nothing is started).  The
  budget gate can turn `started` into `budget`.
* **Budget gate** (factory-45b) enforces `max_paid_usd` from
  [`config/cost-caps.yaml`](../config/cost-caps.yaml).  An engine outside
  `LOCAL_ROUTES` (`factory/s0/killswitch.py`) needs both `per_card` and
  `per_day` above `$0`, otherwise the status is `budget` and the reason names
  the cap.  A missing, empty or unreadable caps file counts as `$0`, so paid
  engines are refused and local engines are unaffected.  Spend is not tracked:
  any cap above `$0` allows every paid start.
  In `rust` mode the dispatcher calls the binary twice: `--select-only` for the
  pick, then `--next-card` and `--engine` once the engine is known.  Without `--engine` (and without `--select-only`), the primary engine is
  read from the card's task file (`Engine: <primary> (fallback: <any>).`); only
  a missing or unknown primary is blocked. A call with neither `--engine` nor
  `--select-only` and no task-file engine is blocked in `rust` mode. Other
  modes only gate an explicit `--engine`.  On `budget` the tick defers without starting
  and writes `tasks/<card>.hold`, so the cards behind it keep moving, and sends
  one `needs-action` report.  The hold is never auto-released.

## Start pick parity (factory-96)

The card Rust would start is the card the Python tick would start, not only
the same ready set.  One selection, two implementations:

* **Python:** `factory/kanban/start_pick.py` (`eligible_cards`, used by
  `tick()`, then `inbox.processor.order_by_queue`, the side-effect-free core of
  `order_eligible`).  `start_pick.start_pick(...)` returns the pick and the ready
  set without writing anything.
* **Rust:** `controller/src/eligibility.rs` (header parser, merged set) and
  `slot_math.rs` (`eligible_cards`, `order_by_queue`, `select_next_card`).

The rules, in order:

1. Candidates are `tasks/factory-*.md` cards (not `*.claude-review.md`).  A
   queue entry with no spec is never picked; a spec with no queue entry is a
   candidate after the queue cards.
2. Out: `# SUPERSEDED` first line; merged (`is_dep_merged` against the merged
   set, so `factory-90` and `factory-90-hermes-builder-reliability` match each
   other); `tasks/<card>.hold`; `tasks/<card>.failed`; `jobs/<card>.r<N>.status`,
   `.started` or `.state`; an active `fj-<card>-*` cron; a leftover
   `scripts/fj-<card>-*-r1.sh` wrapper; any unmerged `Depends` token
   (`parse_card_metadata`: `Depends`, `Depends on`, `Dependencies`,
   `DEPENDENCY`, `Chain after`, `HELD until`, `Run(s) (only) after`, in the first
   30 header lines, up to `Build` / `Acceptance` / `Files` / `Source to read`).
3. Sort by `(Order, card)`: `Order: N` in the header, else the first number in
   the card name.
4. Inbox queue: queue cards first in queue order, the rest after in step-3
   order.  A queue card whose `after` is not *done* (merged or superseded)
   waits; a held, failed, in-flight, unknown or misspelled `after` is not done
   (#139 MINOR: Rust used to treat an `after` missing from the queue as done).

**Merged set.**  `get_merged_cards_from_git(repo, jobs_dir=, tasks_dir=)` and
its Rust twin (`git -C <repo-root> log --merges --format=%x1e%s%n%b main`)
count a card as merged when:

* a `Merge pull request #N from <user>/card/<card>` or `Merge branch
  'card/<card>'` merge is on main (as before);
* a non-`card/` PR merge (e.g. `direct/...`) names it: the branch's last path
  segment is a `factory-...` card id, the PR title (first body line) starts with
  `direct: factory-<id>` (the `direct:` prefix is required, so a title like
  `factory-56a follow-up: ...` does not mark 56a merged), or a body line reads
  `Card: factory-<id>`.  Prose (`replaces factory-88`) does not count.  #124 (`direct/hermes-builder-reliability`,
  title `direct: factory-90 Hermes builder profile ...`) yields `factory-90`,
  which satisfies `Depends: factory-90-hermes-builder-reliability`;
* `jobs/<card>.merged` or `tasks/<card>.done` exists.

**Rust CLI.**  `--tasks-dir` (specs and markers), `--jobs-dir`,
`--scripts-dir` (r1 wrappers), `--merged-cards JSON` (use this set instead of
reading git; markers still count), `--merge-ref REF` (default `main`).  Without
`--merged-cards` the binary reads git in `--repo-root`; a failed `git log`
gives an empty git part.  `rust_slot.check_slot` sends the tick's own merged set.

**Not visible to Rust:** the Hermes board column (`todo` / `blocked` and the
claim lane's Ready-only rule).  Everything else above must match; the hermetic
`tests/test_start_pick_parity.py` checks the pick on each rule (tonight's
56b-after-held-56a and held-65-heads-66/46e/47b/54 shapes, `Depends`,
`# SUPERSEDED`, r1 wrappers, `.started` / `.r1.status`, `.failed`, `.hold`,
merged, active cron, typo `after`, factory-91 after the #124 `direct/` merge)
and a header-parsing corpus.

## Divergence report (factory-42d)

`factory/kanban/divergence_report.py` compares Python and Rust decisions in
the shadow log.  It is read-only.

    python -m factory.kanban.divergence_report                 # state/controller/shadow.jsonl
    python -m factory.kanban.divergence_report --shadow PATH --json
    python -m factory.kanban.divergence_report --python PY.jsonl --rust RS.jsonl

* **Pairing.** In one shared log, rows are walked in file order and each Rust
  row (`"writer": "rust"`) pairs with the latest unpaired Python row before
  it.  Both writers derive `tick_id` from the log's line count, so tick ids
  never match across writers; order is the key.  With two separate logs,
  rows pair by position.  Leftovers are counted as `unpaired_python` /
  `unpaired_rust`.
* **Decision** = `slots_total`, `slots_used`, `slots_free`, `next_card`,
  `status`.  `reason` (free text) and `inputs_hash` (not byte-compatible
  across writers, see above) are not compared.
* **Output.** Pair count, agreement rate (`n/a` with no pairs) and, for each
  divergence, both tick ids, the differing fields, both decisions and both
  inputs hashes.
* **Breaker mirror.** `breaker_states` is the latest paired Rust row's map.
  `breaker_mismatches` lists pairs whose maps differ; rows without the field
  (pre-45c) are skipped.  Neither affects the agreement rate.

The pure Python slot function is `shadow_hook.compute_slots(active_crons,
next_card, agent_running)`; `write_shadow_record` uses it, and the Rust core's
`count_slots_used` mirrors it.

## Parity tests and RSS benchmark

`tests/test_cell_controller_parity.py` builds the binary once per session
(`cargo build --release`, target dir under `$TMPDIR`, never in the repo) and
works only in tmp scratch roots.  Tests that need the binary skip when
`cargo` is not on `PATH`.

* **Parity**: shared fixtures (crons, agent running, next card, status) are
  fed to `compute_slots` and to the binary (`--dry-run`); slots, next card
  and status must match.  A second test writes both rows for each fixture
  into one shared log (Python through the real 42b hook, redirected to the
  scratch root) and asserts a 100% agreement rate in the report.  It then
  forces a divergence (Rust sees an extra `fj-` cron) and asserts that
  divergence shows up with both decisions and both inputs hashes.
* **RSS**: runs the binary under `/usr/bin/time -l` against a large fixture
  (5000 queue cards, 500 waiting, 500 holds, 200 crons) and fails if the
  maximum resident set size is 50 MB or more.  macOS only (BSD `time`
  reports bytes); skipped elsewhere.  Measured about 4.9 MB on that fixture.

## Live parity check (factory-42c2)

`python -m factory.kanban.controller_parity --live [--hermes-home PATH] [--repo-root PATH]` compares the Python start pick and ready set (`start_pick.ready_set`, side-effect free) with the Rust ones (`--dry-run`, temp shadow path, a temp copy of `tasks/`, drained via temp holds), and prints `MATCH (start pick: <card>; N ready: ...)` or the differing start pick and card names; exit 0 match, 1 divergence, 2 error (e.g. no cargo).  Each side computes its own merged set from `--repo-root` (git) plus the `.merged` / `.done` markers, so the Rust merge parsing is compared too.  Live crons and the board column are not modelled.  Read-only: no state file is written and the controller flag is never changed.  Use it as the factory-65 cutover check: start picks must match.

## Install (factory-42e)

`ops/controller/install.sh [--dry-run]` installs the Rust controller as a
LaunchAgent in shadow mode:

1. Builds the release binary (`cargo build --release` in `controller/`) when
   it is missing or older than its sources.
2. Copies it to `~/.hermes/bin/factory-cell-controller`.
3. On the first install only, records the pre-install state of
   `~/Library/LaunchAgents/com.example.factory-cell-controller.plist`: if a
   plist exists it is backed up to `~/factory-backs/<ts>-controller/`.
4. Writes the plist (never loads it; Card 42e is dry-run only).  An unchanged
   plist is left alone.
5. On the first install only, writes the marker
   `~/.hermes/.cell-controller-installed`:

       installed_at=<ts>
       pre_install=none            # or the backup path from step 3

Re-running install with the marker present makes no new backup and keeps the
marker, so the recorded pre-install state always describes the machine before
the first install.

The plist runs the factory-95 wrapper (no `bash -c`):

    <FACTORY_PYTHON> -m factory.kanban.controller_tick \
        --binary ~/.hermes/bin/factory-cell-controller -- \
        --repo-root <repo> --flags ... --shadow ... \
        --queue ~/.hermes/handoffs/inbox/state/queue.json \
        --waiting ~/.hermes/handoffs/inbox/state/waiting.json \
        --tasks-dir ~/.hermes/handoffs/tasks --jobs-dir ~/.hermes/handoffs/jobs \
        --scripts-dir ~/.hermes/scripts

with `WorkingDirectory`/`PYTHONPATH`/`--repo-root` set to the repo root derived
from the script's own location (`pwd -P`, never `$PWD`) and `~/.local/bin` on
`PATH` for `hermes`.  The merged set comes from `git log --merges main` in that
repo root.  A static plist cannot pin live values, so each tick the wrapper
runs the dispatcher's own probes (`factory/kanban/probes.py`:
`get_active_cron_names`, `is_local_agent_running`; stdlib only, so the wrapper
no longer imports the whole orchestrator) and runs the binary with
`--select-only`, `--active-crons <json>` and `--agent-running true|false` added.  A failed
`hermes cron list` fails closed (`--active-crons []`, `--agent-running true`).
A caller passing either flag itself is refused.  The wrapper starts nothing:
in `rust-shadow` the agent only records a row.

**RSS accounting** (factory-96): the binary runs as a child of the wrapper,
not via `exec` (an exec'd process keeps the launcher's peak RSS).  After it
exits the wrapper logs `controller_tick: rust rc=<rc> maxrss_bytes=<n>` to
stderr (the agent log), from `wait4` on that child only, so the number is the
Rust binary's, not the Python launcher's or the probes'.  The wrapper exits
with the binary's exit code.

It runs with `StartInterval=60` and `KeepAlive=false` so launchd runs it once
per minute without a tight loop.  Log output goes to
`~/Library/Logs/factory-cell-controller.log` via `StandardOutPath` /
`StandardErrorPath`.

`--dry-run` prints the build step, the binary copy, the rendered plist (with a
diff against any existing one) and the backup/marker plan without writing
anything.  It does not run `cargo build`.

Since factory-95 a real install:

* refuses (exit 3) while a factory-job / local agent is running (same `pgrep`
  pattern as `is_local_agent_running`), so the binary and plist are never
  swapped under a live job;
* backs up the installed binary and plist it replaces, when they change, to
  `~/.hermes/backups/<ts>-cell-controller/` (md5 printed);
* with `--reload`, reloads an agent that is already loaded (`launchctl
  bootout` + `bootstrap`) so launchd picks up the new arguments.  An unloaded
  agent is never loaded.  Without `--reload` launchd is not touched.

Since factory-96 a real install also:

* refuses (exit 4) from a git worktree (`git-dir` != `git-common-dir`) or from
  outside a git checkout, so the plist never points at a card worktree.
  `--dry-run` prints a note instead.  `CELL_CONTROLLER_ALLOW_WORKTREE=1` skips
  the check (tests only);
* rebuilds the release binary (`cargo build --release`) when any of
  `controller/src/`, `Cargo.toml`, `Cargo.lock` is newer than it.  Before, an
  executable binary was reused even when stale (`install.sh --reload` on
  2026-11-24 installed a pre-#139 binary).  A prebuilt `CELL_CONTROLLER_BIN` is
  used as given.

## Rollback (factory-42e)

`ops/controller/rollback.sh [--dry-run] [--no-set-flag]` reverses an install:

1. Unloads the agent from launchd (if loaded) via `launchctl bootout`.
2. Puts the plist back to its recorded pre-install state: restores the backup
   named in the marker, or removes the plist when the marker says
   `pre_install=none` (or there is no marker).  Other backups in
   `~/factory-backs/` are ignored.
3. Removes the binary from `~/.hermes/bin/`.
4. Removes the marker, so a later install records a fresh pre-install state.
5. Sets `controller: launchd` in `config/factory-flags.yaml`, replacing only
   the value so the trailing `# S7 ...` comment is kept.  `--no-set-flag`
   skips this.

`--dry-run` prints what would be done and changes nothing.

Test overrides (environment): `LAUNCH_AGENTS_DIR` (plist directory),
`CELL_CONTROLLER_BIN` (prebuilt binary for install), `FACTORY_FLAGS_FILE`
(flags file for rollback), `LAUNCHCTL` (launchctl binary), `PGREP` (install's
idle probe) and `FACTORY_PYTHON` (wrapper python in the plist).
`tests/test_controller_tick.py` runs the rendered plist's `ProgramArguments`
end to end against stub `hermes`/`pgrep`/binary and checks both flags arrive.
`tests/test_controller_install_rollback.py` uses them with a temp `HOME` to
check both dry runs and full install/install/rollback round trips without
touching the real machine.

## Flag values

The `controller` flag in `config/factory-flags.yaml`:

| Value | Behaviour |
|-------|-----------|
| `launchd` | Default.  The Python shadow hook writes nothing.  The installed Rust agent is not loaded in Card 42e. |
| `rust-shadow` | The Python shadow hook appends a JSONL record per tick; the Rust binary also appends (with `"writer": "rust"`). |
| `rust` | The Rust binary appends to `shadow.jsonl` (with `"writer": "rust"`).  The Rust slot gate (factory-44b) is the sole live pre-`start_round` slot gate (fail closed); see *Live Rust slot gate*.  The Python shadow hook also writes (no `writer` key), so `divergence_report` still works.  Roll back with `rust-shadow` or `launchd`. |
| `off`, missing | The Python shadow hook writes nothing.  The Rust binary behaves as `launchd` (prints, no write). |
| `on` | Legacy alias for `rust` (both `factory/flags.py` and the Rust binary map it). |

Card 42e does not change the flag; it stays `launchd`.  Rollback only ever
writes `launchd`.

## S7 cards

| Card | Scope | Status |
|------|-------|--------|
| 42a | Controller flag values (`launchd\|rust-shadow\|rust`) | Done |
| 42b | Dispatcher shadow hook (Python) | Done |
| 42c | Rust controller core (binary) | Done |
| 42d | Divergence report, Python/Rust parity tests, RSS benchmark | Done |
| 42e | Install/rollback scripts and docs | In progress |
| **44a** | **Enable rust mode in binary (this card)** | **Done** |

Later S7 work (tentative; see plan v3 §4.3 S7 and §10 for the authoritative
list): load the agent against live launchd, run in `rust-shadow` and review
divergence reports, and only then consider `rust` (flag flip is 44c).  Card 42e
is strictly dry-run: it never loads the agent or changes the `controller` flag.

## Burst stub (factory-45d)

The controller reports a burst decision and never acts on it.  It spends
nothing and starts nothing.  Real burst is S8/46e (factory-46e) and needs
the maintainer's budget approval.

* **Source:** `controller/src/burst.rs`, from `cloud_cell` and `kill_switch` in
  `config/factory-flags.yaml`, and `kill_switch` and the `max_paid_usd` caps in
  `config/cost-caps.yaml`.
* **Rust:** `burst_status` is always in the tick JSON and the shadow row, and
  always starts `refuse:`.  The first failing guard gives the reason:

  | Guard | `burst_status` |
  |-------|----------------|
  | `cloud_cell` is not `on` or `approved` (the same state) | `refuse: cloud_cell=<value> (not approved)` |
  | `kill_switch` is not `off` in either file | `refuse: kill_switch=<value> (flags\|caps)` |
  | `per_card` or `per_day` cap is not above $0 | `refuse: max_paid_usd: <caps> (must be > 0)` |
  | Every guard passes | `refuse: stub: burst not implemented (S8/46e)` |

* **`inputs_hash`:** `cloud_cell` and both `kill_switch` values are part of the
  Rust hash, so changing one changes the hash.  No slot, card or budget decision
  reads them.
* **Python:** nothing under `factory/` reads `burst_status`.  `rust_slot` drops
  it, `shadow_hook` does not write it, and `divergence_report` does not count it
  as a decision field.
* **S8 requirements:** the stub reads neither `state/KILL` (or
  `FACTORY_KILL_FILE`) nor treats an unreadable flags or caps file as killed.
  Real burst must do both, as `factory/s0/killswitch.py` does, before it can
  return anything but `refuse`.
