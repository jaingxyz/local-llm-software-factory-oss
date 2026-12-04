# garvis — Memory skill (M2: MCP registration + cron sweep)

## Summary

Registers the **garvis** MCP server in Hermes (deferred until the server
module exists) and deploys a cron-driven sweep script
(`garvis-sweep.sh`) that periodically reviews memory entries, deletes
stale ones through the approval gate, and hard-blocks VIP and OTP
entries from deletion.

## Memory types (git-backed Markdown KB)

| Type       | Directory      | Description                              |
|------------|----------------|------------------------------------------|
| policy     | `policy/`      | Rules & constraints                      |
| preference | `preference/`  | User preferences                         |
| fact       | `fact/`        | Factual knowledge                        |
| episodic   | `episodic/`    | Life events / interactions               |
| trace      | `trace/`       | Reasoning traces                         |

## MCP tools (deferred)

The following MCP tools are planned but deferred to a future card:

| Tool           | Description                                              |
|----------------|----------------------------------------------------------|
| get_preferences| Return current user preferences (read-only)              |
| recall         | Retrieve memory entries (exact + semantic on demand)     |
| remember       | Store a new memory entry (requires confirmation)         |
| supersede      | Replace an existing entry with a newer version           |

## Cron sweep

`garvis-sweep.sh` runs hourly from a Hermes cron job (`--no-agent`), not
active by default.  It:

1. Scans all memory directories for entries older than the retention
   threshold (default 90 days).
2. Hard-blocks VIP and OTP entries from deletion (never queued, never
   approvable).
3. Deletes stale entries only through the approval gate (git-based
   deletion: `git rm` + a commit limited to the swept paths, so anything
   else staged in the memory repo is left alone).
4. Sends a notification for a deletion only if that notification was
   approved separately.
5. Prints a digest (counts only) on stdout.  Hermes delivers a
   `--no-agent` job's stdout verbatim to its `--deliver` target; empty
   stdout (nothing stale, or flag off) means no delivery.  Nothing is
   written into the memory repo.

Exit code: 0 on success, 1 if a delete, commit or queue write failed.
Log: `~/.hermes/logs/garvis-sweep.log`.

### Cron entry

`hermes cron create --script` accepts only a bare filename under
`~/.hermes/scripts/` and passes no arguments, so the mode is chosen by the
wrapper installed there: `ops/hermes/garvis-mcp/garvis-sweep-cron-dryrun.sh`
(first deployment) or `garvis-sweep-cron-live.sh`.  See
`ops/hermes/garvis-mcp/registration-template.md`.

### Approving deletes and sends

With no gate URL configured, the sweep uses an offline queue at
`~/.hermes/garvis-approval-queue/` (outside the memory repo; override with
`GARVIS_APPROVAL_QUEUE_DIR`).  Each stale entry produces two requests,
`delete` and `notify`, as `pending/<id>.json`:

```sh
ls ~/.hermes/garvis-approval-queue/pending/
cat ~/.hermes/garvis-approval-queue/pending/<id>.json   # id, action, file
touch ~/.hermes/garvis-approval-queue/approved/<id>     # approve it
```

The next run performs the approved operation.  `<id>` is
`sha256("<action>:<relpath>:<sha256 of file content>")`, so an approval
covers one action on one version of one file.  Approvals are single-use:
the marker and pending request are removed when the operation runs.  An
unapproved notification for an entry that was deleted is dropped (logged as
`NOTIFY BLOCKED`).  A configured `GARVIS_APPROVAL_GATE_URL` is not
implemented yet and blocks everything; there is no bypass value.

## Feature flag

`kb_sweep: off` (default; in the factory's config/factory-flags.yaml).  Rollback: set flag to `off`, or remove
the cron job (move the wrapper out of `~/.hermes/scripts/` to a backup).

## Personal data

Class P — local engines only (strands, hermes).  No personal data is
committed to this repository.

## Costs

$0 (local filesystem operations only).
