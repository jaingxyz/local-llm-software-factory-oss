# S0 Runner Integration — factory-job.sh Hook Call Sites (PROPOSED)

> [!IMPORTANT]
> **STATUS: PROPOSED**
> This document proposes the exact integration call sites for S0 runner guardrail hooks into `~/.hermes/scripts/factory-job.sh`.
> **No changes are made automatically to `~/.hermes/scripts/factory-job.sh`.** the maintainer reviews and applies these changes manually.

---

## Executive Summary

Cards `factory-07a`, `factory-07b`, and `factory-07c` implemented and tested the modular Python entry points in `factory.runner.hooks`, `factory.runner.stall`, and `factory.runner.postflight`.

### Flag-Gated Features vs. Policy Guards
- **Flag-gated features:** `kill_switch`, `stall_detection`, `circuit_breaker`, `langfuse_scores`, and `escalate_after_one_round` are gated via `config/factory-flags.yaml` (all default to `off`). When these flags are `off`, their respective Python hooks behave as strict **no-ops** (exit 0, no network calls, and no state written to disk; note that the wrapper bash lines `rm -f "$WT/state/stall/$card.json"` and `echo engine > $S.phase` run unconditionally in bash as clean-up and phase markers).
- **Security policy guard:** The **class-P refusal (exit 3)** in preflight is a data protection policy configured via `config/repos.yaml` (`class_p.repos` and `class_p.paths`), NOT a feature flag in `factory-flags.yaml`. If a repository is classified as personal data (`class_p`) and dispatched with a non-local engine (`agy`), preflight actively refuses execution with exit code 3 regardless of `factory-flags.yaml`. For standard non-class-P repositories (or when using a local engine), preflight exits 0 without modifying the engine.

This document specifies the exact insertion points, bash code, gating flags, expected no-op behavior, and rollback steps for:
1. **Preflight Hook**: kill switch enforcement (`route=local`), cardsize advisory, class-P refusal (exit 3), fix-round stall state reset, and engine phase marking.
2. **Stall-Check Hook**: 5-minute periodic progress evaluation inside the watchdog loop, bounded to the engine execution phase, honoring exit 4 to terminate stalled jobs.
3. **Postflight Hook**: Langfuse score emission and circuit breaker outcome recording after Claude code review.

---

## Hook Specifications

### 1. Preflight Hook & Phase Initialization

#### Purpose
Runs before engine dispatch (`agy` or `hermes`). It performs:
1. **Kill Switch**: If active, forces local execution by rewriting `engine="hermes"` (honoring `route=local`).
2. **Cardsize Advisory**: Computes estimated duration advisory from `~/.hermes/handoffs/tasks/<card>.md`.
3. **Data Classification**: Verifies if the worktree belongs to a `class_p` (personal data) repository. If `class_p` and the engine is non-local (`agy`), it refuses dispatch with exit code **3**.
4. **Stall State Reset**: Removes `$WT/state/stall/$card.json` so fix rounds (e.g. round 2+) reusing the same worktree do not carry over stale `last_progress` timestamps from earlier rounds.
5. **Phase Delimitation**: Writes marker `echo engine > $S.phase` so the watchdog stall-check hook runs exclusively during engine execution and never during test runs or code reviews.

#### Anchor in `factory-job.sh`
Immediately before engine launch at line 29:
```bash
# Existing line 28:
    if [ $round -gt 1 ]; then echo; echo "This is fix round $round. Address every BLOCKING/MAJOR finding (and cheap MINORs) of the Claude review below, add tests as needed, commit."; echo '--- REVIEW ---'; cat $J/$card.r$((round-1)).review.md; fi; } > $P
# Existing line 29:
  if [ $engine = agy ]; then
```

#### Exact Bash Lines to Insert
Insert between lines 28 and 29:
```bash
  # --- S0 Preflight: kill switch, cardsize advisory, class-P refusal ---
  pf_out=$($PY -m factory.runner.hooks preflight --card "$card" --worktree "$WT" --engine "$engine" --round "$round")
  pf_rc=$?
  echo "$pf_out"
  if [ $pf_rc -eq 3 ]; then
    echo "PREFLIGHT REFUSED (class-P repository with non-local engine: $engine) $(date)"
    echo "aborted preflight-refused" > $S.status
    rep failed "r$round engine=$engine preflight refused: class-P guard triggered"
    exit 3
  fi
  if echo "$pf_out" | grep -q "route=local"; then
    echo "PREFLIGHT: kill switch active, routing engine to local hermes"
    engine="hermes"
  fi
  rm -f "$WT/state/stall/$card.json"
  echo engine > $S.phase
```

