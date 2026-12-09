# Engine fallback: Claude as the default escalation and fallback coder (factory-39)

When a card may be coded by a cloud engine and a **local or Claude coding round fails**,
the next round is queued on **Claude** by default. **Claude stays the reviewer.** Nothing
changes for rounds that complete normally: a CHANGES REQUESTED verdict still queues the
next round on the same engine.

A failed Claude coding round is queued on **agy** only when `escalation_engine: agy`
is set (opt-in). In that case, factory-job.sh queues later CHANGES REQUESTED fix rounds
on the engine of the round that just ran, so the card stays on agy until someone queues
it on Claude again (delete the not-yet-run `fj-<card>-agy-r<N>.sh` wrapper and
`hermes cron delete fj-<card>-r<N>`, then queue `factory-job.sh <card> claude <N>`).

## Chain

`factory/runner/auto_recovery.py`:

```python
# engine: strands (rollback) — historical map, CODER_FALLBACK_CHAIN
CODER_FALLBACK_CHAIN = {"hermes": "strands", "strands": "claude"}
# engine: hermes (live default) — HERMES_FALLBACK_CHAIN; no automatic bounce to Strands
HERMES_FALLBACK_CHAIN = {"hermes": "claude", "strands": "claude"}
```

The live chain is `auto_recovery.active_fallback_chain()`, which reads the `engine` flag from the installed checkout. The `claude` → `agy` hop is added only when `escalation_engine` is `agy`.

| failed coder | next round on | driver | gate |
|---|---|---|---|
| hermes | Claude when escalation reaches N failed local rounds or the task header is `Engine: hermes (fallback: claude).` (an explicit `fallback: claude` is honoured as written), or on OOM/low-headroom if `memory_degrade` is off; strands only when `engine: strands` and `auto_stall_recovery` is on | Declared Engine-line fallback and factory-50 escalation go through `coder_fallback.py` (factory-job.sh empty/failed path and the orchestrator tick). hermes→strands only via `auto_recovery.decide` when `engine: strands`. OOM/low-headroom with `memory_degrade` on stays local (no cloud coder only because of memory). | declared `Engine: … (fallback: …).` line; else `escalate_after_one_round` / `coder_fallback.py`; `auto_stall_recovery` (strands hop only) |
| strands | claude | OOM/low headroom: `coder_fallback.py` (factory-43c, `docs/oom-guard.md`); other failures: engine escalation after N failed local rounds (factory-50, `docs/engine-escalation.md`) | escalation: `escalate_after_one_round` sets N (off => 2, on => 1) |
| claude | agy | `factory/runner/coder_fallback.py` | only when `escalation_engine: agy` (opt-in); default has no claude → agy hop |
| agy | claude (once per card, final fallback) | `coder_fallback.py`: a failed agy round (stall, timeout, empty, abort) queues r+1 on Claude, class-P, allowlist, kill-switch and Claude-breaker guards apply; no second hop back to agy | no earlier Claude coder round on the card |

**Claude first by default.** Failed local rounds escalate to Claude (factory-50, `docs/engine-escalation.md`, flag
`escalation_engine`, default `claude`). Set the flag to `agy` to opt in to agy-first routing: if agy is the chosen coder but its headless probe fails (not signed in),
it is not in the card's engine allowlist, or the class-P guard refuses it, the same round is queued on Claude
instead (and the reason is recorded). A failed agy round hands the next round to Claude once per card, and a
card that has already had a Claude coder round never goes back to agy by this path, so nothing loops
between engines (the round cap and de-dupe also apply).

"Failed" means the round's status is one of the following:

- `failed empty round engine=claude rc=N`: the EMPTY ROUND guard (no commits, no edits).
- `aborted stalled`: the stall watchdog.
- `aborted watchdog-timeout`: the `JOB_LIMIT` job limit (default 3480 s).

### Hermes watchdog timeout or stall (t-ref)

