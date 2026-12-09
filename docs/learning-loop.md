# Factory Learning Loop (Card 23)

## Overview

The Factory Learning Loop closes the feedback loop across factory cards so the factory progressively improves with each card processed.

Before each card starts, the factory queries its historical track record to select the most suitable engine, estimate expected rounds, and inject proven lessons into the card prompt.
During each card, a compact per-card memory running log preserves context across rounds, using GitHub PR review comments as the authoritative source of truth.
After each card finishes (whether approved and merged, or stuck), its outcome is recorded, history is parsed, and recurring reviewer themes are synthesized into lessons.

## Architecture & Data Flow

```
                      +-----------------------------+
                      |   state/learn/lessons.json  |
                      +--------------+--------------+
                                     ^
                                     | aggregate_lessons
                      +--------------+--------------+
                      |   state/learn/history.py    |
                      +--------------+--------------+
                                     ^
                                     | parse_history
                 +-------------------+-------------------+
                 |                                       |
    handoffs/jobs/*.status,                 state/learn/decisions.jsonl
    *.review.md, *.tests.log
```

### 1. Pre-card Advisory (`advisor.py`)
Run via:
```bash
python -m factory.runner.hooks advise --card <card>
```
Outputs JSON:
```json
{
  "card": "card-123",
  "recommended_engine": "strands",
  "expected_rounds": 1.0,
  "lessons": [
    "Do not write tests into real state; always use isolated temporary directories (tmp_path)."
  ],
  "data_class": "class-O",
  "card_kind": "runner",
  "fallback": false
}
```

- **Allowlist**: `agy`, `hermes`, `strands`.
- **Class-P safety constraint**: `agy` is strictly forbidden for `class-P` cards. If a card touches personal repositories or paths, only local engines (`hermes`, `strands`) are considered.
- **Insufficient data fallback**: If fewer than 3 similar cards exist for the card kind, the advisor falls back to system defaults (`engine: strands`, expected rounds: 2.0).
- **Approved lessons**: At most 8 lessons with `status: "approved"`, highest evidence first, are appended under `"## Lessons from past cards"`. Their ids are returned as `lesson_ids`.

### 2. Per-Round Card Memory (`card_memory.py`)
Every coder and reviewer CLI session starts fresh. To maintain continuity across fix rounds:
- **Source of truth**: GitHub PR review comments (via `gh pr view card/<card> --json comments`).
- **Offline fallback**: If `gh` is unavailable or offline, falls back to `handoffs/jobs/<card>.rN.review.md`.
- **Regenerated cache**: Writes the formatted memory to `state/learn/cards/<card>.md`. This file is strictly a cache and is never edited by hand.
- **Checklist comment**: After every review, an open/fixed findings checklist is posted as a PR comment.
- **Reviewer consensus**: Reviewers must confirm open findings are fixed or record why they dispute them, preventing silent disagreement across different reviewers.
- **Compact running log**: Formatted with open findings first, capped at ~4k characters.

### 3. Post-card Aggregation & Lessons Review (`lessons.py`)
Run via:
```bash
python -m factory.runner.hooks record-outcome --card <card>
```
Aggregates outcomes into `state/learn/lessons.json`.

#### Lesson status: automatic approval and retirement (factory-110)
All newly discovered recurring themes start with `status: "proposed"`. Only `approved` lessons are ever injected into coder prompts. Hermes approves and retires lessons on its own from evidence. No human edit is needed (the maintainer, 2026-11-29).

```json
{
  "id": "lesson-tests-writing-into-real-state",
  "text": "Do not write tests into real state; always use isolated temporary directories (tmp_path).",
  "theme": "tests writing into real state",
  "evidence": {
    "count": 4,
    "source_cards": ["card-1", "card-2", "card-3", "card-4"]
  },
  "status": "approved"
}
```

The rules run inside `aggregate_lessons()` from the `record-outcome` hook, after history is re-parsed. There is no separate cron. Each run makes at most one status change per lesson.

