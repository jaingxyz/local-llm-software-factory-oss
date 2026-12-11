# Multi-repo factory support (partly implemented)

**Status:** partly implemented. The target config and resolver exist
(`config/targets.yaml`, `python -m factory.targets resolve <Repo: value>`), and
`factory-job.sh` builds any listed target; unlisted repos are still refused (see
"Implemented so far" below). Not live on the host until the job script is reinstalled.

**Author:** factory-120 card (hermes + claude review)
**Date:** 2026-11-30

## Problem

`factory-job.sh` is hard-wired to a single repo (`local-llm-software-factory`).
Worktree paths, the GitHub push guard (`gh api repos/jaingxyz/local-llm-software-factory`),
and the base branch reference are all tied to this repo.

A card whose `Repo:` header names a different repository (e.g. `sample-app-app`)
is now refused early with `needs-action` (factory-120). This card documents what a future
multi-repo mode would look like.

## Proposal

### 1. Config: repo allow-list in `config/repos.yaml`

Each target repo would have its own entry:

```yaml
targets:
  local-llm-software-factory:
    path: ~/code/local-llm-software-factory
    gh_org: jaingxyz
    gh_name: local-llm-software-factory
    visibility_check: true
  sample-app-app:
    path: ~/code/sample-app-app
    gh_org: jaingxyz
    gh_name: sample-app-app
    visibility_check: true
  # ... more repos
```

The factory would look up the card's `Repo:` line (parsed via the same
`^Repo:[[:space:]]+[A-Za-z0-9_.-]+` regex used by factory-job.sh) against
the target config.  Accepted slug forms: a bare repo name (e.g.
`local-llm-software-factory`) or an `owner/repo-name` form (e.g.
`jaingxyz/local-llm-software-factory`).  A slug that does not match a
configured target is refused (current behaviour: all foreign slugs are
refused; this section documents the future path).

### 2. Per-repo checkout path

Worktrees would be created under a per-repo directory:

```
~/code/factory-wt/<target-repo>/<card>
```

Instead of the current flat structure:

```
~/code/factory-wt/<card>
```

The factory-job would resolve the worktree path from the target config.

### 3. Per-repo visibility check on the target slug

The GitHub visibility check (`gh api repos/<org>/<name> --jq .visibility`) would
use the target repo's org and name from config, not a hard-coded name. A public
target repo would still be refused (push guard: `not private` → `needs-action`).

Done in the merge gate: `ops/hermes/factory-merge-pr.sh` runs this check on the
slug resolved from the card's `Repo:` line (the factory slug when the line is
missing or names the factory repo). Anything but `private` fails the merge before
any `gh pr` call. For the factory repo the call and refusal text are unchanged.
Before the visibility check, a non-default target whose entry in `config/targets.yaml`
has `push_forbidden: true` also fails the merge. The key is optional: a missing key
means not forbidden, and no target sets it today.

### 4. Per-repo test command

Each target could define its own test command or test file list:

```yaml
targets:
  local-llm-software-factory:
    test_command: "pytest -q tests ."
  sample-app-app:
    test_command: "pytest -q tests/ integration/"
```

### 5. Never push to a target's main

The factory never pushes directly to a target repo's `main`, and never force-pushes,
for any target. It pushes only the card branch `card/<card>` to the target and opens a PR
against the target's base branch, which comes from config and defaults to `main`. That
change reaches `main` only through the target's merge gate (Claude approval and that
repo's test command). The `main`/force-push refusals in the push step are checked
against the target slug, not this repo's name.

**Target merge gate (implemented in `ops/hermes/factory-merge-pr.sh`).** For a card whose
`Repo:` line resolves to a non-default target, the pre-merge check runs in the target
checkout: it fetches the target's base and `pull/<n>/head` (into `refs/factory/pr-<n>`,
which must equal the PR's head commit), fast-forwards the local base with `--ff-only`,
merges the PR head onto `origin/<base>` in a temporary worktree and runs the target's
`test_command` from `config/targets.yaml` there. Any failure refuses the merge before
`gh pr merge`. After the merge, the target's local base branch is fetched and
fast-forwarded only (`git merge --ff-only` or `git fetch origin <base>:<base>`); a diverged
or dirty base fails the run and is left as it was (no reset, no force). The factory repo
keeps its existing pytest gate and its existing post-merge fast-forward.

**Review merge gate (implemented in `ops/hermes/factory-review-merge-gate.sh`).** The
post-round gate resolves the card's `Repo:` line through the same resolver. For a
non-default target it adds `--repo <slug>` to every `gh pr` lookup and review-state query,
pushes the card branch from the target's card worktree (`worktree_dir`), and passes the
slug to `factory-merge-pr.sh` as `FACTORY_TARGET_REPO`. A `Repo:` value that does not
resolve stops the gate before any `gh` call. Cards for the factory repo make the same
calls as before.