When the failed round ran on **hermes** and the status is a watchdog timeout **or**
`aborted stalled`, coding is **not** handed to Claude, even if the card header says
`Engine: hermes (fallback: claude).`. (A stall used to take the Engine-line Claude
coding fallback, because `should_split` only matched `timeout`.) Instead
`coder_fallback` returns action `timeout-split` and
`factory.runner.timeout_split` asks Claude for a read-only review of the partial work
(card text + git log/diff + log tail), saves any uncommitted parent work to a WIP
branch (`wip/timeout-split/<parent>-rN`), writes smaller sub-cards under `tasks/`
with `Engine: hermes (fallback: claude).` and `Base:` that WIP branch, holds the
parent, and releases the sub-cards on the inbox queue. Child worktrees start from
the WIP branch (not a clean main) so they see the partial work. Before a split is
accepted, file paths named in each child's scope and tests must exist in that
worktree, unless the line marks the path as new (Add/Create/New…).

A refused split does not dead-end the parent:

- **One revision pass.** When the path check fails, Claude is asked once more with
  the same request, its previous answer and the list of missing paths, to mark each
  as new or correct it. The revised split goes through the same id and path checks,
  so a typo that is still not marked new is still refused. At most one revision call.
- **Proposal kept.** A split that is still refused writes
  `splits/<parent>.timeout-split.md` marked `REFUSED` with the reasons, so the plan
  is recoverable.
- **Parent continues.** Within the parent's round cap, the parent is not held:
  `coder_fallback` queues one more round of the parent itself on hermes (Claude
  reviews), and the parent's header gets `Base: wip/timeout-split/<parent>-rN.` (task
  file backed up first) so its worktree never restarts from a clean main. At the
  cap, the parent is held and reported as before; no cap is raised.
- **Worktree resolution.** The orchestrator tick calls the split without a worktree.
  `timeout_split` then resolves it from the card's `Repo:` line with
  `factory.targets.resolve` (`<root>/<card>` for this repo, `<root>/<target>/<card>`
  for a listed target repo), the same rule `factory-job.sh` uses, and uses it for
  the WIP save and the path check. If no worktree is found, the path check is
  skipped and `path check skipped: worktree not found` is logged; an unknown
  worktree never refuses a split.
- **No repeat.** Each refusal is recorded in `splits/<parent>.r<N>.refused` with a
  hash of the card text and worktree. A later tick for the same round with the same
  inputs does not re-run the split, so a hold released by request is not re-created
  and `.failed` is not rewritten.

