# Software Factory Design

## 1. Purpose and goals

The software factory turns small, well-specified work items into reviewed, tested, merged code changes with as little human effort and paid compute as possible. Local models do the typing. A frontier model is used for judgment: reviewing every change, and building only when local coders have failed. The owner sets priorities, budget and data rules, and approves anything that spends money or changes security.

**Goals**

- **Ship like a factory.** Small work items, one isolated workspace per item, automated tests and an independent review as the only path to merge.
- **Local first, $0 by default.** Run on a local model server on owner hardware. Paid or cloud compute is off unless the owner approves it and it fits a budget cap.
- **Personal data never leaves the local machine.** Work that touches personal data uses local models only.
- **Safe by construction.** Every new capability sits behind a feature flag whose "off" value is the previous safe behavior. A kill switch forces everything back to local, $0 operation.
- **Learn from outcomes.** Reviews, test results and merges feed a learning loop that improves routing, prompts and, over time, the local model itself, always behind a promotion gate with rollback.
- **Measured.** Every round is recorded so changes are judged by data: time to approval, rounds per item, approval rate, tokens and cost.
- **Portable.** No cloud vendor lock-in. Any cloud piece has a portable default and sits behind an interface.

## 2. High-level picture

### Overview

The owner, or a planning agent working for the owner, writes a **work item**: a short spec with acceptance criteria, a data class and optional dependencies. A size check flags items that should be split. An **orchestrator** runs on a short fixed interval. On each tick it reads the state of every item, keeps a kanban board in sync, and asks a thin **cell controller** whether a build slot is free, whether the budget allows the run, and which eligible item goes next. The chosen item gets its own git worktree and branch, and a **coder engine**, normally a local coder on the **local model server**, implements it inside a scoped sandbox. The tests run, then a **reviewer** (a frontier model, read-only) reviews the diff and returns APPROVE or CHANGES REQUESTED with BLOCKING, MAJOR and MINOR findings. Changes requested start a fix round with the findings attached, up to a fixed round cap. An approved change goes through a strict **merge gate** that re-runs the full test suite on the merged result and merges with a normal merge commit. Guardrails sit around the whole flow: data-class rules, flags, the kill switch, spend caps, circuit breakers, memory admission and stall detection. A **learning loop** and an **observability** layer record everything.

### Main components

| Component | Role |
| :---- | :---- |
| Work item (card) | Unit of work: spec, acceptance criteria, data class, priority, dependencies, optional engine allowlist and round cap |
| Orchestrator | Periodic tick. Derives item states, updates the board, starts rounds, handles fix rounds, recovery and merges. Has the final veto on eligibility |
| Cell controller | Small, separate controller that does slot accounting, picks the next item and enforces the budget gate. Fails closed: any error defers the tick |
| Local model server | One local open-weights coding model held in memory and shared by all local workers. Sits behind an endpoint registry so callers never hard-code an endpoint |
| Coder engines | Pluggable behind one interface (item in; branch, result and trace out): a primary local coder, a secondary local coder, a frontier coder for escalation, and an optional cloud fallback coder |
| Reviewer | Frontier model in read-only mode. Reviews every diff. An interim reviewer can stand in only under strict rules |
| Merge gate | Deterministic checks and a full test run before any merge. Never force-pushes or rewrites history |
| Isolated VM | Sandboxed virtual machine with no network bridge, shares, clipboard or devices. Runs the guest test suite for environment-sensitive changes and hosts higher-privilege trials |
| Guardrails | Data classes, feature flags, kill switch, spend caps, circuit breakers, memory admission, stall detection |
| Learning loop | Decision and outcome log, scored lessons, nightly memory consolidation, weekly LoRA adapter training with a promotion gate |
| Observability | Per-round records, local trace store, metrics dashboard, kanban board, owner notifications |

### Roles and the products behind them

