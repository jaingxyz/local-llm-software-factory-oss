# Review and Merge

Claude review, PR workflow, and the merge script.

## Overview

After a coding engine completes a round and tests pass, the factory creates a PR to `origin/main` and requests Claude's review. If Claude approves with green tests, `factory-merge-pr.sh` merges the PR into `main`. If Claude requests changes, the orchestrator queues a fix round.

## The flow

```
Engine run completes → git push to branch → PR created → Claude reviews
       │                                         │
       │                    ┌────────────────────┘
       ▼                    ▼
   Tests run           VERDICT: APPROVE or CHANGES REQUESTED
       │                    │
       ▼                    └──→ Fix round queued (r+1)
   PR to main
       │
       ▼ (APPROVE + green tests)
   factory-merge-pr.sh
       │
       ▼
   Merge into main (normal merge, no force-push)
       │
       └──→ .merged marker created, kanban → done
```

## PR title and body (factory-141)

Every factory PR stands on its own: the title says what changed, and the body covers what changed and why, how it works, tests run, and risks. Visible text has no card numbers, no `~/.hermes` or `/Users/` paths, and no engine or round details. The card id appears only in a hidden comment, `<!-- factory-card: <card> -->` (factory-skills v1.0.3 hub rule 8).

- **Engine files first.** The build prompt asks the engine to write two untracked files in the worktree root, `PR_TITLE` and `PR_BODY.md` (both in `.gitignore`).
- **Checker.** `factory/pr_description.py` holds the checker (`check`, CLI `python -m factory.pr_description check`, exit 2 when invalid). It rejects an empty or short title, a `factory-<n>` id or local path in visible text, and a missing or wrong hidden comment.
- **Leak check (factory-147).** `check` also runs `factory/leak_check.py` on the title and visible body: recalled lesson-memory text (whole entry, or any line or sentence of 24+ characters, whitespace- and case-normalized), personal terms, and the class-P content guard (`privacy_reason`, plus the KB's private-terms list while recall is on). The hidden card comment and the recall artifact's ids are not hits. The OSS export forbid-list is not applied to PR text or commit messages, so a stall id or the owner's first name passes. With a card and no texts passed in, `check` loads the round's recalled text itself via `kb_recall.recall_kb` into a temporary jobs dir (no artifact rewritten). Flag `factory_kb_recall` off or shadow means no recalled text and no KB read; with the flag on, a recall timeout or error is a problem (fail closed). `prepare` also checks the branch's commit messages (`git log <base>..HEAD`, `Co-authored-by`/`Signed-off-by` trailers ignored); on a hit, or when the check cannot run, it writes no title or body files, logs `LEAK: …`, edits no PR and exits 2, so `gh pr create` has no body file and no PR is opened. The check CLI takes `--repo R --range A..B` for the same commit check (git failure = refusal). `check_export_tree(path)` runs the existing export scan (`export_pipeline._scan_tree`) plus these checks per file, for the OSS export path.
- **Fail-closed template.** If the files are missing or fail the checker, the body comes from a template built only from the spec header text after the em dash, the totals line of `git diff --stat` (never hunks), and the pytest summary line parsed from the round's test log (`tests: 5 failed, 5523 passed, …`), or `tests: not recorded` when no summary line is found. The template is clean by construction. The title is the spec header text, or a fixed default when that text is missing or leaky.
- **Wiring.** `factory-job.sh` makes one call, `python -m factory.pr_description prepare`, which writes `<card>.r<N>.pr.title` and `.pr.body`, then runs `gh pr create --title … --body-file …`. The publish retrier (`factory/publish/retrier.py`) uses the same `build` function with the card's worktree, spec and latest test log.
- **Later rounds.** The generated prose sits between `<!-- factory-pr-generator: v1 -->` and `<!-- /factory-pr-generator -->`. When an open PR still has both markers, `prepare` replaces only that block: it uses the engine files if they pass the checker (and then updates the title too), otherwise the template. It keeps everything outside the block (human edits, `Design impact:` / `Plan update:` exemption lines) and the hidden comment. To freeze a body, delete the markers.
- **Matching.** PRs are found by branch (`gh pr list --head card/<card>`), never by title, so a descriptive title cannot match a card name. `extract_card_id` reads the hidden comment first, then the old visible `Factory card <card>` wording, for PRs opened before this change.
- **Later rounds, legacy stubs.** If an open PR was opened by an older `factory-job.sh` with the auto-opened stub body (`Factory card <card> (auto-opened by factory-job.sh …)`), the next `prepare` call replaces the title and body in full. A human-edited body that has had the generator markers removed stays frozen.
- **Merge gate.** `factory-merge-pr.sh` runs `python -m factory.pr_description check` on the live PR title and body (card id required in the hidden comment), with `--repo "$R" --range "origin/$B..<head>"` so the PR's commit messages are leak-checked too, and refuses the merge when the check fails. This is the backstop when a stale installed `factory-job.sh` still opens stub PRs.
- **Auto-delete head branches (best-effort).** After a successful `gh pr merge`, the merge helper runs `python -m factory.targets_repo_settings ensure --apply` (`factory/targets_repo_settings.py`); `factory-job.sh` runs the same check for the card's slug at job start, before any build. It reads the repo, acts only when the caller is an admin and the owner is `jaingxyz` (case-insensitive, never a fork's upstream), sends one PATCH with only `-f delete_branch_on_merge=true`, and reads back to confirm. Every decision is appended to the runtime log `jobs/target-repo-settings.jsonl`. A missing/unauthenticated/erroring `gh`, bad JSON, or a skipped decision never fails the merge; the check exits 0.
- **Install drift.** After a successful merge, `python -m factory.install_drift` compares the host copies in `~/.hermes/scripts/` and `~/.hermes/bin/` to the `ops/install.sh` FILES table. It never overwrites a host file. A mismatch is a `needs-action` report (`stale`, `missing`, or `host-diverged` when the host copy is newer and different). `factory-merge-pr.sh` does not copy the PR body or hidden comment into the merge commit message.

## Claude review

After each round, Claude reviews the PR and returns a verdict:

- **APPROVE** — Card is ready to merge (tests pass, no blocking issues)
- **CHANGES REQUESTED** — Issues found; fix round queued
- **NONE** — No verdict yet (provisional)