An empty Hermes/Strands round (`failed empty round`, including rc=0 with no
commits and no worktree diff) queues a Claude coding fallback even when the
card header omitted a fallback. If `escalation_engine` is `agy`, that automatic
cloud fallback is agy instead (Claude if agy is unavailable). The automatic
cloud fallback is capped to once per card (and still respects the card's round cap). A parent
timeout or stall still takes this split path, not a Claude takeover of the
parent.

A card that is already a timeout-split child (its task text includes the
`Split from` / flag `hermes_timeout_split` marker written by
`timeout_split.render_subcard`) does **not** split again if that child itself
times out or stalls. `coder_fallback` falls through to the declared Engine-line
fallback (Claude) so a stuck child is not carved into grandchildren.

Flag: `hermes_timeout_split` in `config/factory-flags.yaml` (default **on**; a missing
key is on). Rollback: set `off` to restore the previous Engine-line Claude coding
fallback. Reuses the sub-card prompt shape from `factory.s0.card_sizing_review` and
`factory.s0.cardsize.estimate` (advisory only on each sub-card). The review call uses native `claude -p` first, then the same secret-file
fallback as intake planning and the code-review route
(`~/.hermes/secrets/claude-token`, or `FACTORY_CLAUDE_TOKEN_FILE`) on an
auth failure only. Set `FACTORY_CLAUDE_AUTH=tokenfile` to reverse that order.
Timeouts and quota errors do not retry. If the review
is still unavailable or has no verdict, the parent is left for needs-action
and no Claude coder is queued.

The host stall/watchdog length (`FACTORY_STALL_MINUTES`, `JOB_LIMIT`) lives in
`~/.hermes/config/factory-stall.env` (see `docs/stall-retry-compaction.md`). Doubling
those values is independent of this fallback change.

- `aborted rc=N (...)`: an abnormal exit, **only if the engine phase ran**. factory-job.sh
  logs `ENGINE START` just before the coder runs; an abort with neither `ENGINE START` nor
  `ENGINE EXIT` in `<card>.rN.log` (e.g. `git worktree add` or `cd "$WT"` failed) is an
  infrastructure failure that agy would hit too, so it is skipped.

`failed engine=claude rc=N` (factory-43a, docs/oom-guard.md) is **not** a failure here: it
is the mid-round mark set after a non-zero `ENGINE EXIT` while tests/review still run.
`classify_failure` ignores it; if the job dies with it set, `fin` rewrites it to
`aborted rc=N` and that is what the fallback sees.

If the round log also matches a quota pattern (`factory/breaker/matchers.py`, e.g. "usage
limit reached"), the reason is tagged `(quota)`.

## Guards (in order)

`coder_fallback.decide()` queues nothing itself. It returns one of `queue`, `needs-action`,
`refused`, `blocked`, `defer` or `skip`:

1. Standing cloud hop: the engine must have `agy` next in the chain (only `claude` does),
   **or** the engine is `agy` (a failed agy round hands r+1 to Claude once per card; a second
   failure after that is reported as needs-action), **or** the task header must declare
   `Engine: <primary> (fallback: <next>).` and the failed round ran on that primary (the factory
   uses `Engine: hermes (fallback: claude).` so an empty or failed Hermes round queues r+1 on Claude,
   within the card cap, instead of leaving a stuck
   `<card>.failed` marker; an explicit `fallback: agy` is honoured as written, including by
   escalation), **or** factory-50 escalation / the OOM path selected a target. A local coder with none of those still `skip`s
   (`no agy fallback after engine … (and no OOM crash)`).
2. The round must have failed (see above). `done …`, `running` and `aborted preflight-refused` are skipped.
   **Report once**: if an `engine_fallback` row for (card, N) already says `needs-action`
   and `<card>.failed` still exists, the decision is `blocked` — no re-probe, no second
   needs-action, no new row. Delete `<card>.failed` to make the next tick re-probe. A prior
   `refused` row stands (skip, no new row) until the task file is modified after it, e.g.
   when a the maintainer override is added.
3. **Round cap**: the next round must be ≤ the task file's `Round cap: N`. The default is 4,
   which matches factory-job.sh's `round -lt 4`.
4. **Class-P guard** (`auto_recovery.agy_allowed`): agy is refused when the task file says
   `Data class: P`, or when the card or worktree matches `class_p` in `config/repos.yaml`,
   unless the task file carries a the maintainer override (see below). In that case a `refused`
   row is logged and nothing else happens. The probe is not even run. The existing
   hermes→strands guard (`auto_recovery.decide` forcing `strands` for class P) uses the
   same function. The card-id match uses the basename of each `class_p` repo as a substring. The public memory-only library (open-sourced 4 Dec 2026) is not in that list, so a factory card whose id happens to mention that library is class O unless its task file says `Data class: P` or its worktree sits under a remaining personal-data path in `config/repos.yaml` (the personal KB directory stays class P).
5. **Engine allowlist**: if the task file has `Engine allowlist: …`, it must contain `agy`.
6. **Kill switch** off (no cloud coder while the kill switch is on).
7. **De-dupe**: never queue round N if any of these exist: an `fj-<card>-r<N>` cron (or an
   `fj-<card>-<engine>-r<N>.sh` script) in `hermes cron list`, a wrapper in `~/.hermes/scripts`,
   `<card>.rN.status`/`.note`, an `auto_retry` row, or a queued `engine_fallback` row. If
   `hermes cron list` fails, the fallback defers (fail closed).
8. **One local agent at a time**: if another factory agent is running, the fallback defers.
   The orchestrator tick retries every 5 minutes. When called from factory-job.sh, the
   job's own process tree and this card are excluded.
9. **agy headless probe** (below). If it fails, nothing is queued, a needs-action
   `agy headless unavailable: <reason>` is reported once, and `<card>.failed` is written
   (the orchestrator then blocks the card without a second "stuck" escalation). A queued
   fallback removes a stale `<card>.failed`.

When every guard passes, it writes the following and creates the usual 1-minute one-shot cron `fj-<card>-r<N>`:

- `~/.hermes/scripts/fj-<card>-agy-r<N>.sh`, which exports `FACTORY_REVIEWER=claude` and runs `factory-job.sh <card> agy <N>`.
- `<card>.rN.note`, which tells agy there may be no review for the failed round.

## Decision log

Each fallback appends one `row_type: "engine_fallback"` row to `state/learn/decisions.jsonl`
(`factory.learn.decisions.DecisionStore`). Like the `reviewer_fallback` rows, these are always
written:

```json
{"row_type": "engine_fallback", "card": "factory-NN", "round": 1, "next_round": 2,
 "from_engine": "claude", "to_engine": "agy", "failure": "empty round (quota)",
 "reason": "claude empty round (quota) -> agy (class O)", "outcome": "queued", "ts": 0}
```

`outcome` is `queued`, `needs-action` (probe or cron create failed) or `refused` (class P).
`to_engine` is empty unless queued.

## Headless probe (`factory/runner/agy_probe.py`)

**Cause of the earlier failures.** The agy review runs failed because headless agy can't
show approval prompts. Every tool call that needs a permission not on the allowlist is
**auto-denied**. Seen in `*.review.md.agy`:

> a tool required the "command" permission that headless mode cannot prompt for, so it was
> auto-denied … (also `read_file`)

The review path runs without `--dangerously-skip-permissions` on purpose (read-only, with
allow rules from `ops/setup/agy-review.sh`). Since factory-62 the **coder** path never passes it
either: it runs in safe agy mode (below), with stdin from `/dev/null` so it never waits on a TTY.
No TCC, keychain or app-permission changes are made or needed.

**The probe** sends no prompt, so it uses no tokens. Total wall time is ≤ 60 s:

1. Check that the binary exists and is executable.
2. Check that `agy --help` lists `--print`, `--mode`, `--sandbox` and `--settings` (the safe build
   flags; factory-62). A permission-skip flag is no longer required, or used.
3. Run `agy models` with stdin=/dev/null. It must exit 0 and print a model list. This proves
   the CLI is signed in and is not blocked on a TTY or an approval prompt. It takes about 2 s.

The output is classified into a reason such as `permission auto-denied in headless mode`,
`not signed in`, `needs a TTY`, `quota/rate limited`, `timed out` or `binary not found`.

Manual check: `~/.venvs/factory/bin/python -m factory.runner.agy_probe` prints `ok` or
`unavailable: <reason>`.

`python -m factory.runner.agy_probe --classify-log <file>` classifies a build round's agy output
with the same patterns (prints e.g. `permission auto-denied in headless mode`, or nothing).

## Safe agy mode (factory-62)

The agy **build** path in `ops/hermes/factory-job.sh` runs the `config/engines.yaml` safe command:

```bash
agy -p "$(cat "$P")" --mode accept-edits --sandbox --settings "$S.agy-settings.json" \
    --output-format json --print-timeout 40m </dev/null 2>&1 | tee "$S.agy.out"; erc=${PIPESTATUS[0]}
```

`tee` streams agy's output into the round log while it runs (so a watchdog kill keeps it) and
into `$S.agy.out` for classification; `erc` is agy's own exit code.

- **Never** on the host: `--dangerously-skip-permissions`, `--yolo` or any other permission-skip flag.
  (factory-67: with `agy_skip_permissions: vm` the skip flag is used only inside the isolated Tart VM,
  after the factory-64 scope gate; otherwise this safe command runs. See `docs/agy-skip-permissions-vm.md`.)
  `tests/test_agy_safe_mode.py` greps every agy invocation under `ops/` and `scripts/`, and
  `config/engines.yaml`, and fails on one. The S4 adapter (`factory/engine/antigravity.py`)
  refuses a skip flag even with `--sandbox`.
- `--settings` is a per-session file, written by `python -m factory.runner.agy_safe settings
  --worktree "$WT" --python "$PY" --out "$S.agy-settings.json"`. agy uses it "for this session
  only, never saved", so `~/.gemini/antigravity-cli/settings.json` is never edited. If the file
  can't be written, agy is not started (`AGY SAFE SETTINGS FAILED`, engine rc 2; the usual empty
  round / needs-action path follows). The file lives in `$J`, outside the worktree, so agy's
  `write_file(<worktree>)` rule can't rewrite its own allowlist. The S4 adapter
  (`antigravity.py`) likewise writes it to a fresh temp dir, not `<worktree>/.factory`.
- **Allow**: `read_file(<worktree>)`, `write_file(<worktree>)`, the exact test command
  `PYTHONDONTWRITEBYTECODE=1 $PY -m pytest -q -p no:cacheprovider tests`, and
  `git status|diff|log|show|add|commit` (with arguments).
- **Deny**: `git push|checkout|switch|reset|rebase|clean|remote|fetch|pull|worktree|config|branch -D`,
  `rm`, `sudo`, network tools (`curl wget ssh scp sftp rsync nc ncat telnet ftp gh`), other
  agents/installers (`hermes claude agy pip install npm brew launchctl osascript`), every MCP tool,
  writes under `~/.hermes`, `~/.gemini`, `~/.claude`, `~/.ssh`, and reads of `~/.hermes/secrets`
  and `~/.ssh`.
- Anything else is auto-denied by headless agy. After the round, `$S.agy.out` is classified;
  `permission auto-denied` is logged as `AGY BUILD: …` and reported once as needs-action
  (`r<N> engine=agy safe mode: permission auto-denied …`) so a too-tight allowlist is visible
  rather than looking like a lazy empty round.
- **Unverified rule format (soak item).** The rule syntax (`read_file(<path>)`, `command(git status:*)`,
  `mcp(*)`, `trustedWorkspaces`) follows the review-path rules in `ops/setup/agy-review.sh` and
  docs, but has not been checked against agy 1.5.9's real `--settings` schema (the card forbids
  live calls). If it is wrong, the first live round will most likely auto-deny everything; that
  surfaces as the needs-action above, not as silent damage. Check the first live round's
  `$S.agy.out` before trusting the allowlist.