| Role | Product or engine today |
| :---- | :---- |
| Agent platform and orchestrator | Hermes Agent (kanban orchestrator on Hermes cron) |
| Cell controller | Rust cell controller |
| Local model server | Rapid-MLX serving Qwen3.6-35B-A3B (4-bit) |
| Primary local coder | Hermes (builder profile) on the local Qwen model |
| Secondary local coder | Strands harness on the local Qwen model |
| Frontier coder (escalation) | Claude, via the included subscription CLI |
| Cloud fallback coder | Google Antigravity (agy), after a failed Claude round; flag off by default |
| Reviewer | Claude, read-only (local Claude CLI for class P) |
| Interim reviewer | Grok, only when Claude is unavailable; flag off by default |
| Isolated VM | Tart macOS VM |
| Trace store | Self-hosted Langfuse |
| Dashboard and board | Hermes dashboard (factory metrics tab) and Hermes kanban board |
| Memory consolidation pass | Hermes-owned nightly dreaming job on the local model |
| LoRA training | QLoRA with mlx-lm on the local Qwen model |
| Owner notifications and escalations | Grok Bot, via the factory report webhook |

### Flow of a work item, from idea to merged change

| Step | What happens | Who |
| :---- | :---- | :---- |
| 1. Idea | The owner or planner writes a work item (spec, acceptance criteria, data class, dependencies) | Owner / planner |
| 2. Size check | The estimator flags items that should be split into smaller items | Size estimator |
| 3. Queue | The item waits until its dependencies have merged, then is ordered by priority and the owner's queue | Orchestrator |
| 4. Start | When a slot is free and the budget allows, the controller picks the item. It gets an isolated worktree and branch | Cell controller + orchestrator |
| 5. Build | The coder engine is chosen by data class, flags, breaker health and history, then implements the item in a scoped sandbox | Coder engine on the local model server |
| 6. Test | Tests for the affected code run, plus the guest suite in the isolated VM if the change needs it | Test runner |
| 7. Review | Read-only review of the diff and test results. Verdict plus graded findings | Reviewer |
| 8. Fix rounds | On CHANGES REQUESTED, the next round starts with the findings and a recovery note, up to the round cap | Orchestrator + coder |
| 9. Merge gate | Approval check, design-doc check, backup, full tests on base plus change, then a normal merge and post-merge tests | Merge gate |
| 10. Learn and report | Outcome recorded. The board moves to done. Lessons and training pairs are harvested. The owner is notified only when action is needed | Learning loop + observability |

In short: **Idea → Size check → Queue → Controller pick → Isolated worktree → Coder → Tests → Review → (Fix rounds) → Merge gate → Merged → Learning and metrics**, with guardrails around every step.

## 3. Design breakdown

### 3.1 Work items and their lifecycle

**Sizing and splitting.** Every item should finish well inside the per-round wall-clock cap (45 minutes on the local model). Before dispatch, a size estimator scores the item from the number of files named, acceptance bullets, concern areas touched (UI, API, data, tests, auth, infra, docs) and spec length. It flags SPLIT when the estimate is over 60% of the cap, or when the item names more than 4 files or more than 6 acceptance bullets. Splitting rules: one concern per item; every item leaves the repo green; later items depend only on items that have already merged; shared context goes in a short paragraph. The check is advisory. It guides planning and does not block dispatch.

**States.** An item is derived into one state each tick from its records and the git history:

| State | Meaning | Board column |
| :---- | :---- | :---- |
| Queued | Eligible: no hold, dependencies merged | Ready |
| Held | Paused by the owner | Scheduled |
| Building | A round is running | Running |
| In review | Tests ran; review in progress | Review |
| Changes requested | Review asked for fixes; fix round queued | Review |
| Approved | Reviewer approved and tests are green; waiting on the merge gate | Review |
| Stuck / blocked | Round cap reached, empty round, recovery exhausted, or merge refused | Blocked |
| Merged | Merge is visible on the main branch | Done |
| Superseded | Replaced by another item | Done |

**Eligibility and queueing.** An item can start only when it is not held, not marked failed (unless newer evidence makes that mark stale), all its dependencies have merged, and no round or pending start already exists for it. Eligible items are ordered by explicit priority. Items the owner puts in the priority queue go first, in queue order, and can be chained so one waits for another. The controller and the orchestrator compute the same pick from the same inputs. The controller decides and the orchestrator can veto. Disagreement or error defers the tick; it never forces a start.

