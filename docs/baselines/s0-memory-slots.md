# S0 baseline — memory and slots for the local model server

grok-reviewed, pending Claude re-review. Measured 2026-10-24 15:56–16:21 PDT by Grok Bot (plan v3 Step 0 / §6.4 / §9.1).

- Script: `bench/s0-slots.py` (stdlib only; client-side context caps only; server not restarted or reconfigured)
- Raw data: `bench/results/s0-slots-20261024-155644.jsonl` (1 meta line + 6 run lines), console log `bench/results/s0-slots-run.log`
- Server: Rapid-MLX `rapid-mlx serve qwen3.6-35b-4bit --port 8000 --no-spec-decode --context-length 262144` (launchd com.example.rapidmlx), model `mlx-community/Qwen3.6-35B-A3B-4bit`
- RAM: `hw.memsize` = 68719476736 bytes = 64 GiB (confirmed again during the run)
- No Hermes coding sessions were active before or after any run (checked per run); sample-app supervisor loop was idle-polling.

## Method
N concurrent synthetic agents (N = 1..4), each streaming one chat completion whose prompt is a synthetic coding-agent transcript (TS code reads + test results) filled to the cap (measured prompt tokens: ~32.8K for the 32K cap, ~66.4K for the 64K cap), unique nonce per prompt so the prompt cache cannot be reused, `max_tokens` 256, thinking off. Runs sequential with 60 s cooldown. Memory sampled every 1 s: **used** = (wired + anonymous − purgeable + compressor) pages from `vm_stat`; swap from `vm.swapusage`; pressure from `kern.memorystatus_vm_pressure_level`. Abort guard used for this run: swap growth > 1 GiB or critical pressure (never triggered). **Caveat (found in Claude review):** in the script version used for these numbers the guard only took effect between streamed chunks, so it could not abort during prompt processing, when memory peaks. Fixed afterwards: the sampler now runs for the whole request, tags samples `prefill`/`decode`, adds a `--mem-limit-gib` (default 56) trigger, and closes every agent socket on abort (verified against a stub server that stalls before responding). Whether Rapid-MLX cancels an in-flight prefill when the client disconnects is **not verified**. The numbers below were collected with the old guard and no memory limit; with the new default limit, 32K N=4 (58.2 GiB) and 64K N=2 (56.8 GiB) would abort — pass `--mem-limit-gib 0` (or a higher value) to reproduce those rows.

## Fixed components
| Item | Value | Source |
|---|---|---|
| Weights (4-bit, on disk) | 19 GiB | `du` of HF snapshot |
| Rapid-MLX process RSS | 8.1–8.2 GiB (weights/KV live in wired Metal memory, not RSS) | `ps` during runs |
| Wired memory, N=1 at 32K / 64K | 29.3 / 36.3 GiB peak | `vm_stat` |
| Theoretical KV per token | 2 × 10 full-attention layers × 2 KV heads × 256 head_dim × 2 B = 20 KiB/token (30 of 40 layers are linear/DeltaNet with constant state) | config.json |
| Theoretical KV per slot | 0.63 GiB at 32K, 1.25 GiB at 64K | computed |
| **Measured** memory per extra agent | ~4.5–5.1 GiB at 32K, ~8.5 GiB at 64K | peak deltas below |
| System "used" at idle (model loaded, all apps) | 33.7–39.7 GiB; grew ~1–2.5 GiB after each heavy run. *Hypothesis (not measured):* server prompt-cache retention; Rapid-MLX RSS stayed flat (~8.1–8.2 GiB) and "used" is system-wide, so other apps could also explain it. Because idle drifted upward, later runs started higher — the "Δ vs idle" column is the more reliable comparison. | idle sample before each run |
| Hermes gateway / dashboard | ~0.3 GiB / ~0.06 GiB RSS | `ps` |
| Langfuse docker | 0 — Docker daemon not running, :3000 unreachable at measurement time (add ~2–4 GiB when it runs; not measured) | `docker stats`, curl |

