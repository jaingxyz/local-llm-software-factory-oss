# Memory dreaming (cards factory-37, factory-41, factory-53b)

Nightly local "dreaming": consolidate the external memory KB (`$KB_MEMORY_ROOT`,
outside this repo) and export the review→fix training dataset. Class P — local
Qwen only, $0, no personal data in this repo.

**Ownership.** Dreaming is a Hermes / personal-agent concern, not a factory-job
dependency: factory build/ship uses builtin memory (`memory_provider: builtin`,
`personal_memory: off`, `kb_sweep: off`; factory-56a) and never waits on or
calls dreaming. The `ops/memory/*dreaming*` scripts live in this repo only
temporarily; see [`ops/hermes/HERMES-OWNED.md`](../ops/hermes/HERMES-OWNED.md).
The factory side only reads the exported dataset counters (LoRA, loop progress).

## Pieces

| Piece | Path |
|---|---|
| Job | `factory/memory/dreaming/job.py` (`python -m factory.memory.dreaming.job`) |
| Cron attempt | `ops/memory/dreaming-cron.sh` |
| Enable / rollback | `ops/memory/enable-dreaming.sh`, `ops/memory/disable-dreaming.sh` |
| Curator config edit | `factory/memory/dreaming/hermes_config.py` |
| Hermes hook | `on_memory_write` of the Hermes KB memory-provider plugin (`ops/hermes/memory-provider/__init__.py`) |
| KB single writer | `factory/kb/server.py` (`remember`, `supersede`, `request_delete`) |
| Loop progress (milestones + digest) | `factory/learn/loop_progress.py` (`python -m factory.learn.loop_progress`) |
| Tests | `tests/test_memory_dreaming.py`, `tests/test_loop_progress.py` |

## Schedule and bounded retry