**Rounds.** A round is one build attempt on its own branch. Fix rounds branch from the previous round. Each round leaves a status record, a full log, test results, review findings and, for retries, a recovery note. The note carries the failure or stall reason, the last log lines with secrets filtered out, the latest review findings, and guidance such as "make smaller edits" or "split the tests". An empty round (no commits and no diff) is a failure, not a pass.

**Caps.**

- **Round cap:** 4 rounds per item by default (an item can set a different cap). After that the item is stuck and the owner is notified.
- **Wall-clock cap:** 45 minutes per local round, inside an overall job time limit.
- **Recovery cap:** at most 2 automatic recovery retries per item, then escalate.
- **Concurrency:** one build slot by default. A second slot, and an "overlap" round that uses the time while another item is in review, exist behind flags and stay off until approved. Local slot count is set by measured memory headroom, not assumed.

### 3.2 Coding engines and fallback

All engines implement one interface, so an engine can be swapped by flag without changing the pipeline.

| Engine role | Where it runs | Used for |
| :---- | :---- | :---- |
| Primary local coder | Local model server | Default builder for every item, any data class |
| Secondary local coder | Local model server | Alternative local harness; the rollback default; optional shadow comparisons |
| Frontier coder | Included subscription (no metered spend) | Escalation after repeated local failures. Never used for personal data |
| Cloud fallback coder | Cloud, sandboxed | End of the chain, only for code-class items, when enabled and within budget |

**Engine choice (first match wins).**

1. Personal-data (class P) item: local coders only.
2. Kill switch on, or a budget cap reached: local only.
3. Engines with an open circuit breaker, or not in the item's allowlist, are skipped.
4. Otherwise use the configured default local coder. History and learned policies may adjust confidence but never override rules 1 to 3.

**Fallback chain.** Primary local coder → (after 2 failed local rounds) frontier coder → (if a frontier coding round fails) cloud fallback coder. The chain ends there, so engines cannot loop. Each hop checks the round cap, data class, allowlist, kill switch, de-duplication, that only one local agent is running, and a health probe of the next engine. A failed hop reports once and blocks the item instead of retrying forever. The reviewer stays the same whichever engine built the change.

**Circuit breakers.** Each engine and reviewer has a breaker (closed, open, half-open). Quota errors open it at once. Infrastructure errors open it after 3 consecutive failures on different items. Item-level failures (a test failure, a rejection, a stall) never trip it. Open breakers back off exponentially up to a per-engine ceiling, then allow one probe. Quota exhaustion opens a breaker. It never turns on paid overage.

**Out-of-memory handling.** An out-of-memory error on the local model is treated as resumable, not as an engine failure. The coder checkpoints its work, continues in a fresh, smaller session with a handoff note, and if needed resumes in the next round on the same local engine. Out-of-memory never trips the local breaker and never moves work to a cloud coder.

### 3.3 Review and merge rules

**Review.** Every round that finishes is reviewed by the frontier reviewer in read-only mode, using an explicit allow/deny tool list. The reviewer sees the diff, the test mode and results, and the list of affected files. It may run targeted tests in a sandbox. It does not re-run the full suite, because the merge gate does that. Findings are graded:

- **BLOCKING:** must be fixed before merge.
- **MAJOR:** should be fixed.
- **MINOR:** nice to have.

The verdict is APPROVE or CHANGES REQUESTED. The review is also posted on the pull request.

**Design docs move with the code.** Every change either updates the design docs or carries a one-line "Design impact: none — <reason>" note. If both are missing, the reviewer marks it BLOCKING and the merge gate refuses the merge.

**When the reviewer is unavailable.** If the frontier reviewer's breaker is open, an interim reviewer can review code-class items only when its flag is on. Every interim-reviewed change is labeled and queued for a mandatory frontier re-review. If the re-review finds a serious problem, the change is reverted with a revert commit (never a history rewrite) and a fix item is created. Personal-data items are never reviewed by an interim reviewer: they wait. If no reviewer is available, the item waits. **Nothing merges unreviewed.**

**Merge gate.** An approved change merges only when all of these pass, in order:

1. The latest round has a frontier-reviewer APPROVE and green tests. Only the latest round counts. A missing or unknown review route fails closed.
2. The repository is confirmed private.
3. A backup bundle of the repository is taken.
4. The change targets the main branch and has no conflicts.
5. The isolated-VM guest suite passed or did not apply.
6. The fetched head matches the reviewed head exactly.
7. The design-impact check passes.
8. The full test suite passes on main with the change merged in. Known flaky tests get exactly one retry.
9. Normal merge commit tied to the reviewed head. No force-push, squash, rebase or branch deletion.
10. The local main checkout fast-forwards, and the full suite runs again after the merge.

Any failed check reports "needs action" and stops. The orchestrator marks the item merged only once the merge appears in the git history.

### 3.4 Safety

**Sandboxing and scope.**

- Each item runs in its own worktree. A scope launcher refuses to start an engine whose working directory is not that item's worktree.
- Secrets, environment files and SSH keys are never inside a worktree or readable by an engine.
- File-management commands (`git rm`, `git mv`, `chmod +x`/`-x`, `git update-index --chmod`) are allowed only when every target is inside the item's own worktree (not its `.git`, not a sensitive home path such as the factory home or SSH keys), and a mode change may never grant setuid/setgid/sticky or world-writable permission. A command checker enforces this for the cloud coder (a pre-tool hook) and the local coder (its shell guard); the OS sandbox still limits every engine's writes to the worktree.
- The cloud coder runs in its own sandbox with an allowlisted command set. Permission-skipping modes are allowed only inside the isolated VM, and only for code-class items.
- The isolated VM runs headless with discard-only networking and no NAT, shared folders, host home, clipboard, audio, USB or screen sharing. That isolation is an operating rule. Any change to it needs owner approval, and the guest-suite gate refuses to run if the VM's isolation settings differ from the approved set.
- The isolated VM is a guest test runner only. It cannot install or run the full factory (installs, the code host and the reviewer all need the internet) and cannot fit or reach a model; giving it model access would be an isolation change needing owner approval. Code and packages reach it only offline: the host builds a repository bundle (and, if needed, a package wheelhouse) and pipes it in through the VM's exec channel, after the same isolation check. Nothing is shared or mounted.
- Tool output, web content and external tool servers are treated as untrusted data.
- The control plane is reachable only on a private network, never on a public interface.

**Data classes and local-only.**

- **Class P (personal):** message, email and chat content, personal knowledge-base memory and preferences, and personal-agent runtime data. Local coders only. No cloud coder, no interim reviewer. Frontier review sees only code diffs, never personal content. Learning logs keep only IDs for class P.
- **Class O (code):** every other repository, including the factory itself. Any enabled engine may work on it.
- The class comes from the item's spec, a central classification of repositories and paths, and the worktree path. It is checked independently at engine selection, engine start, recovery and fallback. Code in a repository is class O; only the listed data paths are class P.

**Feature flags.** All behavior switches live in one flag file. Every flag has a documented safe default. "Off" means the previous safe behavior, not deleted code. A missing, unknown or unparsable value falls back to the default. Turning any flag to a non-off value needs the owner's explicit approval, and rollback is setting it back. New capabilities go through **off → shadow (record decisions without acting) → on**, and are cut over only after they match or beat the current path.

**Kill switch.** Any one of three independent triggers turns it on: the flag file, the cost-cap file, or a stop-file marker. A missing or corrupt config also counts as on (fail closed). When it is on, every paid path, cloud worker and non-local engine or endpoint is refused and routing is forced to local coders. Frontier review stays allowed; frontier coding does not. Managed cloud adapters refuse every call.

**Spend caps.** Paid spend is capped at $0 per item and $0 per day by default, with per-project budgets also at $0. Budget alarms at 50%, 80% and 100% go out as one digest message. Any paid step that would exceed a cap is refused. The controller lets only budget-free engines start (local coders and the included-subscription frontier coder) while caps are $0. Cloud cells and managed adapters stay off until the owner approves a budget.

**Resource and memory guards.**

- Before each request to the local model, memory admission compares the estimated memory need against measured headroom. The request goes ahead if it fits. Otherwise it waits in a bounded queue, then is refused with a "busy, retry later" response. Very large requests run one at a time.
- Sustained low headroom pauses new rounds, which resume on their own when headroom recovers.
- Background jobs such as training must fit beside the live model server and never stop it to make room.

**Crash detection and fallback.**