- The prompt still tells the coder to run the test command and commit; the job also auto-commits
  leftover edits, so a denied `git commit` loses nothing.

Rollback: there is no flag; revert the factory-job.sh agy branch (the old command is in git
history). Do not restore the skip flag without the maintainer's explicit approval.

## Per-card override (task file)

Class O cards need nothing. Claude coding, and therefore the agy fallback, is already allowed.

For a card marked `Data class: P` where the maintainer explicitly allows cloud coding, add this line
to the **task file header** (first 30 lines of `~/.hermes/handoffs/tasks/<card>.md`):

```
Cloud coding override: the maintainer 2026-10-31 (why: synthetic fixtures only, no personal data)
```

- It must name the maintainer (`Cloud coding override: the maintainer …` or `… approved by the maintainer …`). Lines
  naming anyone else are ignored.
- Only the task file counts. Notes, reviews and prompts are never read for overrides.
- Make sure `Engine allowlist:` includes `agy` if the card has an allowlist.
- The override doesn't bypass the S0 preflight. Worktrees inside a `class_p` repo/path in
  `config/repos.yaml` are still refused for every non-local engine by
  `factory.runner.hooks preflight`.

## Where it runs

- **`ops/hermes/factory-job.sh`**, through the `coder_fallback` shell function. It runs at
  most once per job, and only for `engine=claude` in build mode:
  - EMPTY ROUND path: if a fallback is queued, the "no next round queued" needs-action is
    not sent.
  - `fin` trap: covers the stall watchdog, the watchdog timeout and abnormal exits.