Adding or changing a target is a normal factory card that edits `config/repos.yaml`
in this repo (reviewed, merged through this repo's gate). Targets are never added
by hand on the host.

## Open questions

- Who owns which target repos? (Currently, the factory owner owns all.)
- Should cards specify `Repo: target-name` (current behavior: refuse foreign) or
  should the factory auto-detect the repo? (Auto-detect is fragile; explicit is better.)
- How does the Kanban board handle cards targeting different repos?
- What happens to the learning loop when cards from different repos mix?

## Decision (factory-120)

For now, the factory targets only `local-llm-software-factory`. Foreign repo cards are
refused early with `needs-action`. This design note exists for the future owner who
wants to implement multi-repo support.

## Implemented so far: target config and resolver

`config/targets.yaml` lists the allowed targets (`local-llm-software-factory`, the
default, and `plumerize`) with a checkout path, GitHub slug, base branch and test
command, plus `worktree_root`. It is separate from `config/repos.yaml`.

`python -m factory.targets resolve <value> [--card <card>]` accepts a bare target
name or `owner/name`, strips a trailing dot (a `Repo:` header ending in a period),
and refuses anything not listed or with an owner other than the configured one
(exit 2, `refused:` on stderr). On success it prints `path`, `gh`, `base`,
`test_command` and `worktree_dir`. The default target keeps the flat
`~/code/factory-wt/<card>` worktree; other targets use
`~/code/factory-wt/<target>/<card>`.

## Auto-delete merged branches (best-effort)

Adding a target (editing `config/targets.yaml`) needs no manual GitHub setting. On first use, each job (`factory-job.sh`, at job start) runs `python -m factory.targets_repo_settings ensure --slug <card's repo> --apply`, and after a successful merge `factory-merge-pr.sh` runs the same check again. For each resolved target slug it PATCHes only `delete_branch_on_merge=true` when the factory has admin rights on a repo owned by `jaingxyz` (case-insensitive; never a fork's parent or source repo); anything else is logged and skipped. The pass is best-effort (never fails the merge) and logs every decision to `jobs/target-repo-settings.jsonl` in the jobs dir that is passed in; the module creates that file at runtime and it is not committed.

## Auto-delete-merged-branches setting (weekly)

`python -m factory.targets_repo_settings ensure` (CLI: `ensure [--slug X | --default] [--apply]`) reads each target repo's `delete_branch_on_merge` setting, and with `--apply` PATCHes `delete_branch_on_merge=true` (only that field, never `visibility`/`private`). The weekly maintenance pass (`factory/maintenance/weekly.py`, `run_pass`) calls it after housekeeping, reporting one `target-repo-settings: <slug> <decision> (<reason>)` line per slug and appending any exception to the report errors so the pass never aborts. The collector gathers slugs from `config/targets.yaml` plus distinct `Repo:` lines in `tasks/*.md`, resolves each via `factory.targets.resolve`, dedupes and logs/skips unresolvable values. Ownership guard: only act when `permissions.admin` is true and the owner is `jaingxyz` (case-insensitive); never follow a fork's parent/source repo. Fails closed (gh missing/unauthenticated/network error/bad JSON): skip, log, exit 0. Decisions are appended to `jobs/target-repo-settings.jsonl` in the jobs dir passed in.

## Implemented so far: factory-job.sh uses the resolver

The target-repo guard in `ops/hermes/factory-job.sh` keeps the old fast path: no
`Repo:` line, `local-llm-software-factory` or `jaingxyz/local-llm-software-factory`
behave exactly as before (no resolver call). Any other value is resolved against
`config/targets.yaml` of the installed checkout; an unlisted value (or a wrong owner,
or an incomplete entry) still ends with the `foreign-repo` needs-action before any
worktree, engine, git or gh step. For a listed non-default target the job:

- fetches the target base in the target checkout and adds the worktree there
  (`<worktree_root>/<target>/<card>`, branch `card/<card>`);
- runs the target's `test_command` (full mode, same no-network sandboxed test step)
  and skips the factory docs-drift gate, which only checks this repo's docs;
- keeps the private-visibility push guard, now on the resolved slug
  (`gh api repos/<slug> --jq .visibility`; anything not private is refused), and
  also refuses to push unless the worktree's `origin` is that slug (never an upstream);
- pushes only `card/<card>` and opens or reuses the PR on the slug against the target base.

The installed factory checkout stays `$R` for every helper, kanban and state. The cron
wrappers still export the flat worktree path, which the job's own check accepts for a
listed non-default target before it re-exports `FACTORY_WORKTREE` as the nested path.

The per-card scope sandbox (`factory/runner/scope.py`) gets `--target <name>` and
`--git-repo <target checkout>` from every engine launch and job step (tests, docs,
reviewer tests) for such a card. Its canonical worktree check then expects
`~/code/factory-wt/<target>/<card>` instead of the flat path, and the engine's read
and git-write permissions (objects, the `card/<card>` ref, the worktree admin dir)
come from the target checkout's `.git` instead of the factory repo's. Cards for this
repo pass neither flag, so their launches are unchanged.

Merge-pending for a target card: the orchestrator checks the merge in the target
checkout's `origin/<base>` (or GitHub's merged PR state) and writes `jobs/<card>.merged`
/ `tasks/<card>.done` itself, so a target card no longer waits forever at the head of
the queue (see "Merge-pending handling" in `review-and-merge.md`). The metrics
collector counts such a card's merge from its `.merged` marker, with commit time and
line counts from the target checkout and PR links to the target repo.

Known gaps: helpers that read `config/factory-flags.yaml` from the worktree see none
in a foreign repo; a test command that needs the network (for example `npm ci`)
fails inside the no-network test sandbox (fixed for Plumerize: the job runs the target's `setup_command` (or `npm ci` detected from `package-lock.json`) unsandboxed before the engine, so the builder has `node_modules`, and again, forced, right before the test step (`factory/runner/target_setup.py`), with npm's cache at `~/.hermes/npm-cache`, and the target `test_command` skips `npm ci` when `node_modules` is already installed); and the sandbox only accepts the nested
path under `~/code/factory-wt`, so a non-default `worktree_root` is refused by the
scope check (safe, but not buildable) until the sandbox reads that root too.
