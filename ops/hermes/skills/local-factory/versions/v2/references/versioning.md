# Skill versioning, promote, and rollback

Read this when drafting, reviewing, promoting, or rolling back this
skill, or when checking which version is loaded.

## Layout

The skill follows the Agent Skills format (`SKILL.md` plus `references/`
and `scripts/`) and is versioned in place:

- `versions/vN/SKILL.md` and `versions/vN/references/` (and `scripts/`)
  are a complete snapshot of version N.
- `CURRENT` is a manifest file whose contents are the loaded version
  name (`v1`, `v2`, …). A `current` symlink is not used, because macOS
  volumes are often case-insensitive.
- `CHANGELOG.md` records every promotion and rollback.
- The last N versions are kept; the previous version is never deleted.

Install copies this tree to `~/.hermes/skills/local-factory` and
`~/.hermes/profiles/factory-builder/skills/local-factory`. It never
overwrites `~/.hermes/config.yaml`.

## What a candidate may change

Only the Learned section in `SKILL.md` may change. Core rules are
protected; a candidate that alters them is rejected. Bundled
`references/` and `scripts/` are snapshotted into each new version and
are not part of the Learned draft.

A reviewed source PR (not the auto-promote loop) may ship a new packaged
baseline (`vN`) that updates Core. After that lands, auto-promote
candidates are linted against the new Core.

## Auto-promote path

After a card finishes, the learning loop may draft `vN+1`. The draft is
queued and reviewed in a detached `process-pending` process, not inside
postflight. Auto-promote happens only after all of:

1. Lint and structural tests (protected core unchanged, required
   sections present, Agent Skills frontmatter valid).
2. A Claude review on the existing $0 path
   (`hermes-cron-claude-native`, then
   `hermes-cron-claude-tokenfile-fallback`).
3. A metrics gate: over the next K cards (default 3) run with the
   candidate, first-round approval rate and rounds per card are no
   worse than the current version. Per-round model and version records
   are used when those fields exist and skipped when they do not.

`CURRENT` stays on the baseline during the canary. The loaded
`SKILL.md` holds the candidate so the trial cards run on it. After
promotion, the next K finished cards are watched; a metrics regression
rolls back automatically. Every promotion and rollback is logged at
`state/learn/local-factory-skill/log.jsonl`.

## Flag

`local_factory_skill_promote` defaults to on. Set it to off to disable
drafting, canary, promote, and automatic rollback. Operator rollback
still works when the flag is off.

## Commands

```bash
python -m factory.learn.local_factory_skill status
python -m factory.learn.local_factory_skill rollback        # previous version
python -m factory.learn.local_factory_skill rollback v1     # a named version
```

Wrappers in this skill: `scripts/status` and `scripts/rollback`. They
resolve the factory checkout (`FACTORY_ROOT`, a walk up from the script,
or `~/code/local-llm-software-factory`) and the factory Python
(`FACTORY_PYTHON` or `~/.venvs/factory/bin/python`). They do not call
system `python3`.
