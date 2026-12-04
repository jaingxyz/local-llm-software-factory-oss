# S1b Circuit Breaker Enable Path

## Overview

The circuit breaker (plan v3 §5.9) prevents quota exhaustion, rate limit loops, and cascading failures across LLM providers. By default, `circuit_breaker` remains `off` in `config/factory-flags.yaml`.

To safely transition into active enforcement without operational disruption, activation proceeds through a strict phased progression:
```
off  ──>  shadow  ──>  on
 │          │          │
 └──────────┴──────────┴──>  off (always allowed)
```

Direct transition from `off` to `on` is strictly refused.

---

## Transition State Machine

1. **`off -> shadow` (Allowed)**:
   - Activates observational decision logging.
   - Computes breaker-aware routing decisions and appends them to `state/shadow-decisions.jsonl`.
   - `applied_engine` remains fixed (today's baseline behavior).
2. **`shadow -> on` (Allowed)**:
   - Full enforcement.
   - When a provider breaker is OPEN, routing dynamically diverts to an available fallback or pauses the card.
3. **`any -> off` (Always Allowed)**:
   - Emergency escape hatch / rollback path.
   - Instantly restores fixed routing and disables breaker checks.
4. **`off -> on` (Directly Refused)**:
   - Bypassing the shadow phase is forbidden; must validate in shadow first.
5. **`on -> shadow` (Refused)**:
   - De-escalation must roll back to `off` first.

---

## Preconditions for Enabling (`shadow` or `on`)

Before any transition to `shadow` or `on` is approved, `check_enable(target)` validates four essential preconditions:

1. **`kill_switch` is off**:
   - Must be `off` in `config/factory-flags.yaml`.
   - Must be `off` in `config/cost-caps.yaml`.
   - File `state/KILL` must not exist.
2. **Cost caps parsed**:
   - `config/cost-caps.yaml` must exist, parse cleanly as YAML, and declare valid cost caps.
3. **Breaker state store readable**:
   - `state/` directory must exist. If `state/engine_health.json` is present, it must be accessible and contain valid JSON (an absent or empty file is accepted).
4. **`grok_interim_review` flag gating**:
   - `grok_interim_review: on` is only permitted when the target mode is `on`.
   - If `grok_interim_review` is enabled while targeting `shadow`, the check is refused.

---

## Validation Tool & CLI

A dedicated verification tool is provided at `factory.breaker.enable`:

```bash
python -m factory.breaker.enable --check <mode>
```

### Exit Codes
- **`0`**: Transition is allowed and all preconditions are satisfied.
- **`2`**: Transition is refused (invalid transition or failed precondition).

### Example Output
```bash
$ python -m factory.breaker.enable --check shadow
VERDICT: OK — transition to circuit_breaker='shadow' is allowed.

$ python -m factory.breaker.enable --check on
VERDICT: REFUSED — transition to circuit_breaker='on' is refused:
  - direct transition off->on refused: must transition through shadow first
```

---

## Manual Flag Activation & Rollback

> [!IMPORTANT]
> The verification CLI and `check_enable()` function **NEVER** write to `config/factory-flags.yaml`.
> Flipping the feature flag is strictly a manual step requiring the maintainer's explicit approval.

### Exact One-Line Edits

#### 1. Enable Shadow Mode (after approval)
In `config/factory-flags.yaml` (line 8):
```yaml
circuit_breaker: shadow
```

#### 2. Enable Active Mode (after shadow observation & approval)
In `config/factory-flags.yaml` (line 8):
```yaml
circuit_breaker: on
```

#### 3. Exact One-Line Rollback
In `config/factory-flags.yaml` (line 8):
```yaml
circuit_breaker: off
```
Flipping back to `circuit_breaker: off` instantly restores baseline Hermes routing behavior with zero residual state effects.
