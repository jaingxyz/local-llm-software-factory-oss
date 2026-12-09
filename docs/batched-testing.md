# Batched testing (factory-81)

The full suite (~3,650 tests, 4.5–5.5 min) used to run up to three times per round: the job's test step,
the Claude reviewer's rerun, and the merge gate. Testing is now tiered.

| Tier | Where | What runs |
|---|---|---|
| Per round | `ops/hermes/factory-job.sh` test step | Only the test files the branch diff affects, or the full suite on any fallback trigger |
| Review | Claude reviewer prompt | No suite run. Claude reads the job's test log and may run targeted test files |
| Merge | `ops/hermes/factory-merge-pr.sh` | Unchanged: the full suite on `origin/$B` + PR head (a red run blocks the merge), then again on `$B` after merge |

## Per-round selection

`python -m factory.runner.test_batching select --worktree WT --base BASE --list-out FILE`
(`factory/runner/test_batching.py`). The job runs it from the installed checkout `$R`
(`PYTHONPATH=$R`, `PYTHONSAFEPATH=1`), so no worktree code runs outside the sandbox. It only reads
files: git, `ast` and text search.

Changed files are `git diff --name-only --no-renames $base` (committed and uncommitted) plus
untracked files. Each one maps to test files:

- a changed `tests/**/test_*.py` selects itself (deleted test files are dropped);
- a changed Python module (`factory/x/y.py` -> `factory.x.y`, any package directory) selects every test
  that imports it or names it (`import`, `from factory.x import y`, relative imports, `-m factory.x.y`,
  monkeypatch strings), directly or through other modules (reverse-import BFS). Importing `a.b.c` also
  runs `a/__init__` and `a/b/__init__`, so a change to a package `__init__.py` reaches every importer;
- any changed file selects tests that name its basename, its directory as a path (`ops/hermes/`), or its
  directory as quoted parts in a test that globs or walks directories;
- docs (factory-108, `is_doc`): `docs/**`, and `*.md`, `*.rst` and image files outside the code dirs
  (`factory/ ops/ tests/ controller/ config/ scripts/ deploy/ bench/`), select the fixed docs check set
  (`tests/test_docs_drift.py`, `tests/test_docs_flags_table_drift.py`) plus tests that name the file's
  basename. They don't match on the directory, because `docs/` appears in hundreds of tests. Docs never
  force the full suite, and a docs-only diff is not subject to the 40 % cap (stdout `affected … docs only`).
  A `*.md` inside a code dir is mapped like any other file, plus the docs check set.

**Junk files** (factory-108, `junk_reason`) are checked before anything else. These are names starting with `-` (`-cf`
from a mistyped `tar`), debug scratch (`.f*dbg`, `.repro_*.py`, `tests/test_zz_repro_*.py`), editor and backup
files (`*.bak*`, `*.orig`, `*.moved-*`, `*~`, `*.rej`, `*.swp`, `.DS_Store`, `#…#`), and archives or binaries
(NUL bytes) at the repo root. A junk file still on disk is a finding, not an unmappable file. The selection adds
`tests/test_no_junk_files.py`, which fails and names each junk file, and the reason starts with
`junk: <file> (<why>), … - remove them`. So a junk-only diff goes red in seconds (`affected 1 …`) instead of
running the full suite, and the existing red-tests path sends the round back. Junk with mapped code runs the
code's tests plus the guard. Junk with an unmappable or runner file still runs the full suite, which includes
the guard. Deleting a junk file is not a finding. The guard also runs in the merge gate's full suite, and
`.gitignore` keeps these names out of the job's `git add -A` in the first place. The job script needs no change,
because the output format (`affected`/`full`) is the same.

**Full-suite fallback** (stdout `full <reason>`), on any one of:

- the diff touches a `conftest.py`, a non-test file under `tests/` (fixtures, helpers, `__init__.py`),
  `pyproject.toml`, `setup.cfg`, `setup.py`, `pytest.ini`, `tox.ini` or `requirements*.txt`;