- A round that exits abnormally is detected (the engine phase started but did not finish cleanly) and marked aborted. The owner is told when action is needed, and the next hop in the fallback chain is considered.
- Infrastructure failures that would hit any engine (for example, the workspace could not be created) are reported and do not trigger an engine switch.
- Empty rounds, watchdog timeouts and stalls are all recognized failure types.
- After a host restart, a recovery step finds interrupted rounds and resumes or re-queues them. The core services restart on their own.

**Owner notifications (autonomy policy).** The owner is notified only for: new spend, security or isolation changes, a round cap reached, test regressions, a stalled queue, or a stalled factory. Everything else is logged and not sent.

### 3.5 Learning

Learning never overrides hard rules: data class, kill switch, budget caps and open breakers always win. Every learned artifact is versioned and can be rolled back.

**Decision and outcome log.** Every routing decision (engine chosen, alternatives, confidence, breaker states, flag snapshot) and every outcome (tests, verdict, rounds, wall time, tokens, cost) is appended to a local log. Only outcomes labeled by the frontier reviewer count as training labels. Class-P rows keep only IDs.

**Lessons and advisor.** Recurring review blockers become itemized lessons: "do / don't" lines with evidence counts and source items. Lessons start as proposed. Only approved lessons are used. At round start the advisor suggests an engine, expected rounds and a small set of approved lessons, and makes data-driven suggestions only once enough similar items exist. Lesson scores move only on hard signals (tests, review verdicts, merges). A lesson is promoted into the shared skills only when it has been helpful repeatedly, never harmful, on more than one item, and the promotion has passed a staged approval and a reviewed change. Security-related lessons always need the owner. Harmful or stale lessons are retired.

**Memory consolidation pass.** A nightly local pass runs in an idle window. It consolidates long-term memory using the local model only, and exports new review→fix training pairs. It is idempotent, retries in later slots if the system is busy, and never blocks factory work. A skill curator consolidates learned skills on its own idle interval. Nothing appends unvalidated text straight into a skill.

**LoRA adapter fine-tuning.**

- **What:** a weekly QLoRA adapter on the local model, trained on review→fix pairs from changes the frontier reviewer approved. The base model is never modified.
- **When:** only in idle windows, and only once enough new pairs exist (at least 133).
- **Fit:** the live model server keeps serving throughout. A read-only fit check measures memory before training and skips cleanly if nothing fits. If needed, training steps down a ladder of smaller settings. Factory rounds pause from training through evaluation.
- **Promotion gate:** each candidate is served on the side and evaluated against the current model. It is promoted only if it has a recorded evaluation that beats the baseline by at least 0.05. Candidates with no evaluation, a losing evaluation, or a past rollback are always refused.
- **Rollback:** an automatic guard puts the base model back if health checks, the evaluation record, or the live benchmark fail after a promotion. Rollback is always "no adapter" or the previous adapter.

**Shadow learners.** An engine-routing decider, a contextual bandit, a prompt-variant optimizer and a self-tuner for caps all run in shadow. They record what they would do, so they can be compared against real outcomes, and they never change live routing, prompts or caps without the owner's approval.

### 3.6 Observability and dashboard

- **Per-round records:** status, full log, test results, review findings and recovery notes for every round. These are the source for item state and for learning.
- **Local trace store:** per-round scores (test result, verdict, fix rounds, wall time, tokens, cost, engine) go to a self-hosted trace store that refuses remote hosts by default. If it is down, scores are spooled locally and replayed later. Spooled rows hold only numbers and categories, never code or prompts.
- **Kanban board:** mirrors item state every tick (Ready, Scheduled, Running, Review, Blocked, Done). Every move is logged with its reason.
- **Metrics dashboard** (local, read-only, with time-range filters):
  - throughput, merges per week and test growth;
  - a sortable item table with state, rounds, engine, verdict and time to merge;
  - engine approval rates and reviewer activity;
  - interventions;
  - cost by tier (local, subscription, paid);
  - tokens per item and per round, with the local share;
  - model speed and out-of-memory events;
  - live memory headroom and admission events;
  - a LoRA section: what is being served, pair count against the gate, run history, candidate vs baseline evaluations, and promotion and rollback history.
  The dashboard never runs actions. Missing data is shown as a gap, never guessed.