- **Orchestrator tick** (`factory/kanban/orchestrator.py`): for a card whose latest round
  failed on claude, has no next round queued and is not already blocked. This covers deferrals and jobs killed
  before `fin` ran. If round N+1 is already queued, the tick leaves the card alone instead
  of blocking it.

The `antigravity` flag (S4 adapter `factory/engine/antigravity.py`) is untouched and stays
`off`. The fallback uses factory-job.sh's existing `agy` engine path, like cards that
allowlist agy today. No factory flag changes.

## Deployment

The repo is the source of truth. Never edit `~/.hermes/scripts` by hand (docs/ops.md §6).
After this card merges to `main`, run:

```bash
ops/install.sh --dry-run   # review the factory-job.sh diff
ops/install.sh             # copies ops/hermes/factory-job.sh -> ~/.hermes/scripts/factory-job.sh (backs up the old copy)
                           # (factory-62: also ops/hermes/factory-wait-for-idle-then.sh -> ~/.hermes/bin/)
```

The Python modules run from the card worktree (factory-job.sh) or the main checkout
(orchestrator), so they need no separate install.

## Tests

`tests/test_agy_fallback.py` stubs every external command: no real agy, claude or hermes is
run, and `tests/conftest.py` also stubs `agy_probe.probe`. It covers:

- chain order
- each failure kind and quota tagging
- round cap and allowlist
- class-P refusal (task file and repos.yaml) and the override, including that it must name the maintainer
- probe failure → no route plus needs-action
- no duplicate cron, including a second hook call and the next tick
- one-agent deferral, kill switch and fail-closed cron list
- CLI end to end and orchestrator tick
- probe classification and its ≤ 60 s budget
- factory-job.sh wiring (agy line has the safe flags and no skip flag)

`tests/test_agy_safe_mode.py` (factory-62) runs the factory-job.sh agy branch against a fake agy
that records argv and stdin, checks the settings allowlist, the skip-flag grep and the probe's
safe-flag check and `--classify-log`.

## Claude quota window (factory-85)

The fallback above reacts after a Claude call has already failed. The quota window tells
every job in advance that Claude's subscription quota is out until a given time. Until then,
jobs make no Claude calls. They wait until the window ends, unless `escalation_engine` is
`agy` and the card is class O with agy allowlisted, in which case they use agy.

**State file:** `$HERMES_HOME/state/engines/claude-quota.json` (`HERMES_HOME` defaults to
`~/.hermes`):

```json
{"status": "exhausted", "until": "2026-11-21T23:00:00-08:00", "source": "operator", "reason": "...", "set_at": "..."}
```

The file lives under the Hermes home, not the repo. factory-job.sh sets `FACTORY_DATA_ROOT`
to each card's worktree, so a repo-relative file would be per-card, and the operator CLI
would write a file no job reads. One file is shared by the CLI, every job and the merge gate.
`FACTORY_CLAUDE_QUOTA_FILE` overrides the path (tests only).

**Operator CLI** (`factory/runner/engine_quota.py`; run from the main checkout):

```bash
python -m factory.runner.engine_quota set-exhausted --until 23:00   # also 11pm, +90m, or ISO (naive = PT)
python -m factory.runner.engine_quota status                        # active / probe_pending / re-reviews queued
python -m factory.runner.engine_quota clear                         # Claude is back now
```

`HH:MM` means the next such time in Pacific time, so `23:00` set after 23:00 means
tomorrow. A time that is not in the future, an unknown format or a bad command exits 2 and
writes nothing.