| Change | When |
|--------|------|
| `proposed` → `approved` | The lesson has **>= 2 distinct source cards** (`evidence.source_cards`, the cards whose Claude review raised its blocker theme), **and** one of these is true: (a) a card that *received* it merged at or after the round it was injected in, or (b) one of its source cards merged. "Received" means an `advice` row in `decisions.jsonl` lists the lesson by `lesson_ids` (or, for older rows, by text). The row's `round` gives the injection round, and older rows without `round` count as round 1. "Merged" means `CardOutcome.rounds_to_merge` is set, i.e. a Claude `APPROVE` round. Rule (b) is the documented equivalent evidence: a proposed lesson is never injected, so on a fresh install (a) can only fire for lessons that were injected before. A source card that reached APPROVE after the review that raised the blocker shows that fixing that blocker leads to a merge. |
| `approved` → `retired` | A card that received the lesson had **>= 2 consecutive failed rounds** at or after its injection round. Each of those rounds must have a verdict that is not `APPROVE` **and** a Claude review that raised the lesson's own blocker theme again (`CardOutcome.round_blockers`). Failures on other themes are not attributed: up to 8 lessons are injected at once, so one bad card would otherwise retire them all. |

Valid values for `status`:
- `"proposed"`: Initial state. Observed in evidence but not injected.
- `"approved"`: Auto-approved by the rule above (or set by hand). Injected under `"## Lessons from past cards"`.
- `"rejected"`: Declined by hand. Never injected. Never changed automatically.
- `"retired"`: Auto-retired by the rule above. Kept in `lessons.json` (not deleted) with its evidence. Never injected. Never re-approved automatically. To bring it back, set it to `approved` by hand.

`aggregate_lessons()` preserves every status, including `retired` and `rejected`, across re-aggregation. A human can still override any status by editing `lessons.json`. The auto rules move only `proposed` and `approved` lessons.

**Audit log.** Every automatic change is appended to `state/learn/lesson-status.log`, one JSON line per change:
```json
{"ts": "2026-11-29T23:40:00+00:00", "lesson_id": "lesson-wrong-arg-order", "old_status": "proposed", "new_status": "approved", "reason": "auto-approve: 2 source cards; source card card-1 merged at r2"}
```

**Backup.** Before each write, the previous `lessons.json` is copied to `state/learn/lessons.json.bak-<UTC stamp>` and the newest 20 copies are kept. The new file is then written to a temp file and swapped in with `os.replace`, so a crash never leaves a half-written `lessons.json`. `state/learn/` is gitignored, so these files are never committed.

**Injection order.** `get_approved_lessons()` returns approved lessons with the highest evidence first: `evidence.count`, then the number of distinct source cards, and file order for ties. `advise()` injects the first 8 (`MAX_INJECTED_LESSONS`) and logs their ids and the round in the `advice` row (`lesson_ids`, `round`).

**Opt-out.** `lesson_auto_approve: on|off` in `config/factory-flags.yaml` (default `on`) turns the auto rules off without touching `learning_loop`. With `off`, or with the key missing, `record-outcome` still aggregates, backs up and rewrites `lessons.json`, but statuses change only by hand and nothing is written to the audit log. With `learning_loop` off, every hook stays a no-op whatever this sub-setting says.

### 4. Two-level lessons: per target repo and global (`lesson_levels`)

`lesson_levels: on|off` is a sub-setting of `learning_loop` (approved by the maintainer, 5 Dec 2026). A missing key reads as `off`, and it does nothing while `learning_loop` is off. With it off, everything above is unchanged: global theme lessons only, under `## Lessons from past cards`. Rollback is to set the key to `off`. The code is `factory/learn/lesson_levels.py` and the settings are in `config/lesson-levels.yaml`. This is the same lesson system, not a second one. It does not touch KB recall (`factory_kb_recall`), the memory provider, or card memory.

**Two stores.**