#### Controlling Flags & Policy
- **Kill switch:** `kill_switch` in `config/factory-flags.yaml` (`off` | `on`), cost caps in `config/cost-caps.yaml`, and sentinel file `state/KILL`.
- **Class-P refusal:** Governed by `config/repos.yaml` (`class_p.repos` and `class_p.paths`). Not gated by `factory-flags.yaml`.

*Note on kill switch and engine persistence:* When the kill switch is active, preflight returns `route=local` before the class-P check runs (safe because execution is routed to local `hermes`). Note that rewriting `engine="hermes"` causes subsequent fix rounds queued at `factory-job.sh` line 73 to inherit `engine=hermes`, continuing on Hermes even after the kill switch is turned off.

#### Expected Output When Flags Off
- **Standard (non-class-P) repository or local engine:**
  - Output: Empty or `cardsize=<minutes>`.
  - Exit code: `0`.
  - Effect: `pf_rc` is 0, no `route=local` emitted, `engine` is not modified, job proceeds without disruption.
- **Class-P repository with non-local engine (`agy`):**
  - Output: `refuse class-P engine=agy`.
  - Exit code: `3`.
  - Effect: Dispatch refused by data protection policy; job terminates before launching external LLM.

#### Rollback
- **Fast rollback (kill switch only):** Set `kill_switch: off` in `config/factory-flags.yaml` and ensure `state/KILL` does not exist. (Note: this turns off kill switch redirection, but does not bypass class-P refusal).
- **Code rollback (all preflight behavior):** Delete the inserted preflight lines between lines 28 and 29 in `~/.hermes/scripts/factory-job.sh`.

---

### 2. Stall-Check Hook & Watchdog Loop

#### Purpose
Monitors progress while the engine is running. Every 5 minutes (300 seconds), it checks git commit movement and test progress.
- **Engine phase bounding:** Stall checks are guarded by `if [ -f "$S.phase" ]; then`. The phase marker `$S.phase` is set immediately before engine dispatch (line 29) and removed immediately after engine exit (line 34). This guarantees stall detection never runs during test suites (line 39) or Claude review (line 60), preventing false stall timeouts during non-committing phases.
- **Execution directory context:** Because the watchdog subshell starts at line 20 before the worktree is created (line 21) and before `cd "$WT"` (line 22), the watchdog subshell explicitly runs the hook as `(cd "$WT" && $PY -m factory.runner.hooks stall-check ...)`. This ensures Python finds the uninstalled `factory` package inside the worktree.
- **Time limit bounding:** Instead of a static `sleep 300`, the loop computes `STEP=min(300, LIMIT - ELAPSED)`. If `JOB_LIMIT` is not a multiple of 300, the final sleep step is truncated to ensure the loop never overshoots `$LIMIT` or exceeds the Hermes 3600s hard timeout.
- **Multi-round isolation:** Preflight removes `$WT/state/stall/$card.json` before engine launch, preventing fix rounds from inheriting stale progress records.
- When `stall_detection: off` (default), prints `ok`, writes no state, exits 0.
- When `stall_detection: shadow`, records observations to `state/stall/<card>.json`, logs status, exits 0.
- When `stall_detection: on`, if no progress has occurred for 15 minutes, exits **4**. The watchdog loop catches exit 4, logs the stall, marks the card aborted, notifies via `rep needs-action`, and cleanly terminates the job process group.

#### Anchors in `factory-job.sh`

1. **Watchdog definition at line 20:**
```bash
# Existing line 19:
LIMIT=${JOB_LIMIT:-3300}; ME=$$
# Existing line 20:
( sleep $LIMIT; st=$(cat $S.status 2>/dev/null); case "$st" in done*|aborted*) ;; *) echo "WATCHDOG timeout ${LIMIT}s $(date)"; echo "aborted watchdog-timeout" > $S.status; rep needs-action "r$round engine=$engine TIMEOUT after ${LIMIT}s (Hermes script limit 3600s); worktree $WT may hold uncommitted edits (see $log)"; pkill -TERM -P $ME; kill -TERM $ME;; esac ) & WD=$!
# Existing line 21:
if [ ! -d "$WT" ]; then git -C $R worktree add -q -b card/$card "$WT" factory/s0-guardrails || { echo "worktree failed" > $S.status; exit 1; }; fi
```