Measured per-agent memory is ~7× the theoretical KV. *Hypothesis (not measured):* prefill activations/buffers and Rapid-MLX's prompt cache dominate rather than the KV itself; no per-component breakdown was recorded.

## Results
| Cap | N | Peak used (GiB) | Δ vs idle (GiB) | Swap Δ | Pressure | TTFT (s, all agents) | Per-agent decode tok/s | Aggregate tok/s | Per-agent vs N=1 |
|---|---|---|---|---|---|---|---|---|---|
| 32K | 1 | 39.33 | +4.51 | 0 | normal | 59.6 | 54.98 | 54.98 | 100% |
| 32K | 2 | 44.62 | +10.31 | 0 | normal | 118.8 | 25.81 | 51.62 | 47% |
| 32K | 3 | 51.42 | +15.23 | 0 | normal | 180.1 | 18.59 | 55.77 | 34% |
| 32K | 4 | 58.16 | +19.55 | 0 | normal | 245.2 | 15.64 | 62.58 | 28% |
| 64K | 1 | 45.54 | +8.63 | 0 | normal | 155.3 | 41.30 | 41.30 | 100% |
| 64K | 2 | 56.82 | +17.10 | 0 | normal | 323.0 | 20.19 | 40.39 | 49% |
| 64K | 3 | not run | — | — | — | — | — | — | — |
| 64K | 4 | not run | — | — | — | — | — | — | — |

**64K N=3 and N=4 were skipped** (operator stop during cooldown; the "STOPPED by operator" line in the run log was written by hand, not by the script) because they were projected to exceed 64 GiB: ~8.5 GiB per agent on top of the drifted ~40 GiB idle gives ~65 GiB (N=3) and ~74 GiB (N=4). From a fresh ~34 GiB idle N=3 would be ~60 GiB — still over the 56 GiB headroom rule. So the acceptance grid (N=1..4 at both caps) is incomplete at 64K by design.

Observations: every agent's first token arrived at about the same time and TTFT grew linearly with N (*hypothesis:* prefill is batched/serialized across concurrent requests) (~60 s per 32K agent, ~160 s per 64K agent). Decode throughput is shared: aggregate tok/s stays roughly flat (52–63 at 32K — a 14% gain at N=4 — and ~40 at 64K), so extra slots add little throughput, mostly latency. "No swap" means no swap *growth* (3.3 GiB was already swapped before the runs). Free memory fell to 0.06 GiB at 32K N=2–4 while pressure still read normal.

Risk to note for any future multi-slot setup: peak wired memory reached 48.61 GiB (32K N=4) and 47.31 GiB (64K N=2); macOS caps GPU-wired memory (`iogpu.wired_limit_mb`, default roughly 70–75% of RAM, ≈48 GiB here — live value not read), which may be the real ceiling rather than the 56 GiB rule.

## Recommended slot count: **1**
Rule (task spec): largest N with peak < 64 GiB − 8 GiB headroom (= 56 GiB), no swap growth, and per-agent tok/s ≥ 60% of N=1.

- N=1 passes at both caps (39.3 / 45.5 GiB, no swap).
- N=2 fails the throughput criterion at both caps (47% / 49% of N=1). At 64K it also fails memory (56.82 > 56 GiB).
- Memory alone would allow 3 slots at 32K (51.4 GiB) but 4 slots at 32K exceed the headroom (58.2 GiB).

So: **1 concurrent coding agent on local Qwen** (64K cap OK). If parallel cards are needed later, 2 slots at a 32K cap fit in memory but each agent runs at ~half speed with 2× TTFT — no net gain.

## Correction
An earlier docs/STATUS.md line (2026-10-24 08:30 PT) claimed "Recommended 4 slots (peak 47.38 GiB at N=4, 64K cap)" and cited this file and bench/results/; neither existed and no measurement had been made. That line is retracted; this file has the real numbers.