| Level | File | Holds |
|---|---|---|
| `global` | `state/learn/lessons.json` (the same file as above) | General ways of working that carry across every project. The existing theme lessons stay here. |
| `project` | `state/learn/projects/<target-id>/lessons.json` | Lessons that only make sense for one target repo: its paths, files, test command, layout, or review nits specific to it. |

The target id is the card's first `Repo:` line resolved by `factory/targets.py` against `config/targets.yaml` (or `FACTORY_TARGETS_CONFIG`). The factory repo is a normal target. A card with no `Repo:` line, or no task file, uses the default target. A repo that is not listed still gets a target id: the repo name from its `Repo:` line (`owner/name` -> `name`), so its project lessons go to `state/learn/projects/<repo-name>/lessons.json` with no extra setup. Two unlisted repos with the same name under different owners share that store. A `Repo:` that names a listed target under a different owner gets no target id (global only). Note that `factory-job.sh` itself still refuses to build a card whose repo is not listed in `config/targets.yaml`.

Each lesson has `id` (`lg-…` or `lp-…`, a short hash), `text` (one line, at most `max_text_chars`), `level`, `target` (project only), `source_kind` (`review`, `abort`, `fix_note`, `human_note`), `source` and `sources` (card id plus round, such as `factory-12 r2`; never a host path), `evidence` (`count` = sources, `source_cards`), `status` (`proposed|approved|rejected|retired`), `created`, `updated`, `last_used`, and `cause` for abort lessons.

**Capture.** It runs at every round end (`learn capture-lessons` from `fin()`) and again in `record-outcome`, before the global aggregation. It scans the card's job files, so a repeat run adds nothing new. Its sources are:

- **Review findings.** BLOCKING and MAJOR findings of a review whose verdict is CHANGES_REQUESTED, parsed by the existing `history.extract_blocker_findings()`. It reads the review's markdown finding formats: `1. **BLOCKING:** text`, `1. **BLOCKING \`path:line\`** - text`, `1. **MAJOR** \`path:line\` – text`, and a heading-only finding whose text is in the next `- **Problem:**` bullet. Lines inside a prior-round recap section (`### Prior-round findings`, `## Prior findings (round 1)`, `**Round-1 findings:**`) and findings whose bold label ends in a status word (`**MAJOR, empty leak test – fixed.**`) are skipped. MINOR findings are skipped. A finding that matches one of the known blocker themes is already counted by the global theme lesson, so it is not added again.
- **Aborted or failed rounds**, from `<card>.rN.status`. The cause is one of `oom` (`aborted oom-resumable`, `aborted preflight-headroom`), `stall` (`aborted stalled`, `aborted watchdog-timeout`), `empty_round` (`failed empty round`), or `test_failure` (`done … tests=N` with N not 0). Each cause has one fixed global lesson line.
- **Notes.** Only lines that begin with `lesson:` (stored as `human_note`) or `Fix/rule:` (stored as `fix_note`) count. They are read from the card's task file, from reports in `handoffs/reports/` whose file name contains the card id, and from processed inbox decision files (`handoffs/inbox/processed/`) whose `note:` names the card or that release, hold or prioritise it. Other free text is ignored. The operator `lessons-learned.md` skill file is not read.

New lessons start `proposed`. When a capture source contains text that looks like a secret (token or key assignments, bearer tokens, `ghp_`/`sk-` style keys, private-key headers, long hex strings) or a host path (`/Users/`, `~/`, `.hermes`, `.env`), the whole line is dropped. A class-P card captures nothing.

**Level.** A lesson is `project` when the card has a target and the text names a repo path, file or test tool (for example `factory/learn/advisor.py`, `conftest`, `pytest`, `npm`). Otherwise it is `global`, so the classifier picks global when it is unsure. Abort-cause lessons are always global.

**Merge.** A new lesson merges into an existing lesson at the same level and target when they have the same theme or cause, or when their word sets overlap by at least 60% (Jaccard). The sources are combined, the shorter text is kept, and `updated` is set. The same note read again in a later round is not counted as new evidence. Similar lessons already in a store are merged the same way: approved beats proposed, and the merged id is kept in `merged_ids`. Rejected lessons are never merged or revived.