- the diff touches the runner: `factory/runner/`, `ops/lib/`, or `ops/hermes/factory-job.sh`,
  `factory-run-round.sh`, `factory-merge-pr.sh`, `factory-detach.sh`, `factory-review-merge-gate.sh`;
- the mapping is unsure: a changed code module or non-doc file that no test reaches, no changed files, git failure,
  or a selected path that is not an existing `tests/…test_*.py`;
- the selected test functions are more than 40 % of the suite (`MAX_FRACTION`);
- the mapper is missing (e.g. `$R` predates factory-81) or crashes: the job treats any non-`affected`
  output as full.

With `affected`, the job runs `pytest -q -p no:cacheprovider <files…>` through the same sandboxed
`scoped_step tests` as before and writes the file list to `<card>.r<N>.tests.affected`. The round log
line is `TESTS rc=N mode=affected|full <secs>s <pytest summary>`; `<card>.r<N>.tests.log` starts with
`=== TESTS … mode=… (<mapper output>)`. The rc feeds `trc` exactly as before (docs drift folds in,
push/PR/approval need `trc=0`).

## Reviewer

`TESTCMD` no longer ends in `tests`; the prompt tells Claude not to rerun the suite, gives it the mode,
rc, seconds, the test log and the affected list, and allows targeted runs:
`<scope.py exec … --step review-tests …> env PYTHONDONTWRITEBYTECODE=1 $PY -m pytest -q -p no:cacheprovider tests/test_x.py`.
The allowlist is a prefix rule (`Bash($TESTCMD:*)`), so "no full run" is a prompt rule, not a hard block.

## Merge gate

`factory-merge-pr.sh` is not changed by factory-81: the pre-merge full suite on `origin/$B` merged with
the PR head is still the hard gate. A regression the batched step missed is caught there and fails the
merge, which goes back to the card as before.

Test once (factory-171, `docs/design/review-and-merge.md` "Test once"): the full suite runs once per
merge. The pre-merge pass records the tested base SHA, PR head and tree hash; after `gh pr merge` the
post-merge run on `$B` is skipped, with the log line
`post-merge suite skipped: identical to pre-merge tested tree`, when the merged tip's first parent, second
parent and tree match that record. If another PR landed in between (base moved) or the tree differs, the
post-merge suite runs as before, with the flake retry and a `health_watch --record-failure` on failure.
The rule is the same for every target in `config/targets.yaml`: a non-default target's own
`test_command` runs before the merge and, only when the tree changed, once more after it.

## Telemetry

Round-telemetry rows (`$HERMES_HOME/state/round-telemetry.jsonl`, docs/self-tuning.md) gain
`tests_mode` (`affected`/`full`), `tests_s` (wall seconds of the test step) and `tests_count` (tests in the
pytest summary). They are null when the round never reached the test step. The metrics dashboard
(docs/factory-metrics-dashboard.md) can compare per-round test seconds before/after from these rows.

## Expected effect

Replaying the last 15 merged cards' diffs through the mapper (21 Nov 2026) gives `full` for all of them:
most touched the runner, test fixtures or `conftest.py`, and the rest reach hub modules (`factory.flags`,
`factory.kb`, `factory.runner.hooks`) imported by most tests, which puts them over 40 %. So the main
per-round saving today is the reviewer no longer rerunning the suite (one full run per round instead of
two); `affected` rounds add to that for cards that stay out of the runner and the hubs.

## pytest-xdist

Not adopted in this card. `pytest-xdist` is not in `requirements.txt` or `~/.venvs/factory`, and the
suite has not been audited for parallel safety (many tests start subprocesses, use the real repo's
`ops/` scripts, or share temp `HOME` / `HERMES_HOME` layouts). Adding it needs that audit, an install
into `~/.venvs/factory` with a backup, and a worker cap (e.g. `-n 4`) behind the memory gate.

## Skill

`ops/hermes/apply-skill-batched-testing.py [--dry-run]` appends these rules to the host
software-factory-ops skill and a lesson to its lessons-learned file, backing both up to
`~/.hermes/backups/` first. Run it by hand once the factory is idle.
