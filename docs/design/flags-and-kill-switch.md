# Flags and Kill Switch

Every feature flag lives in `config/factory-flags.yaml`. This document lists all flags, their values, meanings, and current defaults.

## All flags

Full list from `config/factory-flags.yaml` (read directly at runtime by `factory/flags.py:get_flag()`):

| # | Flag name | Allowed values | Current default | Description |
|---|-----------|---------------|-----------------|-------------|
| 1 | `kill_switch` | `off` \| `on` | `off` | Stops all paid paths and cloud workers; routes everything to local Qwen. Also triggered by `config/cost-caps.yaml` `kill_switch: on` or presence of `state/KILL` file. See kill switch below. |
| 2 | `model_registry` | `off` \| `on` | `on` | When on, resolves endpoints from `config/model-endpoints.yaml` via `MODEL_ENDPOINT` env var. When off, uses `http://localhost:8000/v1` directly. Controlled by `factory/model/registry.py:resolve()`. |
| 3 | `circuit_breaker` | `off` \| `shadow` \| `on` | `on` | Per-engine circuit breaker (S1b). Closed/open/half_open transitions. `shadow` logs decisions but doesn't apply them. |
| 4 | `grok_interim_review` | `off` \| `on` | `off` | Only effective when `circuit_breaker=on` AND Claude breaker is open. Uses Grok for interim review. Class-P cards: never Grok (see class-P/local-only). Controlled by `factory/breaker/review.py`. |
| 5 | `claude_rereview_queue` | `off` \| `on` | `on` | Grok-interim-reviewed PRs queue for mandatory Claude re-review. Queue is empty today but active — ensures no grok-reviewed merge goes unreviewed. Controlled by `factory/breaker/review.py:ReviewQueue`. |
| 6 | `stall_detection` | `off` \| `shadow` \| `on` | `on` | Detects stalled rounds (no commits or test progress for N=15 min). `off` = never reports a stall (today's behaviour). `shadow` = logs a stall (action='log' only). `on` = escalates (caller ends the run). Controlled by `factory/s0/stall.py`. |
| 7 | `escalate_after_one_round` | `off` \| `on` | `off` | Engine escalation (factory-50): after N failed local (strands/hermes) rounds the next round is built by Claude by default (see `escalation_engine`; Claude still reviews). When on, N=1; when off (default), N=2. Kill switch on => escalation refused; never past the card round cap. Policy in `factory/s0/escalation.py`, wired by `factory/runner/escalation_route.py` (`docs/engine-escalation.md`). |
| 8 | `langfuse_scores` | `off` \| `on` | `on` | Per-card Langfuse scores (ci_result, claude_verdict, fix_rounds, wall_time_s, tokens, cost_usd, engine). Posted to self-hosted Langfuse (default `http://localhost:3000`). Spools locally (`state/langfuse-spool.jsonl`) if Langfuse is down. Controlled by `factory/s0/langfuse_scores.py`. |
| 9 | `engine` | `hermes` \| `strands` | `hermes` | Live local builder (S2/S3). Honored by `factory/kanban/engine_choice.py:choose_engine` (round-1 and local retries, read from the installed checkout, never FACTORY_DATA_ROOT) and by `factory/engine/engine_select.py:get_engine()` (tests/bench). Default `hermes` (the maintainer 2026-11-22: Hermes on MLX :8000). Rollback: set `strands` (restores Strands-first defaults; no `strands.broken` marker required). |
| 10 | `strands_shadow` | `off` \| `dryrun` | `off` | When `dryrun`, Strands runs alongside the primary coder in a separate throwaway worktree. Never pushes, commits, or opens PRs. Never touches class-P data. Writes comparison rows to `state/shadow/<card>.json`. Controlled by `factory/engine/shadow.py`. |
| 11 | `antigravity` | `off` \| `trial` \| `on` | `off` | Enables the Antigravity (agy) cloud engine (S4). Refuses class-P cards always. Refuses under kill switch. Refuses when the agy circuit breaker is open. Controlled by `factory/engine/antigravity.py`. |
| 12 | `decider` | `off` \| `shadow` \| `on` | `shadow` | S5 engine/route recommendation (factory-15/43f/52). `off` = no-op. `shadow` = once per build round `python -m factory.runner.decider_shadow` probes headroom, runs the rules-only `decide()` and, when configured, the d3 decision model from `config/decider.yaml` (default `vllm-sr/d3-flash` on vllm-metal, fallback `vllm-sr/d3-mini`, then the heuristic), and appends one row to `$WT/state/shadow-decisions.jsonl`; the applied engine never changes. `on` is refused (rc 2, routing unchanged). Rollback = set `off`. Controlled by `factory/decider/decider.py`, `factory/decider/model.py`, `factory/runner/decider_shadow.py`. See `docs/s5-decider.md`. |
| 13 | `personal_memory` | `off` \| `readonly` | `off` | S6 personal-memory adapter (not part of factory build/ship; factory-56a/56b). `off` = PersonalMemory unusable. `readonly` = read-only access to the external KB directory. Controlled by `factory/memory/personal_memory.py`. See `docs/s6-personal-memory.md`. |
| 14 | `controller` | `launchd` \| `rust-shadow` \| `rust` (legacy: `off`→`launchd`, `shadow`→`rust-shadow`, `on`→`rust`) | `rust` | S7 Controller. Loader maps legacy values to S7 modes. Live value is `rust` as of the 2026-11-24 factory-65 cutover (start-pick/ready-set parity matched over the idle soak; the maintainer approved rust cutover 2026-11-16 if exit criteria pass). Rollback: `controller: rust-shadow` or `controller: launchd`. Controlled by `factory/flags.py:get_controller_mode()`. |
| 15 | `cloud_cell` | `off` \| `approved` \| `on` | `off` | S8. `off` refuses every cloud cell start; `approved` (the maintainer's budget sign-off) and `on` both let a cloud entrypoint start. Missing/unparsable/unknown values read as `off`. Read by `factory/flags.py:get_cloud_cell_flag()` / `cloud_cell_allows()`. Enforced only on cloud entrypoints: `factory/cell/cloud.py:RefuseUnlessCloudApproved` refuses `start()`/`scale_to()` unless `approved`/`on` (`stop()`/`scale_to_zero()` are never blocked by this flag), and the Rust burst stub (`controller/src/burst.rs`) applies the same rule and then always refuses; see `docs/cell-controller.md`. Local runtimes (`LocalLaunchdRuntime`) are **not** gated on it. The kill switch is checked first and wins over `approved`/`on`. Real burst logic is deferred to S8/46e (factory-46e). |
| 16 | `learning_log` | `off` \| `on` | `on` (L0) | Append-only JSONL of routing decisions and outcomes (`state/learn/decisions.jsonl`). When off (default at code level, but currently overridden by the file default of `on`), all entry points are no-ops. Class-P rows store IDs only — no prompt, code, or message content. Controlled by `factory/learn/decisions.py`. |
| 17 | `auto_stall_recovery` | `off` \| `on` | `on` (Card 21) | Auto-retry stalled/failed hermes rounds on strands. Writes `.note` files with stall reason, log lines, review findings. Enforces a 2-retry cap; exceeded retries escalate. Controlled by `factory/runner/auto_recovery.py`. |
| 18 | `kanban_orchestrator` | `off` \| `on` | `on` (Card 19) | Board-driven factory orchestrator. `tick()` runs periodically on a 5-minute cron schedule. Discovers card states, updates kanban columns, starts rounds, handles merge transitions. Controlled by `factory/kanban/orchestrator.py`. |
| 19 | `learning_loop` | `off` \| `on` | `on` (Card 23) | Learning loop advisor and card memory. Advisor recommends engine and expected rounds; card memory builds running history from PR comments (or offline fallback). Controlled by `factory/learn/advisor.py` and `factory/learn/card_memory.py`. |
| 39 | `lesson_auto_approve` | `off` \| `on` | `on` (factory-110) | Sub-setting of `learning_loop` (no effect when `learning_loop` is off). On = the `record-outcome` hook auto-approves a `proposed` lesson seen on >= 2 distinct source cards once a card that received it (advice row) merged at or after the injection round, or one of its source cards merged; and retires (`retired`, kept, never injected) an `approved` lesson after >= 2 consecutive failed rounds, at or after injection, in which Claude raised the lesson's own blocker theme again. Every change is a JSON line in `state/learn/lesson-status.log`; `lessons.json` is backed up to `lessons.json.bak-<UTC stamp>` (newest 20 kept) before each write. Off (or key missing) = statuses change only by hand. Approved by the maintainer 2026-11-29. Controlled by `factory/learn/lessons.py` (`is_on_lesson_auto_approve()`, `apply_auto_status()`). See `docs/learning-loop.md`. |
| 45 | `lesson_levels` | `off` \| `on` | `on` (factory-172) | Sub-setting of `learning_loop` (no effect when `learning_loop` is off). On = two-level lessons: global lessons stay in `state/learn/lessons.json`, lessons for one target repo go to `state/learn/projects/<target>/lessons.json` (target from the card's `Repo:` line via `factory/targets.py`; an unlisted repo uses the repo name from its `Repo:` line). The `record-outcome`, `postflight` and `capture-lessons` hooks capture proposed lessons from CHANGES_REQUESTED BLOCKING/MAJOR findings, aborted/failed round causes (out of memory, stall, empty round, test failure) and explicit `lesson:` / `Fix/rule:` notes; similar lessons merge; a lesson with no use and no new evidence for `stale_days` (60) is retired. The `advise` hook injects approved target lessons then general lessons within `token_budget` (600 tokens, `config/lesson-levels.yaml`), and writes `<jobs>/<card>.rN.lessons.json`. Off (or key missing) = global-only "Lessons from past cards" as before. Approved by the maintainer 2026-12-05. Controlled by `factory/learn/lesson_levels.py`. See `docs/learning-loop.md`. |
| 20 | `self_tuning` | `off` \| `shadow` \| `on` | `shadow` | 43h4/factory-49. `off` = tuner/decider never called. `shadow` = once per build round `ops/hermes/factory-job.sh` runs `python -m factory.selftune` (right after the decider shadow line, never fails the round); it appends per-engine cap recommendations to `$HERMES_HOME/state/self-tuning-shadow.jsonl` and rewrites the digest section; engine and caps are never changed and nothing is written to the worktree. `on` = also applies safe learned caps (audit in `$HERMES_HOME/state/self-tuning-apply-audit.jsonl`; rollback = set `shadow`). Controlled by `factory/selftune/shadow.py` and `factory/selftune/apply.py` (getter `factory/flags.py:self_tuning_mode()`). |
| 21 | `kanban_claim_lane` | `off` \| `on` | `off` | factory-61. Hermes Kanban control plane: tick claims from board Ready order, factory-job.sh claim/heartbeat/review/block/complete; flipped only by the guarded migration (`python -m factory.kanban.lane_migrate apply`); rollback = `lane_migrate rollback` (sets off). Controlled by `factory/kanban/claim_lane.py`. |
| 22 | `qwen_lora` | `off` \| `on` | `on` | Card 38. On since 2026-11-01 (approved by the maintainer). QLoRA fine-tune of Qwen on review/fix pairs. Job skips until >=133 review/fix pairs exist; first promotion is standing-approved (the maintainer 2026-11-26 11:05 AM PT) if the recorded eval beats the baseline by the promotion margin (0.05), with auto-rollback. Read by `factory/tuning/job.py` (`FLAG_NAME = "qwen_lora"`, lines 195-199) and the weekly cron wrapper `ops/tuning/lora-cron.sh`. Serving state, pair gate, runs, evals and promotion/rollback history are shown read-only in the factory-metrics LoRA section (factory-98); the dashboard adds no flag and never trains, promotes or rolls back. factory-99 adds no flag either. Its GPU pre-flight, config ladder and training pause (`factory/runner/lora_pause.py`) are always on whenever the job trains. The pause is honoured by the collector and by `memory_degrade tick`/`gate` even when `memory_degrade` is off. |
| 23 | `card_sizing_review` | `off` \| `on` | `off` | Card 43g. Controlled by `factory/s0/card_sizing_review.py`. |
| 24 | `parallel_slots` | `off` \| `shadow` \| `on` | `off` | factory-62. Off = single slot (unchanged); shadow = log second-slot decisions to `state/controller/shadow.jsonl` only; on = `slots_total` 2. Controlled by `factory/kanban/parallel_slots.py`. |
| 25 | `kb_sweep` | `off` \| `on` | `off` | S6/M2. Gates the external KB sweep cron (Hermes-owned, not a factory-job dependency; factory-56a/56b). Off = KB MCP registration + cron sweep inactive; the sweep script is a no-op. Toggled by the Hermes-owned enable/disable-memory scripts; see `ops/hermes/HERMES-OWNED.md`. |
| 26 | `kb_mcp` | `off` \| `on` | `on` | S6/M3. KB MCP server. Controlled by `factory/kb/server.py`. |
| 27 | `worker_kb` | `off` \| `on` | `on` | S6/M5. Worker KB read. Controlled by `factory/kb/client.py`. |
| 28 | `memory_provider` | `builtin` \| `kb` | `builtin` | S6/M4. MemoryProvider plugin. Factory build/ship uses `builtin` (factory-56a); `kb` = KB-backed provider for the separate personal agent. Controlled by `factory/memory/provider.py`. |
| 29 | `agy_skip_permissions` | `off` \| `vm` | `off` | factory-67. `off` = every agy round uses the factory-62 safe command (`--mode accept-edits --sandbox --settings`, no skip flag). `vm` = an agy build round may run `--dangerously-skip-permissions` **only inside the isolated Tart VM** `factory-isolated-macos` (guest clone over `tart exec`; only verified commits come back), and only when `antigravity` is `trial`/`on`, the factory-64 scope gate is installed, the worktree/cwd/`FACTORY_WORKTREE` checks pass, the card is class O and names agy. Read from the installed checkout only. Enable: `python -m factory.runner.agy_vm enable`; one-command rollback (also automatic on a failed trial, class-P guard trip or refusal miss): `python -m factory.runner.agy_vm rollback` (sets this, `antigravity` and `parallel_slots` off). Controlled by `factory/runner/agy_vm.py`; see `docs/agy-skip-permissions-vm.md`. |
| 30 | `overlap` | `off` \| `shadow` \| `on` | `off` | factory-84. Off = no overlap round (unchanged). Shadow = while the one in-flight card is in its Claude review, log the overlap decision to `state/controller/shadow.jsonl` (`row_type: "overlap"`) only. On = the tick starts one overlap round (next eligible card, local strands only) and pauses it when the review lands so the fix round / merge gate goes first. Controlled by `factory/kanban/overlap.py`; see `docs/overlap-during-review.md`. Flip to `on` needs the maintainer approval after tests pass; rollback = set `off`. |
| 31 | `stall_escalation` | `off` \| `on` | `on` | factory-86. On = the 5-min Hermes cron `factory-stall-escalate` (`factory/runner/stall_escalate.py`, read-only) escalates a factory stall of more than `stall_escalation_minutes` to Taskfree via `factory-report.sh` (`escalation`, then `escalation-resolved`), one post per reason per 60 min. Off = the cron is a no-op. Default `on` approved by the maintainer for factory-86; rollback = set `off`. See `docs/stall-escalation.md`. |
| 32 | `stall_escalation_minutes` | `5` \| `10` \| `15` \| `20` \| `30` \| `45` \| `60` | `15` | factory-86. Minutes a stall must last (after Hermes' self-fix window) before `stall_escalation` posts. |
| 33 | `hermes_builder_proxy` | `off` \| `on` | `on` | factory-90. On = factory Hermes build rounds (the `factory-builder` profile, `factory/runner/hermes_builder.py`) send model calls through the token proxy, tagged `http://127.0.0.1:18000/tag/hermes/<card>/<round>/v1`, so the ledger records Hermes rounds and the factory-91 memory admission applies (`--provider custom --base-url`); when `:18000` does not answer the round goes to `:8000` directly. Off = Rapid-MLX `:8000` directly. Read from the installed checkout. Flipped on by the factory-91 card (the maintainer, 2026-11-22: "route the factory builder through it", default on); rollback = set `off`. See `docs/s2-coding-engine.md`. |
| 34 | `skills_autopromote` | `off` \| `shadow` \| `on` | `off` | factory-48a (L1a, plan v3 §12.5). `off` = no-op. `shadow` = `python -m factory.learn.skills_promote` writes skill candidates (`SKILL.md`, `skill.diff`, `meta.json`) under `state/learn/skill-candidates/<card>/` for merged cards with a Claude `APPROVE` and a green merge-gate test run; the Hermes skills dir is never written. `on` = also writes `$HERMES_HOME/skills/factory-learned/<card>/SKILL.md`. Class-P cards and candidates with class-P markers are always refused. Flip to `on` needs the maintainer's approval; rollback = `off`. Controlled by `factory/learn/skills_promote.py` (getter `factory/flags.py:skills_autopromote_mode()`). See `docs/learning-loop.md`. |
| 35 | `bandit` | `off` \| `shadow` \| `live` | `off` | factory-48b (L1b, plan v3 §12.6). `off` = no-op. `shadow` = once per build round (from `python -m factory.runner.decider_shadow`) a pure-Python epsilon-greedy bandit picks the engine it would use and appends one row to `state/learn/bandit-shadow.jsonl`; the applied engine never changes. The pool is filtered by data class (class-P: no pick, IDs only), kill switch (local engines only), budget (no paid `agy` at $0), the `antigravity` flag, open/half-open breakers and headroom. `live` is reserved and refused (no row, routing unchanged). Controlled by `factory/learn/bandit_shadow.py` (getter `factory/flags.py:bandit_mode()`). See `docs/learning-loop.md`. |
| 36 | `prompt_variant` | `off` \| `shadow` \| `on` | `off` | factory-48c (L2 GEPA scaffold, plan v3 §12.7). `off` = no-op. `shadow` = `python -m factory.learn.gepa_scaffold` turns recurring BLOCKING/MAJOR Claude review findings from class-O cards into candidate versions of the SDE build instructions (`ops/hermes/factory-job.sh`) or a skill file, with diffs, scores and a Pareto front, under `state/learn/prompt-candidates/<target>/<run>/`; live prompts are never written. `on` is reserved and refused. Rollback = the previous prompt version in git. Controlled by `factory/learn/gepa_scaffold.py` (getter `factory/flags.py:prompt_variant_mode()`). See `docs/learning-loop.md`. |
| 37 | `memory_admission` | `off` \| `shadow` \| `on` | `on` | factory-91. On = the token proxy `:18000` checks memory headroom (vm_stat, memory_pressure, swap, Metal wired headroom) against an estimate for each local model request (prompt tokens x KV bytes/token + margin, `config/memory-admission.yaml`): it is sent when it fits, else waits (bounded, `queue_timeout_s`) and is then refused with 503 `busy: low memory` + `Retry-After`; requests of `big_request_tokens` or more run one at a time (FIFO). Shadow = decide and log to `state/memory-events.jsonl` only. Off = forward at once. Read from the installed checkout (cached 10 s). Default `on` per the factory-91 card; rollback = set `off`. Controlled by `factory/runner/memory_admission.py`; see `docs/oom-guard.md`. |
| 38 | `memory_degrade` | `off` \| `on` | `on` | factory-91. On = a local model OOM is resumable: the Hermes builder checkpoints (WIP commit) and continues in a fresh smaller session with a handoff note; a round that still ends in OOM is `aborted oom-resumable`, its continuation r+1 runs on the same local engine (now, or after a memory pause); sustained low headroom with refused/OOM requests pauses new rounds and resumes them by itself. OOM never trips `qwen_local` or queues a cloud coder. Off = the factory-43b/43c breaker + fallback path. Default `on` per the factory-91 card; rollback = set `off`. Controlled by `factory/runner/memory_degrade.py`; see `docs/oom-guard.md`. |
| 39 | `local_factory_skill_promote` | `off` \| `on` | `on` | Default local-factory skill (`ops/hermes/skills/local-factory`, installed with the factory-builder profile). `on` (shipped default) = after cards finish, the learning loop may draft a candidate `vN+1` that edits only the Learned section (core rules are protected), then auto-promote it after lint/tests, a Claude review on the existing $0 path, and a metrics gate (the next K cards, default 3, have a first-round approval rate and rounds per card no worse than the current version, using per-round model/version records when present). `off` = feature rollback: draft, canary, promote and auto-rollback are no-ops. Operator rollback: `python -m factory.learn.local_factory_skill rollback [vN]`. Metrics regressions roll back automatically. Controlled by `factory/learn/local_factory_skill.py` (getter `factory/flags.py:local_factory_skill_promote_mode()`). See `docs/learning-loop.md`. |
| 40 | `hermes_timeout_split` | `off` \| `on` | `on` | t-ref. On = a Hermes watchdog timeout or stall does not hand coding of the parent to Claude; Claude reviews the partial work, uncommitted work is saved to a WIP branch, and smaller sub-cards are queued with `Engine: hermes (fallback: claude).` based on that branch. A card that is already a timeout-split child does not split again; it takes the Engine-line Claude fallback instead. Off = rollback to the Engine-line hermes timeout -> declared-fallback coding. A missing key reads as on. Controlled by `factory/runner/timeout_split.py`. See `docs/engine-fallback.md`. |
| 41 | `vm_idle_stop` | `off` \| `on` | `off` | factory-127. Off = the on-demand headless VM is never auto-stopped. On = `python -m factory.vm_ondemand idle-stop` asks for a clean stop when the VM is up, no live lease is held (`jobs/vm-ondemand.lease`), no `tart exec` is running and the VM has been idle for 20 min. The default mechanism is report-only, because no clean stop is available without new privileges. `--mechanism guest-sudo-shutdown` works after a one-time guest sudoers rule. It never force-stops the VM (no `tart stop`/`delete`, no SIGKILL/SIGINT). Controlled by `factory/vm_ondemand.py`. See `docs/autonomy-policy.md`. |
| 42 | `card_intake_plan` | `off` \| `shadow` \| `on` | `on` | factory-133. Intake planning: when on/shadow, gather lessons (approved lessons used today, KB recall when `worker_kb` is on, engine-scope learnings) and the size estimate, append one JSON line to `state/intake-plan.jsonl` (including the frontier breakdown verdict and the Claude plan-grill verdict, or a skip reason); off = no-op. Missing key or bad value reads as on. Controlled by `factory/s0/card_intake_plan.py`. factory-135-a: the same flag gates `factory/s0/intake_plan_apply.py` `apply_split` (on = hold parent and queue the frontier's children through the inbox helper; shadow = log the decision to `state/intake-plan-apply.jsonl` only; off = no-op). Note: advice rows written before the `ts` stamp existed have no `ts`, so "used today" only reflects rows written after that stamp; rollback = set `off`. |
| 43 | `escalation_engine` | `agy` \| `claude` | `claude` | Which coder builds an escalation round (factory-50) and the automatic empty-round fallback. `claude` (default; the maintainer 4 Dec 2026): Claude builds those rounds; Hermes stays the default builder and Claude stays the reviewer. The factory does not drive agy automatically. `agy`: opt-in to agy in headless safe mode, with Claude as the final fallback coder when agy fails its headless probe (not signed in), is not in the card's engine allowlist, or is refused by the class-P guard, and for the next round after a failed agy round. `docs/engine-escalation.md`. |
| 44 | `factory_kb_recall` | `off` \| `shadow` \| `on` | `on` | factory-147. Off = no-op (no recall text is injected). Shadow = recall runs and logs only (never changes prompts). On = recall text may be injected into local hermes/strands coding prompts only — never Claude, agy or review prompts. Rollback = set `off`. Shadow-then-on: flip to `on` only after a shadow soak (see "KB recall soak" below; `factory/memory/kb_recall_soak.py`, run by `ops/hermes/factory-merge-pr.sh` after each merge); the flag does not touch `memory_provider` or `personal_memory`. Controlled by `factory/memory/kb_recall.py` (recall core) and injected by `factory/runner/kb_recall_prompt.py` from `ops/hermes/factory-job.sh` (local hermes/strands rounds only) (accessor `factory/flags.py:factory_kb_recall_mode()`). |

### KB recall soak

`factory_kb_recall` starts at `shadow` (the maintainer approved 3 Dec 2026, 7:02 AM PT). The move to `on` is automatic but guarded:

- **When it runs.** `ops/hermes/factory-merge-pr.sh` calls `python -m factory.memory.kb_recall_soak --card <card> --jobs-dir <jobs> --flags-path <repo>/config/factory-flags.yaml --backup-dir <backups>` once per merged card, after the post-merge tests pass. There is no cron. With the flag at `off` or `on` the step does nothing and records nothing, so `off` never flips.
- **Soak window.** At `shadow`, a merged card joins the window only if it has at least one recall artifact written in shadow mode (`<jobs>/<card>.r<N>.kb-recall.json`). Cards built only by cloud engines have no artifact and do not count. The window is the next three such cards; its state is in `<jobs>/kb-recall-soak.json`.
- **Criteria.** With three cards in the window, the soak is judged once. It passes only with zero leak-check failures (a `LEAK:` line at the start of a line in a `<card>.r<N>.log` round log, or a leak `INVALID:` line from the PR description gate in a merge log; transcript prose that only mentions leak checks does not count), zero personal-class recalls (type `preference`, data class P, or a class-P match in the entry id or name) and zero denied-type recalls (any type other than `policy`/`fact`, a `hermes-*` filename, or a denied author/source). An unreadable artifact fails the soak (fail closed).
- **Pass.** The flags file is copied to `<backups>/factory-flags.yaml.bak-before-kb-recall-on-<YYYYmmdd-HHMMSS>`, then only the `factory_kb_recall:` value changes to `on` (the line comment stays). The step exits 3 and the merge script reports it as needs-action, because the change is made in the main checkout and must be landed through a flag PR before the next merge can fast-forward.
- **Fail.** The flag stays `shadow`, the state file records `failed` with the problems, the step exits 2 and the merge script reports the problems. A decided soak is not judged again; to start a new window, delete `kb-recall-soak.json`.
- **Rollback.** Set `factory_kb_recall: off` (or restore the backup to return to `shadow`).

## Kill switch

The kill switch is the most important safety mechanism. It can be triggered by **any** of three independent conditions:

1. `config/factory-flags.yaml` has `kill_switch: on` (or any non-"off" value — fail-safe)
2. `config/cost-caps.yaml` has `kill_switch: on` (mirror of the flag file)
3. The file `state/KILL` exists (touch it to kill without editing YAML)

When killed:

- **Every paid path / cloud worker / non-local engine is refused**
- **Routing is forced to local Qwen** (the `LOCAL_ROUTES` set: `local`, `hermes`, `strands`, `claude_review_local_cli`, `qwen_local`). `claude` is deliberately **not** in `LOCAL_ROUTES`: it is only in `REVIEW_ROUTES`, so Claude review stays allowed under kill but a Claude *coding* round (`Engine: claude`) is refused (#33)
- Callers check `killswitch.allow(route)` before dispatching — non-local routes are refused
- The merge script has no kill switch check (the claim in the README and merge doc about the script refusing to push is unsupported)
- Non-local model endpoints in the registry are refused (forced to `DIRECT_ENDPOINT`)

Implementation: `factory/s0/killswitch.py` — `is_killed()` and `allow()` functions.

Fail-safe: missing config file, unparsable YAML, or corrupted YAML all result in `is_killed() = True` (fail-closed).

## Cost caps

`config/cost-caps.yaml` (read by `factory/s0/killswitch.py`):

| Cap | Value | Description |
|-----|-------|-------------|
| `per_card.max_paid_usd` | 0 | Max $ per card (0 = no paid steps) |
| `per_card.max_wall_minutes` | 45 | Max wall-clock time per card |
| `per_day.max_paid_usd` | 0 | Max $ per day (0 = no paid steps) |
| `per_project` | `{}` | Per-project budgets (all 0 by default) |
| `alarms_pct` | `[50, 80, 100]` | Single digest message, no per-event notifications |
| `policy.refuse_paid_step_exceeding_cap` | `true` | Refuse any paid step that would exceed cap |
| `policy.quota_exhaustion_opens_breaker_never_enables_overage` | `true` | Quota exhaustion opens the breaker, never enables overage |

All three paid paths are disabled by default:
- `antigravity_ai_credits_overage: off`
- `cloud_cell: off`
- `managed_adapters: off`

`managed_adapters` is the spend switch for the whole S9 adapter layer
(`factory/adapters/base.py:get_managed_adapters_paid_path()`); it enables no
adapter by itself.  See [Managed adapter placeholders](#managed-adapter-placeholders-s9).

Note: included-subscription CLIs (Claude review, Grok fallback, and factory builder rounds with `Engine: claude` via the subscription / token-file route) are not "paid cloud" per today's setup — their per-card spend is unmeasured and gets baselined in Phase 0 before caps are set. Do not raise `max_paid_usd` to start those rounds.

**Rust budget gate (S7, PR #146).** With `controller: rust`, the controller's start decision passes through `enforce_budget_caps` (`controller/src/slot_math.rs`). A budget-free engine always starts: `LOCAL_ROUTES` (same list as `factory/s0/killswitch.py`) plus subscription `claude` (`budget_free()`). Any other engine (`agy`, an unknown engine, or none) needs both `per_card.max_paid_usd` and `per_day.max_paid_usd` above 0, else the decision becomes `budget`. Under today's $0 caps that means an `Engine: claude` card starts and an agy card does not. This does not change the kill switch: `claude` is still not a kill-switch `LOCAL_ROUTE`.

## Managed adapter placeholders (S9)

`adapter_bedrock`, `adapter_vertex` and `adapter_azure` (values `off` \| `on`,
default `off`) select one managed provider.  They are **placeholders**: they
appear in `config/factory-flags.yaml` only as comments, not keys, so they are
not rows in the table above and every read returns `off`.  While a provider's
flag is `off`, `factory/adapters` refuses to load or use that adapter.  An
adapter needs all five ADR-F01 conditions (kill switch off, class not P,
`cloud_cell` `approved`/`on`, `paid_paths.managed_adapters: on`, its own flag
`on`); see [managed-adapters.md](managed-adapters.md) and
[ADR-F01](../adr/ADR-F01-portable-first-cloud.md).  Turning one on is
factory-47b (held) and needs the maintainer's approval.

## Changing flags

**Every flag change to a non-off value requires the maintainer's explicit approval.**

To change a flag:

1. Edit `config/factory-flags.yaml`
2. Change the flag value (e.g., `stall_detection: shadow`)
3. Document the change in STATUS.md with reason and date
4. (Optional) Add a reasoning note as a YAML comment on the flag line

Rollback: Set the flag back to `off` to revert to the previous (safe) behaviour.

## Flag file format notes

YAML 1.1 parses bare `off`/`on`/`no`/`yes` as booleans. The factory normalizes these back:
- `False` (Python bool) → `"off"`
- `True` (Python bool) → `"on"`
- All other values → `str(value).strip().lower()`

Missing flag, missing key, or unparsable YAML → the flag's documented default (normally `"off"`).

---

See also:
- [Architecture](architecture.md) — how flags are read and used by modules
- [Card Lifecycle](card-lifecycle.md) — flags that affect card lifecycle (stall_detection, auto_stall_recovery, escalate_after_one_round)
- [Review & Merge](review-and-merge.md) — flags that affect review (circuit_breaker, grok_interim_review, claude_rereview_queue)
- [Class-P / Local-Only](data-classes-and-local-only.md) — flags that affect class-P handling (kill_switch, antigravity, model_registry)