**Prune.** A `proposed` or `approved` lesson is retired when it has had no use (`last_used`) and no new evidence (`updated`) for `stale_days` (default 60). A lesson from before two-level lessons, which has no timestamp, is stamped on the first run so that its window starts then. Merges and retirements go to `lesson-status.log` next to the store. The project store also gets the factory-110 auto-approve and auto-retire rules in `record-outcome` when `lesson_auto_approve` is on. The global store gets them from `aggregate_lessons` as before.

**Injection.** `advise` replaces the global-only list with approved lessons only. The target's project lessons come first, then the global ones. Each group is ranked by relevance (words shared with the card text), then evidence, then recency. The lessons go under these headers:

```
## Lessons for <target-id>
- …

## General lessons
- …
```

The added text is capped at `token_budget` tokens (default 600; this is separate from the 800-token KB-recall budget) and at most `max_lessons` lessons (default 8). Tokens are estimated as max(words × 1.3, chars / 4), the same heuristic as KB recall. A lesson that would push the block over the budget is skipped. Each injected lesson gets `last_used` set. The round writes `<jobs>/<card>.rN.lessons.json`:

```json
{"kind": "factory-lessons", "card": "factory-12", "round": 2, "mode": "two-level", "target": "local-llm-software-factory",
 "ts": "2026-12-06T20:00:00+00:00", "budget_tokens": 600, "token_count": 143,
 "lessons": [{"id": "lp-3f0c1a9b2e", "level": "project", "tokens": 18}, {"id": "lesson-syntax-error", "level": "global", "tokens": 14}]}
```

The `advice` row in `decisions.jsonl` keeps `lessons` and `lesson_ids`, and adds `lesson_mode`, `target`, `lesson_levels` (id → level) and `lesson_tokens`. KB-recall text is never injected here.

**Settings** (`config/lesson-levels.yaml`; a bad or out-of-range value uses the default): `token_budget` 600 (50–4000), `stale_days` 60 (1–3650), `max_lessons` 8 (1–20), `max_text_chars` 160 (40–400).

The metrics page shows lessons added, lessons used, and the repeat-mistake rate. See "Factory lessons" in `docs/factory-metrics-dashboard.md`.

## `factory-job.sh` Integration

**Status: runner wire done (factory-53a).** `ops/hermes/factory-job.sh` calls the hooks itself. Deploy with `ops/install.sh`; never hand-edit the copy under `~/.hermes`.

The helpers are the two lines in `factory-job.sh` that run from `LEARN_SD=` to the `# learn-end` comment. They are kept on two lines, and the other wiring is folded onto existing lines, so that the `factory-job.sh:<line>` refs in `docs/design/review-and-merge.md` do not move. Every call goes through one function:

```bash
learn <phase> [...]   # = $PY -m factory.runner.hooks <phase> --card "$card" --round "$round" \
                      #     --flags-path "$R/config/factory-flags.yaml" --jobs-dir "$J" --tasks-dir "$T" \
                      #     --state-dir "${FACTORY_LEARN_STATE_DIR:-$R/state/learn}" [...] || true
```

All cards share one learn dir, the main checkout's `state/learn`, which the decider and bandit shadows also use. This means `lessons.json` and the card-memory cache outlive worktree cleanup. When `learning_loop` is off, every hook prints nothing and returns 0, so the prompts are byte-for-byte what they were before. A hook error never fails the round.