- **Owner reports:** items that need action, stuck items, finished batches and escalations go to the owner's notification channel, filtered by the autonomy policy.

### 3.7 Stall detection and escalation

**Inside a round.** A progress tracker watches each round for progress signals: new commits, more tests passing, fewer tests failing. With no progress for the stall threshold (15 minutes by default), the run ends and goes to the recovery and escalation path, with a recovery note for the next round.

**Across the factory.** A cheap, read-only checker runs every few minutes and uses no model. It looks for three kinds of stall:

- **Idle queue:** a releasable item exists but nothing is running or queued.
- **Unresolved failure:** a queued item has an active failure mark and nothing is scheduled to fix it.
- **Silent round:** a running round's log has not grown for several minutes. Intentional waits are excluded, such as pauses during review or waits for memory admission.

The platform first gets a self-fix window. If a stall lasts longer than the escalation threshold (15 minutes by default, configurable), the checker escalates it to the owner's assistant, at most once per reason per hour, and sends a "resolved" notice when it clears. The checker never starts, stops or re-queues work, and never changes flags.

**Recovery path.** Stalled or failed rounds get a recovery note and are retried within the recovery cap, then go up the fallback chain under its guards. An item that runs out of recovery or rounds is marked stuck and reported once.

### 3.9 Factory targeting (factory-120)

**One target repo.** `factory-job.sh` builds only `local-llm-software-factory`. Worktrees (`~/code/factory-wt/<card>`, branch `card/<card>`) come from this checkout, and the push guard checks the visibility of `jaingxyz/local-llm-software-factory` by name.

**The card's `Repo:` line is enforced.** It used to be informational. Now the job reads the first `Repo:` line of the task file right after the round-cap gate, before the job log, memgate, Kanban claim, worktree, engine and every git/gh step. Accepted values are `local-llm-software-factory` and `jaingxyz/local-llm-software-factory`; a trailing `.` is ignored, and a card with no `Repo:` line counts as this repo. Any other value, such as `Repo: sample-app-app` or `Repo: other-owner/local-llm-software-factory`, ends the round. The round gets status `aborted foreign-repo`, a `REPO MISMATCH` line appended to `<card>.r<N>.log` and one `needs-action` report. Nothing is built, pushed or opened as a PR. All existing guards are unchanged. Tests: `tests/test_factory120_target_repo.py` runs the guard block taken from the real script.

**Why.** The retest on 2026-11-29 built an sample-app-app card by calling the Strands engine directly on an sample-app-app clone, because `factory-job.sh` hard-wired itself to the factory repo. A card targeting another repo should never silently build here. Foreign repo cards need a separate pipeline.

Multi-repo support (per-repo checkout paths, per-repo configs, per-repo push guards) is documented separately in `docs/design/multi-repo-factory.md` (proposed; needs owner approval).

## 4. Operating principles and non-goals

**Operating principles**

- **Deterministic rules before models.** Hard checks (data class, kill switch, caps, breakers, the merge gate) run before any model call and always override learned behavior.
- **One local model in memory**, shared by all local workers. Capacity comes from measurement, not guesses.
- **Fail closed.** Missing config, unknown values, probe failures and controller errors defer or refuse. They never proceed.
- **Shadow before cutover.** New paths record decisions alongside the live path and take over only after they match or beat it.
- **Rollback is always one switch.** A flag, a previous adapter, a previous prompt or skill version, or a revert commit. The plain local pipeline is always available as a fallback: local coder, frontier review, tests, round cap.
- **Back up before change.** Repositories and state are backed up before any merge or migration.
- **The owner approves** cutovers, paid or cloud paths, cap raises, security or isolation changes, and security-related learned lessons.
- **Design docs stay current** with every change.
- **Nothing merges unreviewed.** History is never rewritten on main.

**Non-goals**

- No paid cloud spend by default. Cloud burst cells and managed cloud adapters exist only as interfaces behind approval and budget gates.
- No container orchestration on the local machine. The local model server runs natively for GPU access. A portable cloud cell is the path for future burst.
- No public network exposure.
- No personal data processed by any cloud engine or reviewer.
- No rewrite or fork of the agent platform the factory runs on. Only the thin cell controller is purpose-built.
- No multi-tenant product. The factory serves one owner's repositories.