2. **Engine exit at lines 34–35:**
```bash
# Existing line 34:
  echo "ENGINE EXIT $erc $(date)"
# Existing line 35:
  [ $erc -ne 0 ] && rep failed "r$round engine=$engine exited $erc (see $log)"
```

#### Exact Bash Lines to Insert / Replace

1. **Replace line 20 with the periodic watchdog loop:**
```bash
ELAPSED=0
(
  while [ $ELAPSED -lt $LIMIT ]; do
    STEP=300
    REMAIN=$((LIMIT - ELAPSED))
    [ $REMAIN -lt $STEP ] && STEP=$REMAIN
    sleep $STEP
    ELAPSED=$((ELAPSED + STEP))
    st=$(cat $S.status 2>/dev/null)
    case "$st" in done*|aborted*) exit 0;; esac

    # --- S0 Stall Check: 5-minute periodic evaluation (honoring exit 4) ---
    if [ -f "$S.phase" ]; then
      (cd "$WT" && $PY -m factory.runner.hooks stall-check --card "$card" --worktree "$WT")
      src=$?
      if [ $src -eq 4 ]; then
        echo "WATCHDOG stall detected exit 4 $(date)"
        echo "aborted stalled" > $S.status
        rep needs-action "r$round engine=$engine STALLED (15m without progress); worktree $WT (see $log)"
        pkill -TERM -P $ME
        kill -TERM $ME
        exit 4
      fi
    fi
  done
  st=$(cat $S.status 2>/dev/null)
  case "$st" in done*|aborted*) ;; *)
    echo "WATCHDOG timeout ${LIMIT}s $(date)"
    echo "aborted watchdog-timeout" > $S.status
    rep needs-action "r$round engine=$engine TIMEOUT after ${LIMIT}s (Hermes script limit 3600s); worktree $WT may hold uncommitted edits (see $log)"
    pkill -TERM -P $ME
    kill -TERM $ME
    ;;
  esac
) & WD=$!
```

2. **Insert between lines 34 and 35 (to clear the engine phase marker):**
```bash
  rm -f $S.phase
```

#### Controlling Flags
- `stall_detection` in `config/factory-flags.yaml` (`off` | `shadow` | `on`; default: `off`).

#### Expected Output When Flags Off (No-op)
- Output: `ok`.
- Exit code: `0`.
- Effect: `src` is 0, the watchdog loop continues sleeping until `$LIMIT` is reached. No state files created under `state/stall/`. Today's timeout behavior is 100% preserved.

#### Rollback
- **Fast rollback:** Set `stall_detection: off` in `config/factory-flags.yaml`.
- **Code rollback:** Restore line 20 to `( sleep $LIMIT; st=$(cat $S.status ... ) & WD=$!` and delete the `rm -f $S.phase` line between lines 34 and 35.

---

### 3. Postflight Hook

#### Purpose
Executes immediately following the Claude code review and verdict parsing.
1. Constructs a `CardResult` and records telemetry scores to Langfuse (or spools locally if keys or endpoints are unavailable).
2. Updates circuit breaker state with card outcome (`success` if tests pass with `APPROVE`; `failure` otherwise) if breaker is in `shadow` or `on` mode.
3. Never raises; always exits 0.

#### Anchor in `factory-job.sh`
Immediately after the Claude review report at line 69:
```bash
# Existing line 69:
rep review "r$round verdict=${v:-none} route=$route claude_rc=$crc tests_rc=$trc review=$out"
# Existing line 70:
[ -n "$PRURL" ] && { { echo "**Claude review (factory r$round, engine=$engine, tests rc=$trc) — verdict: ${v:-none}**"; echo; cat $out; } > $S.prcomment.md; gh pr comment "$PRURL" --body-file $S.prcomment.md >/dev/null 2>&1 || echo "PR comment failed"; }
```

#### Exact Bash Lines to Insert
Insert between lines 69 and 70:
```bash
# --- S0 Postflight: Langfuse score emission and circuit breaker outcome recording ---
$PY -m factory.runner.hooks postflight --card "$card" --engine "$engine" --round "$round" \
  --tests-rc "$trc" --verdict "${v:-NONE}" --wall-s "${SECONDS:-0}" \
  --worktree "$WT" --reviewer "$reviewer"
```