The verdict line in the review file is `VERDICT: CHANGES REQUESTED` (with a space, not an underscore or hyphen). See `factory-job.sh:573` (VERDICT extraction) and `:647-655` (echo verdict reported to user).

Read-only review prompt is constructed in `factory-job.sh:514-520` with `ALLOW`/`DENY` tool lists. The review output (with `VERDICT:` line) is written to `<card>.r<N>.review.md` in `~/.hermes/handoffs/jobs/`. If the PR exists, the review is posted as a GitHub comment (`factory-job.sh:662`).

Review findings are written to `<card>.r<N>.review.md` in `~/.hermes/handoffs/jobs/`. Findings are categorized as:

- **BLOCKING** — Must fix before merge
- **MAJOR** — Should fix
- **MINOR** — Nice to have

Finding headers follow the pattern `*BLOCKING*` or `*MAJOR*` or `*MINOR*` followed by a description. Sub-bullets provide context (file:line references).

Claude's verdict is extracted from the review file (`VERDICT:` line) and the status file (`verdict=` field).

## Code review (read-only Claude)

The review prompt is constructed in `factory-job.sh:514-520` and includes:

- A list of allowed tools (read-only) — the prompt specifies `ALLOW` and `DENY` tool lists to constrain Claude to read-only review operations
- The PR diff and the job's test results: the test step's mode (`affected` or `full`), rc and seconds, its log `<card>.r<N>.tests.log` and the affected-file list `<card>.r<N>.tests.affected`. The reviewer does not rerun the full suite; it may run targeted test files through the sandboxed `review-tests` step (factory-81, see `docs/batched-testing.md`). The merge gate still runs the full suite.
  - factory-108: a docs-only diff runs just the docs checks (`affected … docs only`). Stray junk files (`-cf`, `.f107dbg`, `*~`, root archives) are flagged instead of forcing a full run. The selector adds `tests/test_no_junk_files.py`, so the test step fails fast and the mapper line in the test log starts with `junk: <file> (<why>)`. The reviewer treats that as BLOCKING (remove the files). The same guard runs in the merge gate's full suite. Unmappable code still runs the full suite.