| When | What runs | Effect |
|------|-----------|--------|
| Build round, before preflight and the coder | `learn_memory` (`card-memory`) | The card memory, plus a one-line note that it is a regenerated cache, is **prepended** to the coder prompt `$J/<card>.rN.prompt`. |
| Same point | `learn_lessons` (`advise`) | Logs `LEARN ADVISE engine=… expected_rounds=… fallback=… lessons=N (advisory; routing unchanged)`. The approved lessons (`prompt_addition`, at most 8) are **appended** to the coder prompt under `## Lessons from past cards`, after the previous review. The recommended engine is logged only and `$engine` is never changed. |
| Before the review | `learn_memory` | The card memory is **prepended** to the reviewer `PROMPT`. Its `Reviewers: … confirm whether it is fixed` line asks the reviewer to settle each open finding. |
| After the review PR comment, when `$PRURL` is set | `learn card-memory --pr-url "$PRURL" --post-pr` | Posts the open/fixed findings checklist as a PR comment. |
| `fin()` (every exit path), every round end | `learn capture-lessons` | With `lesson_levels` on, captures this card's review findings, aborted or failed round causes, and `lesson:` / `Fix/rule:` notes into the global or target store (see "Two-level lessons"). Otherwise it prints nothing and changes nothing. |
| `fin()` (every exit path), at most once per round | `learn_record` (`record-outcome`) | Re-parses history and rewrites `lessons.json`. It runs only when the round ended terminally: APPROVE with green tests and guest suite (`LEARN_OUTCOME=approved`), or stuck/needs-action with no automatic next round (round cap reached, no more rounds, approved but guest suite blocked, `aborted stalled`, `aborted watchdog-timeout`). Holds (Claude review retry, Claude quota) are not terminal and are not recorded. New lessons start `proposed`. With `lesson_auto_approve: on`, this run also applies the auto-approve / auto-retire rules, writes `lesson-status.log` and backs up `lessons.json` (see above). |

Postflight (`hooks postflight`) still refreshes the card-memory cache and writes the L0 outcome row as before.

Nothing here flips a flag or changes routing. Lesson status changes happen only in `record-outcome`, by the evidence rules described above (factory-110), or by hand.

Default jobs and tasks folders automatically point to `~/.hermes/handoffs/{jobs,tasks}` (or `<repo>/handoffs/{jobs,tasks}` if present). The runner always passes `$J` and `$T` explicitly.

## Feature Flag

The learning loop is gated behind `learning_loop` in `config/factory-flags.yaml`:
```yaml
learning_loop: false   # off|on (Card 23)
```
When `learning_loop: false` (or `off`), `advise`, `record-outcome`, and `card-memory` hook subcommands are complete no-ops.

The sub-setting `lesson_auto_approve` (factory-110) gates only the automatic lesson status rules:
```yaml
lesson_auto_approve: on   # off|on; a missing key reads as off; no effect when learning_loop is off
```

The sub-setting `lesson_levels` (factory-172) turns on two-level lessons (see "Two-level lessons" above):
```yaml
lesson_levels: on   # off|on; a missing key reads as off; no effect when learning_loop is off; rollback = off
```

## L1a: Skills Auto-Promotion (factory-48a)

`factory/learn/skills_promote.py` turns merged factory cards that passed Claude review and CI into Hermes skill candidates (plan v3 §12.5 / L1a). It is gated by `skills_autopromote` in `config/factory-flags.yaml`:

```yaml
skills_autopromote: off     # off|shadow|on (default off)
```

| Mode | Behaviour |
|------|-----------|
| `off` (default) | Complete no-op. Nothing is read or written. |
| `shadow` | For each eligible card, writes `SKILL.md` (candidate skill), `skill.diff` (unified diff against `$HERMES_HOME/skills/factory-learned/<card>/SKILL.md`) and `meta.json` under `state/learn/skill-candidates/<card>/`. The Hermes skills dir is never written. |
| `on` | As `shadow`, and also writes `$HERMES_HOME/skills/factory-learned/<card>/SKILL.md`. Flipping to `on` needs the maintainer's approval after a shadow soak; rollback = `off`. |

The mode comes only from the flag. There is no CLI or API override, so live promotion cannot be turned on without the flag.

Run it with:
```bash
python -m factory.learn.skills_promote [--card <card> ...] [--jobs-dir DIR] [--tasks-dir DIR]
```
It prints a JSON report (`mode`, `candidates`, `promoted`, `refused`, `skipped`). With no `--card`, every `<card>.merged` in the jobs dir is considered.

