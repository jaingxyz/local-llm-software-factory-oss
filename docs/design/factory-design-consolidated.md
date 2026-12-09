> **Superseded:** the current design is [factory-design.md](factory-design.md); this file is kept as a historical record.

# Software factory design (consolidated, Nov 2026\)

*Canonical copy (17 Nov 2026, America/Los\_Angeles): the repo file docs/design/factory-design-consolidated.md is the source of truth going forward. This Google Doc is a convenience mirror. When they differ, the repo markdown wins. Edit the repo file (or copy the change there in the same update). Mirroring repo → this Doc is optional and not required for a change to count.*  
*Consolidated 16 Nov 2026, America/Los\_Angeles. This document is the current design. It supersedes the earlier Google Docs listed in Sources, which are kept as historical sources and are not deleted. Facts about the current build-out were verified the same day against jaingxyz/local-llm-software-factory on main at [53c4c60](https://github.com/jaingxyz/local-llm-software-factory/commit/53c4c60) (merge of [PR 89](https://github.com/jaingxyz/local-llm-software-factory/pull/89) at 9:44 PM PST) and the Mac install (read-only). No milestone dates are invented; a date appears only if it was recorded in a source doc, a merged PR, a flag comment, or the 16 Nov 2026 audit. Where earlier docs disagree, current verified reality wins; the older text is listed under Superseded decisions.*

## Contents

1. Purpose  
   2. Goals and non-goals  
   3. Invariants and operating rules  
   4. Current operating picture  
   5. Stage-by-stage milestone plan  
   6. Current build-out map  
   7. Target architecture  
   8. Engines, routing, and review  
   9. Memory and on-board learning  
   10. Security, cost, and approvals  
   11. Measurement, risks, and rollback  
- Appendix A. Superseded decisions  
- Appendix B. Strands vs Hermes benchmark (summary)  
- Appendix C. Sources

## 1\. Purpose

The factory ships software in small cards, on isolated worktrees, with CI as the only merge gate and frontier models spent on judgment rather than typing. Hermes stays the platform (engineering manager and executive assistant). It is never deleted, never forked, and not rewritten in Rust. Local Qwen3.6-35B-A3B on Rapid-MLX is the default coding model. The Strands harness is the default coding engine (the maintainer, 24 Oct 2026). Claude reviews diffs. The Mac is one cell. New pieces are added behind feature flags in `config/factory-flags.yaml`, measured, and cut over only after they beat or match the previous path. The flag's off value returns to the plain local pipeline.

This consolidation merges the October 2026 design docs, the 24 Oct Strands benchmark, the 16 Nov 2026 memory-architecture research, and a read-only audit of the live Mac and the repo on main. It is a design and status document, not a schedule.

## 2\. Goals and non-goals

### Goals

- Ship like a factory: small cards, isolated worktrees, CI as the only merge gate.  
- Minimize compute, memory, and wall time per card on the Mac first, and measure in Langfuse.  
- Stay elastic and pay-per-use: \$0 when idle; burst only with the maintainer's cost-versus-time approval.  
- No cloud vendor lock-in. Every cloud piece needs a portable default and a documented swap path.  
- Adapters may later wrap managed services if they pass the same contract tests and are cheaper or better.  
- Personal data never leaves the Mac.  
- Keep a working rollback to the plain local Hermes pipeline at every step.

### Non-goals (for now)

- No rewrite, fork, or retirement of Hermes.  
- No Kubernetes on the Mac. Docker on macOS cannot pass the Metal GPU through, so the model server stays native.  
- No public network exposure. Tailscale only.  
- No cloud deploy or paid cloud spend without the maintainer's approval. Default caps are \$0.  
- No multi-tenant product yet.  
- Mobile / personal-agent Android remote-brain (in the earliest plan) is outside this factory milestone plan.

## 3\. Invariants and operating rules

These apply to every stage.

- **Strangler pattern.** Each new component wraps or replaces one function. The old path keeps running until the new one meets its exit criteria.  
- **Feature flags.** One file, `config/factory-flags.yaml`. Off means the previous safe behavior, not "delete the new code."  
- **Rollback target.** The plain local pipeline: worktree per card, Hermes as platform, local Qwen on Rapid-MLX at `:8000`, Claude review, CI, a 45-minute cap. A weekly canary of that path was proposed in v3 and was not verified as running in the 16 Nov audit.  
- **Backup before migration.** Git bundle of affected repos, a copy of `~/.hermes`, and a Langfuse dump, before any step that changes state.  
- **Who builds.** Default builder is Hermes on local Qwen (`engine=hermes` since 22 Nov 2026; Strands was the default from 24 Oct). Hermes manages the work. Claude reviews every diff. Antigravity may build in any code repo once its flag is on, never on class P data, and only while its breaker is closed. the maintainer approves ADRs, cutovers, flag-on for paid or cloud paths, and anything that spends money.  
- **Design docs move with the code.** Every PR either updates `docs/design/` (including the Current plan section in this file when a card finishes) or carries one line `Design impact: none — <reason>` in its PR body or a commit message. A design-doc change that does not edit the Current plan needs `Plan update: none — <reason>` (the maintainer's rule; enforced by factory-97: Claude's review prompt treats a miss as BLOCKING and `factory-merge-pr.sh` refuses the merge, see `review-and-merge.md` "Design-impact gate").  
- **Shadow before cutover.** Where possible, the new path runs in shadow on the same cards and is compared in Langfuse before it takes traffic.  
- **Hard rules beat learning.** Data class, the kill switch, budget caps, and open circuit breakers override any learned policy.  
- **Isolated VM.** The Tart VM `factory-isolated-macos` is started headless with discard-only networking and no NAT, shares, host home, sockets, clipboard, audio, USB, or VNC. That isolation is an operating rule, not an optional convenience.  An owner-approved throwaway test VM can instead be started with ``--internet-softnet`` (Tart's ``--net-softnet``, internet only, no host or LAN), which requires the upstream ``softnet`` binary on PATH, installed setuid-root on the host.  The supervisor refuses ``factory-isolated-macos`` (and any name starting with it) in that mode.  NAT and bridged are never used.  
- **\$0 default.** `config/cost-caps.yaml` is at \$0 paid cloud. `cloud_cell` stays off. Do not flip paid paths or `cloud_cell` without the maintainer's explicit approval.

## 4\. Current operating picture

As of 16 Nov 2026, America/Los\_Angeles, on main at 53c4c60 and on the Mac:

- **Platform.** Hermes Agent v0.23.1+canary at `~/.hermes/hermes-agent` (git describe `v0.23.1+canary.20261116T070005Z-3-gf65af53f28e`, commit `f65af53f`, 15 Nov 2026, 11:38 PM PST).  
- **Model.** Rapid-MLX serving `qwen3.6-35b-4bit` / `mlx-community/Qwen3.6-35B-A3B-4bit` on `:8000`. `:8001` (lora-candidate) is not serving.  
- **Engines.** Flag `engine=strands`. Adapters exist for Hermes, Strands, and Antigravity. Flag `antigravity=off`. Claude was reviewing factory-63 at the time of the check.  
- **Orchestration.** Hermes crons, not the October idea of "Grok Bot over Tailscale SSH with a watchdog": `factory-kanban-orchestrator` (id `5f534c38c0b8`, every 5 minutes), `factory-requests` (id `d2b9b8a9ef11`, no-agent, `~/.hermes/bin/factory-requests.py`), `factory-status-reaper` (id `780f5d1fcce5`).  
- **Learning jobs.** `factory-retro` (id `9a9c0bd67a31`, agent job, every 120 minutes, first run 9:08–9:11 PM PST). The personal agent's dreaming cron (id `04fdc69daeee`, no-agent, Hermes-owned, last attempt 5:30 AM PST skipped, busy). `qwen-lora-weekly` (id `16583f8854d4`, last failed 15 Nov 2026, 2:00 AM PST, `ModuleNotFoundError: factory`).  
- **VM.** Tart VM `factory-isolated-macos` running (64 GB disk image), started by `~/.hermes/bin/factory-vm-headless.sh`. Sibling images `clean-install`, `initialized`, and `ready` are stopped. Since factory-101 the repo carries the provisioning path too: `ops/vm/offline_vm_supervisor.py` (discard-only `--net-fd` supervisor; only `--vm` and `--graphics`), `ops/vm/factory-vm-headless.sh` (exact VM-name match, never a second copy), and a hash-pinned guest-agent bootstrap ISO (`ops/vm/guest-agent.pin`, `ops/vm/build-guest-agent-iso.sh`, guest-only `ops/vm/guest/`), so `docs/SETUP.md` section 7 builds the VM from a restore image with repo files only.  
- **Observability.** Local Langfuse at `http://127.0.0.1:3000` returned HTTP 200\. `learning_log=on`; `state/learn/decisions.jsonl` is growing. `state/learn/outcomes.json` has 40 unique card entries, 39 with `has_outcome=true`. `lessons.json` has 5 lessons, all status `proposed`.  
- **Selected flags.** `kill_switch=off` (not tripped), `model_registry=on`, `circuit_breaker=on`, `grok_interim_review=off`, `claude_rereview_queue=on`, `stall_detection=on`, `escalate_after_one_round=off` (so N=2), `langfuse_scores=on`, `engine=strands`, `antigravity=off`, `decider=off`, `personal_memory=readonly`, `memory_provider=kb`, `kb_sweep=on` (flag names as renamed in factory-56b; all three set back to `off`/`builtin` by factory-56a), `controller=launchd`, `cloud_cell=off`, `kanban_orchestrator=on`, `learning_loop=on`, `kb_mcp=on`, `worker_kb=on`, `qwen_lora=on` (approved 1 Nov 2026), `card_sizing_review=off`, `self_tuning=off`, `parallel_slots=off`.  
- **In progress on 16 Nov.** Open [PR 88](https://github.com/jaingxyz/local-llm-software-factory/pull/88) (factory-61, Claude: CHANGES REQUESTED). factory-63 detached wrappers, r1 running. Held (`.hold` in `~/.hermes/handoffs/tasks/`): factory-46e, factory-47b, factory-54.

The stage table in section 5 and the map in section 6 are the detail. This picture is a snapshot, not a promise that the same processes are still running later.

**Repo-side changes since the 16 Nov snapshot** (main at e74a6b1, 26 Nov 2026; from `config/factory-flags.yaml` and merge history only, host crons not re-checked):

- **Flags that changed.** `engine=hermes` (22 Nov, the maintainer: Hermes on MLX `:8000`; rollback `strands`), `decider=shadow` (factory-52, PR 136), `self_tuning=shadow` (16 Nov, record-only), `controller=rust` (factory-65 cutover, 24 Nov, PR 145), `personal_memory=off`, `memory_provider=builtin`, `kb_sweep=off` (factory-56a). New flags since then are in `flags-and-kill-switch.md`.  
- **Merged.** factory-61 (PR 88), factory-63 (PR 90), factory-52 (PR 136), factory-53a/53b (PRs 135, 137), factory-48a/b/c (PRs 118, 130, 131), factory-95/96 Rust start-pick parity (PRs 139, 142), Rust budget gate for subscription Claude (PR 146), factory-66 L4 import fix + eval-gated promote with auto-rollback (PR 147), LoRA gate 133 pairs + standing approval (PR 148), LoRA idle-window fix (PR 149), LoRA section on the factory-metrics dashboard (factory-98, read-only; see L4 in section 5), merge-gate flake retry and flush (PRs 138, 140).  
- **Still held.** factory-46e, factory-47b, factory-54 (and any card with a `.hold`).  

**Repo-side changes since 30 Nov 2026** (America/Los_Angeles):

- **Model.** Inkling 2 Mini 4-bit is the local coding model on Rapid-MLX (cut over 30 Nov 2026, 9:07 PM PT). Rollback: `~/.hermes/rollback-to-qwen36.sh`. The 16 Nov snapshot above still describes Qwen, which was the model at that audit.  
- **Skill.** The default local-factory skill (PR #184) is installed with the factory-builder profile.  
- The living work plan is the Current plan in section 5; this file remains the status and milestone tracker. The Google Docs mirrors are convenience copies and are not edited when this file changes.

## 5\. Stage-by-stage milestone plan

### Current plan (updated 7 Dec 2026, America/Los_Angeles)

This is the living work plan for the factory. The earlier stage table and S0–S9 write-ups below stay as a historical record of that milestone set. When a card merges, update this section in the same PR (move the item to Done, or add a Done line; `python -m factory.docs.cli plan-update --item "..."` can add the bullet), or carry `Plan update: none — <reason>`.

**Goal.** A factory anyone can install fresh from the setup guide. The local model does the coding. Claude or agy is used sparingly to break down cards, grill plans, and review code. The factory learns from its own rounds. It runs on this Mac now and is designed to be portable later. It is the basis for the maintainer's blog.

**Done (30 Nov 2026, America/Los_Angeles).**
- Inkling 2 Mini became the local model (9:07 PM PT; rollback `~/.hermes/rollback-to-qwen36.sh`).
- Local-only review path (PR #181).
- Setup builder profile (PR #182).
- Default local-factory skill (PR #184), installed on the live Mac.
- Fix for approved work getting stuck when tests failed (PR #185).
- OSS export pipeline (factory-136): a repeatable dry-run export of a cleaned public tree (forbid-list leak check + gitleaks/trufflehog + single squashed commit + leak report), off-by-default push flag, non-blocking leak-check warning in the private merge gate, and a public-side CI workflow for non-live tests. Proposed public name: `jaingxyz/local-llm-software-factory-oss` (NOT created). factory-137 fresh-install gates publication.
- Living Current plan section in this doc, and the design-impact gate now requires each merge to update it (or carry a Plan update exemption).
- The post-round review merge gate resolves a card's target repo: its `gh pr` lookups use the target slug, it pushes from the target's card worktree, and it passes the slug to the merge helper. Factory-repo cards are unchanged.
- Starting a round (`new-round.sh`) is target-aware too: a card whose `Repo:` line names a non-default target looks up its open card PR on the target slug and base branch, and the round wrapper carries the target slug, base and nested worktree dir. Unlisted repos are refused before anything is scheduled. With this, the merge helper, the review merge gate and new-round all resolve the card's target. Factory-repo cards make no extra `gh` call and get the same wrapper. Still pending: the live host install of these scripts.
- When a Hermes coding round hits the job watchdog timeout or is aborted as stalled, Claude reviews the partial work and splits the card into smaller sub-cards queued on engine hermes; coding is not handed to Claude (flag `hermes_timeout_split`, default on). Host stall/watchdog window doubled to 100 minutes / `JOB_LIMIT=6480` in `~/.hermes/config/factory-stall.env` (next rounds; a job already running keeps the limit it started with).
- Factory skills (2 Dec 2026, the maintainer approved): our own Agent Skills (an always-on hub, seven spokes Hermes picks at most two of per card, three Claude-only reviewer skills) in the separate private repo `jaingxyz/factory-skills`, with evals, an Agent Skills validator and token ceilings there. The factory pins a release in `config/factory-skills.lock`; `ops/install.sh` fetches it to `~/.hermes/skills-factory`; `factory.runner.skill_packs` injects them into build and review prompts. Local skill text is capped at 2,100 tokens per card. The OSS export carries the lock, not the skills. See `docs/design/skills-hub-and-spoke.md`.
- Live-model Strands session tests (`tests/test_strands_session_live.py`) are opt-in (`FACTORY_RUN_LIVE=1`). The default host suite no longer talks to `:8000`, so a flaky or OOM live session cannot turn an otherwise approved card red or skip the guest suite.

**Done (1 Dec 2026, America/Los_Angeles).**
- Test VM on demand (factory-127): the guest gate boots a stopped `factory-isolated-macos` through the existing headless launcher (bounded wait, per-card lease in `jobs/vm-ondemand.lease`; fails closed as `blocked`), and guest-irrelevant cards never boot it. `python -m factory.vm_ondemand idle-stop` is behind the new flag `vm_idle_stop` (default off). It is report-only until the guest shutdown-only sudoers rule exists, and it never forces a stop (`docs/autonomy-policy.md`).
- Model and version on every round (factory-128): the status line, Langfuse trace/score metadata, breaker `round_outcome` event and round-telemetry row carry `coder_model`, `coder_model_version`, `reviewer_model`, `reviewer_model_version` and `runtime_version` (local: `/v1/models` + the Rapid-MLX version of the `:8000` listener; cloud: the model the CLI reported; else `unknown`). `scripts/backfill_round_models.py` tags past Hermes rounds at the 9:07 PM PT cutover (read-only by default). See `docs/design/round-model-record.md`.
- factory-135-b (factory-135-intake-plan-apply-b): `factory/s0/intake_plan_apply.py` `plan_gate(card_ids, ...)` writes a plan per resulting task (Hermes, local model) from the card text plus factory-133 lessons, grills it with the factory-134 Claude helper, and revises until Claude approves, bounded by the card's round cap. Returns an approval state per card; execution is allowed only after approval. Shadow logs only and never gates anything; off returns None. If the cap runs out, the card stays held and a log line is written. Infrastructure or availability reasons (Claude skipped or unavailable, breaker open, empty plan writer) skip or defer without a permanent hold.
- factory-135-c (factory-135-intake-plan-apply-c): wires `plan_gate` (factory-135-b) into the kanban orchestrator ahead of the sizing-review gate. On: launch only when `execution_allowed` is True; hold only when the plan reaches the round cap; defer with no hold on infrastructure or availability reasons, exceptions, or a missing result. Shadow: never gates and skips the sizing-review gate. Off: unchanged (the older sizing-review gate still runs).
- factory-135-a (factory-135-intake-plan-apply-a): `factory/s0/intake_plan_apply.py` `apply_split(parent, decision, flag)` applies only a non-skipped frontier `VERDICT: SPLIT` from the factory-134 breakdown (the local model never builds a breakdown). Caps: one level only (no split of a split child, no nested child split), at most 5 children, each child's own spec must pass `cardsize.estimate`; any failure refuses the whole split, logs, and leaves the parent and the queue unchanged. On: writes child cards (parent header constraints and `Engine:` line copied verbatim), then one inbox `apply_decision` (release children listed/sequential, hold parent) — the only queue write; a parent `.hold` marker is copied to each child. Shadow: same checks and log line, no writes. Off: no-op. Log: `state/intake-plan-apply.jsonl`. Not wired into the orchestrator yet.
- factory-134 (factory-134-intake-plan-claude): the intake-plan helper now also makes two read-only frontier calls on the $0 Claude Pro path (native Claude first, then the secret-file fallback on auth failure) — one breakdown call (VERDICT: OK/SPLIT with a proposed child list when SPLIT) and one plan-grill call (VERDICT: APPROVE/CHANGES REQUESTED). Gated by the kill switch and the Claude breaker (open or unreadable => skip, log reason); unparseable reply => skip; local model never breaks cards down. The log line records the breakdown verdict (or skip reason) and the grill verdict (or skip reason).
- factory-133 (factory-133-intake-plan-lessons): `card_intake_plan` flag (off|shadow|on, default `on`, missing key or bad value reads as `on`; rollback = set to `off`). `factory/s0/card_intake_plan.py` is a no-op when off; on shadow/on it gathers approved lessons used today, KB recall when `worker_kb` is on, and the Hermes coding-learnings section, runs the size estimate, and appends one JSON line to `state/intake-plan.jsonl`.
- Setup guide lists Inkling 2 Mini 4-bit alongside Qwen 35B (factory-129)
- Timeout-split Claude review uses the same secret-file fallback as other $0 Claude calls (`~/.hermes/secrets/claude-token`, override `FACTORY_CLAUDE_TOKEN_FILE`) when native `claude -p` auth fails; timeouts and quota still do not retry. The Depends parser no longer treats the word “dependency” in card prose as a Depends line (so “in dependency order through factory-inbox” is not a phantom dep); `factory-inbox` is ignored as a token in both the Python and Rust parsers. The secret-file reader now drops all whitespace in the token file (same as `factory-job.sh`), so a wrapped `claude-token` still authenticates, and an auth error is retried even when native `claude -p` exits 0.
- Installer model choice, step 1 (factory-130a): `ops/install.sh --model {qwen35b|inkling2mini|small}` (else `FACTORY_MODEL_CHOICE`, else interactive prompt on a TTY, else `qwen35b`) looks the id and window up in `factory/model/served.py` (`python -m factory.model.served choice <token>`) and writes `FACTORY_MODEL_ID` / `FACTORY_MODEL_CONTEXT` to `~/.hermes/factory-model.env` (`--dry-run` only reports them; helpers in `ops/lib/model_choice.sh`). The lookup needs the factory venv python (PyYAML), so a failed lookup stops the install before anything is written.
- Installer model choice, step 2 (factory-130b): interactive numbered prompt (Qwen 35B default) when no flag/env and stdin is a TTY; non-TTY skips the prompt and uses the default; an unknown value from flag, env or prompt exits non-zero with a clear message and writes nothing; --help/usage text updated
- Installer model choice, step 3 (factory-130c): re-running the installer with a different choice replaces the existing `FACTORY_MODEL_ID` / `FACTORY_MODEL_CONTEXT` lines in `~/.hermes/factory-model.env` (other keys kept); full suite passes.

- Timeout-split children start from a WIP branch of the parent's uncommitted work (not a clean main), use `Engine: hermes (fallback: claude).`, and are refused if they name a file path that does not exist unless the line marks it as new. Only the file path is checked: a symbol, line number or node id after it (`factory/x.py:func`, `x.py::Cls.m`, `x.py:12`) is ignored, and a path with no extension or with a glob (`tests/test_x`, `tests/test_kb_*.py`) matches the real file. A missing file is still refused. An empty Hermes/Strands round (rc=0, no commits, no diff) queues a Claude fallback once per card instead of only writing a failed marker. The local-factory skill records these rules and is now appended to each per-card Hermes build prompt (factory-builder rounds do not have the skills tool).
- A refused timeout split no longer dead-ends the parent: Claude gets one revision pass to mark missing paths as new or correct them; a split that is still refused keeps its proposal (marked refused, with the reasons) and queues one parent continuation round on Hermes from the WIP branch (`Base:` line) within the round cap, or holds the parent at the cap. A split run without a worktree (the orchestrator tick) resolves it from the card's `Repo:` line like `factory-job.sh`; if none is found the path check is skipped and logged instead of refusing. A refusal is recorded per card and round, so a released hold is not re-created for the same round unless the card text or worktree changed. See `docs/engine-fallback.md`.
- factory-131: a LaunchAgent service per model (--with-rapidmlx writes the chosen model's agent — Qwen com.example.rapidmlx or Inkling com.example.rapidmlx-inkling — leaving the other model's plist untouched)
- factory-132: the Ansible prototype (ops/ansible/site.yml, still check-mode only) installs Rapid-MLX (0.15.7 for Qwen, 1.1.3 for Inkling, each in its own venv with its own launcher) and writes the chosen model's LaunchAgent only when missing, matching launchagents.sh --with-rapidmlx; the other model's plist is never touched
- factory-135-intake-plan-apply-d: documented the intake step on the card-splitting page (intake step position, caps, refuse-and-log, decision log, flag, order, auto-decomposer stays false, sizing-review gate skipped on on/shadow)
- factory-143: live smoke gate before merge (`factory/smoke_gate.py`, wired into `factory-merge-pr.sh`): any PR touching `factory/model/`, `factory/inbox/`, `factory/s0/card_intake_plan.py` or `factory/s0/intake_plan_apply.py` must pass one read-only chat call to the model served on :8000 (served-model resolution, never a hard-coded id); fails closed when :8000 is unreachable. Post-merge health watch (`factory/health_watch.py`, on the status-reaper tick): idle-with-queue >= 30 min after the newest merge, or the same merged-path failure recorded twice, opens and merges a revert PR (`git revert -m 1` of the card's `merge_commit` on a branch from `origin/main` in a temporary worktree, `gh pr merge --merge`, no force-push, no branch delete), holds the offending card through the inbox hold path with the reason, and the rest of the queue resumes. Stale-artifact check (`factory/stale_artifacts.py`, after every merge): rebuilds and reinstalls `factory-cell-controller` with a backup when its build stamp differs from the last `origin/main` commit touching `controller/`; holds the card and alerts if the rebuild fails. See `review-and-merge.md`.
- Standalone PR titles and bodies (factory-141): PRs get a descriptive title and a self-contained body (what and why, how, tests, risks) with the card id only in a hidden `<!-- factory-card: … -->` comment. The engine's `PR_TITLE`/`PR_BODY.md` are used when they pass the checker in `factory/pr_description.py`, else a clean template from the spec header, diff-stat totals and the parsed test summary. Later rounds regenerate only the marked generator block. `config/factory-skills.lock` is pinned to v1.0.3. See `review-and-merge.md` "PR title and body".
- Registry default follows the served model (factory-142): the `rapid-mlx-local` model in `config/model-endpoints.yaml` and the `DIRECT_ENDPOINT` fallback in `factory/model/registry.py` are now `mlx-community/Inkling-2-Mini-4bit`, the model `:8000` serves, so callers no longer send the stale Qwen id and get HTTP 404. A unit test checks both against `factory.model.served.resolve_served_model` with a faked `/v1/models` listing. The LoRA candidate endpoint, `served.py`'s 35B fallback, and the Qwen LoRA and memory-admission settings are unchanged.
- Plan gate respects locked decisions: the Claude plan grill receives the task file's `## Design decisions` section as authoritative and must not re-open it, and points that are only open decisions for the task file come back as one `needs-locks` outcome listing them (the card is held with that list, no more plan rounds spent on them). A header line `Plan gate: skip (<reason>)` in the task file (before the first `## ` heading) is a deterministic escape hatch: the card goes straight to build with no plan or grill call, and the decision log records `plan_skipped_by_task`. Code: `factory/s0/intake_plan_apply.py`, `factory/s0/card_intake_plan.py`; held on needs-locks by the orchestrator hook.
- Engine routing (4 Dec 2026): Claude is the default escalation and automatic empty-round fallback coder. Hermes stays the default builder and Claude stays the reviewer. After two failed local rounds, an empty round, or a card line Engine: hermes (fallback: claude)., the next round goes to Claude. The factory does not drive agy unless the escalation_engine flag is set to agy, or a card explicitly declares fallback: agy. New cards and timeout-split sub-cards use Engine: hermes (fallback: claude).
- Path-picked builder skills (part A): besides the Hermes or rules choice, the paths a card's Goal/Scope names (first segment must be a real top-level entry or the `rust` alias; globs and prose rejected) and, on fix rounds, the paths of `git diff --name-status <base>...<previous round head>` (renames give both sides; spec only when that cannot be resolved) pick spokes from a fixed table: `ops/**`, `*.sh` -> ops; `controller/**`, `rust/**`, `*.rs`, Cargo files -> rust; `*.py` -> python. They are appended after today's choice with reason `touched path <glob>`; the token ceiling and drop rule are unchanged, and a dropped path pick records its `path` and `glob`. Part B (a verify-before-done rule in the hub skill of the skills repo, a new tag and a lock bump) is pending. See `skills-hub-and-spoke.md` section 11.
- factory-139-weekly-maintenance-a: weekly branch/worktree maintenance (`factory/maintenance/weekly.py`, wrapper `scripts/factory-weekly-maintenance.sh`, `setup_weekly_maintenance_cron` in `ops/install.sh` creates the Hermes cron `factory-weekly-maintenance` at `0 4 * * 0` only if absent; not installed on the live host yet). The cron only reports (dry-run with a backup list); pruning needs a manual `--apply`. Apply writes the pre-fetch backup first, then `fetch --prune`, removes clean merged worktrees, `worktree prune`, `branch -d`, and deletes remote branches whose same-repo PR merged at the backed-up commit; queued/waiting/held/running cards are protected and unreadable state fails closed; never forced. TODO: whether the cron may apply (factory-139-weekly-maintenance-b or a follow-up). Rollback `hermes cron remove factory-weekly-maintenance`. See `card-lifecycle.md`.
- factory-139-weekly-maintenance-b: the same weekly command (same lock, dry-run unless `--apply`; the cron still only reports) now also runs `factory/maintenance/housekeeping.py`. Rotation moves, never deletes: `jobs/*.log` older than 14 days (cap 2 GiB) to `jobs/archive/`, `~/factory-backups` entries older than 30 days (cap 5 GiB) to `_weekly-archive/`, after writing a rotation plan; keeps anything touched in 24 hours, the newest per group/subject and the overall newest backup, the pinned lesson-evidence keep-list (`factory-smoke-hermes-114*`) and names cited in skills/lessons, in-flight cards, symlinks, Hermes config, models and hold-backups. Read-only dependency audit (offline pin check; `pip-audit --no-deps --disable-pip` only if already installed, sends package names/versions to OSV/PyPI; a skip is reported, never counted as 0). With findings, `--apply` files `tasks/factory-weekly-dep-audit-<date>.md` plus an inbox `release` at the end of the queue. Status in `jobs/weekly-maintenance-status.json` plus a `factory-report.sh` line. See `card-lifecycle.md`.
- Rust cell controller reads the card's Engine line for the budget gate

**Done (3 Dec 2026, America/Los_Angeles).**
- factory-147-b: `factory/memory/kb_recall.py` recall core. Reads through `factory/kb/client.py` only (no new :8000 call). Allowlist: `policy`/`fact` with `author: dreaming` or learning-loop provenance. Denials: `preference`/`episodic`/`trace`, `hermes-backfill`/`hermes-memory-write` author/source, `hermes-*` filenames, class-P content. Ranks kept entries and caps injected text at 800 tokens (truncation ids logged). 3-second timeout: no recall text on timeout. `off` = no KB read and no artifact; `shadow` = artifact written, no text; `on` = text returned. Artifact at `<jobs_dir>/<card>.r<N>.kb-recall.json` with mode, injection_happened, considered/recalled/dropped (with reason)/truncated ids, type, name, token counts and elapsed time; no entry bodies. `recall_texts()` returns recalled entry texts for a round.
- factory-147-a: `factory_kb_recall` flag (off|shadow|on, default `off`; missing key or bad value reads as `off`; rollback = set `off`). `factory/flags.py:factory_kb_recall_mode()` returns the mode; drift registers the three values. Shadow = recall runs and logs only; on = recall text may be injected into local hermes/strands coding prompts only. Does not touch `memory_provider` or `personal_memory`.
- Fresh-install e2e gate for the OSS export: `scripts/factory-fresh-install-check.sh` (`python -m factory.fresh_install run`) exports the tree (dry-run, no push), installs it in an isolated dir with no private config (scrubbed env, throw-away HOME, stub hermes/brew/launchctl), and has that fresh install plan, build, review and merge a tiny to-do web app on the local model; it passes only when the app's tests and an HTTP smoke check pass. The result is recorded against the exported tree hash: the export is unsuccessful when that tree failed, and publication-ready (push path included) only after a pass in the last 7 days. A weekly cron `factory-fresh-install-check` (Sunday 05:00) still exists but stays disabled (created paused, wrapper inert without an approval marker) pending a separate approval. The check never kills, restarts or reconfigures :8000. See `review-and-merge.md` "Fresh-install gate".
- Daily OSS export sync (3 Dec 2026, the maintainer asked for a daily Hermes job to clean up and sync): cron `factory-oss-sync` at 01:00 PT (`python -m factory.oss_sync`). It fetches private main, rebuilds the cleaned export when that tree changed, and fails closed on leak-scanner findings. The live fresh-install e2e runs only when the factory is idle and the already-running model server is free; it never starts, stops or reconfigures :8000, and it defers during the Sunday LoRA window. After those gates pass, it adds one new commit on a local clone of the future public repo (`~/code/local-llm-software-factory-oss`) and pushes only when `~/.hermes/state/oss-publish-approved` exists. It never creates that file, never creates the public GitHub repo, and never force-pushes. Old dated export dirs are moved to an archive, not deleted. Missed runs do not catch up during the day.
- OSS sync idle window (8 Dec 2026): the factory was busy around the clock, so the e2e deferred every night from 5 Dec. After 2 busy deferrals in a row (`OSS_SYNC_HOLD_AFTER_DEFERRALS`, `OSS_SYNC_NO_WINDOW=1` turns it off) the sync starts a detached helper (`factory/oss_idle_window.py`, log `~/.hermes/state/oss-sync-window.log`). It drops an inbox hold YAML for queued cards that have not started, waits up to 2 hours for the running work to end, runs the normal sync (scanners and e2e are never skipped), then drops release YAMLs (one per order run, in queue order) for only the cards whose `.hold` marker names its own hold file. It also waits for any queued card that was already mid-flight to leave the queue. State is kept in `~/.hermes/state/oss-sync-window.json`; if the helper dies, the next sync run releases what it left held (same ownership rule). Queue changes go through inbox YAML only.
- Standalone PR description backstops: `factory-merge-pr.sh` refuses a merge whose title or body fails `python -m factory.pr_description check` (card id or local path in visible text, or a missing hidden comment). A later job round replaces a pre-standard auto-opened stub title and body in full; a human-edited body with the generator markers removed stays frozen. After each merge, `factory.install_drift` reports when the installed `factory-job.sh` / `factory-merge-pr.sh` (and the rest of the install FILES table) differ from the repo copies; it never overwrites a host file. See `review-and-merge.md` "PR title and body".
- Scope reminder in every coding prompt and one local Hermes retry after a scope-denied empty round (docs/engine-scope.md)
- Scope reminder also carries the factory-56b naming rule (docs/engine-scope.md)

**Done (4 Dec 2026, America/Los_Angeles).**
- The public factory export keeps Dependabot config and a security policy (templates under ops/oss so the daily sync cannot drop them). The skills pin moves to v1.1.0 now that jaingxyz/factory-skills is public.
- factory-147-c: KB recall wiring. `factory/runner/kb_recall_prompt.py` is called once from `ops/hermes/factory-job.sh` after the round's engine is final, just before `ENGINE START`. For engine `hermes` or `strands` it appends one `## Lessons from KB` section to the coding prompt file when `factory_kb_recall` is `on` and recall returned text. `off` never calls recall; `shadow` calls it (artifact only) and leaves the prompt byte-identical to `off`; claude, agy and review prompts never get recall text and recall is not even called for them. Any recall failure leaves the prompt unchanged and logs one `KB recall failed` line. Tests: `tests/test_kb_recall_wiring.py`. Not part of this slice: filtering the strands `worker_kb` hook (no such hook exists in `strands_session.py` today); that needs its own card if wanted. The flag stays `off`.
- Merge-progress watch (`factory/progress_watch.py`, run from the 5-minute status-reaper tick): flags no progress when nothing has merged for 3 hours while cards are queued or running, and names the card family that keeps splitting or retrying. Activity-based watches could not see this because retries and splits keep rewriting job files.
- Timeout-split path check validates file paths only (4 Dec 2026): a reference like `factory/x.py:func` or `tests/test_x` no longer makes the coder-fallback refuse the whole split. Before this, two cards (147-d and 148) were held and marked failed for referencing symbols and a path without `.py`.
- Class P no longer keys on the public memory-library name. `config/repos.yaml` keeps the personal KB path and drops the public memory-only library (open-sourced 4 Dec 2026). Factory cards whose id mentions that library (for example the 147 recall slices) are class O unless the task file says `Data class: P` or the worktree is under a remaining personal-data path, so agy can be the fallback coder.
- Fresh-install e2e: a missing local-review `VERDICT:` line is inconclusive, not a change request. The 4 Dec OSS sync refused to push because the local model looped (and the repetition guard cut the answer) before writing `VERDICT: APPROVE`, even though the to-do app's tests had passed. `app-job` now merges in that case and still requires the HTTP smoke check; an explicit `CHANGES REQUESTED` or a reviewer error still feeds the next round. See `review-and-merge.md` "Fresh-install gate".
- Finished-card branch cleanup: when a card is merged and `.done`, the factory deletes that card's `wip/timeout-split/*` snapshot branches and its merged card branch (remote and local), logs the SHAs first, and never touches a queued, running, or held-unfinished card. Weekly maintenance still only reports unless `--apply` is passed, and still skips snapshots that have no merged PR at the exact tip.
- Fail-closed KB leak check (`factory/leak_check.py`): PR titles, visible bodies and the branch's commit messages are refused when they carry recalled lesson-memory text (whole entries or any line or sentence of 24+ characters) or class-P content. The PR builder writes no PR files on a hit, and the merge gate checks the PR's commit range too. With `factory_kb_recall` on, a recall timeout or error refuses as well. `check_export_tree(path)` is ready for the OSS export card. See `review-and-merge.md` "PR title and body".
- KB recall shadow soak: `factory_kb_recall` now starts at `shadow` (the maintainer approved 3 Dec 2026, 7:02 AM PT). After each merge and its post-merge tests, `factory-merge-pr.sh` runs `python -m factory.memory.kb_recall_soak`. The next three merged cards that have a shadow recall artifact form the soak window. The flag flips to `on` only if those cards show zero leak-check failures, zero personal-class recalls and zero denied-type recalls; the flags file is backed up first and only that value changes. Otherwise it stays at `shadow` and the failures are reported. No new cron. Rollback = `factory_kb_recall: off`. See `flags-and-kill-switch.md` "KB recall soak".

**Done (5 Dec 2026, America/Los_Angeles).**
- Factory metrics and memory-dashboard URLs now use `http://127.0.0.1:9120/...` (the stand-alone dashboard). Port 9119 remains the Hermes web app. The memory provider (`dashboard_url`) and the installers (`${HERMES_DASHBOARD_PORT:-9120}`) read `HERMES_DASHBOARD_PORT` (default 9120).
- Post-merge health watch no longer reverts a good merge for a busy or memory-gated queue: the idle trigger stays quiet while a round is in flight (live fj-/req- pid whose command is a factory job, or a recent round log), a round status since the merge is a memory deferral or OOM continuation, memory_degrade is paused, memgate says low, or a waiting request targets the queue head; when it fires the reason names the evidence. The repeated-failure trigger is unchanged. The stall escalation reports a `.failed` card with a waiting request as `waiting: <reason>` instead of escalating (`review-and-merge.md`, `docs/stall-escalation.md`).
- Lessons and delivery impact on the factory metrics page (`factory/metrics/lessons_view.py`): KB recalls per card and round (injected, shadow, dropped by category), top lessons by id and name, lessons added per day from the dreaming reports, and first-pass approval, rounds to merge, escalations and time to merge for cards with lessons injected, in the shadow baseline, and with no recall. Local files only, filtered by the existing time window, no entry bodies; personal-class ids or names are withheld. Missing artifacts or reports are gaps, not zeros. The live plugin reinstall from main waits until the factory is idle. See `factory-metrics-dashboard.md` "Lessons and delivery impact".
- Multi-repo groundwork: `config/targets.yaml` lists the factory repo (default) and plumerize with path, GitHub slug, base and test command, and `python -m factory.targets resolve <Repo: value>` accepts a bare name or owner/name (trailing dot tolerated), refuses anything unlisted or with the wrong owner, and prints the worktree dir (flat for the default target, `factory-wt/<target>/<card>` otherwise). No script uses it yet; foreign-repo cards are still refused (`multi-repo-factory.md`, now partly implemented).
- The factory job builds any listed target repo: a card whose `Repo:` line names a target in `config/targets.yaml` gets that repo's checkout, worktree dir, base (fetch, start and PR), test command and GitHub slug; the private-visibility push guard checks the resolved slug, the push also needs the worktree's `origin` to be that slug, and only `card/<card>` is pushed. The scope sandbox accepts the target's nested worktree and grants git access through the target checkout's `.git`. Cards with no `Repo:` line or the factory repo behave as before; unlisted repos still end with the foreign-repo needs-action. Not installed on the host yet (`multi-repo-factory.md`).
- The merge step gates a target-repo PR on that repo: before merging it runs the target's configured test command on its base plus the PR head in the target checkout, and refuses on failure; after the merge it fast-forwards the target's local base branch with `--ff-only` and fails, without reset or force, if the base has diverged. The factory repo keeps its own pytest gate and fast-forward (`multi-repo-factory.md`).
- The factory handles model-server memory pressure itself (`factory/memory_pressure.py`, run first on every orchestrator tick). It reads recent memory-stopped rounds and wired memory as a share of RAM, and reports ok, elevated, critical or unknown (a missing `vm_stat` is unknown, never pressure). Pressure is logged to `jobs/memory-pressure.log` and posted once as a plain check-in sentence with no card ids, which `scripts/factory-status.sh` also shows. Routing reuses the two-memory-stops-to-Claude path: while pressure is critical, one memory stop is enough and no local continuation is queued. the maintainer approved (5 Dec 2026) an automatic restart of the :8000 model server through one guarded function (`factory/model/server_restart.py`). It runs only when the server is idle (no connections on :8000/:18000, no local round running), at most once per 3 h, and never during Hermes maintenance. It does a bootout plus bootstrap of the unchanged plist, verifies within 3 min, and on failure restores the last-known-good plist and escalates. A smaller memory budget still needs the owner. A Hermes maintenance lock (`factory/maintenance/lock.py`, stale after 2 h or a dead pid) pauses new rounds, requests, merges and restarts, and stall alerts report `paused: Hermes maintenance (<job>)` instead (`docs/oom-guard.md`).

**Done (6 Dec 2026, America/Los_Angeles).**
- The merge gate (`factory-merge-pr.sh`) runs its visibility check on the target slug resolved from the card's `Repo:` line. Anything but private, such as a public target, fails the merge before any `gh pr` call. Cards with no `Repo:` line or the factory repo get the same call and refusal text as before (`multi-repo-factory.md` §3).

**Done (7 Dec 2026, America/Los_Angeles).**
- The merge gate also refuses a non-default target whose `config/targets.yaml` entry has `push_forbidden: true`. This check runs before the visibility check and any `gh pr` call. The key is optional (missing = allowed) and no target sets it yet. Factory-repo and no-`Repo:` cards are unchanged (`multi-repo-factory.md` §3).
- Test once at merge (the maintainer approved skipping the duplicate run, 5 Dec 2026): the merge helper records the base SHA, PR head and tree its pre-merge suite passed on, and skips the post-merge suite (log `post-merge suite skipped: identical to pre-merge tested tree`) when the merged tip has that first parent, second parent and tree. If the base moved or the tree differs, the suite runs again as before, and a failure is still recorded for the health watch's revert. The same rule applies to every target: a non-default target's own test command runs before the merge and, only if the tree changed, after it; the factory pytest no longer runs after a target card's merge (`review-and-merge.md` "Test once", `docs/batched-testing.md`).
- Every round gets the full installed factory skill set, for any target repo: the hub and all seven spokes in the builder prompt (no chooser), all three reviewer skills in the review prompt, plus the local-factory rules. Token ceilings were raised so nothing is dropped (local builder 7,000 tokens and at most 12% of the window, Claude builder 16,000, reviewer 8,000). Each round's `skills.json` records the expected and loaded sets, and a check in the round log says `skills check ok` with the names, or `skills check FAILED` with what is missing (`skills-hub-and-spoke.md` section 11). `full_set: off` in `config/skill-packs.yaml` restores the two-spoke chooser.
- Per-board filter on the factory metrics tab: a **Board** selector (All boards plus every non-archived Kanban board by its `board.json` name, read from `$FACTORY_METRICS_BOARDS_DIR`, default the Hermes boards directory) kept in the URL as `board=<slug>` next to `profile` and the time window. With a board selected, every job-derived figure counts only the cards that board's DB carries (title, idempotency key or `Factory card:` body line) and Kanban counts come from that board; All boards stays the unfiltered view, with Kanban counts summed over every live board and listed per board. The snapshot API and window CLI take `board`; an unknown or archived slug is a 400. Not reinstalled on the live host yet (`factory-metrics-dashboard.md` "Board filter").
- Two-level learning (the maintainer approved, 5 Dec 2026; flag `lesson_levels: on`, a sub-setting of `learning_loop`; rollback = `off`): the learning loop now keeps lessons per target repo (`state/learn/projects/<target>/lessons.json`, target from the card's `Repo:` line) beside the global ones. It captures proposed lessons at every round end from CHANGES_REQUESTED BLOCKING/MAJOR findings, aborted or failed round causes (out of memory, stall, empty round, test failure) and explicit `lesson:` / `Fix/rule:` notes, drops secret- or host-path-looking text, merges similar lessons and retires ones unused for 60 days. Each coding prompt gets the target's approved lessons, then general ones, within a 600-token budget (`config/lesson-levels.yaml`), logged in `<card>.rN.lessons.json` and the advice row. The factory metrics tab gains a Factory lessons block (added per day by level, uses, repeat-mistake rate). Repo files only; not reinstalled on the live host yet (`docs/learning-loop.md` "Two-level lessons").

**Next (in order).**
- Add the guest sudoers shutdown-only rule (`docs/autonomy-policy.md`), then, with the maintainer's approval, turn on `vm_idle_stop` and an idle-stop cron with `--mechanism guest-sudo-shutdown` so the VM stops cleanly when idle.
- Self-planning, in three steps: intake applies past lessons; Claude or agy breaks the card down and grills the plan; the local model plans and builds each piece, then code review and iterate.
- Model choice for fresh installs, in three steps (setup docs list Inkling beside Qwen is done — factory-129): the installer offers a choice (flag/env, settings write, interactive prompt and safe re-runs done — factory-130a/b/c); Ansible scripts for the Rapid-MLX / model service (done — factory-132).

**Milestone.** Fresh-install retest: a clean VM set up only from the setup guide, running a small local model, with internet on, building a small sample-app card. Every guide or install problem is filed as a factory card.

**After the milestone.** Inkling vs Qwen verdict once 5–10 cards have run with model-and-version records; a Qwen3.8-27B trial; a standalone portable design doc; then the blog.

**Parked.** the maintainer's held cards stay untouched (114b, 46e, 47b, 54, 87, 88). Refresh Claude's native OAuth on the Mac (needed before the self-planning cards, which lean on Claude).

The 16 Nov 2026 built-not-live focus notes are omitted here as historical noise; the stage table below is the record of that earlier plan. Status in that table means: **done** (built and cut over, or the decision is in force), **in progress** (a card or PR is open), **next** (unblocked work that should follow, with no invented date), or **held** (waiting on the maintainer's approval).

### Status at a glance

| Stage | Status | Owner | What done still leaves open |
| :---- | :---- | :---- | :---- |
| Step 0 — Guardrails and better use of today's setup | done (core); some follow-ups open | Hermes \+ Claude; the maintainer for caps and repos.yaml | card\_sizing\_review flag off; escalate-after-one flag off; B03 Strands rerun and 20-card default review not verified; KV/slot measurement table not verified |
| S1 — Model endpoint registry | done | Hermes \+ Claude | None for cutover |
| S1b — Circuit breaker and quota router | done (flag on); design partly stale | Hermes \+ Claude; the maintainer if Grok-interim review is turned on | grok\_interim\_review=off; builder escalation is now Claude (factory-50), not Grok |
| S2 — Coding-engine interface | done | Hermes \+ Claude | S2 row in v3 still said default hermes; that text is stale |
| S3 — Strands as default SDE | done, then superseded: default builder is `engine=hermes` on MLX `:8000` since 22 Nov 2026 (the maintainer; rollback `engine: strands`) | the maintainer decided 24 Oct 2026 and 22 Nov 2026; Hermes \+ Claude operate it | Small-sample caveat; 20-card review not verified |
| S4 — Antigravity engine | done (built, not live) | agy builds cards only when the flag is on; Claude reviews; the maintainer flips the flag | antigravity=off; parallel\_slots=off; factory-62 second slot awaits soak approval |
| S5 — Decider layers | shadow (factory-52 merged, PR 136, 24 Nov 2026\) | Hermes or Strands \+ Claude; the maintainer for flag on | decider=shadow (logs only; `on` is refused); live routing unchanged |
| S6 — personal memory / KB | done (readonly cutover); decoupled from factory build/ship by factory-56a | Local engines only; Claude reviews code, never KB content | Dreaming/LoRA is a separate path (L4) |
| S7 — Rust cell controller | done (live: controller=rust since the 24 Nov 2026 factory-65 cutover, PR 145\) | Hermes/Strands/agy \+ Claude; the maintainer approved the rust cutover (16 Nov 2026\) | Start-pick parity with Python (factory-95 PR 139, factory-96 PR 142); $0 budget gate treats subscription `Engine: claude` as free (PR 146). Rollback: `controller: rust-shadow` or `launchd` |
| S8 — Portable Kubernetes cell | held | Hermes/Strands/agy \+ Claude; the maintainer must approve any cloud trial or spend | stubs merged; factory-46e held; cloud\_cell=off |
| S9 — Managed adapters | held | Same as S8; the maintainer approval | factory-47b held; no adapter\_\* flags |
| Kanban orchestration | done (factory-61 PR 88 merged 17 Nov 2026\) | Hermes crons \+ Claude; the maintainer for policy | kanban\_claim\_lane=off (flipped only by the guarded lane migration) |
| Isolated Tart VM | done (built; not in the Oct table) | Hermes scripts; the maintainer for any isolation change | Operating rule: no NAT/shares/clipboard/VNC |
| Detached wrappers (factory-63) | done (PR 90 merged 16 Nov 2026\) | Hermes \+ Claude | None recorded here |
| Self-tuning (factory-49) | shadow (record-only since 16 Nov 2026; factory-68 PR 106\) | Hermes \+ Claude; the maintainer for on after soak | self\_tuning=shadow; `on` needs the maintainer |
| L0 — Rewards and decision log | done (logging on) | Hermes \+ Claude | Flag name in code is learning\_log, not learning\_rewards; held-out set freeze not verified |
| L1a' — Hermes-native scored lessons and outcome feed | next (and factory-retro already running) | Hermes agent turn \+ Claude for promotions; the maintainer for security-adjacent lessons | Must not append unvalidated lessons into the skill; write\_approval still unset |
| L1b, L2, L3, L5 — Bandit, GEPA, decider retrain, ART GRPO | L1b/L2 shadow scaffolds merged (48b PR 130, 48c PR 131), flags off; L3/L5 not started | Local first; L3/L5 need S8 and the maintainer approval (paid) | bandit=off, prompt\_variant=off; L3/L5 not built |
| L4 — QLoRA / DPO | in progress (built, not promoting); first promote held until a passing eval/candidate exists | Local Hermes jobs; Claude-approved traces only; first promotion standing-approved (the maintainer 2026-11-26) if eval beats the baseline by 0.05 | Training gate is MIN_PAIRS (133); LoRA status is on the factory-metrics dashboard (factory-98); weekly-job import fixed and promotion eval-gated with auto-rollback (factory-66, PR 147); idle gate no longer treats the enabled dreaming schedule as busy (PR 149); training sized to fit beside a live :8000 (smaller default + ladder, GPU pre-flight that fails closed, OOM retry, collector/factory-job pause; factory-99); 27 Nov run trained adapter-20261127-1 beside :8000 but refused eval ("factory is not idle", self-inflicted); factory-100 makes the idle check ignore only the weekly run, holds the pause through serve/eval, and adds `--eval-only <id>` to finish that adapter without retraining; :8001 down |

### Step 0 — Guardrails and better use of today's setup

- **Goal.** Make the existing pipeline safer and measurable before adding components: backups, \$0 caps, kill switch, personal-data tags, Langfuse scores, stall detection, and smaller cards.  
- **Deliverables / cards.** `factory/s0/`, `config/cost-caps.yaml`, `config/repos.yaml` (approved 26 Oct 2026, factory-11, [PR 11](https://github.com/jaingxyz/local-llm-software-factory/pull/11)), s0-guardrails [PR 15](https://github.com/jaingxyz/local-llm-software-factory/pull/15), Langfuse scores, stall detection, card sizing (factory-43g, [PR 59](https://github.com/jaingxyz/local-llm-software-factory/pull/59)), escalation proposal (later factory-50, [PR 86](https://github.com/jaingxyz/local-llm-software-factory/pull/86)).  
- **Exit criteria.** Kill switch exists and, in the original plan, is tested once; restore test passed; 100% of new card traces carry CI, Claude verdict, fix rounds, wall time, tokens, cost, and engine; repos.yaml lists class P paths and was approved; under-cap rate and Claude pass rate improve on later cards versus the benchmark (proposed). A 20-card review of the Strands default was proposed. B03 was to be rerun on Strands.  
- **Dependencies.** None. This is the first step.  
- **Owner.** Hermes and local Qwen implement; Claude reviews. the maintainer approves repos.yaml, caps, and any escalate-after-one flag flip.  
- **Status.** Core guards are done. Flags: `stall_detection=on`, `langfuse_scores=on`, `kill_switch=off` (not tripped), `card_sizing_review=off`, `escalate_after_one_round=off`. The 16 Nov audit did not verify a completed restore test, a kill-switch drill, a B03 Strands rerun, a 20-card default review, or a 1-to-4-agent KV/slot table.

### S1 — Model endpoint registry

- **Goal.** All engines resolve the model through one OpenAI-compatible registry, so later cloud or adapter endpoints can be swapped without rewriting callers.  
- **Deliverables / cards.** `config/model-endpoints.yaml`, `factory/model/registry.py`; finish card factory-35, [PR 42](https://github.com/jaingxyz/local-llm-software-factory/pull/42). Flag `model_registry`.  
- **Exit criteria.** All engines resolve from the registry. Contract tests pass against Rapid-MLX. No change in time to Claude pass on 5 canary cards (v3). Rollback: flag off sends calls straight to `http://localhost:8000/v1`.  
- **Dependencies.** Step 0 guardrails.  
- **Owner.** Hermes plus local Qwen; Claude reviews.  
- **Status.** Done and cut over. `MODEL_ENDPOINT=rapid-mlx-local`, model `mlx-community/Inkling-2-Mini-4bit` (factory-142; was `qwen3.6-35b-4bit`), `context_limit` 131072 (factory-103: aligned with the 128K window the host serves; was 262144), flag on.
- **Served-model override (factory-119).** For a small machine or test VM serving another model on `:8000` (docs/SETUP.md §3.1), `factory/model/served.py` is the one resolver for the served model id and window, shared by the Strands session and the Hermes builder profile install: `FACTORY_MODEL_ID` [+ `FACTORY_MODEL_CONTEXT`, ≥ 65536], else loopback `GET /v1/models`, else the 35B default. The 35B model (alias, repo id, or a fused LoRA adapter) always keeps `qwen3.6-35b-4bit` / 131072, so the reference host is unchanged; with the flag on, Strands only departs from the registry model when `:8000` answers and lists no 35B model. No flag changes.

### S1b — Circuit breaker and quota-aware router

- **Goal.** A failing or quota-exhausted engine or reviewer is paused automatically, work is rerouted, and unreviewed code never merges.  
- **Deliverables / cards.** `factory/breaker/`; factory-14 [PR 13](https://github.com/jaingxyz/local-llm-software-factory/pull/13); flag-on [PR 52](https://github.com/jaingxyz/local-llm-software-factory/pull/52). `claude_rereview_queue`. Designed Grok-interim review when Claude's breaker is open (grok-reviewed tag, later Claude re-review). Builder escalation after N local failures is now a separate path (factory-50).  
- **Exit criteria (v3, proposed numbers kept as the yardstick).** Replay tests open and close breakers on recorded quota and failure signatures. Shadow with no wrong trip on a healthy engine. An injected quota error pauses with exactly one notification and resumes with exactly one. No card merges without a Claude or designated interim review. Rollback: `circuit_breaker=off`.  
- **Dependencies.** Step 0 scores (to feed the health store). Should be on before Antigravity takes regular traffic.  
- **Owner.** Hermes plus local Qwen; Claude reviews. the maintainer decides whether to turn on `grok_interim_review` or `escalate_after_one_round`.  
- **Status.** Flag `circuit_breaker=on`, `claude_rereview_queue=on`, `grok_interim_review=off`. Design stale in one respect: v3 still describes Grok as the builder after 2 failed local rounds. factory-50 ([PR 86](https://github.com/jaingxyz/local-llm-software-factory/pull/86), 16 Nov 2026\) makes Claude the next-round builder and drops Grok and agy as escalation targets. The flag is off, so N=2.

### S2 — Coding-engine interface

- **Goal.** One CodingEngine contract (card in; branch, result, and trace out) with adapters, so harnesses can be swapped by flag.  
- **Deliverables / cards.** `factory/engine/` (`hermes.py`, `strands_engine.py`, `strands_session.py`, `antigravity.py`, `engine_select.py`), `config/engines.yaml`.  
- **Exit criteria.** Hermes adapter reproduces then-current results on 5 canary cards; Strands adapter matches its pilot. Rollback: `engine=hermes`.  
- **Dependencies.** S1.  
- **Owner.** Hermes plus local Qwen; Claude reviews.  
- **Status.** Done. The October S2 table still listed default `hermes`; that default was flipped in S3.

### S3 — Strands as default SDE

- **Goal.** Use the faster local harness as the default builder, without removing Hermes as the platform or Claude as the review gate.  
- **Deliverables / cards.** Flag `engine=strands`. factory-08 [PR 7](https://github.com/jaingxyz/local-llm-software-factory/pull/7), factory-17 [PR 17](https://github.com/jaingxyz/local-llm-software-factory/pull/17), fixes factory-22 [PR 20](https://github.com/jaingxyz/local-llm-software-factory/pull/20) and factory-27 [PR 25](https://github.com/jaingxyz/local-llm-software-factory/pull/25). Evidence: 24 Oct 2026 benchmark (Appendix B).  
- **Exit criteria.** the maintainer's decision on the benchmark (done 24 Oct 2026). Monitor later cards against the small-sample caveat; a 20-card review was proposed.  
- **Dependencies.** S2; Step 0 benchmark.  
- **Owner.** the maintainer decided the default. Hermes operates the platform; Strands builds; Claude reviews.  
- **Status.** Done and cut over. Live server is Rapid-MLX on `:8000`.

### S4 — Antigravity engine

- **Goal.** Offer Google Antigravity (`agy`) as an optional coding engine on any code repo, never on class P data, with telemetry off, sandbox on, and the S1b breaker wired.  
- **Deliverables / cards.** `factory/engine/antigravity.py`, `factory/runner/agy_safe.py`; factory-09 [PR 2](https://github.com/jaingxyz/local-llm-software-factory/pull/2), factory-39 [PR 45](https://github.com/jaingxyz/local-llm-software-factory/pull/45), factory-62 [PR 89](https://github.com/jaingxyz/local-llm-software-factory/pull/89) (safe mode and second slot, merged 16 Nov 2026, 9:44 PM PST). Code flag name is `antigravity` (v3 said `engine_antigravity`).  
- **Exit criteria.** Contract tests pass. At least 2 of 3 trial cards reach a Claude pass (v3 target). Personal-data guard rejects class P in tests. Telemetry confirmed off. Breaker wired. \$0 paid spend. Rollback: flag off.  
- **Dependencies.** S1b on before regular traffic; S2 interface.  
- **Owner.** agy builds when the flag is on; Claude reviews every result; the maintainer flips `antigravity` or `parallel_slots`.  
- **Status.** Built, not live. `antigravity=off`, `parallel_slots=off`. The second slot was not in the October 2026 plan; it stays off pending soak approval.

### S5 — Decider layers

- **Goal.** Replace fixed routing with layered rules (and embeddings if needed) for route, tools, skills, stall, and data class. A 2B decider model only if layers 1–2 are not enough.  
- **Deliverables / cards.** `factory/decider/` skeleton (factory-15, [PR 14](https://github.com/jaingxyz/local-llm-software-factory/pull/14)); shadow headroom factory-43f [PR 58](https://github.com/jaingxyz/local-llm-software-factory/pull/58); queued `factory-52-s5-decider-shadow.md` (not merged). Flag `decider`: off/shadow/on.  
- **Exit criteria.** On a held-out set: capped-run rate down at least 50% versus baseline, senior calls down at least 25%, CI pass rate equal or better (v3 proposed targets). Rollback: `decider=off`.  
- **Dependencies.** S1b and S2. Shadow before live.  
- **Owner.** Hermes or Strands plus local Qwen; Claude reviews. the maintainer for shadow/on.  
- **Status.** Next. Scaffold is built; cutover is not. Flag off.

### S6 — personal memory / KB

- **Goal.** A personal-data-safe memory provider and KB, with confirm-before-remember, supersede instead of delete, provenance, and a single writer. Cloud engines get skills only, never personal memory.  
- **Deliverables / cards.** `factory/memory/`, `factory/kb/`; factory-16 [PR 18](https://github.com/jaingxyz/local-llm-software-factory/pull/18); M1–M5 and switch-on [PRs 37–41, 43–44](https://github.com/jaingxyz/local-llm-software-factory/pull/37), including ADR-M1 [PR 37](https://github.com/jaingxyz/local-llm-software-factory/pull/37). Flags `personal_memory`, `memory_provider`, `kb_sweep`, `kb_mcp`, `worker_kb`.  
- **Exit criteria.** Per original phases M1–M5: ADR path, cron sweeps with approval gates and hard blocks, KB MCP invariants, MemoryProvider injects preferences, workers read KB read-only, cloud traces show no KB access.  
- **Dependencies.** Can start after Step 0; does not depend on S3–S5. Local engines only for class P.  
- **Owner.** Local engines; Claude reviews code diffs, which must not contain KB content.  
- **Status.** Done for the readonly cutover (`personal_memory=readonly`, `memory_provider=kb`, MCP flags on at the time). Since factory-56a, factory build/ship uses builtin memory (`memory_provider=builtin`, `personal_memory=off`, `kb_sweep=off`); the personal agent is a separate system. The dreaming/LoRA harvest is L4, not S6.

### S7 — Rust cell controller

- **Goal.** A thin Rust binary, not a Hermes rewrite, takes over slot accounting, then queue, then budgets and breaker state, then burst, one function at a time.  
- **Deliverables / cards.** `controller/` (Cargo); `~/.hermes/bin/factory-cell-controller` (arm64). factory-42\*, factory-44\*, factory-45\* ([PRs 65–73, 76–80](https://github.com/jaingxyz/local-llm-software-factory/pull/65)), including ADR-F01 [PR 76](https://github.com/jaingxyz/local-llm-software-factory/pull/76). Flag `controller`: launchd / rust-shadow / rust.  
- **Exit criteria.** Each function runs in shadow with zero divergence from the dispatcher's decisions on real cards, and stays under 50 MB RSS (v3 target). Rollback: `controller=launchd`.  
- **Dependencies.** After S5/S6 in the original order; the binary already exists.  
- **Owner.** Hermes, Strands, or agy may implement; Claude reviews. the maintainer flips rust-shadow or rust.  
- **Status.** Live. `controller=rust` since the 24 Nov 2026 factory-65 cutover ([PR 145](https://github.com/jaingxyz/local-llm-software-factory/pull/145)); the maintainer approved the cutover on 16 Nov 2026 if the exit criteria passed, and start-pick / ready-set parity matched over the idle soak. In `rust` the binary is the sole pre-`start_round` slot gate and picks the card to start; Python keeps inbox, engine choice, sizing, `start_round` and an eligibility veto, and any controller error defers the tick (fail closed). Parity work before the cutover: factory-95 ([PR 139](https://github.com/jaingxyz/local-llm-software-factory/pull/139)) added `.failed`, sequential `after` / `order`, `--active-crons` and `--agent-running` (supplied each tick by the `factory.kanban.controller_tick` wrapper; install refuses while a job runs and backs up what it replaces); factory-96 ([PR 142](https://github.com/jaingxyz/local-llm-software-factory/pull/142)) made the Rust start pick equal the Python one (`factory/kanban/start_pick.py` ↔ `controller/src/eligibility.rs`, `slot_math.rs`), including `Depends` parsing and a merged set that counts `direct/` merges naming the card. Budget gate: `max_paid_usd` applies to any engine outside `LOCAL_ROUTES` except subscription `claude`, so under the \$0 caps an `Engine: claude` card starts and an agy card is refused ([PR 146](https://github.com/jaingxyz/local-llm-software-factory/pull/146); the kill switch still refuses Claude coding). Rollback: `controller: rust-shadow` (Rust observes only) or `controller: launchd`; no restart needed. When `--engine` is omitted and `--select-only` is not set, the primary engine is read from the card's task file (`Engine: <primary> (fallback: <any>).`); only a missing or unknown primary fails closed. The launchd wrapper passes `--select-only` on every tick. Details: `docs/cell-controller.md`.

### S8 — Portable Kubernetes cell

- **Goal.** A portable cloud cell (Rust controller as a Deployment, worker Job image, vLLM on the same Qwen family, scale to zero) so burst is not locked to one vendor. Tested first on a local CPU kind or k3d cluster with a stub model.  
- **Deliverables / cards.** `factory/cell/`, `deploy/cell`; factory-46a [PR 81](https://github.com/jaingxyz/local-llm-software-factory/pull/81), factory-46d [PR 83](https://github.com/jaingxyz/local-llm-software-factory/pull/83), factory-46b [PR 87](https://github.com/jaingxyz/local-llm-software-factory/pull/87). GPU cloud trial factory-46e is held.  
- **Exit criteria.** Contract tests pass on the stub, then on one approved GPU cloud test. A backlog of public-repo cards finishes within budget. Idle cost is \$0 after scale-down. Rollback: `cloud_cell=off`, delete the namespace. No state in the cloud.  
- **Dependencies.** S7 logically; the maintainer's explicit approval and caps before any paid trial. \$0 default remains in force.  
- **Owner.** Hermes, Strands, or agy implement; Claude reviews. the maintainer must approve any cloud trial or spend.  
- **Status.** Held. Stubs are merged; `cloud_cell=off`; factory-46e has a `.hold` file.

### S9 — Managed adapters

- **Goal.** Optional adapters for Bedrock, Vertex AI, Azure, or similar, behind the same interfaces and contract tests, used only if they beat the portable cell on cost or quality.  
- **Deliverables / cards.** factory-47b-s9-managed-adapter-trial is held. No `adapter_*` flags exist yet in `factory-flags.yaml`.  
- **Exit criteria.** Contract tests pass, plus a cost/quality comparison against the portable cell on the same cards, plus the maintainer's approval. Rollback: adapter flag off, fall back to the portable cell or local.  
- **Dependencies.** S8 (or at least the same interfaces). Approval required.  
- **Owner.** Same as S8; the maintainer approval is mandatory.  
- **Status.** Held. Designed, not built.

### Kanban orchestration

- **Goal.** Hermes owns the work queue: claim, heartbeat, spawn, reclaim stale claims, and intake requests, without a parallel dispatcher fighting it.  
- **Deliverables / cards.** `factory/kanban/orchestrator.py`; factory-19 [PR 21](https://github.com/jaingxyz/local-llm-software-factory/pull/21); crons listed in section 4; `~/.hermes/bin/factory-requests.py`. factory-61 kanban source-of-truth: open [PR 88](https://github.com/jaingxyz/local-llm-software-factory/pull/88).  
- **Exit criteria.** Orchestrator is the source of truth for card state; no conflicting writers; cron jobs stay healthy; Claude reviews the factory-61 PR to completion.  
- **Dependencies.** None beyond the live Hermes install. This shape was not a v3 strangler row.  
- **Owner.** Hermes crons operate it; Claude reviews PRs; the maintainer for policy.  
- **Status.** In progress. Orchestrator flag is on. PR 88 had Claude CHANGES REQUESTED on 16 Nov 2026\.

### Isolated Tart VM

- **Goal.** Give factory work an isolated macOS VM that cannot see the host home, network NAT, shares, or clipboard.  An owner-approved throwaway test VM can be started with ``--internet-softnet`` (Tart's ``--net-softnet``, internet only, no host or LAN).  The supervisor refuses ``factory-isolated-macos`` (and any name starting with it) in that mode.  NAT and bridged are never used.  The upstream ``softnet`` binary must be on PATH and installed setuid-root on the host (owner step, not this card).  
- **Deliverables / cards.** Running VM `factory-isolated-macos`; `~/.hermes/bin/factory-vm-headless.sh` (discard-only net-fd; no NAT, shares, clipboard, audio, USB, or VNC). Sibling images stopped, as listed in section 4\.  Repo copies of the launcher and supervisor live in `ops/vm/` (factory-101); `--internet-softnet` added by factory-112.  
- **Exit criteria.** VM stays isolated as started; no new sharing or NAT is added. Internet-softnet mode (owner-approved test VMs only) blocks host and LAN by default and allows internet only. This was not in the October 2026 milestone table, so exit criteria are the operating rules in section 3\.  
- **Dependencies.** None.  
- **Owner.** Hermes scripts start it. the maintainer must approve any isolation change.  
- **Status.** Done as a built operating component. Not designed as a strangler row in v3.

### Detached wrappers (factory-63)

- **Goal.** Keep long factory jobs and crons inside process and time limits (the cron hour-limit problem) by detaching safely.  
- **Deliverables / cards.** `~/.hermes/bin/factory-detach.sh` (mtime 16 Nov 2026, 8:32 PM PST). Card factory-63-detached-wrappers-runner.  
- **Exit criteria.** The card's acceptance tests (as written in the card and its PR, once filed) pass Claude review and merge. Not invented here.  
- **Dependencies.** Live cron/runner path.  
- **Owner.** Hermes implements; Claude reviews.  
- **Status.** In progress. r1 was running and Claude review had started on 16 Nov 2026\. Not merged at the time of the audit.

### Self-tuning (factory-49)

- **Goal.** A self-tuning loop for factory parameters, first in shadow.  
- **Deliverables / cards.** `factory/selftune/`; [PR 85](https://github.com/jaingxyz/local-llm-software-factory/pull/85) merged 16 Nov 2026\. Flag `self_tuning`.  
- **Exit criteria.** Shadow/on only after soak and the maintainer's approval. Rollback: flag off.  
- **Dependencies.** L0-style logging is already on.  
- **Owner.** Hermes plus local Qwen; Claude reviews. the maintainer for the flag.  
- **Status.** Built, not live. `self_tuning=off`.

### L0 — Rewards and decision log

- **Goal.** Every card gets provisional and final reward labels in Langfuse, and a decision log, so later learning has ground truth.  
- **Deliverables / cards.** `factory/learn/decisions.py`; factory-10 [PR 8](https://github.com/jaingxyz/local-llm-software-factory/pull/8). Flags `learning_log` (code) and `langfuse_scores`. Local Langfuse. A frozen held-out set of cards with final Claude labels was part of the original acceptance criteria.  
- **Exit criteria.** 100% of new cards carry CI, verdict, rounds, time, cost, and label status. The held-out set is frozen and versioned (v3, proposed). Rollback: flag off; traces remain.  
- **Dependencies.** Step 0 scores.  
- **Owner.** Hermes plus local Qwen; Claude supplies the final label.  
- **Status.** Logging is on (`learning_log=on`, `langfuse_scores=on`, Langfuse HTTP 200, `decisions.jsonl` growing). The 16 Nov audit did not verify that a held-out set has been frozen.

### L1a' — Hermes-native scored lessons and outcome feed

This replaces the October L1a plan ("autopromote Claude-passed cards into skills," mostly by configuring Hermes skills and the curator). The 16 Nov audit showed why that would not work out of the box: factory rounds run as no-agent cron scripts, so they never become Hermes sessions and never trigger a memory nudge, background review, `/learn`, or curator intake. Cron agent jobs also set `skip_background_review=True`. MEMORY.md is capped at 2,200 characters, saves are by model judgment with no outcome scoring, and Hermes docs warn that small local models often confirm a save without calling the tool. Until 16 Nov 2026, 9:08 PM PST, there had been no agent session since 31 Oct 2026, 3:23 AM PST, and MEMORY.md still held mid-October sample-app-app notes.

Build on Hermes's native memory, skills, `write_approval`, curator, and (for LoRA) the existing dreaming schedule. Add only an outcome feed and a scoring layer. Do not add a second memory writer that appends straight into a skill.

- **Goal.** Itemized, outcome-scored lessons (ACE / ExpeL / Reflexion / Voyager / ReasoningBank pattern), stored in a thin table, with Hermes MEMORY.md and skills as the user-visible stores, fed by a short agent turn after each factory round.  
- **Deliverables / cards.** Already present and imperfect: `factory-retro` cron `9a9c0bd67a31`; software-factory-ops skill at `~/.hermes/skills/software-factory/software-factory-ops/`; MEMORY.md reseeded 16 Nov 2026, 9:11 PM PST (1,910 of 2,200 characters); `state/learn/lessons.json` (5 proposed); learning-loop advisor [PR 23](https://github.com/jaingxyz/local-llm-software-factory/pull/23). Still to build, in this order:  
  1. Stop factory-retro writing straight into the skill. Keep MEMORY.md to about 10 invariant rules. Turn on `skills.write_approval` (and `memory.write_approval` if unattended adds should stage). Either call memory and `skill_manage` explicitly, or lift `skip_background_review` for this job only.  
  2. A thin SQLite/FTS5 lesson table next to `kanban.db` (id, text, scopes, failure class, source runs, status, helpful/harmful/injected counts, valid\_from/invalid\_at). Migrate `lessons.json` and `lessons-learned.md` as candidates.  
  3. Retrieve at most 5 lessons at round start, inside card 49's token cap, and log injected ids.  
  4. After each round, start a short Hermes agent turn on the tests / Claude / merge digest. Counters move only from those hard signals (ADD, UPVOTE, DOWNVOTE, EDIT, INVALIDATE), citing the round id. Fire on round end, not every two hours.  
  5. Promote a lesson with at least 3 helpful, 0 harmful, on at least 2 distinct cards, through `skill_manage` or the memory tool, staged by `write_approval`, then a factory PR that Claude reviews. Security-adjacent lessons always need the maintainer. The existing curator consolidates those skills on its idle interval.  
  6. Forget on native rails: retire when harmful outweighs helpful or the count hits 0; invalidate with a timestamp on contradiction; decay unused rows after 30 days. No full rewrite of a skill.  
  7. Shadow replay: re-run past prompts with and without injected lessons on local Qwen; keep a 20% live holdout. Track first-round pass rate, rounds to merge, repeat-failure rate, and Claude change requests per PR.  
- **Exit criteria.** Unvalidated appends into the skill have stopped. Counters move only from hard outcome signals. Promotions go through write\_approval and Claude review. On a held-out set, time to a Claude pass is down at least 15% or first-pass approval is up at least 10 points, with no CI regression (v3 S10/L1a yardstick, reused).  
- **Dependencies.** L0 logging (already on). An agent session must be started on the outcome digest; a no-agent script is not enough.  
- **Owner.** Hermes (agent turn, memory, skills, curator); Claude reviews promotions; the maintainer for security-adjacent lessons and for turning on write\_approval policy.  
- **Status.** Next, with one already-running piece that must be corrected: factory-retro's first run (9:08–9:11 PM PST) wrote because its prompt told it to use the file and memory tools, and cron still skipped background review. That unvalidated append is the pattern to stop.

### L1b, L2, L3, L5 — Later learning tiers

These remain later tiers. They have not been built. Original acceptance criteria in v3 section 12.12 still apply.

- **L1b contextual bandit** (Vowpal Wabbit, shadow then live). Queued `factory-48b-l1b-bandit-shadow.md`, not merged. No `bandit` flag in `factory-flags.yaml`. Needs S1b and S2 (already done). Live needs N\_min labeled cards (still a measurement, not a chosen number). Hard rules always override the bandit.  
- **L2 GEPA** on the SDE prompt and top skills. Queued `factory-48c-l2-gepa-scaffold.md`, not merged.  
- **L3 decider retrain** after S5, in the burst lane only, with the maintainer's approval (paid). Not built. Depends on S8.  
- **L5 ART GRPO** only if L4 plateaus, burst lane, approval (paid). Not built.  
- **Owner.** Local first for L1b/L2; L3/L5 need the maintainer approval and S8. Claude reviews. Rollback is always the previous versioned policy, prompt, decider, or adapter.  
- **Status.** Next, later. Not started.

### L4 — QLoRA / DPO

- **Goal.** A DPO or QLoRA adapter on local Qwen, from merged, Claude-approved rounds and promoted lessons, trained only in idle windows, with the base model untouched.  
- **Deliverables / cards.** Flag `qwen_lora=on` (approved 1 Nov 2026; v3 name was `lora_adapter`). `factory/tuning/job.py`, `ops/tuning/`; factory-38 [PR 46](https://github.com/jaingxyz/local-llm-software-factory/pull/46), harvest factory-41 [PR 49](https://github.com/jaingxyz/local-llm-software-factory/pull/49), serving factory-40 [PR 50](https://github.com/jaingxyz/local-llm-software-factory/pull/50). Crons `qwen-lora-weekly` (`16583f8854d4`) and the Hermes-owned dreaming cron (`04fdc69daeee`, `ops/memory/dreaming-cron.sh`; see `ops/hermes/HERMES-OWNED.md`). First promote card factory-54 stays held until a passing eval/candidate exists; promotion itself is standing-approved (the maintainer 2026-11-26) if eval beats the baseline by 0.05.  
- **Exit criteria.** Memory trial passes (no swap, fits the idle window). The adapter wins on the held-out set without slowing inference. Rollback: no adapter, or the previous one. Base model untouched.  
- **Dependencies.** L0, and preferably promoted lessons from L1a'. Standing approval covers the first promotion if eval beats the baseline by 0.05, with auto-rollback; factory-54 stays held until a passing eval/candidate exists.  
- **Owner.** Local Hermes jobs; traces must be Claude-approved. the maintainer standing-approved first promotion (2026-11-26) when eval beats the baseline by 0.05, with auto-rollback.  
- **Status.** Built, not promoting. The weekly job last failed 15 Nov 2026, 2:00 AM PST (`ModuleNotFoundError: factory`); factory-66 ([PR 147](https://github.com/jaingxyz/local-llm-software-factory/pull/147), 24 Nov 2026\) fixed that (`lora-cron.sh` finds the repo, `cd`s there, sets `PYTHONPATH`, and checks the import first) and added `--dry-run` (no training, serving change or promotion). Every candidate eval is recorded under `reports/lora-evals/`; `promote-adapter.sh` refuses, even with `--force`, an adapter with no recorded eval, a losing eval, or a past rollback. The auto-rollback guard (`python -m factory.tuning.job guard`) puts `:8000` back on the base model when health, the eval record, or (after a promotion) the live benchmark fails; it runs after each promotion and health-only at the start of every weekly run. Idle gate ([PR 149](https://github.com/jaingxyz/local-llm-software-factory/pull/149)): the job is busy only when dreaming is actually running (process or lock) or the clock is inside the 03:00–05:30 PT dreaming window; an enabled dreaming schedule alone no longer counts as busy. The training gate is `MIN_PAIRS` (133). First promotion is standing-approved (the maintainer 2026-11-26) if eval beats the baseline by 0.05, with auto-rollback. Last dreaming attempt 16 Nov 2026, 5:30 AM PST skipped, busy. `:8001` is not serving. factory-54 stays held until a passing eval/candidate exists. On 26 Nov 2026 at 8:47 PM PT a run hit Metal "Insufficient Memory" in `mlx_lm.lora` and skipped as "training failed", although the wrapper exited 0. The dashboard counts that as a failed run.  
- **Training fits beside `:8000` (factory-99).** Cause of the 26 Nov OOM: the trainer loads a second copy of the 35B-4bit model while `:8000` holds 21 GB, 20 GB of it IOAccelerator, under the 48 GB Metal ceiling (`iogpu.wired_limit_mb` 49152). The run used batch 4, 8 layers and the implicit 2048 tokens. The rule is that **`:8000` stays up**: nothing kills, unloads or restarts it to make room for training, and no retry frees it. What changed:
  - **Defaults** (`gpu_fit.LADDER` r0): batch 1, top 4 layers, `max_seq_length` 768 written explicitly to `lora_config.yaml`, rank 16, 100 iters, grad checkpointing on.
  - **Ladder** r0 → r3: r1 trains 2 layers; r2 trains 2 layers at 512 tokens; r3 trains 1 layer at 512 tokens with rank 8, which gives a weaker adapter that still has to beat the margin.
  - **Pre-flight** before every rung, read-only and failing closed. It reads the ceiling from `sysctl`, `:8000`'s IOAccelerator from `lsof` plus `footprint`, and the host GPU in use from `ioreg`. It adds an estimated training peak and a 2 GiB margin. Estimated peaks with the 26 Nov figures: old config 48.3 GiB; r0 25.1 GiB against a 26.0 GiB budget. If no rung fits, or anything is unmeasurable, the job skips: it writes the report, exits 0 and does not start `mlx_lm.lora`.
  - **OOM retry** goes to the next rung. After the last rung it is a clean skip.
  - **Pause.** `factory/runner/lora_pause.py` is held for the whole ladder and, since factory-100, through fuse, candidate serve, eval and candidate stop. It is released in a `finally`, before promotion. While it is held, collector refresh no-ops, `memory_degrade tick` and `gate` return 6, and deferred rounds are re-queued on release. The Hermes dashboard and the MLX server are untouched.
  - **Fit check without training.** `--dry-run` / `LORA_DRY_RUN=1` and `python -m factory.tuning.job fit-check` report the fit verdict. Unmeasured values show as GAPs, never as guessed numbers.
  - The fit of the new defaults on the host is **not yet confirmed**: it needs that dry-run before the next weekly job. No flag, cap or Seatbelt change. See `docs/qwen-lora-tuning.md#fitting-beside-8000-factory-99`.
  - **27 Nov 2026 outcome.** The weekly run trained `adapter-20261127-1` with r0-default beside `:8000` (7:49–8:01 AM PT, no OOM). It then refused to evaluate: `Candidate not served: factory is not idle`, and `l4_gate.eval=failed`. No factory job was running.
- **Post-train eval ignores the weekly run itself (factory-100).**
  - **Self-exclusion rule.** Every idle check the LoRA job makes ignores only this LoRA run (`is_factory_idle(exclude_self=True)`). That covers the opening gate, the re-check after the pause, both `serve_candidate` checks, `--eval-only` and the dry-run. Ignored: the job's pid, its descendants, the ancestors that belong to the run (cron `16583f8854d4` / `qwen-lora-weekly`, `lora-cron-wrapper.sh`, `lora-cron.sh`, `factory.tuning.job`; never a `factory-job.sh` ancestor, and never an ancestor's other children), and the weekly cron's own id/name.
  - **Cron probe.** A failed nested `hermes cron list` is retried, then read from `$HERMES_HOME/cron/jobs.json`. The check fails closed only if both fail.
  - **Still busy.** A live `factory-job.sh`, any enabled `fj-` cron, a running/started/`failed engine=` round status, live dreaming (process, lock, or the 03:00–05:30 PT window), and anyone else's `hermes chat` / agy / strands session. The orchestrator's own probes are unchanged.
  - **Pause-through-eval rule.** The pause is not released until the candidate is stopped (or a failed serve/eval has cleaned up). An eval exception stops the candidate and refuses promotion.
  - **`--eval-only <adapter-id>`.** Also `LORA_EVAL_ONLY=<id>` on the wrapper. It finishes an already-trained adapter such as `adapter-20261127-1`: fuse if needed, serve on the lora-candidate port, eval against the current `:8000`, record, then promote only under the 0.05 margin, recorded-win, standing-approval and auto-rollback rules. No retraining, no pair gate, no manifest reset, and `:8000` is never stopped. Exit codes: 0 evaluated, 1 bad id / missing weights / error, 2 busy.
  - Not yet run on the host for `adapter-20261127-1`. That is an ops step outside this card. No flag, cap or Seatbelt change. See `docs/qwen-lora-tuning.md` ("Ignore self, not factory work" and "`--eval-only`").  
- **Dashboard (factory-98).** The factory-metrics tab (`http://127.0.0.1:9120/factory-metrics`) has a read-only **LoRA** section, built by `factory/metrics/lora_view.py` in the collector snapshot. It shows:
  - what `:8000` serves: the `lora-serving-state.json` `current_model` next to the live `/v1/models` and `rapid-mlx serve` args, with any disagreement labelled;
  - new pairs vs `MIN_PAIRS` (133), from the dataset manifest counter (counts only);
  - last and next run of cron `16583f8854d4`, from schedule and status fields only;
  - each run's status and duration from the cron output (training failure or OOM counts as failed even when the wrapper exits 0);
  - candidate vs base evals and whether each would promote under the 0.05 margin;
  - promotion and rollback history;
  - the rollback command `bash ops/tuning/rollback-adapter.sh`, as text only. The dashboard never runs it.

  Missing sources are listed as gaps. There are no new flags, routes or network calls beyond a loopback probe of `:8000`, and plugin auth is unchanged. See `docs/factory-metrics-dashboard.md#lora-section-factory-98`.

## 6\. Current build-out map

Verified 16 Nov 2026, America/Los\_Angeles, against `https://github.com/jaingxyz/local-llm-software-factory` on main at [53c4c60](https://github.com/jaingxyz/local-llm-software-factory/commit/53c4c60) (merge of [PR 89](https://github.com/jaingxyz/local-llm-software-factory/pull/89) at 9:44 PM PST) and the Mac install (read-only). PR links use `https://github.com/jaingxyz/local-llm-software-factory/pull/<n>`. Flag values are from `config/factory-flags.yaml` on main. Gap values are: designed but not built; built but not designed (or design stale); in progress (with card id); or none (cut over).

| Stage or component | Designed in v3 (Oct 2026\) | What exists now | Gap |
| :---- | :---- | :---- | :---- |
| S0 guardrails (stall, scores, kill switch, card size, repos.yaml, \$0 caps) | Step 0 / section 8 | factory/s0/, config/cost-caps.yaml, config/repos.yaml (approved 26 Oct 2026). Flags: stall\_detection=on, langfuse\_scores=on, kill\_switch=off, card\_sizing\_review=off. PRs include \#15 (s0-guardrails) and \#11 (factory-11 repos approved). | none for the core guards. card\_sizing\_review is built (factory-43g, PR \#59) but the flag is off. |
| S1 model endpoint registry | model\_registry on/off | config/model-endpoints.yaml; factory/model/registry.py; MODEL\_ENDPOINT=rapid-mlx-local, model mlx-community/Inkling-2-Mini-4bit (factory-142; was qwen3.6-35b-4bit), context\_limit 131072 (factory-103; was 262144)\. Flag model\_registry=on. Finish card factory-35, PR \#42. | none (cut over). |
| S1b circuit breaker and quota router | circuit\_breaker off/shadow/on; Grok interim review when Claude is open | factory/breaker/; flag circuit\_breaker=on, grok\_interim\_review=off, claude\_rereview\_queue=on. Enable path factory-14 PR \#13; flag-on PR \#52. | Design stale in part: v3 still describes Grok takeover after 2 failed local rounds. factory-50 (PR \#86) wires Claude as the next-round builder after N failed local rounds and drops Grok/agy as escalation targets; flag escalate\_after\_one\_round is still off, so N=2. |
| S2 coding-engine interface | engine: hermes/strands (v3 table still says default hermes) | factory/engine/ (hermes.py, strands\_engine.py, strands\_session.py, antigravity.py, engine_select.py). config/engines.yaml. | none for the interface. The designed default in the S2 row is stale; S3 decided Strands. |
| S3 Strands as default SDE | engine=strands (decided 24 Oct 2026, section 9.3) | Flag engine=strands. factory-08 PR \#7, factory-17 PR \#17, later fixes factory-22 PR \#20 and factory-27 PR \#25. Live model server: rapid-mlx serve qwen3.6-35b-4bit on :8000 (also listed as mlx-community/Qwen3.6-35B-A3B-4bit). | none (cut over). |
| S4 Antigravity engine | engine\_antigravity off/on (code flag is antigravity) | factory/engine/antigravity.py, factory/runner/agy\_safe.py, factory-09 PR \#2, factory-39 PR \#45, factory-62 PR \#89 (safe mode and second slot). Flag antigravity=off, parallel\_slots=off. | Built, not live. Flag-name drift (engine\_antigravity vs antigravity). Second slot (factory-62) was not in the Oct 2026 plan; flag remains off pending soak approval. |
| S5 Decider layers | decider off/shadow/on | factory/decider/ skeleton (factory-15 PR \#14); shadow headroom factory-43f PR \#58; factory-52 d3 decider in shadow (PR \#136). Flag decider=shadow. | Shadow only (logs decisions; routing unchanged; on is refused). |
| S6 personal memory / KB | memory\_provider builtin/kb | factory/memory/, factory/kb/; flags (16 Nov, current names) personal\_memory=readonly, memory\_provider=kb, kb\_sweep=on, kb\_mcp=on, worker\_kb=on. PRs \#18 (factory-16), \#37–\#41 and \#43–\#44 (M1–M5 and switch-on, including ADR-M1 PR \#37). | Readonly memory was on; factory-56a later decoupled factory build/ship (memory\_provider=builtin, personal\_memory=off, kb\_sweep=off). Dreaming/LoRA path is separate (see L4). |
| S7 Rust cell controller | controller launchd/rust-shadow/rust | controller/ (Cargo Rust project) and \~/.hermes/bin/factory-cell-controller (arm64 binary). Cards factory-42\* and factory-44\* / factory-45\* merged (PRs \#65–\#73, \#76–\#80, including ADR-F01 PR \#76). Start-pick parity factory-95 PR \#139 and factory-96 PR \#142; budget gate treats subscription Engine: claude as \$0 (PR \#146). Flag controller=rust since the 24 Nov 2026 factory-65 cutover (PR \#145). | none (cut over, 24 Nov 2026). Rollback: rust-shadow or launchd. |
| S8 portable Kubernetes cell | cloud\_cell off/approved | factory/cell/ (runtime.py, cloud.py, deploy\_stub.py), deploy/cell; factory-46a PR \#81, factory-46d PR \#83, factory-46b PR \#87. Flag cloud\_cell=off. factory-46e-s8-gpu-cloud-trial is held (.hold in \~/.hermes/handoffs/tasks/). | Stubs merged; not deployed. GPU cloud trial held (46e). \$0 cap and kill switch unchanged. |
| S9 managed adapters | adapter\_off/on | No adapter\_\* flags in factory-flags.yaml. factory-47b-s9-managed-adapter-trial is held. | Designed but not built; held (47b). |
| S10 / L0 rewards and decision log | v3 flag name learning\_rewards (default off) | Code flags learning\_log=on and langfuse\_scores=on; factory/learn/decisions.py; factory-10 PR \#8. Local Langfuse at [http\://127.0.0.1:3000](http://127.0.0.1:3000) returned HTTP 200\. state/learn/decisions.jsonl is growing. | Flag-name drift (learning\_rewards vs learning\_log). Logging is on. |
| L1a skills autopromote | skills\_autopromote | No skills\_autopromote flag. Queued task factory-48a-l1a-skills-autopromote.md, not merged. Tonight’s software-factory-ops skill and factory-retro are a manual/cron path without a promotion gate. | Designed but not built as specified. Replaced by L1a' (Hermes-native scored promotion). |
| L1b contextual bandit | bandit off/shadow/live | Queued task factory-48b-l1b-bandit-shadow.md, not merged. No bandit flag in factory-flags.yaml. | Designed but not built. |
| L2 GEPA | prompt\_variant | Queued task factory-48c-l2-gepa-scaffold.md, not merged. | Designed but not built. |
| L3 decider training | decider\_version | Not built. Depends on S8 and approval. | Designed but not built. |
| L4 DPO / QLoRA | lora\_adapter (off) | Code flag qwen\_lora=on (approved 1 Nov 2026). factory/tuning/job.py, ops/tuning/, factory-38 PR \#46, harvest factory-41 PR \#49, serving factory-40 PR \#50. Cron qwen-lora-weekly (id 16583f8854d4) last failed 15 Nov 2026, 2:00 AM PST (ModuleNotFoundError: factory); import fixed, dry-run, recorded eval gate and auto-rollback guard in factory-66 PR \#147; idle gate counts dreaming as busy only when it is running or inside the 03:00–05:30 PT window (PR \#149). 26 Nov 2026 Metal OOM beside :8000 addressed by factory-99 (batch 1 / 4 layers / max\_seq\_length 768 default, ladder, fail-closed GPU pre-flight, OOM retry, collector and factory-job pause; :8000 never stopped). 27 Nov 2026 run trained adapter-20261127-1 but refused eval ("factory is not idle" from its own cron); factory-100: self-excluding idle check (jobs.json fallback for a failed nested hermes cron list), pause held through serve/eval, `--eval-only <id>`. Training gate is MIN\_PAIRS (133). factory-54-lora-first-promote stays held until a passing eval/candidate exists; first promotion is standing-approved if eval beats the baseline by 0.05. :8001 (lora-candidate) is not serving. | Built, not promoting. Training gate is MIN_PAIRS (133). factory-54 stays held until a passing eval/candidate exists. |
| L5 ART GRPO | rl\_adapter | Not built. | Designed but not built. |
| Kanban orchestrator (not a v3 strangler row) | v3 orchestration was “Grok Bot over Tailscale SSH with a watchdog” | factory/kanban/orchestrator.py; flag kanban\_orchestrator=on (factory-19 PR \#21). Cron factory-kanban-orchestrator (id 5f534c38c0b8), script factory-kanban-orchestrator.sh, every 5 minutes, last ok at 9:47 PM PST. factory-requests (id d2b9b8a9ef11) plus \~/.hermes/bin/factory-requests.py. factory-status-reaper (id 780f5d1fcce5). | Built but not designed as this cron/queue shape in Oct 2026 v3. factory-61 kanban source-of-truth is in progress: open PR \#88, Claude verdict CHANGES REQUESTED (16 Nov 2026). |
| Detached wrappers / cron hour limit | Not in Oct 2026 v3 | \~/.hermes/bin/factory-detach.sh (mtime 8:32 PM PST). Card factory-63-detached-wrappers-runner is in progress (r1 running; Claude review started). | In progress (factory-63). Built pieces exist; card not merged. |
| Self-tuning (card 49\) | Not a v3 strangler row | factory/selftune/; PR \#85 merged 16 Nov 2026\. Flag self\_tuning=off (shadow/on needs the maintainer approval after soak). | Built, flag off. |
| Escalation after one local round (card 50\) | Step 0 proposal; default was 2 rounds | factory/runner/escalation\_route.py; PR \#86 merged 16 Nov 2026\. Flag escalate\_after\_one\_round=off (N=2). docs/engine-escalation.md. | Built, flag off. See also S1b design-stale note. |
| Learning loop advisor (card 23\) | Related to S10 | factory/learn/advisor.py, lessons.py, card\_memory.py; flag learning\_loop=on; PR \#23. lessons.json has 5 proposed lessons. | On for logging/advice; no scored promotion gate yet (L1a'). |
| factory-retro learning cron | Not in Oct 2026 v3 | Cron id 9a9c0bd67a31, every 120 minutes, first run 9:08–9:11 PM PST. | Built but not designed. Must not append unvalidated lessons into the skill (L1a'). |
| Dreaming nightly job (Hermes/personal-agent-owned) | Section 6 / L4 data path | Cron id 04fdc69daeee; ops/memory/dreaming-cron.sh; factory/memory/dreaming/job.py. Last attempt 5:30 AM PST skipped, busy. After each dataset export, factory/learn/loop\_progress.py (factory-53b, PR \#137) reports pair milestones (now 50/80/100/133, train-ready at MIN\_PAIRS 133\) and refreshes the "Closed learning loop" digest section; it never trains or flips flags. | Built; producing no new pairs since 7 Nov 2026\. |
| Isolated macOS VM | Not in the Oct 2026 strangler table | Tart VM factory-isolated-macos is running (64 GB disk image). \~/.hermes/bin/factory-vm-headless.sh starts it headless with discard-only net-fd and no NAT, shares, clipboard, audio, USB, or VNC. Sibling images factory-isolated-macos-clean-install, \-initialized, and \-ready are stopped. Repo copies of the launcher and supervisor live in ops/vm/ (factory-101). Internet-softnet mode (--internet-softnet) runs Tart --net-softnet for owner-approved test VMs; refuses factory-isolated-macos (and prefixes). | Built but not designed in v3’s milestone table. |
| Hermes platform and models | v3 section 3.1 | Hermes Agent v0.23.1+canary. Live Rapid-MLX on :8000 serving qwen3.6-35b-4bit / mlx-community/Qwen3.6-35B-A3B-4bit. Engines in config: hermes, strands (default), antigravity (flag off). Claude is in use as reviewer (factory-63 review running at the time of this check). | none for the local default path. Cloud/managed models are still off. |
| Held cards (not started) | S8 GPU trial, S9 adapter trial, first LoRA promote | \~/.hermes/handoffs/tasks/ has .hold files for factory-46e, factory-47b, and factory-54. | Held by design/approval: 46e, 47b, 54\. |

## 7\. Target architecture

The unit of deployment is a cell. The Mac is one cell. A portable Kubernetes cell is the default cloud path, so burst is not locked to one vendor. Managed services are optional adapters behind the same interfaces (ADR-F01, merged as [PR 76](https://github.com/jaingxyz/local-llm-software-factory/pull/76); v3's decision log still said this ADR was "to be merged").

Roles:

| Role | Who |
| :---- | :---- |
| CEO / owner | the maintainer: deadline, budget, data class, approvals, kill switch, and any paid path |
| Engineering manager | Hermes factory profile: board, approvals, sessions, cron, skills, MCP |
| Executive assistant | Separate personal agent (Hermes profile): personal tools and the external KB, isolated from workers and cloud reviewers; not part of the factory |
| SDEs | Strands workers by default, on local Qwen; optional Antigravity on code repos when its flag is on; Hermes remains available as an engine |
| Senior reviewers | Claude reviews finished diffs. Grok is the designed interim reviewer if Claude's breaker is open (flag currently off). After N failed local builder rounds, the next builder is Claude (factory-50), not Grok or agy |

Inside the cell: Hermes control plane (Tailscale only, never a public bind); shared learning (skills git, MCP tools, the personal agent's external KB); a local SDE pool sized by measured memory, not by a guessed slot count; a model gateway (local Rapid-MLX today, registry-indirection already on). Outside the cell and paid per use, only with approval: a portable cloud cell or a managed adapter, plus senior reviewers.

Principles, in order of impact: one model in memory, shared by every local worker through continuous batching; deterministic code and hard blocks before any model; measure, then change; personal data never leaves the Mac; rollback to the plain local pipeline at every step.

Rust is only for the thin cell controller. A full Rust rewrite of Hermes was rejected because model weights dominate RAM (decision D10; same conclusion in the cell-architecture doc, 23 Oct 2026). No Kubernetes on the Mac. The earlier phrase "same container images on a laptop or in the cloud" does not mean running Kubernetes or the model server in Docker on the Mac.

Data classes (the maintainer, 23 Oct 2026):

- **P** — personal data (WhatsApp, email and message content, KB preferences/ and memory/, personal agent runtime data). Local only, enforced in code (`repos.yaml` plus a guard in every cloud adapter and reviewer call).  
- **Code** — every other repo, including sample-app and the factory. Any engine may work on it, including Antigravity, with secrets excluded from worktrees. Code context sent to Google while agy works is accepted for class Code only. Keep Antigravity telemetry off.

Local slot count is an output of measurement (KV cache per slot at a fixed context cap, peak unified memory, tok/s at 1 to 4 agents). It is not assumed. v2's "about 2 slots" left out KV cache. The 16 Nov audit did not find a completed measurement table.

## 8\. Engines, routing, and review

Rules are evaluated in order. The first match wins. This is the 23 Oct 2026 routing table, updated where factory-50 changed builder escalation.

| \# | Condition | Route |
| :---- | :---- | :---- |
| 1 | Card touches class P data | Local only (Hermes or Strands on local Qwen). No cloud engine and no cloud reviewer sees the content. Claude may review a code diff only if a scanner confirms it has no personal data. |
| 2 | Kill switch on, or any budget cap hit | Local only. Paid paths disabled. |
| 3 | Any code repo, card small or medium | Local engine first (\$0). |
| 4 | Code repo, and the queue will miss the deadline, or the card is marked hard, or local already failed on this card — and Antigravity is eligible | Antigravity only if its flag is on and its breaker is closed. Otherwise stay local. This is not an automatic escalate-to-agy path today (flag off; factory-50 dropped agy as an escalation target). |
| 5 | After N failed local builder rounds (N=2 today; N=1 if escalate\_after\_one\_round is turned on) | The next builder is Claude (factory-50, 16 Nov 2026), not Grok or agy. If that path is unavailable, the card waits and stays local. |
| 6 | Every finished card | Claude review if Claude's breaker is closed, then CI. If Claude's breaker is open, the designed path is: queue, or Grok interim review flagged grok-reviewed for Claude re-review (grok\_interim\_review is currently off). Nothing merges unreviewed: `factory-merge-pr.sh` requires the latest round's Claude APPROVE (factory-71), a green guest suite (factory-57), the design-impact gate (factory-97), and green pytest on base + PR head before `gh pr merge`. |

Cost-versus-time: prefer \$0 marginal paths (local Qwen, then Antigravity within included quota if it is on). Paid paths stay off until the maintainer approves them and they fit the caps.

D7 (24 Oct 2026): Strands is the default coding engine; Hermes stays the platform; Claude stays the gate. See Appendix B for the benchmark summary and the conflict between v3's in-bench tallies and the decision-pass re-check.

## 9\. Memory and on-board learning

Two different memory problems are easy to conflate and must stay separate.

**Personal / chat memory (S6).** The external KB holds policy, preference, fact, episodic, and trace data for the separate personal agent. Invariants: confirm-before-remember, supersede instead of delete, provenance, single writer. Workers may read the KB read-only; cloud engines must not. Since factory-56a, factory build/ship does not use it (builtin memory: `memory_provider=builtin`, `personal_memory=off`, `kb_sweep=off`).

**Factory experiential memory (L1a').** Lessons from success and failure on factory cards, scored against hard outcomes (tests, review verdicts, merges). Chat-memory products (Mem0, Zep) are a weaker fit; LoCoMo scores are disputed and do not measure a coding factory. Dynamic Cheatsheet-style full rewrites can collapse context (ACE's replication shrank a cheatsheet from 18,282 to 122 tokens and accuracy fell below the no-memory baseline). That is why factory-retro must not append unvalidated lessons straight into a skill. The staged plan is in section 5, L1a'. Parametric learning (L4, then L5 only if L4 plateaus) comes last, on the existing dreaming path, after lessons and skills have already been proven.

Hermes built-ins that already exist and should be reused, not reimplemented: MEMORY.md / USER.md (this install: `memory_char_limit` 2,200, `user_char_limit` 1,375, `nudge_interval` 10), the memory tool, skills and `skill_manage`, the skill curator (this install: `interval_hours` 24, last run 15 Nov 2026, 11:28 PM PST, no automatic changes), `/learn` (interactive, not a schedule), and optional `write_approval` gates (currently unset, default false). Honcho, Mem0, and the community hermes-dreaming plugin are not installed. `flush_min_turns: 6` is in `config.yaml` but is not referenced in this tree's Python; treat it as a leftover key.

The October companion doc and v3 sections 12.1–12.14 remain useful as the later-tier plan (bandit, GEPA, decider retrain, DPO, ART) and as the promotion-gate and rollback rules in v3 section 12.11. They are superseded where they assumed Tier 0 was mostly configuration. Research page: [Hermes memory architecture](https://cursor.com/canvas/store-07f41383-f7f7-438b-89e7-ebc9a2d48093/36ac736e-ea33-434a-9161-b6a5f1b9b0d0).

## 10\. Security, cost, and approvals

Assets: personal data; credentials (API keys, GitHub tokens, Antigravity and Google sign-in, cloud credentials); private source and the merge pipeline; factory skills, prompts, and memory (a poisoned skill spreads); Langfuse traces; budget.

Trust boundaries: the Mac host and the Tailscale network (nothing bound to `0.0.0.0`); personal-agent profile versus factory profile; local engines versus cloud engines and reviewers; sandboxed worktrees versus the host and secrets; MCP servers and web content as untrusted input; the portable cloud cell and managed adapters; the isolated Tart VM versus the host.

Controls, in brief: class P enforced in code; API keys in the Keychain, bound to localhost or Tailscale; tool outputs treated as data; deletes, sends, pushes to main, deploys, and spend need approval regardless of what a model says; pin and allowlist MCP servers; no marketplace skill installs; Antigravity and cloud workers in sandbox or containers, no `.env` or SSH keys in the worktree, never `--dangerously-skip-permissions` outside a sandbox; gated skill promotion; caps, kill switch, and circuit breakers; backups and branch protection; Langfuse plus an approval log.

Cost: default \$0 paid cloud. Antigravity "Use AI Credits" stays off. `cloud_cell` and managed adapters stay off. The controller must refuse a paid step that would exceed a cap. Quota exhaustion opens a breaker; it never turns on paid overage by itself. the maintainer's explicit approval is required for any cloud deploy, any paid adapter or AI credits, raising a cap, destructive migrations, and the held cards 46e, 47b, and 54\.

Per-card paid spend and Claude/Grok review spend baselines were still listed as Phase 0 work in v3; the 16 Nov audit confirmed Langfuse is up and scores are flagged on, but did not verify that review-spend caps have been set from a measured baseline.

## 11\. Measurement, risks, and rollback

Phase 0 metrics (record and keep collecting): time to Claude pass (median, p90) per engine; CI pass rate on first submission; Claude first-pass approval and fix rounds; capped-run rate; senior/escalation calls per card; frontier tokens and cost; prompt tokens and prefix-cache hit rate; peak unified memory, tok/s, and slot count at 1 to 4 agents; idle footprint; quota and rate-limit errors per engine.

v3 proposed acceptance targets, still the yardstick: S1/S2, no regression beyond 10% time-to-pass and no CI drop; at least 2 concurrent cards without swap; S5, capped runs down at least 50% and senior calls down at least 25%; S1b, 100% injected quota errors caught, zero wrong trips in shadow, zero unreviewed merges; S4, at least 2 of 3 trial cards to a Claude pass, zero class P violations, \$0 paid; S7, zero shadow divergence, under 50 MB RSS; S8, backlog within budget and deadline, idle \$0; learning, held-out time-to-pass down at least 15% or first-pass approval up at least 10 points, no CI regression.

Rollback is always a flag, plus versioned skills, prompts, and adapters. The base model is never overwritten. Cloud rollback is `cloud_cell=off` and delete the namespace. Memory rollback is `memory_provider=builtin` and restore `~/.hermes`. A Grok-reviewed merge that later fails Claude re-review is fixed or reverted with a revert PR, never a history rewrite.

Main residual risks: the Strands default still rests on a small sample; breaker signatures can false-trip or miss; a Grok-interim merge (if that flag is turned on) might land a bug before re-review; Antigravity sends code context to Google (accepted for class Code only); a decider can mis-route; memory or skills can be poisoned if promotion is ungated; the Rust controller can diverge until shadow is clean; S8/S9 can spend money or lock in a vendor if caps and interfaces slip; LoRA can overfit or fail to fit memory; factory-retro can pollute the skill if L1a' is not tightened.

## Appendix A. Superseded decisions

Each row is an older statement, the dated replacement, and the source. The old docs are not deleted.

| Older statement | Superseded by | When | Sources |
| :---- | :---- | :---- | :---- |
| Retire Hermes once parity is reached (earlier plan, section K). | Hermes stays the platform; never deleted, never forked, no full Rust rewrite (D2, D10). | Oct 2026 | v3 decision log; cell architecture 23 Oct 2026; earlier Software factory plan section K |
| Cloud lane is a managed runtime plus a managed model API, Bedrock-first (v2; cell architecture). | Portable Kubernetes is the default cloud path; managed services are optional adapters (D3). ADR-F01 merged. | Decided Oct 2026; ADR-F01 merged as PR 76 (already on main by 16 Nov 2026\) | v3 D3 and section 5.6; PR 76 |
| Use Bedrock's Qwen3-Coder-30B-A3B in the cloud (v2). | Prefer the same Qwen3.6-35B-A3B family on vLLM in the cell; a different managed model is a fallback after a benchmark (D4, still proposed, not built). | Oct 2026 (proposed) | v3 D4 |
| v2 went straight to target phases. | Execution plan first: improve today's setup, then strangler steps (D1). | Oct 2026, the maintainer | v3 D1 |
| S2 default engine is hermes. | Strands is the default coding engine (D7 / S3). | 24 Oct 2026, the maintainer | v3 section 9.3; flag engine=strands; benchmark report |
| After 2 failed local rounds, Grok (or, in a Step 0 proposal, Grok or Antigravity after 1\) takes over as builder. | After N failed local rounds the next builder is Claude; Grok and agy are not escalation targets (factory-50). N=2 while escalate\_after\_one\_round is off. Grok interim review remains the designed path for a Claude review outage, and that flag is off. | Code 16 Nov 2026 (PR 86). Review-outage rule still dated 23 Oct 2026\. | PR 86; docs/engine-escalation.md; v3 section 5.4 and D11 |
| v3 section 9.3 / Appendix A.1: no run passed CI-equivalent; only 1 Claude pass (Hermes I13); formal gate inconclusive. | Those tallies used the harness's own bench flags. The 24 Oct decision-pass re-check found the bench CI flag not meaningful (untracked *.hermesref.test.* files tripped tsc/jest) and recorded fresh Claude reviews plus a clean CI-equivalent rerun (Appendix B). the maintainer still set the default from under-cap and test results; the formal primary metric (time to a Claude pass for Strands, from in-bench verdicts) was inconclusive. | 24 Oct 2026 | Strands vs Hermes benchmark report; v3 section 9.3 and A.1 |
| Tier 0 / L1a is mostly configuration of Hermes skills and the curator, which will learn factory rounds out of the box (v3 section 12.5; companion learning doc). | Factory rounds are no-agent scripts, so built-ins never see outcomes unless an outcome feed starts an agent turn. Replace autopromote-as-config with L1a'. | 16 Nov 2026 audit | v3 sections 12.15–12.18; research Page; companion doc |
| Orchestration is Grok Bot over Tailscale SSH with a watchdog (v3). | Live orchestration is Hermes kanban, requests, and reaper crons (factory-19 and later). | In force on 16 Nov 2026 (kanban\_orchestrator=on); factory-61 still in progress | Section 6 map; PR 21; PR 88 |
| Flag names learning\_rewards, lora\_adapter, engine\_antigravity, skills\_autopromote, as in the October tables. | Code on main uses learning\_log, qwen\_lora, antigravity. skills\_autopromote is not present. | Observed 16 Nov 2026 on main | config/factory-flags.yaml |
| Same container images run the cell on the laptop and in the cloud, read as Kubernetes-on-the-Mac. | No Kubernetes on the Mac; model server stays native; local workers are processes and worktrees. Images are for the portable cloud cell. | Already in the 23 Oct cell doc and v3 non-goals; restated here to prevent the misread | Cell architecture; v3 non-goals |
| Local slot count is about 2 (v2 memory guess). | Slot count is measured (D8). Measurement table not verified on 16 Nov 2026\. | Oct 2026 (proposed) | v3 D8 and section 6.4 |
| LangGraph owns the loop (earlier plan). | Hermes owns the loop (D6, proposed as an ADR in v3). ADR-M1 (memory) merged as PR 37\. A separate Hermes-owns-the-loop ADR merge was not independently verified in the 16 Nov audit. | Oct 2026 | v3 D6; PR 37 |

## Appendix B. Strands vs Hermes benchmark (summary)

Bench ran 23 Oct 2026, 5:02 PM, to 24 Oct 2026, 12:59 AM PDT (America/Los\_Angeles). Decision pass about 2:00 AM PDT, 24 Oct 2026\. Six sample-app cards (I13, I02, A03, F12, B09, B03), both harnesses, local Qwen3.6-35B-A3B-4bit on Rapid-MLX `:8000`, 45-minute cap, \$0 engine API cost. Full table: [Strands vs Hermes benchmark report](<private doc link removed>).

The harness's own `ci_equiv_passed` flag was false for all 12 runs and is not meaningful: CI was run after copying Hermes reference tests into the worktree as untracked `*.hermesref.test.*` files, which tripped tsc and jest. The decision pass re-ran CI-equivalent steps on `git archive` exports (app and backend jobs, minus emulators, docker, and terraform). Fresh Claude reviews (Claude Code 2.1.296) were done one call per diff; I13 was re-reviewed with tools after a tool-less false negative on `.maestro/common/`.

Decision-pass totals:

| Harness | Wall time | CI-equiv pass (re-run) | Fresh Claude PASS / CHANGES / FAIL | Own unit verify | Cap hits | Notes |
| :---- | :---- | :---- | :---- | :---- | :---- | :---- |
| Strands | 198.9 min | 4 of 5 real diffs (I13, I02, F12, B09\*) | 2 / 3 / 0, plus one empty diff | 4/6 (one is the B03 no-op) | 2 of 6 | B03: model-server OOM, empty diff, invalid as a coding result |
| Hermes | 276.7 min | 2 of 6 (I13, F12) | 1 / 2 / 3 | 2/6 | 6 of 6 | Session timeout on every card; 4 cards never reached in-bench Claude review |

Strands used about 28% less wall time, about half the output tokens, and was equal or better on every card where both produced code, in the fresh reviews. List-price Claude review in the bench plus fresh reviews was \$14.20 (not necessarily billed). the maintainer made Strands the default the same morning. Caveat: six cards, five valid for Strands. A 20-card review and a B03 Strands rerun were proposed and were not verified as done in the 16 Nov audit. v3's formal primary metric, time to a Claude pass, could not be computed for Strands from in-bench verdicts (only Hermes I13 was an in-bench Claude pass). The default was set on under-cap rate, own tests, and the decision-pass re-check, not on that formal gate.

## Appendix C. Sources

- Software factory plan v3 (canonical), including the 16 Nov 2026 updates to section 4.5 and sections 12.15–12.18: [<private doc link removed>](<private doc link removed>)  
- Software factory plan (earlier): [<private doc link removed>](<private doc link removed>)  
- Software factory: efficient architecture v2: [<private doc link removed>](<private doc link removed>)  
- Agent factory cell architecture (23 Oct 2026): [<private doc link removed>](<private doc link removed>)  
- Software factory: on-board learning and RL: [<private doc link removed>](<private doc link removed>)  
- Strands vs Hermes benchmark report 24 Oct 2026: [<private doc link removed>](<private doc link removed>)  
- Memory-architecture research Page, 16 Nov 2026: [https\://cursor.com/canvas/store-07f41383-f7f7-438b-89e7-ebc9a2d48093/36ac736e-ea33-434a-9161-b6a5f1b9b0d0](https://cursor.com/canvas/store-07f41383-f7f7-438b-89e7-ebc9a2d48093/36ac736e-ea33-434a-9161-b6a5f1b9b0d0)  
- Repo on main, 53c4c60: [https\://github.com/jaingxyz/local-llm-software-factory/commit/53c4c60](https://github.com/jaingxyz/local-llm-software-factory/commit/53c4c60)  
- Factory flags, paths, PRs, crons, VM, and models: read-only check of the Mac and [https\://github.com/jaingxyz/local-llm-software-factory](https://github.com/jaingxyz/local-llm-software-factory) on 16 Nov 2026, America/Los\_Angeles  
- ACE (arXiv 2510.04618), ExpeL (arXiv 2308.10144), Reflexion (arXiv 2303.11366), Voyager (arXiv 2305.16291), ReasoningBank (arXiv 2509.25140); Mem0 (arXiv 2504.19413) and Zep/Graphiti (arXiv 2501.13956) as contrast

Older docs listed above remain in this Drive folder as historical sources.