- Instructions to categorize findings as BLOCKING, MAJOR, or MINOR
- A two-part structure: (1) spec and correctness (does the change meet the card's spec and is it correct?); (2) code quality and tests (tests fit the change, test at clearly named seams, and must not depend on the job's environment, for example env vars like `FACTORY_CLAUDE_AUTH` leaking into tests)
- Findings must be real and evidenced (each points at a `file:line` or a concrete failing behavior). Style nitpicks and speculative suggestions do not block approval; list them as optional notes at most, never as BLOCKING or MAJOR. Only BLOCKING or MAJOR findings yield `VERDICT: CHANGES REQUESTED`
- The factory-97 design-impact rule: no `docs/design/` change and no `Design impact: none — <reason>` line is BLOCKING (see [Design-impact gate](#design-impact-gate-factory-97))

The review output is written to `<card>.r<N>.review.md` in `~/.hermes/handoffs/jobs/`. If the PR exists on GitHub, the review is posted as a GitHub comment (`factory-job.sh:662`).

## Frontier CLIs are optional; Claude stays the merge reviewer (factory-106)

The factory installs and runs on the local engine alone. A frontier CLI (claude, agy, or another CLI behind an adapter) is opt-in, chosen per role (`coding`, `review`) in `config/frontier-cli.yaml` (committed default: none) or the checkout's untracked `config/frontier-cli.local.yaml`, written by `python -m factory.runner.frontier_cli choose`. `ops/install.sh` installs and signs in to none of them. It prints the choice (`frontier CLI: none configured (optional)` on a fresh install) and runs `ops/setup/agy-review.sh` only when agy is chosen or already installed.

The adapter contract lives in `factory/runner/frontier_cli.py`: `name`, binary lookup, a `probe()` that sends no prompt, `needs_login()`, `argv(prompt, mode)` with a read-only `review` mode, `run()`, and `login_hint`. Sign-in is lazy. It is checked on the first real `run()`, or by `python -m factory.runner.frontier_cli test <name>`. A CLI that isn't signed in stops that turn with `sign in to <cli>: <hint>` and never crashes local work. Adapters never read credentials.

The claude and agy adapters mirror the existing command lines (`factory/runner/scope.py` for the Claude build, `ops/hermes/factory-job.sh` for the Claude review and agy). `tests/test_frontier_cli.py` pins them. `factory-job.sh` keeps its own calls. It reads the selection in one place only: to decide whether a round is local-only (next section). A host with `claude` or `agy` installed never counts as local-only, so rounds on the reference host are unchanged.

The merge gate is unchanged: `factory-review-merge-gate.sh` and `factory-merge-pr.sh` still accept only a Claude review route. Reviews from agy or any other CLI are advisory. A local-only install can build, test and open PRs, but it can't merge without a Claude review. Changing the merge-authorizing reviewer is an owner decision for a separate card.

## Local-advisory review (factory-121)

Before this card, a local-only install had no reviewer at all after the coding round: the merge gate needs a Claude route, and nothing else reviewed. The obvious substitute, `hermes -z "<review prompt>"`, is unsafe. Hermes is a tool-using agent. During a measured "review" (2026-11-29, fresh-install VM, 4B model) it tried `write_file` on the reviewed file, `execute_code` and web tools. A plain chat completion with no tools gave a useful review, but the small model looped and never printed a `VERDICT:` line.

**When it runs.** Before the review, `ops/hermes/factory-job.sh` runs `python -m factory.runner.local_review is-local-only`. The answer is yes only when the frontier-CLI selection is empty for both roles **and** no `claude` or `agy` binary is found. Then the round makes no Claude, agy or Hermes call for the review. Otherwise the existing Claude/agy review path runs unchanged, including the factory-85 quota window.

**What it does** (`factory/runner/local_review.py`, the `review` subcommand):

* One POST to `<base>/chat/completions` on a **loopback** URL: `http://127.0.0.1:8000/v1`, or `$FACTORY_LOCAL_REVIEW_BASE_URL`. Any other host is refused, so the diff stays on the machine. The model id is `$FACTORY_MODEL_ID`, else what the server lists (`factory.model.served`).
* **No tools.** The body has no `tools`, `tool_choice` or `functions` keys, and `post_completion` refuses a body that has them. It sends `temperature 0`, `max_tokens` 2048 and `stream false`: a system message and one user message with the card spec (capped at 20k characters) and `git diff <base>..HEAD` (capped at 120k characters).
* **Repetition guard.** When a line, or a block of up to 8 lines, first repeats 3 times in a row, the answer is cut after its first copy, and the review header says `truncated=yes`. `<think>` blocks are dropped.
* **Verdict.** The `VERDICT:` line is parsed with the same pattern as the job's grep; the last match wins, giving `APPROVE` or `CHANGES_REQUESTED`. No line means `advisory_verdict=none`. In the saved review the line is rewritten to `ADVISORY VERDICT (local, not merge-authorizing): …`, so nothing that greps review files can mistake it for a real verdict.
* The review goes to `<card>.r<N>.review.md` under a header saying it is advisory and not merge-authorizing, and is posted on the PR like any review. If the endpoint is down or the answer is empty, the command exits 1 and the file says why. The round still finishes, with `advisory_verdict=none`.

**What the round records.** The status is `done … review_route=local-advisory verdict=none local_advisory=<APPROVE|CHANGES_REQUESTED|none> hold=merge-reviewer-required`, followed by one `needs-action` report. No fix round is queued, because an advisory verdict does not drive rounds. The status token is `local_advisory=`, not `advisory_verdict=`, because several status readers (kanban card state, card memory, history, `factory-requests.py`) match `verdict=`; those readers now also only accept `verdict=` as a whole token, and the kanban board shows a local-advisory round as `blocked` (needs a merge-authorizing reviewer), never as approved or as a queued fix round. If `local_review` crashes without writing its review file, the job writes a one-line failure note there so the PR comment explains the round.

**The merge gate is unchanged.** `factory-review-merge-gate.sh` accepts only `hermes-cron-claude-native`, `hermes-cron-claude-tokenfile-fallback` and the factory-85 class-O `hermes-cron-agy-quota-window` route (which `factory-merge-pr.sh` re-checks). `local-advisory` falls into the catch-all and holds (rc 10). `factory-merge-pr.sh` refuses it too, even with `verdict=APPROVE`; `tests/test_local_review.py` runs both scripts against such statuses. Who can authorize a merge is still the owner decision above.

## Circuit breaker: Claude unavailable

When `circuit_breaker` flag is on (or shadow), and Claude is unavailable:

1. The router (`factory/breaker/router.py`) checks if `grok_interim_review` flag is on
2. If on, Grok performs interim review (not allowed for class-P cards)
3. Grok-reviewed PRs are tagged with a `[grok-reviewed]` label and queued for mandatory Claude re-review (`claude_rereview_queue` flag, on by default)
4. If neither Claude nor Grok is available, the card waits — nothing merges unreviewed

## Review queue

`factory/breaker/review.py:ReviewQueue` manages the Claude re-review pipeline:

- `enqueue(pr, merge_commit, card, engine, grok_verdict)` — adds a Grok-reviewed PR to the queue
- `drain(process_func, max_items)` — processes queued entries; `process_func` returns verdict (pass/changes/serious)
- States: `pending` → `passed` (claude-rereviewed), `changes_requested` (with fix card), or `reverted` (with revert PR)
- Serious issues (critical bugs) trigger a `mark_as_reverted` — the PR is reverted via `git revert` (never history rewrite) and a fix card is created

## The merge script

`factory-merge-pr.sh` (at `~/.hermes/bin/factory-merge-pr.sh`) handles the merge:

```bash
~/.hermes/bin/factory-merge-pr.sh <card-id>
```

Steps:

1. Runs the factory-71 hard Claude APPROVE gate before any GitHub call (lines 38-81): only the latest round counts; its status must be `done` with `tests=0` (or only the two tolerated live Strands flakes, `FLAKES`), and either the status has a Claude `review_route` with `verdict=APPROVE`, or a separate Claude review file for that round (`<card>.r<N>.review.md.claude`, or a newer `<card>.claude-review.md`) ends with `VERDICT: APPROVE`. agy reviews never satisfy the gate, with one exception: an agy APPROVE recorded under `review_route=hermes-cron-agy-quota-window` while the Claude quota window was active, for a class O card whose review file says "reviewed by agy (Claude quota out)" (factory-85, `python -m factory.runner.engine_quota merge-ok`; a read-only Claude re-review is queued for after the window, see [engine-fallback.md](../engine-fallback.md#claude-quota-window-factory-85)). Missing/unknown routes fail closed
2. Checks that the repo is private (via `gh api` confirming *this* repo is private — not checked against `config/repos.yaml` visibility; repos.yaml `visibility` is metadata only, no enforcement, line 84)
3. Finds the PR for the card (or accepts a PR URL as argument, line 87)
4. Creates a git bundle backup (`~/.hermes/backups/lsf-premerge-...`) before merging (line 89 — NOT via `scripts/backup_restore.sh`)
5. Retargets the old base branch (e.g. `factory/s0-guardrails`) to `main` if needed (line 90)
6. Checks that the PR base is `main` and there are no merge conflicts (lines 93-94)
7. Refuses the merge if the latest round's guest-suite gate is red (`guest=fail|blocked` in its status; factory-57, line 96)
8. Fetches `origin/$B` and `pull/<n>/head` and checks the fetched head equals the PR `headRefOid` (lines 100-106)
9. Runs the factory-141 standalone PR description gate (lines 118-125; `python -m factory.pr_description check` on the live title and body, including the hidden card comment, plus the leak check over the PR's commit messages via `--repo "$R" --range "origin/$B..<head>"`). A failed check, or a title that cannot be read, refuses the merge, before the design-impact gate, the smoke gate, pytest, and `gh pr merge`
10. Runs the factory-97 design-impact gate (lines 126-128; the PR body and title are read at lines 110-117; see [Design-impact gate](#design-impact-gate-factory-97)): the PR diff must touch `docs/design/` (and the Current plan section, or carry `Plan update: none — <reason>`), or the PR body or a merged commit must carry `Design impact: none — <reason>`. Fails closed, before any test or merge
10b. Runs the factory-143 live smoke gate (lines 129-137; see [Live smoke gate](#live-smoke-gate-factory-143)): the changed paths (`git diff --name-only origin/$B...<head>`, passed one per line through `--diff-file`) are checked, and a PR touching the model, planning or intake paths needs one real read-only call to the model served on :8000 to pass. A failed diff or a failed smoke call refuses the merge
11. Runs pre-merge pytest on a detached worktree checked out from `origin/$B` with the PR head merged in (line 193 — factory-71: tests run BEFORE `gh pr merge` at line 202, fails closed). The suite runs with `FACTORY_SKIP_LIVE=1` (factory-122), so `tests/test_strands_session_live.py` is skipped and never talks to the model on :8000 (those tests are also opt-in for the host suite and any other pytest run: they run only when `FACTORY_RUN_LIVE=1`); the flake retry below sets it too. Note: this skip only applies once the merge helper actually running is the post-factory-122 script — a later merge of #167 (using the then-installed helper, which had not yet picked up factory-122) still showed the tolerated `1 failed` retry of the live test; that is expected, not a regression. As a backstop, if the only failures are the two known live Strands flakes, they are retried once in the same worktree (`_tolerate_live_flakes`, line 154; pytest rc 1 only, the retry marker is flushed before the child runs — PRs #138/#140) and tolerated if still the only failures; any other rc or failure refuses the merge
12. Performs `gh pr merge --merge --match-head-commit` (line 202) — no force-push, no squash, no branch delete
13. Fast-forwards the local `main` checkout (or its tracking branch) with `git merge --ff-only` (line 206)
14. Runs the post-merge suite once more only when the merged tree is not the one already tested (see [Test once](#test-once-factory-171) below). When it runs: pytest on the updated `$B` (also with `FACTORY_SKIP_LIVE=1`, same flake retry), then `done` via `factory-report.sh`. A failure there is also recorded as a merged-path failure (`python -m factory.health_watch --record-failure`, signature = the failing test ids) for the [post-merge health watch](#post-merge-health-watch-factory-143). When it is skipped, the log says `post-merge suite skipped: identical to pre-merge tested tree`, the `done` report quotes the pre-merge result, and no failure record is written
15. Runs the factory-143 stale-artifact check (line 224, `python -m factory.stale_artifacts`; see [Stale installed artifacts](#stale-installed-artifacts-factory-143)); a non-zero rc sends `needs-action`
16. Runs the install-drift check (lines 228-233, `python -m factory.install_drift`; see below in this file and `factory/install_drift.py`). It compares the host copies of the factory scripts to the repo and only reports differences (stale, missing, or host-diverged); it never overwrites a host file. A non-zero rc sends `needs-action` with the summary line

Any failed check reports `needs-action` via `factory-report.sh` and exits 1 (line 20). A GitHub step that fails as github-unavailable exits 75 instead (factory-94, `docs/github-outage.md`). The script does not write `.failed` or `.merged` markers (those are handled by the orchestrator).

### Test once (factory-171)

The installed skills say to run the full suite once before done, and the reviewer prompt already tells Claude the merge gate runs it once on the merged result. The merge helper used to run it twice: on `origin/$B` merged with the PR head (step 11), then again on `$B` after `gh pr merge` (step 14), about 10 minutes for a tree that was usually identical.

- **Record.** When the pre-merge suite passes, `python -m factory.merge_tested_tree record` saves what was tested to `jobs/<card>.merge-<ts>.tested-tree.json`: `base` (the test merge's first parent, i.e. `origin/$B` at test time), `head` (its second parent, the PR head) and `tree` (`HEAD^{tree}` of the test merge).
- **Check.** After the merge and the fast-forward, `python -m factory.merge_tested_tree check` reads the merged base tip. Only when its first parent equals the recorded base, its second parent equals the recorded head and its tree equals the recorded tree does it print `post-merge suite skipped: identical to pre-merge tested tree` and exit 0. Anything else (the base moved because another PR landed in between, a different tree, the tip is not a merge commit, a missing or unreadable record, a git error) exits 1 with the reason (`post-merge suite runs: base moved: ...`), and the suite runs exactly as before. The skip never claims a pass without that SHA-and-tree match to a green pre-merge run.
- **Every target.** The same record and check apply to a card whose `Repo:` line names another target in `config/targets.yaml` (factory-154/156). Its pre-merge gate runs the target's own `test_command` on the target's base merged with the PR head; after the merge the target's base is fast-forwarded and, unless the check skips it, the same `test_command` runs again on that base (log `<card>.merge-<ts>.target-posttests.log`). A failure there fails the merge report (`needs-action`) but is not recorded with `health_watch --record-failure`, because the health watch's automatic revert acts on the factory repo only. The factory's own pytest no longer runs after a target card's merge.
- **Health watch.** A skipped run is not a failure and writes nothing. When the post-merge suite runs and fails, the merged-path failure is recorded as before, so the repeated-signature revert still works.

Tests: `tests/test_merge_pr_skip_duplicate_suite.py` (record/check on real temp repos; the whole helper with the fake `gh` for the default target and a second target: skip on an identical tree, a second run when the base moved, a post-merge failure recorded for the factory repo and not for the target).

### Design-impact gate (factory-97)

Every PR must keep `docs/design/` current, including the living work plan. A PR passes when **either**

- its diff (`origin/main...<PR head>`) touches at least one file under `docs/design/`, **and** it either changes the Current plan section in `docs/design/factory-design-consolidated.md` or carries a line `Plan update: none — <reason>`, **or**
- its PR body or one of the commits being merged (`origin/main..<PR head>`) has a line of its own: `Design impact: none — <reason>`.

The dash may be `—`, `–`, `--` or `-`; the label is case-insensitive and may carry a list or bold prefix. An empty reason, the literal `<reason>` (or any unfilled `<...>`), and filler such as `n/a` or `tbd` do not count, and neither does the phrase in the middle of a sentence.

Checker: `ops/hermes/design-impact-check.sh` (wraps `python -m factory.docs.cli design-impact`, `factory/docs/design_impact.py`). The same checker also requires a Current plan section change (or `Plan update: none — <reason>`) when the PR touches `docs/design/`. The builder can add a Done line with `python -m factory.docs.cli plan-update --item '...'`. The CLI defaults to `--plan-mode advisory` (or `FACTORY_PLAN_UPDATE_GATE`) so an older installed `factory-merge-pr.sh` will not refuse in-flight PRs the moment this lands; the repo merge helper passes `--plan-mode enforce`, which takes effect once that helper is reinstalled with `factory-job.sh` (same install window). Read-only, no network. Exit codes: **0** OK (or an advisory plan warning), **1** usage error (factory python missing, unreadable input, a git command failed), **2** no `docs/design/` change and no valid exemption line, or (enforce mode) a design touch with no Current plan update and no plan exemption.

Where it is enforced:

- **Builder prompt** (`factory-job.sh`, build mode): states the rule, so the engine updates `docs/design/` or writes the exemption line in a commit message. Factory-opened PR bodies are generated, so for factory cards the exemption normally lives in a commit message.
- **Claude review prompt** (`factory-job.sh:514-520`): the reviewer checks `git diff --name-only` and `git log` for the branch and must report a missing design touch plus missing exemption line as BLOCKING (so the verdict cannot be APPROVE), and a design-doc change that leaves the Current plan section untouched without a `Plan update: none — <reason>` line as BLOCKING, and a design doc left stale by the change as MAJOR.
- **`factory-merge-pr.sh`** (step 10 above): reads the PR body with `gh pr view --json body` and runs the checker on the fetched PR head. Any non-zero rc, or a PR body that cannot be read, refuses the merge before pytest and before `gh pr merge`.

This gate is separate from the factory-55b docs↔code drift gate (`ops/hermes/docs-drift-check.sh`, [docs-code-drift.md](../docs-code-drift.md)), which checks that specific doc claims still match the code. The drift gate runs on every round; the design-impact gate runs per PR.

### Live smoke gate (factory-143)

Mocked tests can miss a live model or intake failure, so a PR that touches `factory/model/`, `factory/inbox/`, `factory/s0/card_intake_plan.py` or `factory/s0/intake_plan_apply.py` must also pass one real call to the model served on :8000 before merge (`factory/smoke_gate.py`). The model id comes from the factory's served-model resolution (`factory/model/served.py`); a pinned `FACTORY_MODEL_ID` must appear in the server's `/v1/models` list. The call is a single read-only chat completion (`max_tokens` 16) to a loopback URL; the gate never starts, stops or restarts the server. If :8000 is unreachable, answers with no usable model, or returns an empty completion, the gate fails (exit 1) and the merge is refused; it never skips and never falls back to the default model id. PRs that touch none of those paths pass without a call. Tests: `tests/test_smoke_gate.py` (including the merge-helper fragment with a failing gate refusing the merge).

### Post-merge health watch (factory-143)

`factory/health_watch.py` runs on every 5-minute `factory-status-reaper.sh` tick once any `jobs/<card>.merged` marker exists (output to `jobs/health-watch.log`; a revert or a failed revert sends one `needs-action`). It fires on either trigger:

- **Idle with queue:** at least one queued card that is not held and not merged, 30 minutes have passed since the later of the newest `.merged` marker and the oldest live queue entry's `ts` (so a card queued after a quiet period is not a stall), and no `jobs/*.rN.status` was written since the merge. The offending card is that newest merge.
  The idle trigger stays quiet (healthy, with the cause in the reason line of `jobs/health-watch.log`) when the queue is not moving for a legitimate reason (`stall_cause`): a round is in flight (an `fj-*.pid` / `req-*.pid` whose pid is alive and whose command line is a factory job, the same rule as the pid-file check in `factory-detach.sh`, or a `jobs/*.rN.log` / `*.hermes.out` written within the idle window; a round that started before the merge only rewrites its status when it ends); a card's newest round status since the merge is `deferred: low memory`, `deferred: memory paused` or `aborted oom-resumable`; memory_degrade reports a pause or pending rounds (unreadable state counts as not paused); a pending request in `requests/state/waiting.json` targets the head of the live queue; or `~/.hermes/bin/factory-memgate.sh hermes` says low (20 s timeout; missing counts as not low). When it does fire, the reason names the evidence it checked. The repeated-failure trigger is unchanged.
- **Repeated merged-path failure:** the same failure signature was recorded twice (`--record-failure`; the merge helper records post-merge pytest failures with the failing test ids; a post-merge run skipped under [Test once](#test-once-factory-171) records nothing). The offending card is the card of the first failure with that signature, i.e. the merge after which it first appeared.

On a trigger it reads `merge_commit=` from `jobs/<card>.merged` (written by `factory-review-merge-gate.sh`), creates `revert/<card>-<ts>` from `origin/main` in a temporary worktree (the main checkout is not switched), runs `git revert -m 1 --no-edit <merge_commit>`, pushes the branch normally, runs `gh pr create` and `gh pr merge <branch> --merge --match-head-commit <revert commit>` inside that worktree, then removes the worktree. No force-push, no squash, no branch delete. Then it holds the offending card through the inbox hold path (`apply_decision`, which also drops it from `queue.json` so the rest of the queue resumes) and appends `reason: ...` to `tasks/<card>.hold`. A `jobs/<card>.reverted` marker (or `.revert-failed` when the revert could not complete, including a marker with no `merge_commit`) stops later ticks from acting on that card again. Other cards are never held or released. Tests: `tests/test_health_watch.py`.

### Stale installed artifacts (factory-143)

After every merge, `factory-merge-pr.sh` runs `python -m factory.stale_artifacts`. The installed `~/.hermes/bin/factory-cell-controller` carries a `<binary>.build-stamp` with the last `origin/main` commit that touched `controller/` (`git log -1 --format=%H origin/main -- controller/`). If the stamp is missing or differs, the binary is rebuilt with `cargo build --release` in a clean detached worktree of `origin/main`, the old binary is backed up to `~/.hermes/backups/factory-cell-controller.bak-before-stale-rebuild-<ts>`, and the new one is installed atomically with a new stamp. If the rebuild fails, the merged card is held through the inbox hold path with the reason and the helper sends `needs-action`. That card has already merged, so this hold is a marker and alert, not a queue stop; the `needs-action` report is what asks for a person. Exit codes: 0 fresh or rebuilt, 1 rebuild failed (hold written), 2 `origin/main` could not be resolved (nothing changed). This is the check that would have caught the 2026-12-02 stall (a Nov 24 binary missing the Dec 1 eligibility fix). Tests: `tests/test_stale_artifacts.py`.

### Post-merge self-install

The install-drift check above only reports. `python -m factory.self_install run` installs. It runs after every factory-repo merge (`factory-merge-pr.sh`, after the install-drift check) and on every `factory-status-reaper.sh` tick. That tick catches drift and retries installs that were waiting.

- **One map.** `ops/hermes/installed-components.json` lists each installed component: its repo source, its installed path under `HERMES_HOME` and its installer argv. A new component is added there and nowhere else. The request processor uses `install-factory-requests.sh`. The `ops/install.sh` FILES-table scripts use `install-factory-script.sh <src> <dest>`, which has the same busy guard, syntax check, backup and md5 verify. A test keeps the map in step with the FILES table.
- **Drift.** Each installed copy is compared with the blob on `origin/main`. A component that differs is installed only when the checkout file equals that blob. A component that is not installed at all is skipped; the first install is by hand.
- **Only when idle.** One shared busy guard decides: `factory/busy_guard.py` (`python -m factory.busy_guard`). Both installers run it, and `self_install` checks it once before running any installer. Only the factory's own work counts as busy: `factory-job.sh`, `factory-merge-pr.sh`, `strands_session.py`, or a runner under `factory-runners/` (`fj-`, `req-`, `unstall-chain`). A process counts only when that script is the program it runs, so an editor or `tail` naming the script does not count. A person's own agy, claude or codex session never counts. An agent CLI counts only as a child of a factory runner. The caller's own ancestors are skipped, so the post-merge run inside `factory-merge-pr.sh` is not blocked by its own merge. A refusal names each busy process (pid, start time, command head). If `ps` cannot be read, the guard fails closed. Exit 3 marks the component pending, and a later tick retries it. `--force-busy` is never passed, so a running round is never interrupted.
- **Health and rollback.** After an install, a health check runs. The default is a syntax check of the installed copy. For the request processor it processes one sample `release` request in a scratch home. On failure, the installer's backup is restored (a first install is moved aside to `backups/`), and one check-in alert goes out through the existing check-in ping. That component is not retried until main changes.
- **Manual only.** Entries marked `manual` are never installed: LaunchAgent plists, `config.yaml`, model servers. Any destination that looks like a plist, config, flags, secret or env file is also manual, as is anything outside `bin/`, `scripts/` or `lib/`. A change to the source of a manual entry on main is listed as "Needs manual install" until `python -m factory.self_install ack` records it.
- **Status and log.** `scripts/factory-status.sh` prints `Installed vs main:` followed by `in sync`, `pending (waiting for idle)` or `drift` with the component names. Every install attempt is appended to `$HERMES_HOME/state/self-install.log.jsonl` with the old and new md5 and the main commit. Tests: `tests/test_self_install.py`.

### Fresh-install gate for the OSS export (factory-137)

The OSS export (`python -m factory.export_pipeline`) is publication-ready only when a clean install of the exported tree has been shown to plan, build, review and merge a tiny app on the local model. `factory/fresh_install.py` does that check; `scripts/factory-fresh-install-check.sh` is the entry point.

**What the live check does** (`run`):

1. Exports the tree with the export pipeline (dry-run artifact, never pushed) and takes the squashed commit's tree hash (`git rev-parse HEAD^{tree}`; the same content gives the same hash on every export).
2. Clones the artifact into an isolated directory and refuses it if private config came along: `.env` files, `config/*.local.yaml`, a `.hermes` directory, class-P entries in `config/repos.yaml`, or a symlink out of the tree.
3. Runs the isolated tree's own `ops/install.sh` with a throw-away `HOME`, a scrubbed environment (no host tokens or settings), and stub `hermes`, `brew` and `launchctl`, so no host cron, package or LaunchAgent changes. The skills step runs as on any fresh install (`factory skills: installed`, or `NOT installed` with exit 0 when the skills repo is unreachable).
4. From the isolated tree, `app-job`: the local model writes a plan, builds `app.py` and `test_app.py` (a to-do app with `/`, `/about` and a JSON API) on a branch, the branch's tests run, and the local reviewer (`factory.runner.local_review`, no tools) reviews the diff. An `APPROVE` is merged into `main`. An explicit `CHANGES REQUESTED` or a reviewer error (for example the model server returning 503) feeds the next round (3 rounds). An inconclusive review (`advisory_verdict=none`, usually because the local model looped or the repetition guard cut the answer before the `VERDICT:` line) is not a change request: if that round's tests already passed, the branch is merged and the HTTP smoke check still has to pass.
5. Passes only when the merged app's tests pass **and** an HTTP smoke check loads `/` and `/about` from the app on a free loopback port.

The result (`pass` or `fail`) is written to `~/.hermes/state/oss-fresh-install.json` (`FACTORY_FRESH_INSTALL_RECORD` overrides) against the tree hash.

**How the export uses it.** By default (`--fresh-install-result auto`) the export looks up its own tree hash. A pass recorded in the last 7 days makes it publication-ready; a recorded failure makes the export unsuccessful (exit 1, `export UNSUCCESSFUL`); no recent result leaves it not publication-ready. There is no manual "pass" value, only a recorded run counts, and the slow live check is not run inline on each export. `--push` is refused unless the artifact already under `--out` has a recent pass (and is refused anyway without the maintainer's sign-off). The leak report shows the tree hash and the gate result.

**Model server invariant.** The check only reads `GET /v1/models` and POSTs chat completions to the already-running loopback server (`FACTORY_MODEL_BASE`, default `http://127.0.0.1:8000/v1`; any other host is refused). It never kills, starts, restarts or reconfigures :8000 or a co-host model and never calls `launchctl`; the app it smoke-tests runs on its own free port and is the only process it stops. `tests/test_fresh_install.py` checks this.

**Running it on the Mac.** With the model server already up on :8000: `scripts/factory-fresh-install-check.sh` (add `--work DIR` to keep the files, `--dry-run` to see the steps without contacting the server). From pytest: `FACTORY_LIVE_E2E=1 python -m pytest -q tests/test_fresh_install.py -k live`. The default suite uses fixtures (fake chat and reviewer, stub CLIs, a local stand-in skills repo) and never contacts :8000; `FACTORY_NETWORK_TESTS=1` adds the real pinned skills fetch.

**Weekly entry, disabled.** `ops/install.sh` creates the Hermes cron `factory-fresh-install-check` (`0 5 * * 0`, no agent) paused, and its wrapper does nothing until `~/.hermes/state/fresh-install-weekly.enabled` exists. Both stay off until the maintainer approves that weekly job on its own. Rollback: `hermes cron remove factory-fresh-install-check`.

**Daily OSS sync (enabled).** On 3 Dec 2026 the maintainer asked for a daily Hermes job to clean up and sync the export. `ops/install.sh` also creates `factory-oss-sync` (`0 1 * * *` PT, no agent, no catch-up). That job rebuilds the cleaned export, fails closed on scanner findings, and runs the live fresh-install e2e only when the factory is idle and `:8000` is already free; it never starts, stops or reconfigures the model server. After a pass it adds one new commit on the local public-repo clone and pushes only if `~/.hermes/state/oss-publish-approved` exists (the job never creates that file, never creates the public GitHub repo, and never force-pushes). Rollback: `hermes cron remove factory-oss-sync`.

### Card branch sync

Split pieces of one card edit the same files, so once one piece merges, the next approved piece usually conflicts with the base. Before calling the merge helper, `factory-review-merge-gate.sh` runs `factory-card-sync.sh <worktree> <card> <base> jobs/<card>.r<N+1>.note` in the card worktree, for every target repo alike:

- It fetches `origin/<base>` and `origin/card/<card>`.
- If the round rewrote the branch locally (for example the engine rebased it), the reviewed local head replaces the stale remote card branch with a lease pinned to the fetched remote sha. Only `card/<card>` is ever pushed; the base branch is never touched.
- If `origin/<base>` is not in the branch, it runs `git merge --no-edit origin/<base>`. A clean merge is committed and pushed fast-forward; the merge helper's pre-merge tests then run on exactly that tree.
- A conflicting merge is aborted, leaving the branch as it was. The script writes a "merge origin/<base>" instruction to `jobs/<card>.r<N+1>.note` (which `factory-job.sh` adds to the next round's prompt), and the gate stops with a `.failed` that says a fix round must merge the base, instead of calling the merge helper on a PR GitHub already reports as conflicting.
- Fetch or push failures, or uncommitted tracked changes, fall back to the old behaviour (merge the PR as it is on GitHub). `FACTORY_CARD_SYNC=0` turns the step off.

A `fix_round` request's `note` is also written to `jobs/<card>.r<n>.note` (appended to any existing note), so a "rebase onto main" request reaches the engine instead of only the request log.

### Merge-pending handling

When the merge script exits 0 but `git log --merges main` does not yet show the merge, the orchestrator (not the merge script) writes a `<card>.merge-pending` marker in `~/.hermes/handoffs/jobs/`. On later ticks, an approved card with that marker is never sent to the merge script again; there is no timeout that turns it into `.failed`. Once the merge is visible in the factory repo's git log, the card is in the tick's merged set and moves to `done`.

A card whose `Repo:` line names another target (`config/targets.yaml`, for example Plumerize) merges in that target repo, so the factory repo's git log never shows it. Early in each tick, `factory/kanban/target_merge.py` checks every merge-pending card of a non-default target:

- **Merged**: the target checkout's `origin/<base>` (after a best-effort `git fetch origin <base>`) has a merge commit naming the card (same parser as the factory log, `merge_commit_cards`), or `gh pr list --repo <slug> --head card/<card> --base <base> --state merged` reports a merge commit that is on `origin/<base>` (when the fetch failed, the local base may be stale, so GitHub's MERGED-into-base state is accepted without the ancestry check; after a good fetch a commit that is missing or not an ancestor is not merged). A `targets.yaml` that cannot be read skips the whole check for that tick. The orchestrator writes `jobs/<card>.merged` and `tasks/<card>.done` in the merge gate's format, renames the marker to `<card>.merge-pending.cleared-<YYYYmmdd-HHMMSS>` (never deleted), logs a `merge-pending-cleared` decision and adds the card to this tick's merged set, so the board moves it to `done`, the inbox queue prunes it and a sequential follower stops waiting in the same tick.
- **Stale marker**: `jobs/<card>.merged` or `tasks/<card>.done` already exists. The marker is renamed aside the same way; the existing markers are not rewritten.
- **Not merged yet**: nothing changes; the marker stays.
- **Fail closed**: a `Repo:` value that does not resolve, a missing target checkout, or a git/gh error means "not merged": the marker stays, nothing is marked merged or failed, and one `merge-pending-error` decision is logged per card per tick while the marker stays.

Factory-repo cards (no `Repo:` line or the default target) are untouched by this check. The Rust controller still reads the merged set from the factory git log; target-repo cards reach it through the `.merged` / `.done` markers.

### Safety guarantees

- **No force-push** — The script never uses `--force` or `--force-with-lease`
- **No history rewrite** — Merge commits are linear; no rebase/amend on main
- **No `--delete-branch` on merge** — `factory-merge-pr.sh` still does not pass `--delete-branch` to `gh pr merge`. GitHub's "automatically delete head branches" repo setting already removes merged PR heads. Finished-card branch cleanup (below) then removes that card's leftover `wip/timeout-split/*` snapshots and its merged card branch, which the weekly pruner misses because those snapshots have no merged PR at the exact tip.
- **Private repo check** — Checks via `gh api` that *this* repo (local-llm-software-factory) is private (line 84); `config/repos.yaml` visibility is metadata only, no enforcement
- **Bundle backup** — `git bundle create` to `~/.hermes/backups/` (line 89), NOT via `scripts/backup_restore.sh`
- **Design docs kept current** — The factory-97 design-impact gate refuses a PR with no `docs/design/` change and no `Design impact: none — <reason>` line, and refuses a design-doc change that does not update the Current plan section and has no `Plan update: none — <reason>` line
- **No kill switch check** — The script has no kill switch integration

The script is at `~/.hermes/bin/factory-merge-pr.sh` (external to this repo).


### Auto-delete merged branches (best-effort)

The job gate (`ops/hermes/factory-job.sh`, at job start, for the card's slug) and, after a successful merge, the
merge path (`ops/hermes/factory-merge-pr.sh`) run
`python -m factory.targets_repo_settings ensure --apply`, which PATCHes the target repo with only
`delete_branch_on_merge=true` when the factory has admin rights on a repo owned by `jaingxyz` (case-insensitive;
never a fork or parent repo). It is best-effort: any failure is swallowed and never fails the merge. Every
decision is appended to `jobs/target-repo-settings.jsonl` in the jobs dir that is passed in.

### Auto-delete-head-branches setting (weekly)

The weekly maintenance pass also ensures GitHub's "automatically delete head branches" setting is on for every owned target repo (`factory/targets_repo_settings.py`). It reads each repo once, acts only when the caller is an admin and the owner is `jaingxyz` (never a fork's parent/source repo), PATCHes only `delete_branch_on_merge=true` (never `visibility` or `private`), confirms the read-back, and logs every decision to `jobs/target-repo-settings.jsonl`. gh failure, bad JSON or any exception skips the slug and is recorded in the report errors; the pass never aborts. The setting is applied even though the weekly cron is otherwise a dry run: turning it on deletes nothing, so it is not gated by `--apply`.

### Finished-card branch cleanup

When a card finishes (`tasks/<card>.done`; the merge gate also writes `jobs/<card>.merged`, but a hand-written `.done` is enough), `python -m factory.runner.branch_cleanup` deletes that card's leftover `wip/timeout-split/<card>-rN` snapshot branches and its merged card branch (`card/<card>`, or `direct/<name>` when the card is `direct-<name>`), both on the remote (`git push origin --delete`, never force) and locally. A `git fetch --prune` runs first so stale remote-tracking refs (for example a PR head GitHub already deleted) are not treated as live. Every SHA is appended to `jobs/branch-cleanup.jsonl` before the delete, and a result line is appended after.

It never deletes a branch for a queued, running, or held card. A leftover `.hold` on a card that is already `.done` (the usual timeout-split parent) does not protect it. A WIP snapshot is also kept while any queued, running, or held-unfinished card still names it in a `Base:` line, because timeout-split children start their worktree from that snapshot. If queue, waiting, hold, or running state cannot be read, it deletes nothing. A `card/` or `direct/` branch that still has unique unmerged content is skipped. WIP snapshots may not be ancestors of main; after the SHA is logged they are removed locally with `git branch -D`. A local branch that is still checked out in a worktree is left in place. A remote ref that no longer exists is treated as already gone; the tracking ref is pruned and the failing delete is not retried every tick.

The merge gate calls this for the card it just marked `.done`. The status reaper sweeps all finished cards on each tick (best-effort; a failure does not fail the tick). This is separate from weekly maintenance (`factory/maintenance/weekly.py`), which only reports unless `--apply` is passed and only deletes a remote branch when a merged PR exists at the exact recorded tip.

### Merge check-in ping

Right after the merge gate writes `jobs/<card>.merged`, it runs `python -m factory.kanban.merge_checkin ping` for that card. This sends one short check-in through the existing webhook sender in `factory/kanban/idle_watchdog.py`, with status `merged`, the card's board (`board_order.board_for_card`, the same rule the kanban mirror uses), the card id as the feature, and a summary of at most 500 characters. The summary holds the card title, PR URL, merge time and rounds used (`unknown` when not recorded), plus the number of live queued cards left (merged, done and held cards are excluded) and the next card id.

- Once only: `jobs/<card>.merged.pinged` is written only after an HTTP 2xx. An fcntl lock (`.merged.ping-lock`) stops the gate and the reaper from sending at the same moment.
- Bounded retry: each attempt is counted in `jobs/<card>.merged.ping-attempts`. Each tick, the status reaper runs `merge_checkin sweep`, which retries cards that have an attempts file and no `.pinged` marker, up to 3 attempts in total. Then it logs "giving up" once and stops. Merges that never had an attempt are never swept, so old merges are not pinged.
- Never blocks a merge: the POST has a 5 s inner timeout and an 8 s hard outer limit. A hang or an error counts as a failed attempt, and the CLI always exits 0. Results go to `jobs/merge-checkin.log`. Webhook values and payload bodies are never logged.
- No webhook env file: the ping is skipped quietly and no attempt is counted.

## Post-pr checklists

After a successful merge, the following post-merge tasks are performed:

1. The card is marked merged (`.merged` marker created by the orchestrator)
2. The kanban board is updated to `done` (by the orchestrator, not the merge script)
3. The review file (`<card>.r<N>.review.md`) remains as an artifact for learning

No Langfuse score is posted at merge time; when `langfuse_scores` is on, scores are emitted per round from `factory/runner/postflight.py:61`.

---

See also:
- [Card Lifecycle](card-lifecycle.md) — states, markers, rounds
- [Flags & Kill Switch](flags-and-kill-switch.md) — circuit_breaker, grok_interim_review, claude_rereview_queue flags
- [Architecture](architecture.md) — CircuitBreaker, Router, ReviewQueue modules

## Merge-progress watch

Activity is not progress. The idle and stall watches look at running jobs and at `jobs/` files changing, and a card that times out, is split and is retried keeps rewriting those files. On 4 Dec 2026 one card family ran about seven hours without a merge while the queue grew from 4 to 8 cards, and every watch said healthy.

`factory/progress_watch.py` (read-only) compares the newest card merge (`jobs/*.merged`, else the newest merge on main) with now. When nothing has merged for `FACTORY_NO_PROGRESS_HOURS` (default 3) and a card is queued or running, the status is `no-progress`. The report names the card family (an id without its trailing split letters) with the most rounds that ended failed, aborted or empty and the most split children created since that merge. Run it by hand with `python -m factory.progress_watch --jobs-dir J --tasks-dir T --queue-file Q --repo R` (exit 3 = no-progress, `--json` for machine output).

`ops/hermes/factory-status-reaper.sh` runs it on every 5-minute tick and sends one `escalation` report per hour while the condition holds. Escalations always pass the report gate. A no-progress report means: fix the loop (task scope, engine, test hang, model memory) instead of letting more splits pile up.

Limits: merge time is the latest of `jobs/*.merged`, `tasks/*.done`, `jobs/<card>.merge-pending` (and the `.merge-pending.cleared-<ts>` file it is renamed to) and the newest merge commit on the factory repo main, so hand-made merges and merges in any target repo count. Since 2026-12-08 a live, progressing `factory-merge-pr.sh` (any card) also makes the verdict `ok`: a merge in progress is progress. A hung merge helper (no progress for an hour) does not count. Only timeout splits (task text carrying `hermes_timeout_split`) count as split children. A factory paused on purpose (kill switch, low-memory pause, disabled cron) with cards queued for more than the threshold is also reported, so read the report as a prompt to look.