### Eligibility
A card is promoted only when all of these hold (read from `$HERMES_HOME/handoffs/jobs`):
1. `<card>.merged` exists.
2. The last `<card>.rN.status` has `verdict=APPROVE` from a Claude review: `review_route` is one of the merge gate's exact Claude routes (`CLAUDE_ROUTES`), or `<card>.rN.review.md.claude` exists and its last `VERDICT:` line is `APPROVE`. Grok-only approvals do not count.
3. CI is green. That status has `tests=0`, and the newest `<card>.merge-*.tests.log` (the merge gate's full-suite run) reports passes with no failures or errors.

### Class-P refusal
Class-P content never enters skills:
- If the card's task spec (`handoffs/tasks/<card>.md`) declares `Data class: P`, or there is no task spec, the card is refused.
- Every candidate is scanned before anything is written, frontmatter included. The scan uses the shared personal-data indicators from `factory/kb/skill_scan.py` (labelled or bare PII, credentials, KB preferences), personal KB paths (the external KB directory name and `KB_MEMORY_ROOT`; see `factory/external_names.py`) and `data class: P` declarations. Any hit means the card is refused.
- Home-directory paths (`/Users/<name>/`) are rewritten to `~/` so usernames never land in a skill.
- A refused card gets only a `meta.json` with `status: refused`, the reason and the line numbers and indicator indexes of any hits. The matched text is never stored. Any earlier `SKILL.md` or `skill.diff` for that card is deleted.

### Candidate content
Each candidate holds Hermes-style frontmatter (`name: factory-<card>`, `category: factory-learned`, source card, rounds, engines) followed by the card title, its `## Scope` section (the approach that passed review), its `## Out of scope` section, and the files touched (taken from the newest `<card>.rN.pr.diff`). Code and review text are not copied.

Out of scope for L1a: bandits, GEPA, weight updates, and flipping the flag to `on`.


## Default local-factory skill (`local_factory_skill_promote`)

`factory/learn/local_factory_skill.py` versions the default skill installed
with the factory-builder profile (`ops/hermes/skills/local-factory`). The
skill follows the Agent Skills format (`SKILL.md` plus `references/` and
`scripts/`); each `versions/vN/` snapshot includes those bundled files. Core
rules encode the per-card sequence (a frontier model splits, Hermes writes
the plan, Claude grills it, then execution starts). The promote loop is
gated by `local_factory_skill_promote` in `config/factory-flags.yaml`:

```yaml
local_factory_skill_promote: on     # off|on (default on)
```

- `on` (shipped default) — after cards finish, the loop may draft a candidate
  `vN+1` that edits only the Learned section (the Core rules section is
  protected and a core change is rejected). The candidate is auto-promoted
  only after lint/tests, a Claude review on the existing $0 review path, and
  a metrics gate: over the next K cards (default 3) run with the candidate,
  first-round approval rate and rounds per card are no worse than the current
  version. Per-round coder/reviewer model and version fields are used when
  present and skipped when absent. After promotion the next K cards are
  watched; a regression rolls back automatically. Every promotion and
  rollback is appended to `state/learn/local-factory-skill/log.jsonl`. The
  last N versions are kept; the previous version is never deleted.
- `off` — feature rollback: draft, canary, promote and auto-rollback are
  no-ops. The packaged skill can still be installed with the factory-builder
  profile.

Operator rollback, even when the flag is off:

```bash
python -m factory.learn.local_factory_skill rollback        # previous version
python -m factory.learn.local_factory_skill rollback v1     # a named version
```

## L1b: Contextual Bandit Shadow (factory-48b)

`BanditPolicy` (`factory/selftune/tuner.py`) is a contextual bandit over the engine allowlist (`hermes`, `strands`, `agy`, `claude`). `factory/learn/bandit_shadow.py` runs it in shadow (plan v3 §12.6 / L1b). It is gated by `bandit` in `config/factory-flags.yaml`:

```yaml
bandit: off     # off|shadow|live (default off)
```

| Mode | Behaviour |
|------|-----------|
| `off` (default) | Complete no-op. Only the flag is read. |
| `shadow` | Once per build round the bandit picks the engine it would use and appends one row to `state/learn/bandit-shadow.jsonl`. The applied engine is never changed. |
| `live` | Reserved. Refused with a `BANDIT SHADOW REFUSED` line: no row is written and routing does not change. |

**Hook.** `factory-job.sh` already runs `python -m factory.runner.decider_shadow` once per build round. After the decider shadow, its CLI calls the bandit hook, whatever the `decider` flag is set to. The hook never changes that CLI's exit code. Any error is printed to stderr and skipped. The hook can also run on its own with `python -m factory.learn.bandit_shadow --card C --engine E [--flags-path F] [--tasks-dir T]`.

**Why not Vowpal Wabbit.** There are four arms and a few hundred labelled rows, which does not justify a compiled dependency. The policy is pure Python: epsilon-greedy (ε = 0.10) on a Laplace-smoothed success rate, `(successes+1)/(n+2)`. An unseen arm scores 0.5, and ties go to arm order. Each pick learns afresh from the labelled L0 rows (`join_to_labeled` over `state/learn/decisions.jsonl`, Claude-labelled outcomes only). A row's reward is the decider's success rule: `tests_rc == 0` and the verdict is not a rejection. No model is trained and nothing goes to the cloud.

**Filters.** The context is applied as hard filters on the arm pool, in this order:
1. **Data class.** The pick runs only when the task file says `Data class: O`. A class-P card, or one with no data class (the filter fails closed), gets no pick. Its row records only the card, data class, applied engine and `filtered: "class-P"`. Only class-O history rows are learned from.
2. **Kill switch** (`factory.s0.killswitch.is_killed`). Only local routes remain (`hermes`, `strands`).
3. **Budget.** `agy` (the paid Antigravity AI-credit overage path) needs `cost-caps.yaml` `paid_paths.antigravity_ai_credits_overage: on` and `caps.per_card.max_paid_usd > 0`. At today's $0 caps it is always excluded.
4. **`antigravity` flag** off: no `agy`.
5. **Breakers** (`state/engine_health.json`) that are `open` or `half_open`: that engine is excluded.
6. **Headroom** `ok=False`: no local coders. The CLI hook does not pass headroom today.

If nothing survives, the row has `bandit_engine: null` and `filtered: "empty-pool"`.

Row fields: `ts`, `card`, `mode`, `data_class`, `applied_engine`, `bandit_engine`, `explored`, `epsilon`, `filtered`, `pool`, `excluded` (engine → reason), `reason`, `arms` (per-arm `n`/`successes`/`mean`), `breakers`, `killed`, `paid_budget_usd`, `headroom_ok`, `routing_changed` (always `false`).

**State root.** Shadow rows and bandit history use the learn dir: `--state-dir` if given, else `$FACTORY_LEARN_STATE_DIR`, else `<flags root>/state/learn`. `factory-job.sh` passes `--learn-state-dir "${FACTORY_LEARN_STATE_DIR:-$R/state/learn}"` (the main checkout) to the decider shadow call, which hands it to the bandit hook, so rows survive worktree cleanup. Breakers are still read from the flags root's `state/engine_health.json`, as `decider_shadow` does.

Out of scope for L1b: a live bandit, cloud training, and flipping the flag to `live`.

## L2: GEPA Prompt-Variant Scaffold (factory-48c)

`factory/learn/gepa_scaffold.py` is a shadow-only scaffold for GEPA-style reflective prompt evolution on the SDE prompt and skills (plan v3 §12.7 / L2). It is gated by `prompt_variant` in `config/factory-flags.yaml`:

```yaml
prompt_variant: off     # off|shadow|on (default off)
```

| Mode | Behaviour |
|------|-----------|
| `off` (default) | Complete no-op. Only the flag is read. |
| `shadow` | Write candidate prompt / skill text under `state/learn/prompt-candidates/`. Live prompts and skills are never written. |
| `on` | Reserved. Refused with a `PROMPT VARIANT REFUSED` line (exit 2): nothing is read or written. |

**Run.** There is no automatic hook. Run it by hand or from a cron:

```bash
python -m factory.learn.gepa_scaffold --target sde \
    --jobs-dir ~/.hermes/handoffs/jobs --tasks-dir ~/.hermes/handoffs/tasks
python -m factory.learn.gepa_scaffold --target skill:<repo-relative path to a SKILL.md> \
    --reflections fixtures.jsonl
```

**Targets.** `sde` is the SDE build instructions that `ops/hermes/factory-job.sh` appends to every build prompt (the "You are working in the git worktree ..." and "This is fix round ..." lines). The `sde` baseline is the raw shell `echo` template text, with `$WT`, `$card` and `$PY` unexpanded, so candidate diffs are against the template, not the exact prompt an engine receives. `skill:<path>` is any skill file in the repo. Both baselines are files tracked in git.

**Reflections.** BLOCKING and MAJOR finding lines from `<jobs dir>/<card>.rN.review.md`, or a JSONL fixture (`card`, `round`, `data_class`, `severity`, `text`) for tests and offline runs. Only finding-shaped lines count: a numbered or bulleted item (or bare line) that opens with the severity tag, such as `1. **MAJOR** — ...` or `- **[BLOCKING]** ...`. Summary lines ("No BLOCKING or MAJOR findings."), status lines about earlier findings ("fixed", "remain", "resolved") and table rows are skipped. Review files named `<card>.rN.agy.review.md` (not Claude reviews) and un-numbered `<card>.review.md` (duplicates) are ignored. Only class-O cards are used. A card with no data class in its task spec is skipped (fails closed).

**Proposer.** The upstream `gepa` package needs a reflection LM, which costs money or GPU time. The scaffold therefore uses a local, deterministic proposer that makes no model calls and costs $0. It groups findings into themes (the first four content words, with file refs removed) and keeps themes seen on at least `--min-support` cards (default 2). For k = 1..`--max-candidates` (default 3) it proposes the baseline plus a "Lessons from recent Claude reviews" list of the top k themes. Each candidate is scored per reflection (1 if it addresses that finding's theme) and by length. The Pareto front over (per-reflection coverage, brevity) is recorded, as in GEPA, and the front member with the most coverage is marked `selected`. `meta.json` records whether the `gepa` package is importable. It is not a dependency and is not used. A later card can swap in a GEPA-backed proposer behind the same flag.

**Class-P.** Reflections from non-class-O cards are dropped before clustering. The text each candidate adds is scanned with the L1a class-P markers (`skills_promote.scan_class_p`). A hit drops that candidate, and `meta.json` records only line and marker indices. `meta.json` lists reflection sources as `<card>.r<N>` IDs only.

**Output.** Each run with at least one candidate writes `state/learn/prompt-candidates/<target>/<UTC stamp>/` (created exclusively; a second run in the same second gets `<UTC stamp>-2`, and so on) containing:
- `baseline.md`
- `candidate-N.md` and `candidate-N.diff` (unified diff against the baseline)
- `meta.json`: baseline source path and git blob id, themes, per-candidate scores, Pareto front, `selected`, refused candidates, and `live_changed: false`

Every run, including runs with no candidates, appends one row to `state/learn/prompt-candidates/index.jsonl`. The learn dir is resolved as for L1b: `--state-dir`, else `$FACTORY_LEARN_STATE_DIR`, else `<flags root>/state/learn`.

**Rollback.** No live prompt is changed, so there is nothing to undo at runtime. Set `prompt_variant: off` to stop writing candidates. If a later card adopts a candidate by editing `ops/hermes/factory-job.sh` or a skill file, rollback is the previous version of that file in git (`meta.json` records the baseline's blob id).

Out of scope for L2: live prompt swaps, flipping the flag to `on`, DPO/LoRA, and burst GPU.
