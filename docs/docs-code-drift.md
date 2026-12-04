# Docs↔Code Drift Gate (factory-55b)

A read-only, deterministic check that the high-signal design docs still match the code. There is no prose linter, no LLM judge, and no cloud. It follows the same shape as `ops/hermes/model-drift-check.sh` / `python -m factory.model.cli check-hermes`.

## When it runs

- **Every card round**: `ops/hermes/factory-job.sh` runs it right after the pytest suite and writes `<card>.r<N>.docs-drift.log`. A non-zero exit is folded into the round's tests rc (`trc`), so the round fails closed, the same way a red pytest run does: no push or PR merge, the reviewer sees `tests rc=2`, and a fix round is queued.
- **Locally**: `tests/test_docs_drift.py` runs the same checks against the real repo, so `pytest -q` catches drift too.
- **By hand**:

```bash
python -m factory.docs.cli check      # or: ops/hermes/docs-drift-check.sh
```

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | OK, no material drift |
| 1 | Usage error (unknown subcommand, factory python not found) |
| 2 | Material drift, or a required file is missing. Each finding is printed to stderr as a `DRIFT:` line |

## What it checks (`factory/docs/drift.py`)

**(a) Flags.** `config/factory-flags.yaml` vs the table in `docs/design/flags-and-kill-switch.md`:

- Every YAML flag has a row.
- Every row names a YAML flag.
- The row's *Allowed values* equal `FLAG_ALLOWED[flag]`. Trailing annotations such as `(legacy: …)` are ignored.
- The row's *Current default* equals the YAML value. Annotations such as `(L0)` are ignored.
- The YAML value is one of the allowed values.
- `FLAG_ALLOWED` covers exactly the YAML flags. A missing or extra entry counts as drift.

**(b) factory-job.sh line refs.** In `docs/design/review-and-merge.md`, the check finds every `` `factory-job.sh:N` ``, `` `factory-job.sh:N-M` `` ref, and every bare `` `:N` `` ref that follows one on the same line. Each ref must:

- be pinned in `JOB_LINE_PINS`,
- fall inside the file, and
- cover lines that contain every anchor string pinned for it.

A pin that the doc no longer cites is also drift. Any change to `factory-job.sh` that shifts a cited line therefore fails the gate until the doc is updated.

**(c) 55a material design claims** (`DESIGN_CLAIMS`, from `docs/docs-code-drift-report.md`):

- The factory-71 Claude APPROVE merge gate (§3c): it is still documented in review-and-merge.md and still present in `factory-merge-pr.sh`.
- The factory-57 guest-suite merge gate (§3c): the same two conditions.
- The removed false claim "does not verify the verdict" (§3c) has not come back.
- The flag count in `docs/design/architecture.md` (§5) equals the number of flags in the YAML.
- The factory-97 design-impact gate (below) is still documented in review-and-merge.md, still run by `factory-merge-pr.sh`, and still in the Claude review prompt in `factory-job.sh`.

STATUS.md is not checked. 55a classified its old flag-state lines as dated history (stale, no fix), not as material drift.

## Per-PR design-impact gate (factory-97)

The drift gate above checks that specific doc claims still match the code. It does not notice a PR that changes behavior and leaves `docs/design/` untouched. The design-impact gate covers that case. It sits next to the drift gate and does not replace it.

When the PR does touch `docs/design/`, the same checker also requires a change to the Current plan section in `docs/design/factory-design-consolidated.md` (the living work plan in section 5), or a line `Plan update: none — <reason>` in the PR body or a commit message. A valid `Design impact: none — <reason>` line already covers the plan when no design file changed. Builders can add a Done bullet with `python -m factory.docs.cli plan-update --item "..."`.

**Rule.** Every PR must either touch a file under `docs/design/`, or carry one line, on its own, in the PR body or in a commit being merged:

```
Design impact: none — <reason>
```

`—`, `–`, `--` or `-` are accepted as the dash. An empty reason, an unfilled `<reason>`, and filler (`n/a`, `tbd`, `none`, …) fail.

```bash
bash ops/hermes/design-impact-check.sh --base origin/main --head HEAD [--body-file pr-body.md]
# or with fixtures, no git:
python -m factory.docs.cli design-impact --files-file F --messages-file M [--body-file B]
```

| Code | Meaning |
|------|---------|
| 0 | OK: `docs/design/` touched, or a valid exemption line is present |
| 1 | Usage error (factory python not found, unreadable input file, git failed) |
| 2 | No `docs/design/` change and no valid `Design impact: none — <reason>` line |

**Where it runs.** `factory-merge-pr.sh` runs it on the fetched PR head with the PR body (`gh pr view --json body`) before pre-merge pytest and before `gh pr merge`; any non-zero rc, or an unreadable PR body, refuses the merge. Claude's read-only review prompt in `factory-job.sh` makes the same miss a BLOCKING finding, and the builder prompt states the rule. Details: [review-and-merge.md](design/review-and-merge.md#design-impact-gate-factory-97). Tests: `tests/test_design_impact.py`, `tests/test_factory_71_merge_gate.py` (`TestMergePrPreMergeTests`).

## Updating after an intentional change

1. **New, removed or flipped flag**: update the row in `flags-and-kill-switch.md`, update `FLAG_ALLOWED` in `factory/docs/drift.py`, and update the flag count in `architecture.md`.
2. **factory-job.sh lines moved**: run the check and find the cited code with `grep -n`. Then update the line numbers in `review-and-merge.md` and change the matching keys in `JOB_LINE_PINS`. Keep the anchors unless the code itself changed.
3. **A material claim intentionally changed**: edit the doc and the code together, then update the `Claim` in `DESIGN_CLAIMS`. To add a claim, keep it small and point it at a 55a (or later audit) reference.
4. Run `python -m factory.docs.cli check` until it exits 0, then commit on the card branch.