*Note on `--reviewer` and `--worktree`:* Callers must pass `--worktree "$WT"` (so data class can be resolved from `config/repos.yaml`) and `--reviewer "$reviewer"` (`claude` for final Claude review, `grok` for interim review, as determined by the Review Router). If `--reviewer` is omitted or not `claude`, the outcome is recorded as `provisional=True` in the learning log and excluded from the labeled training dataset. Note that `factory-job.sh` does not set `$reviewer` today; while unset or empty, the hook defaults to provisional outcomes (`provisional=True`), so labeled training data remains empty until `$reviewer` is explicitly wired in `factory-job.sh`.

*Note on engine names:* Engine identifiers differ across the runner, decider, Langfuse, and breaker (`hermes` / `strands` / `agy` vs. `qwen_local` / `claude` / `grok`). See [Engine name mapping](s5-decider.md#engine-name-mapping); translation mapping implementation is deferred to the future wiring card.

#### Controlling Flags
- `langfuse_scores` in `config/factory-flags.yaml` (`off` | `on`; default: `off`).
- `circuit_breaker` in `config/factory-flags.yaml` (`off` | `shadow` | `on`; default: `off`).

#### Expected Output When Flags Off (No-op)
- Output: `postflight langfuse=off breaker=noop`.
- Exit code: `0`.
- Effect: Zero network traffic. Circuit breaker unchanged. Exits 0 cleanly.

#### Rollback
- **Fast rollback:** Ensure `langfuse_scores: off` and `circuit_breaker: off` in `config/factory-flags.yaml`.
- **Code rollback:** Delete the postflight line between lines 69 and 70 in `~/.hermes/scripts/factory-job.sh`.

---

### 4. Optional Hook: Escalate Hook Reference

For completeness, `factory.runner.hooks escalate` is also available for dynamic round escalation:
```bash
$PY -m factory.runner.hooks escalate --card "$card" --worktree "$WT"
```
- **Controlling flag:** `escalate_after_one_round` (`off` | `on`; default: `off`).
- **Behavior:** Returns `local_rounds=2` (when `off`, today's behavior) or `local_rounds=1` (when `on`).
- The round runner itself is wired by factory-50: `factory-job.sh` calls `python -m factory.runner.escalation_route` when queueing a fix round, and N failed local rounds route the next round to Claude. See `docs/engine-escalation.md`.

---

## Annotated Full Diff View of Proposed `factory-job.sh`

For convenient manual review and application by the maintainer, the following annotated view shows the proposed modifications in context. Every line and comment matches the per-hook sections above identically:

```diff
--- a/factory-job.sh
+++ b/factory-job.sh
 LIMIT=${JOB_LIMIT:-3300}; ME=$$
-( sleep $LIMIT; st=$(cat $S.status 2>/dev/null); case "$st" in done*|aborted*) ;; *) echo "WATCHDOG timeout ${LIMIT}s $(date)"; echo "aborted watchdog-timeout" > $S.status; rep needs-action "r$round engine=$engine TIMEOUT after ${LIMIT}s (Hermes script limit 3600s); worktree $WT may hold uncommitted edits (see $log)"; pkill -TERM -P $ME; kill -TERM $ME;; esac ) & WD=$!
+ELAPSED=0
+(
+  while [ $ELAPSED -lt $LIMIT ]; do
+    STEP=300
+    REMAIN=$((LIMIT - ELAPSED))
+    [ $REMAIN -lt $STEP ] && STEP=$REMAIN
+    sleep $STEP
+    ELAPSED=$((ELAPSED + STEP))
+    st=$(cat $S.status 2>/dev/null)
+    case "$st" in done*|aborted*) exit 0;; esac
+
+    # --- S0 Stall Check: 5-minute periodic evaluation (honoring exit 4) ---
+    if [ -f "$S.phase" ]; then
+      (cd "$WT" && $PY -m factory.runner.hooks stall-check --card "$card" --worktree "$WT")
+      src=$?
+      if [ $src -eq 4 ]; then
+        echo "WATCHDOG stall detected exit 4 $(date)"
+        echo "aborted stalled" > $S.status
+        rep needs-action "r$round engine=$engine STALLED (15m without progress); worktree $WT (see $log)"
+        pkill -TERM -P $ME
+        kill -TERM $ME
+        exit 4
+      fi
+    fi
+  done
+  st=$(cat $S.status 2>/dev/null)
+  case "$st" in done*|aborted*) ;; *)
+    echo "WATCHDOG timeout ${LIMIT}s $(date)"
+    echo "aborted watchdog-timeout" > $S.status
+    rep needs-action "r$round engine=$engine TIMEOUT after ${LIMIT}s (Hermes script limit 3600s); worktree $WT may hold uncommitted edits (see $log)"
+    pkill -TERM -P $ME
+    kill -TERM $ME
+    ;;
+  esac
+) & WD=$!
     if [ $round -gt 1 ]; then echo; echo "This is fix round $round. Address every BLOCKING/MAJOR finding (and cheap MINORs) of the Claude review below, add tests as needed, commit."; echo '--- REVIEW ---'; cat $J/$card.r$((round-1)).review.md; fi; } > $P
+  # --- S0 Preflight: kill switch, cardsize advisory, class-P refusal ---
+  pf_out=$($PY -m factory.runner.hooks preflight --card "$card" --worktree "$WT" --engine "$engine" --round "$round")
+  pf_rc=$?
+  echo "$pf_out"
+  if [ $pf_rc -eq 3 ]; then
+    echo "PREFLIGHT REFUSED (class-P repository with non-local engine: $engine) $(date)"
+    echo "aborted preflight-refused" > $S.status
+    rep failed "r$round engine=$engine preflight refused: class-P guard triggered"
+    exit 3
+  fi
+  if echo "$pf_out" | grep -q "route=local"; then
+    echo "PREFLIGHT: kill switch active, routing engine to local hermes"
+    engine="hermes"
+  fi
+  rm -f "$WT/state/stall/$card.json"
+  echo engine > $S.phase
   if [ $engine = agy ]; then
   echo "ENGINE EXIT $erc $(date)"
+  rm -f $S.phase
   [ $erc -ne 0 ] && rep failed "r$round engine=$engine exited $erc (see $log)"
 rep review "r$round verdict=${v:-none} route=$route claude_rc=$crc tests_rc=$trc review=$out"
+# --- S0 Postflight: Langfuse score emission and circuit breaker outcome recording ---
+$PY -m factory.runner.hooks postflight --card "$card" --engine "$engine" --round "$round" \
+  --tests-rc "$trc" --verdict "${v:-NONE}" --wall-s "${SECONDS:-0}" \
+  --worktree "$WT" --reviewer "$reviewer"
 [ -n "$PRURL" ] && { { echo "**Claude review (factory r$round, engine=$engine, tests rc=$trc) — verdict: ${v:-none}**"; echo; cat $out; } > $S.prcomment.md; gh pr comment "$PRURL" --body-file $S.prcomment.md >/dev/null 2>&1 || echo "PR comment failed"; }
```

---

## Safety and Rollback Summary Table

| Hook | Anchor in `factory-job.sh` | Controlling Flag / Policy | Behavior When Flags Off | Rollback (Fast) | Rollback (Code) |
|---|---|---|---|---|---|
| **Preflight** | Before line 29 (`if [ $engine = agy ]; then`) | `kill_switch: off` (in `factory-flags.yaml`); Policy: `repos.yaml` (class-P) | Exits 0, prints cardsize advisory, engine unaltered (or exits 3 if class-P repo with engine=agy) | Set `kill_switch: off`, remove `state/KILL` (disables kill switch redirection; class-P refusal remains active by policy) | Delete preflight lines between lines 28 and 29 |
| **Stall-Check** | Line 20 watchdog (`LIMIT=... WD=$!`) & line 34 (`rm -f $S.phase`) | `stall_detection: off` (in `factory-flags.yaml`) | Prints `ok`, exits 0, no state written, watchdog timeout unchanged | Set `stall_detection: off` | Restore line 20 to single-sleep watchdog; remove `rm -f $S.phase` |
| **Postflight** | After line 69 (`rep review ...`) | `langfuse_scores: off`, `circuit_breaker: off` (in `factory-flags.yaml`) | Prints `postflight langfuse=off breaker=noop`, exits 0, no network I/O | Set both flags to `off` | Delete postflight invocation line between lines 69 and 70 |