`enable-dreaming.sh` creates one Hermes cron job, `<dreaming-cron>` (the
personal agent's cron name; `DREAMING_CRON_NAME` in `factory/external_names.py`):

```
hermes cron create "0,30 3-5 * * *" --name <dreaming-cron> --no-agent \
  --script <dreaming-cron>.sh --deliver local
```

The schedule uses the Hermes configured timezone, which must be
America/Los_Angeles. Each slot (03:00, 03:30 … 05:30) is one attempt
(`dreaming-cron.sh`); no attempt sleeps, so the Hermes 3600 s script cap is
never hit. Per-night state lives in `$HERMES_HOME/logs/dreaming-state/<date>.done`:

| Job exit | Meaning | Cron script |
|---|---|---|
| 0 | ran | mark done, ack `dreaming-done` |
| 2 | busy | retry next slot; on 05:30 log `skipped: busy`, mark done, ack `dreaming-skipped` |
| 3 | skipped (endpoint not local, KB writer off, no KB) | mark done, ack `dreaming-skipped` |
| other | error | ack `dreaming-failed`, exit 1 (next slot retries) |

Acks go through `$HERMES_HOME/bin/factory-report.sh <dreaming-cron> <event> <summary>`.
Logs: `$HERMES_HOME/logs/dreaming.log`, `dreaming-err.log`.

## Idle gate

`busy_reasons()` reuses the orchestrator tick's checks:

- `factory.kanban.orchestrator.is_local_agent_running` (factory-job.sh,
  strands_session.py, `hermes chat`, `agy build` / `agy -p`; process-tree aware);
- `get_active_cron_names` — `fj-` crons count as busy unless their block is
  ``[paused]`` or ``[completed]``, so leftover paused rounds do not block
  dreaming indefinitely; a failing `hermes cron list`, or output with `fj-`
  jobs but no parseable `<id> [state]` header, also counts as busy (fail closed);
- round lock: any `$HERMES_HOME/handoffs/jobs/*.status` that says `running` / `started`.

Nothing is ever killed.

## Local model only

`resolve_for_engine(data_class="P", loopback_only=True)` from the model
registry decides the endpoint. With `model_registry: off` this is the
direct `http://localhost:8000/v1`; with it on, the registry endpoint must be
marked `local` and its URL host must be loopback. Anything else
(for example a hosted `…/qwen2.5` URL) refuses the run before any model call.
The provenance `model` is the endpoint's model name.

## What a run does

1. Inputs: in `$HERMES_HOME/handoffs/jobs`, every `<card>.r<N>.review.md`
   (or `.review.md.claude` when the `.md` is missing) whose review, or its
   fix, changed since the last successful run (first run: last 24 h). See
   [Review → fix sources](#review--fix-sources). Round notes: the tail of
   `<card>.r<N>.log`. Reviews with no fix yet (and approvals) are still
   distilled; they just produce no dataset pair.
2. The local model distils each round to JSON: an episode summary, up to five
   `policy`/`fact` lessons (each may name a lesson it `supersedes`) and
   `obsolete` lessons.
3. Writes, all through `KBServer` with provenance (`source`, `card`,
   `round`, `model`, `review_source`; server-stamped `author=dreaming`,
   `timestamp`, `entry_id`):
   - episodic: `episodic/<card>-r<N>` (unchanged → deduped; changed → supersede);
   - lessons: exact duplicates (in the batch or the KB) are dropped;
     similar ones (difflib ratio ≥ 0.8) are merged into the existing entry by
     `supersede` (`merged_from`); otherwise `remember`;
   - outdated: when a new lesson names one it supersedes, the old entry gets
     a new version pointing to it (`superseded_by`, `superseded_by_entry`);
   - obsolete: `request_delete` writes `approval_queue/delete-*.json`.
     Nothing is ever hard-deleted.
4. Writes are approved by `dreaming_confirm`: only episodic/policy/fact,
   author `dreaming`, with full provenance. Preferences are never written.
5. Report: `<KB>/reports/dreaming-<YYYY-MM-DD>.md` (added / merged /
   superseded / queued deletes / deduped, skip reasons, details). Each
   attempt appends a section.

## Review → fix sources

The fix for review round N is the work of round N+1, taken from the first
source that has it:

1. `<card>.r<N+1>.pr.diff` in the jobs dir (the file every round saves; the
   legacy `<card>.r<N+1>.diff` is still read).
2. Git, in this repo: the `<card> r<N+1>:` auto-commit plus the `card/<card>`
   commits made after review N and up to review N+1 (other rounds'
   auto-commits excluded). Branch commits come from each
   `Merge pull request #… from <owner>/card/<card>` merge (`M^1..M^2`) and,
   for unmerged work, the local `card/<card>` branch minus `main`. The commit
   graph is read once per run (`git log --all` without patches,
   `git for-each-ref`); `git show` runs only for pairs that are kept.
3. GitHub, read-only: one `gh pr list --repo <origin slug>` per run, matched
   on the `card/<card>` head branch; `gh pr diff` runs only for kept pairs.
   The PR diff covers the whole card, so it is used only for the card's
   latest unfixed round, and only when the PR is merged (`mergedAt`) after
   that review. An open or unmerged PR's diff is the code under review, not
   a fix, so it is never used (`updatedAt` is ignored, because posting the
   review comment bumps it). A PR diff identical to the round's own
   `<card>.r<N>.pr.diff` is also skipped. `--no-gh` turns this off.

Approvals (last `VERDICT:` line says `APPROVE`) get no git/gh lookup and
never become pairs. The nightly window is keyed on the newest of the review
time and the fix time (file mtime, newest commit time, or PR
`mergedAt`/`updatedAt`), so a fix that lands nights after its review is
still caught. The window is checked before any patch or PR diff is read.
Missing jobs dir, git errors, or no gh auth just mean fewer sources (clean
no-op, exit 0).

## Backfill

Run once, by hand, after factory-41 merges (nothing else needs the KB
writer, model, or flags):

```
~/.venvs/factory/bin/python -m factory.memory.dreaming.job --backfill [--no-gh]
```

It ignores the time window and scans all review history. It is dataset only:
no model call, no KB memory writes, and the nightly `last_success` state is
left alone. Like the nightly run it skips when busy (exit 2). The ledger makes
it idempotent: rerunning it, or the nightly pass afterwards, never adds a
duplicate.

## Privacy filter

Only code cards of this repo are eligible: the card's round prompt
(`<card>.r<N>.prompt`) must start a line with
`Repo: local-llm-software-factory` (`DATASET_REPOS`). Cards with no prompt
or another repo are skipped (`ineligible` count).

A pair is dropped (never written) if its review or fix contains:

- the class-P data patterns shared with `factory/kb/skill_scan.py`
  (`CLASS_P_DATA_INDICATORS`): labelled identifiers / financial data /
  credentials / preferences (`password: …`, `email = …`), bare emails, and
  phone numbers;
- street addresses; token values (GitHub `ghp_`/`github_pat_`, `sk-…`
  incl. `sk-proj-`, AWS `AKIA…`, Google `AIza…`, Slack `xox?-`, PEM private
  keys);
- personal dirs (`~/Library/Mail`, `Messages`, `Keychains`, WhatsApp,
  AddressBook, `~/Contacts`) and paths into KB content
  (`<KB dir>/{preference,episodic,fact,policy,trace,approval_queue}/…`).
  Plain mentions of the KB directory or its `datasets/` dir are fine;
- any term in `<KB>/privacy/private-terms.txt` (optional, one contact/vault
  name per line, `#` comments; it lives in the KB and is never committed).

Two narrow code exemptions keep ordinary diffs: a labelled key assigned a
code expression or type (`api_key = os.environ[...]`, `address: str`,
`secret = None`) is not data, and emails at reserved test domains
(`example.com/org/net`, `.example`, `.test`, `.invalid`, `.localhost`) are
fixtures. Literal values (`password: hunter2`, `secret = "abc"`) still drop.
Commit-trailer and `noreply@` lines are ignored, as in skill_scan. Dropped
pairs go into the ledger tagged `privacy`, so they are counted once.
Only counts are logged and reported (`privacy_dropped`, by category in the
log), never content.

## Dataset

`<KB>/datasets/review-fix-<YYYY-MM-DD>.jsonl` — one row per review→fix pair
(`id`, `card`, `round`, `review`, `fix`, sources, `hash`).
`exported-pairs.txt` is the ledger: `<pair id>\t<sha256 of the normalized
(review, fix)>` (plus `\tprivacy` for dropped pairs). A pair whose id *or*
content hash is already there is never written or counted again (old
id-only lines still count). `manifest.json` holds `total_pairs`,
`new_since_last_training` (factory-38 resets it and sets
`last_training_at`), `privacy_dropped`, per-file counts (only files that
got rows; stale zero entries for missing files are pruned) and
`updated_at`. An empty run changes only `updated_at`.

The job refuses to write datasets or reports inside this repo, and
`.gitignore` ignores the KB directory name, `datasets/` and `review-fix-*.jsonl`.

## Closed learning loop progress (factory-53b)

Hermes needs countable progress toward LoRA training without grepping
manifests. After a dreaming run whose dataset export ran (`main()` of the
job, nightly or `--backfill`), `factory.learn.loop_progress.check_progress`:

1. reads only the counters in `<KB>/datasets/manifest.json`
   (`new_since_last_training`, `total_pairs`, `last_training_at`), never the
   pair JSONL;
2. fires milestones at 50 / 80 / 100 / 133 new pairs, once each per
   training cycle. Ledger: `state/learn/pair-milestones.json`
   (`$FACTORY_LEARN_STATE_DIR` overrides) with `cycle` (= `last_training_at`)
   and `fired`. A new `last_training_at`, or the counter going backwards,
   starts a new cycle. Crossing several at once sends one event (the
   highest). Events go through
   `factory-report.sh closed-learning-loop <event> <summary>`:
   `pairs-milestone` (50/80/100) and `lora-train-ready` (133, the LoRA
   job's `MIN_PAIRS`). Summaries are counts and flag values only;
3. replaces in place the `## Closed learning loop` section of the factory
   digest (`$FACTORY_DIGEST`, else `$HERMES_HOME/state/factory-digest.md`,
   else `$HERMES_HOME/state/self-tuning-digest.md`; the same target as the
   self-tuning section). Lines: pairs new/133 + total + next milestone,
   milestones fired, last training, last dreaming (`dreaming-state.json`),
   the newest `reports/lora-<date>.md` as a fixed label (`skipped: qwen_lora
   off`, `skipped: under MIN_PAIRS`, `skipped: factory busy`, `failed`,
   `trained`, …; free-text reasons are never copied), and the `qwen_lora` /
   `self_tuning` flag values.

It never trains, never touches `:8000`, never flips `qwen_lora` or
`self_tuning`, and swallows every error so dreaming cannot fail because of it.
By hand: `python -m factory.learn.loop_progress [--kb-root R] [--no-report]`
(`--no-report` refreshes the digest only and leaves due milestones unfired).

## Hermes hook: on_memory_write

Hermes's MemoryManager calls `on_memory_write(action, target, content,
metadata=…)` on every external provider, including for background-review
writes. The Hermes KB memory-provider plugin mirrors them into the KB through `KBServer`:

- target `memory` → `fact`, `user` → `preference`;
- `add` → `remember` (exact duplicates skipped);
- `replace` → `supersede` of the entry mirrored from `metadata.previous_content`;
- `remove` → `request_delete` (approval queue).

Provenance: `source` = `write_origin` / `tool_name`, plus `session_id`,
`card`, `round`, `model`. A failing mirror is logged and never breaks Hermes.

## Enable / disable

```
ops/memory/enable-dreaming.sh [--force]
ops/memory/disable-dreaming.sh [--pause]
```

Enable (idempotent): refuses while a round runs (status file or `fj-` cron)
unless `--force`; backs up `config.yaml` with `cp -p` to
`config.yaml.bak-before-dreaming-<ts>`; sets `curator.enabled: true`,
`curator.consolidate: true`, `curator.interval_hours: 24` with a ruamel
round-trip (previous values saved in `$HERMES_HOME/.dreaming-curator-prev.json`;
only these keys are printed); writes `$HERMES_HOME/scripts/<dreaming-cron>.sh`;
creates the cron job only if none named `<dreaming-cron>` exists; any
`hermes cron` failure stops the script with an error. It prints
`hermes gateway restart` and does not run it.

Disable: removes (or `--pause`s) the cron job, backs up the current config,
restores the saved curator values (or, without them, the newest
`config.yaml.bak-before-dreaming-*`). The KB is never touched.