**Detection.** After every `claude -p` call, `quota_observe` checks the output. That covers
each review call, the Claude re-review, and a claude build round. For a build only the last
15 non-empty lines before `ENGINE EXIT` count (the CLI's usage-limit error is its final
output), so a failed build that merely discussed rate limits earlier does not open a window.
A review call whose first attempt hits the quota gets **no** token-file retry: it is the same
account and the same quota, so the retry would only waste a second call.
- A **failed** call whose output matches a usage or rate-limit signature opens the window,
  with `source=detected`. Signatures are `factory/breaker/matchers.py` `QUOTA_PATTERNS` plus
  Claude Code's "you've hit your limit", "limit will reset" and "weekly limit reached".
- `until` is the reset time parsed from the message when there is one: `resets 11pm
  (America/Los_Angeles)`, `reset at 11:30pm`, `resets Nov 24, 9am`, `limit reached|<epoch>`,
  `reset: <ISO>` or `retry-after: N`. Otherwise it is now + 1 h. A later window that is
  already set is never shortened.
- Auth failures (`not logged in`, `invalid api key`) are **not** quota.
- A call that succeeded (a `VERDICT:` line for a review, rc 0 for a build) is never treated
  as quota, even if its text mentions rate limits.

**Expiry and re-probe.** Once `until` has passed, the window is over by itself, with no
cron and no file edit, and the next job uses Claude again. That first call is the cheap,
single re-probe:
- If it succeeds, the file is set to `available` (`source=claude-success`).
- If it hits the limit again, a new window opens (parsed reset, else +1 h).
- A malformed file counts as available (fails open to the pre-85 behaviour).

**While the window is active** (`quota_route`, decision rows in `state/learn/decisions.jsonl`):

Whether a live job may start agy during the window is `engine_quota.may_swap_to_agy`:
`escalation_engine` must be `agy`, the card must be class O **and**, if its task file has an
`Engine allowlist:`, that list must contain `agy`. `agy_refused` still covers only the
class/allowlist half (used by historical merge-ok). When `may_swap_to_agy` refuses (the
default, because the flag is `claude`), the card waits; no agy, no Claude call. The
decision row's reason names the refusal (for example `escalation_engine is not agy` or
`agy not in Engine allowlist`).

| step | opted in (`escalation_engine: agy`), class O, agy allowed | otherwise (default: flag is not `agy`; or class P — task file or `config/repos.yaml`, a missing task file counts as P; or an allowlist without agy) |
|---|---|---|
| review (`FACTORY_REVIEWER=claude`) | agy reviews with the same read-only prompt, with no permission-skip flag. There is no Claude call and no Claude fallback. Row: `reviewer_fallback`. | No agy and no Claude call. The status gets `hold=claude-quota` (route `claude-quota-wait`), and a needs-action asks for the review to be re-run after the reset. Row: `reviewer_fallback` with an empty `to_reviewer`. |
| build round queued on claude | `ENGINE FALLBACK: claude -> agy`; agy runs in factory-62 safe mode. Row: `engine_fallback`. | Not started: `aborted preflight-refused claude-quota-wait`, plus a needs-action. |
| fix/escalation round that would be claude | The wrapper is written for agy (`fj-<card>-agy-rN.sh`, reviewer still claude). Row: `engine_fallback`. | Nothing queued; needs-action "card waits (escalation_engine is not agy, class P, or agy not in its Engine allowlist)". |

If agy gives no verdict during the window, the round HOLDs (`hold=claude-quota`) and no fix
round is queued.

**Merging agy approvals (class O, agy allowlisted).** During the window, an agy verdict stands under
`review_route=hermes-cron-agy-quota-window`. The review file and the PR comment say
**"reviewed by agy (Claude quota out)"**.

This is the only exception to the factory-71 rule "nothing merges without a Claude APPROVE".
`factory-review-merge-gate.sh` lets the route through, and `factory-merge-pr.sh` re-checks
it with `engine_quota merge-ok`. All of these must hold:
- route `hermes-cron-agy-quota-window` and `verdict=APPROVE`
- the card is class O, and its `Engine allowlist:` (if any) contains agy
- the review file carries the marker

