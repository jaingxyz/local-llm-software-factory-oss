# factory-55a: Docs↔Code Drift Report

> Audit date: 2026-11-17. Scope: `docs/design/flags-and-kill-switch.md`, `docs/design/review-and-merge.md`, `docs/design/architecture.md`, `docs/STATUS.md` vs `config/factory-flags.yaml`, `factory/flags.py`, `ops/hermes/factory-job.sh`, `ops/hermes/factory-merge-pr.sh`.
>
> Baseline: `main` at `f183b7f`. No code or flag values were changed by this card.

---

## 1. flags-and-kill-switch.md — stale "Current default" values (material)

Of the 19 rows in the original table, 3 had a stale "Current default". The YAML values are approved flips (approval notes at `config/factory-flags.yaml:5-13`). **Fix applied: doc updated.**

| Flag | Doc said | YAML actual | Severity | Fix |
|------|----------|-------------|----------|-----|
| `model_registry` | off | on (approved 2026-11-01) | material | Edit doc: off→on (applied) |
| `circuit_breaker` | off | on (approved 2026-11-02, shadow→on after r3 OOM) | material | Edit doc: off→on (applied) |
| `personal_memory` (renamed in factory-56b) | off | readonly (approved 2026-10-30; back to off in factory-56a) | material | Edit doc: off→readonly (applied) |

---

## 2. flags-and-kill-switch.md — missing flags (material)

9 flags exist in `config/factory-flags.yaml` but were absent from the original 19-row table. **Fix applied: rows 20-28 added.** The table now has 28 rows, matching the 28 flags at YAML lines 15-42 (not counting `version`).

| Flag | YAML default | Read by (code truth) |
|------|-------------|----------------------|
| `self_tuning` | shadow | `factory/selftune/shadow.py`, `factory/selftune/apply.py` (43h4/factory-49) |
| `kanban_claim_lane` | off | `factory/kanban/claim_lane.py` (factory-61) |
| `qwen_lora` | on | `factory/tuning/job.py:195-199`, `ops/tuning/lora-cron.sh` (Card 38) |
| `card_sizing_review` | off | `factory/s0/card_sizing_review.py` (Card 43g) |
| `parallel_slots` | off | `factory/kanban/parallel_slots.py` (factory-62) |
| `kb_sweep` (renamed in factory-56b) | on (off since factory-56a) | the Hermes-owned KB sweep script; toggled by `ops/memory/{enable,disable}-memory.sh` (S6/M2; see `ops/hermes/HERMES-OWNED.md`) |
| `kb_mcp` | on | `factory/kb/server.py` (S6/M3) |
| `worker_kb` | on | `factory/kb/client.py` (S6/M5) |
| `memory_provider` | kb (value renamed in factory-56b; builtin since factory-56a) | `factory/memory/provider.py` (S6/M4) |

The other 16 original rows already had correct defaults.

---

## 3. review-and-merge.md — stale line references and flow (material)

### 3a. factory-job.sh line references

| Doc claim | Doc line | Actual line | Severity | Fix |
|-----------|----------|-------------|----------|-----|
| `factory-job.sh:104` (VERDICT) | 38 | Line 268 (`grep -iE '^[*_ #]*VERDICT'`) | material | Updated to 268 (applied) |
| `factory-job.sh:135` (VERDICT) | 38 | Lines 317-318 (echo verdict reported to user) | material | Updated to 317-318 (applied) |
| `factory-job.sh:96-104` (ALLOW/DENY prompt) | 40, 54 | Lines 233-236 (ALLOW/DENY definitions + PROMPT construction) | material | Updated to 233-236 (applied) |
| `factory-job.sh:166` (PR comment) | 40, 60 | Line 322 (`gh pr comment "$PRURL" --body-file "$S.prcomment.md"`) | material | Updated to 322 (applied) |

### 3b. factory-merge-pr.sh line references

