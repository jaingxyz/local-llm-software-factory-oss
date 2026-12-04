# Multi-repo factory support (proposed)

**Status:** proposed — needs owner approval. Not implemented.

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