The exception applies only when the window was active **before** the review started. If
Claude fails during a review (the reactive Addendum 3 path), the window is recorded for
later rounds, but that round's agy APPROVE stays advisory and HOLDs as before.

**Claude re-review after the window.** Each agy APPROVE given during the window is queued
in `$HERMES_HOME/state/engines/claude-rereview.jsonl`, de-duplicated per (card, round).

At the end of every job, `quota_rereview_kick` starts
`engine_quota rereview run` in the background (log `jobs/<card>.rN.claude-rereview.log` of the job that started it).
The 5-minute `factory-status-reaper` cron does the same whenever the queue has a pending entry
(log `jobs/claude-rereview.log`), so the queue drains after the window even if no job ends. The reaper
detaches the drain with a synchronous perl fork/`setsid`/fork (factory-107), not `nohup`. macOS `nohup`
exits "can't detach from console" before exec when there is no console session (e.g. under `tart exec`),
and an un-setsid'd child dies when the caller's process group is torn down. It does
nothing while the window is active and keeps a single runner with a lock. For each pending
entry, at most 3 per run, it:
- saves `gh pr diff` to `jobs/<card>.rN.claude-rereview.diff`;
- runs a **read-only** `claude -p` (Read/Grep/Glob and git show/log/diff only; Edit/Write,
  commit, push and rm denied) and saves the output to `jobs/<card>.rN.claude-rereview.md`;
- posts the findings as a PR comment;
- if any finding is **BLOCKING**, writes the fix card `tasks/<card>-rereview-fix.md` (never
  overwritten) and sends a needs-action to queue it. The fix card copies the original card's
  Repo, Data class, Engine allowlist, Reviewer and Builder, so it never gets a wider engine set
  (original missing: `Engine allowlist: claude, strands`).

A usage-limit error stops the drain, leaves the entries pending and opens a new window.
`rereview list` shows the queue. You can also start a drain by hand with
`rereview run`.

**Tonight (21 Nov 2026).** After installing while idle, run `status`. If Claude is still out,
run `set-exhausted --until 23:00`. The window then ends at 23:00 PT, and the first job after
that re-probes Claude.

**Tests:** `tests/test_engine_quota.py` (detection and parsing, expiry and clear-on-success,
CLI, class P and allowlist waiting, reviewer and builder swap against the real factory-job.sh code, the
merge-gate exception, the re-review queue, the reaper drain, the no-retry-on-quota review path).

## Claude builder token-file fallback (2026-11-22, approved by the maintainer)

Background factory jobs cannot refresh the keychain OAuth session, so a Claude build can fail at once with an
auth error ("OAuth token has expired", "not logged in", "/login", "invalid api key", "failed to authenticate").
By default `factory-job.sh` tries native login first, then retries the build once, through the same scoped
launcher, with `CLAUDE_CODE_OAUTH_TOKEN` read from `~/.hermes/secrets/claude-token` (override:
`FACTORY_CLAUDE_TOKEN_FILE`), the file the Claude reviewer already falls back to
(`review_route=hermes-cron-claude-tokenfile-fallback`). Set `FACTORY_CLAUDE_AUTH=tokenfile` (typically in
`~/.hermes/config/factory-stall.env`) to use the token file first and native login only if that call fails
with an auth error. The log gets one `BUILDER FALLBACK:` or `BUILDER AUTH:` line; the token itself only goes
into the child environment (`scope.py` keeps it for claude only) and is never echoed or written. No retry when the build succeeded, the engine is not claude, the
token file is missing or blank, or the auth text appears only before the last `ENGINE START` of the round.
The match is limited to Claude's auth errors; a bare mention of OAuth in build output does not trigger it.
Note: while the retry runs, commands the builder starts inside its Claude session can read the token from
their environment (the same exposure as the reviewer fallback and `ANTHROPIC_API_KEY`), so it is used only
for the one retry after an auth failure.
Tests: `tests/test_builder_tokenfile_fallback.py`.