| Doc claim | Actual line | Severity | Fix |
|-----------|-------------|----------|-----|
| "line 13" (private check) | Line 63 (`gh api repos/... --jq .visibility`) | material | Updated to 63 (applied) |
| "line 7" (PR lookup) | Line 64 (`gh pr list --head`) | material | Updated to 64 (applied) |
| "line 16" (bundle backup) | Line 66 (`git bundle create`) | material | Updated to 66 (applied) |
| "line 17" (retarget) | Line 67 (`gh pr edit --base main`) | material | Updated to 67 (applied) |
| "line 19" (base check) | Lines 69-70 (base + mergeable check) | material | Updated to 69-70 (applied) |
| "line 21" (gh pr merge) | Line 92 (`gh pr merge --merge --match-head-commit`) | material | Updated to 92 (applied) |
| "line 26" (ff merge) | Line 96 (`git merge --ff-only`) | material | Updated to 96 (applied) |
| "lines 27-31" (pytest) | Lines 88, 99 (pre-merge + post-merge pytest) | material | Updated to 88, 99 (applied) |
| "line 32" (report) | Line 103 (`rep done ...`) | material | Updated to 103 (applied) |

### 3c. factory-merge-pr.sh flow (material)

| Doc claim | Code truth | Severity | Fix |
|-----------|-----------|----------|-----|
| "The script does **not** verify the verdict" | Lines 25-62 run the factory-71 hard Claude APPROVE gate first: latest round must be `done`, tests green (or only the tolerated flake), and a Claude `review_route` with `verdict=APPROVE` (or a separate Claude review file ending in `VERDICT: APPROVE`) | material | Edit doc (applied): sentence removed, gate added as step 1 |
| Step list omits the guest-suite gate | Line 72 refuses the merge when the latest status has `guest=fail\|blocked` (factory-57) | material | Edit doc (applied): added as step 7 |

---

## 4. STATUS.md — historical flag states (stale, no fix)

Three dated entries record `circuit_breaker` (and, on line 25, `model_registry`) as off:

- Line 7: S1b entry, "flag circuit_breaker stays off"
- Line 17: "circuit_breaker all off"
- Line 25: 2026-10-26 05:10 PDT entry, "circuit_breaker off ... model_registry off"

Today both flags are `on` (`model_registry` approved 2026-11-01, `circuit_breaker` approved 2026-11-02). All three lines are dated historical log entries that were correct when written, so they are left unchanged. The current values are documented in `docs/design/flags-and-kill-switch.md`.

---

## 5. architecture.md — flag count (stale)

`docs/design/architecture.md:10` said "Feature flags (19 flags)". The YAML has 28 flags (lines 15-42, not counting `version`). **Fix applied: changed to 28.**

---

## Summary

| Doc | Issue | Severity | Action |
|-----|-------|----------|--------|
| `docs/design/flags-and-kill-switch.md` | 3 stale defaults | material | **Fixed** (off→on/readonly) |
| `docs/design/flags-and-kill-switch.md` | 9 flags missing | material | **Fixed** (rows 20-28 added) |
| `docs/design/review-and-merge.md` | 4 stale factory-job.sh refs | material | **Fixed** (line numbers) |
| `docs/design/review-and-merge.md` | 9 stale factory-merge-pr.sh refs | material | **Fixed** (line numbers) |
| `docs/design/review-and-merge.md` | False "does not verify the verdict" claim; APPROVE and guest-suite gates missing | material | **Fixed** (steps 1 and 7) |
| `docs/design/architecture.md` | Flag count (line 10: "19 flags") | stale | **Fixed** (28) |
| `docs/STATUS.md` | Lines 7, 17, 25 show old flag states | stale | **No fix**: dated historical log entries |

No code changes. No flag flips. `config/factory-flags.yaml` is unchanged. Where the YAML has a dated approval note (`model_registry`, `circuit_breaker`, `personal_memory`, the other S6 flags, `qwen_lora`), the doc was updated to match it. `self_tuning`, `kanban_orchestrator`, `auto_stall_recovery` and `learning_loop` have no explicit approval note in the YAML. This audit records their values as they are and does not judge them.

No findings require a follow-up card. The ongoing drift gate is factory-55b.
