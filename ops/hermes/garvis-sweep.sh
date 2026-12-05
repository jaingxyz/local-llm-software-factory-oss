#!/bin/bash
# garvis-sweep.sh — Cron-driven sweep of garvis memory entries.
#
# Usage: garvis-sweep.sh [--dry-run] [--retention-days N] [--flags PATH]
#
# Scans ~/code/garvis-memory for entries older than *retention-days*
# (default 90).  Stale entries are deleted (subject to the approval
# gate).  VIP and OTP entries are hard-blocked from deletion.
#
# Output: stdout carries ONLY the run digest (and approved notifications),
# so a `hermes cron create --no-agent` job delivers it verbatim.  Nothing
# stale found => empty stdout => Hermes stays silent.  Details go to the log.
#
# Exit code: 0 on success (including flag off / nothing to do), 1 if any
# delete, commit or queue write failed.
#
# Feature flag: kb_sweep (default off; formerly named after the personal agent).
# Hermes/personal-agent owned — not a factory-job dependency (ops/hermes/HERMES-OWNED.md).  When off, the script
# exits 0 without doing anything.
#
# Personal data: class P — local engines only (strands, hermes).
# No personal data is committed to this repository.

set -euo pipefail

export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"
# Python/Git resolution: ops/lib/toolchain.sh (FACTORY_PYTHON, GARVIS_VENV_PYTHON, FACTORY_GIT).
_d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _c in "$_d/../lib/toolchain.sh" "$_d/lib/toolchain.sh" "$_d/../ops/lib/toolchain.sh" \
  "${HOME:-}/.hermes/lib/toolchain.sh" "${HOME:-}/code/local-llm-software-factory/ops/lib/toolchain.sh"; do
  [ -f "$_c" ] && . "$_c" && break
done
unset _d _c
if [ -z "${_FACTORY_TOOLCHAIN_LOADED:-}" ]; then
  echo "$0: toolchain.sh not found" >&2
  exit 1
fi
factory_install_git || true

# ── defaults ──────────────────────────────────────────────────────────────
DRY_RUN=0
RETENTION_DAYS=90
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
FLAGS_PATH="${GARVIS_FLAGS_PATH:-$REPO_ROOT/config/factory-flags.yaml}"
GARVIS_ROOT="${GARVIS_MEMORY_ROOT:-$HOME/code/garvis-memory}"
APPROVAL_GATE_URL="${GARVIS_APPROVAL_GATE_URL:-}"
LOG_FILE="${GARVIS_SWEEP_LOG:-$HOME/.hermes/logs/garvis-sweep.log}"
# Offline approval queue (local filesystem, OUTSIDE the memory repo).
APPROVAL_QUEUE_DIR="${GARVIS_APPROVAL_QUEUE_DIR:-$HOME/.hermes/garvis-approval-queue}"

# ── parse args ────────────────────────────────────────────────────────────
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)    DRY_RUN=1; shift ;;
    --retention-days) RETENTION_DAYS="$2"; shift 2 ;;
    --flags)      FLAGS_PATH="$2"; shift 2 ;;
    *)            echo "unknown arg: $1" >&2; exit 1 ;;
  esac
done

# ── logging ───────────────────────────────────────────────────────────────
# Log writes never abort the sweep (set -e): a missing/unwritable log dir
# must not stop a run halfway through.
mkdir -p "$(dirname "$LOG_FILE")" 2>/dev/null || true
log() {
  echo "$(date) $*" >> "$LOG_FILE" 2>/dev/null || true
}

ERRORS=0

# ── feature flag check ────────────────────────────────────────────────────
# Only runs when the flag is explicitly "on".  Missing file, "off", or any
# other value (false, no, "off" in quotes, comments) all count as off.
# Strips inline comments (everything from '#' onward) before comparing.
check_feature_flag() {
  local flag_file="$1"
  if [ -f "$flag_file" ]; then
    local val
    # Strip inline comments FIRST (from '#' to end of line),
    # then extract the value after the colon, then trim whitespace.
    val=$(grep -E '^\s*kb_sweep\s*:' "$flag_file" 2>/dev/null \
      | sed 's/#.*$//' \
      | sed 's/.*:[[:space:]]*//' \
      | tr -d '[:space:]' || true)
    if [ "$val" = "on" ]; then
      return 0
    fi
  fi
  return 1
}

if ! check_feature_flag "$FLAGS_PATH"; then
  log "kb_sweep flag is off — exiting"
  exit 0
fi

# ── ensure garvis root exists ─────────────────────────────────────────────
if [ ! -d "$GARVIS_ROOT" ]; then
  log "garvis root $GARVIS_ROOT does not exist — exiting"
  exit 0
fi

# ── helpers: hashing / JSON ───────────────────────────────────────────────
# sha256 of stdin, hex only.  printf '%s' (never echo) is used by callers
# so no trailing newline is hashed — operators can reproduce IDs with
# `printf '%s' "$s" | shasum -a 256`.
sha256_stdin() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum | cut -d' ' -f1
  else
    shasum -a 256 | cut -d' ' -f1
  fi
}

json_escape() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\r'/\\r}"
  s="${s//$'\t'/\\t}"
  printf '%s' "$s"
}

# Request ID = sha256("<action>:<relpath>:<sha256 of file content>").
# Binding the content hash means an approval covers exactly this action on
# exactly this version of the file: a later file at the same path, or the
# other action (delete vs notify), never matches.
request_id() {
  local action="$1" relpath="$2" content_hash="$3"
  printf '%s' "${action}:${relpath}:${content_hash}" | sha256_stdin
}

# Write a pending request for the operator (once; never rewritten, so the
# first-seen time is preserved across hourly runs).
queue_request() {
  local req_id="$1" action="$2" relpath="$3" content_hash="$4"
  local pending_file="$APPROVAL_QUEUE_DIR/pending/${req_id}.json"
  [ -f "$pending_file" ] && return 0
  if ! mkdir -p "$APPROVAL_QUEUE_DIR/pending" "$APPROVAL_QUEUE_DIR/approved" 2>/dev/null \
    || ! printf '{"id": "%s", "action": "%s", "file": "%s", "content_sha256": "%s", "time": "%s"}\n' \
      "$req_id" "$action" "$(json_escape "$relpath")" "$content_hash" \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$pending_file" 2>/dev/null; then
    log "ERROR (queue write failed): $pending_file"
    ERRORS=$((ERRORS + 1))
  fi
}

# ── helper: check approval gate ───────────────────────────────────────────
# Returns 0 if the approval gate allows the operation, 1 otherwise.
#
# Offline mode (no gate URL): local filesystem queue at $APPROVAL_QUEUE_DIR.
#   - Each request is $APPROVAL_QUEUE_DIR/pending/<id>.json (see request_id).
#   - The operator approves by creating $APPROVAL_QUEUE_DIR/approved/<id>.
#   - An approval is single-use: the marker and the pending request are
#     removed when the approved operation runs.
#
# Real gate URL: not implemented yet — BLOCK (conservative default).
# There is no bypass mode.
check_approval_gate() {
  local req_id="$1"
  if [ -n "$APPROVAL_GATE_URL" ]; then
    return 1
  fi
  [ -f "$APPROVAL_QUEUE_DIR/approved/${req_id}" ]
}

consume_approval() {
  local req_id="$1"
  rm -f "$APPROVAL_QUEUE_DIR/approved/${req_id}" \
        "$APPROVAL_QUEUE_DIR/pending/${req_id}.json" 2>/dev/null || true
}

# ── helper: check VIP/OTP hard block ──────────────────────────────────────
# Returns 0 if the entry is NOT VIP/OTP (i.e., can be deleted), 1 otherwise.
# Matches:
#   - Header lines: # VIP: ...  or # OTP: ...  or # priority: ...  or # critical: ...
#   - Frontmatter:  tags: \[vip\]  or  tags: \[otp\]
#   - Body text containing "VIP" or "OTP" (case-insensitive) anywhere in the file
is_vip_or_otp() {
  local filepath="$1"
  # Check header-style markers: lines starting with # followed by VIP/OTP/priority/critical
  if grep -qiE '^\s*#\s*(VIP|OTP|priority|critical)' "$filepath" 2>/dev/null; then
    return 1  # hard-blocked
  fi
  # Also check frontmatter-style tags: tags: [vip], tags: [otp], etc.
  if grep -qiE 'tags:\s*\[.*\b(vip|otp|priority|critical)\b' "$filepath" 2>/dev/null; then
    return 1  # hard-blocked
  fi
  # Check body text for any occurrence of VIP or OTP (case-insensitive)
  if grep -qiE '\b(VIP|OTP)\b' "$filepath" 2>/dev/null; then
    return 1  # hard-blocked
  fi
  return 0  # not blocked
}

# ── helper: get file age in days ──────────────────────────────────────────
file_age_days() {
  local filepath="$1"
  local file_mtime
  file_mtime=$(stat -c '%Y' "$filepath" 2>/dev/null || stat -f '%m' "$filepath" 2>/dev/null || echo 0)
  local now
  now=$(date +%s)
  local age_seconds=$((now - file_mtime))
  echo $((age_seconds / 86400))
}

# ── sweep logic ───────────────────────────────────────────────────────────
# Uses git-based deletion: instead of rm -f, we use `git rm` so that every
# deletion is a proper transaction (file = transaction unit, git commit =
# transaction).  This respects the KB's transaction model.
MEMORY_SUBDIRS="policy preference fact episodic trace"
TOTAL_SCANNED=0
TOTAL_DELETED=0
TOTAL_BLOCKED=0
TOTAL_PENDING=0
TOTAL_NOTIFIED=0

# Tracked paths removed with `git rm` (array: paths may contain spaces).
CHANGED_PATHS=()
# Approved notifications, emitted on stdout (the delivered channel).
NOTIFICATIONS=()

for subdir in $MEMORY_SUBDIRS; do
  dir="$GARVIS_ROOT/$subdir"
  [ -d "$dir" ] || continue

  while IFS= read -r -d '' filepath; do
    TOTAL_SCANNED=$((TOTAL_SCANNED + 1))

    # Path-escape check: refuse files outside GARVIS_ROOT (symlink escapes)
    case "$filepath" in
      "$GARVIS_ROOT"/*) ;;  # OK, under root
      *) log "SKIPPED (path escape): $filepath"; continue ;;
    esac

    age=$(file_age_days "$filepath")
    if [ "$age" -lt "$RETENTION_DAYS" ]; then
      continue
    fi

    # VIP/OTP hard block — never queued, never approvable.
    if ! is_vip_or_otp "$filepath"; then
      TOTAL_BLOCKED=$((TOTAL_BLOCKED + 1))
      log "BLOCKED (VIP/OTP): $filepath (age=${age}d)"
      continue
    fi

    relpath="${filepath#"$GARVIS_ROOT"/}"

    # Dry-run: report what would happen; no queue, no deletes, no commits.
    if [ "$DRY_RUN" -eq 1 ]; then
      log "DRY-RUN would delete: $relpath (age=${age}d)"
      TOTAL_DELETED=$((TOTAL_DELETED + 1))
      continue
    fi

    content_hash=$(sha256_stdin < "$filepath")
    delete_id=$(request_id delete "$relpath" "$content_hash")
    notify_id=$(request_id notify "$relpath" "$content_hash")

    if ! check_approval_gate "$delete_id"; then
      TOTAL_BLOCKED=$((TOTAL_BLOCKED + 1))
      log "BLOCKED (approval gate): $filepath"
      if [ -z "$APPROVAL_GATE_URL" ]; then
        # Queue both requests together so the operator can approve the
        # delete and (separately) the notification in one review.
        queue_request "$delete_id" delete "$relpath" "$content_hash"
        queue_request "$notify_id" notify "$relpath" "$content_hash"
        TOTAL_PENDING=$((TOTAL_PENDING + 1))
      fi
      continue
    fi

    # Delete — git rm for tracked files (transaction model), rm -f otherwise.
    if git -C "$GARVIS_ROOT" ls-files --error-unmatch -- "$relpath" >/dev/null 2>&1; then
      if git -C "$GARVIS_ROOT" rm -q -- "$relpath" >/dev/null 2>&1; then
        CHANGED_PATHS+=("$relpath")
      else
        log "ERROR (git rm failed): $relpath"
        ERRORS=$((ERRORS + 1))
        continue
      fi
    else
      if ! rm -f "$filepath" 2>/dev/null; then
        log "ERROR (rm failed): $relpath"
        ERRORS=$((ERRORS + 1))
        continue
      fi
    fi
    consume_approval "$delete_id"
    log "DELETED: $relpath (age=${age}d)"
    TOTAL_DELETED=$((TOTAL_DELETED + 1))

    # Notification is a send: it needs its own approval.  Unapproved
    # notifications are suppressed (the file is gone, so the request can
    # never be re-evaluated) and their pending request is dropped.
    if check_approval_gate "$notify_id"; then
      consume_approval "$notify_id"
      NOTIFICATIONS+=("deleted $relpath")
      TOTAL_NOTIFIED=$((TOTAL_NOTIFIED + 1))
    else
      rm -f "$APPROVAL_QUEUE_DIR/pending/${notify_id}.json" 2>/dev/null || true
      log "NOTIFY BLOCKED (approval gate): $relpath"
    fi
  done < <(find "$dir" -type f \( -name '*.md' -o -name '*.txt' \) -print0 2>/dev/null)
done

# ── commit ────────────────────────────────────────────────────────────────
# Commit ONLY the paths this run removed (pathspec), never anything else
# the operator may have staged in the memory repo.
if [ "${#CHANGED_PATHS[@]}" -gt 0 ]; then
  if git -C "$GARVIS_ROOT" commit -q -m "garvis-sweep: remove ${#CHANGED_PATHS[@]} stale entries" \
      -- "${CHANGED_PATHS[@]}" >/dev/null 2>&1; then
    log "COMMIT: garvis-sweep removed ${#CHANGED_PATHS[@]} tracked entries"
  else
    log "ERROR (commit failed): $GARVIS_ROOT"
    ERRORS=$((ERRORS + 1))
  fi
fi

# ── digest ────────────────────────────────────────────────────────────────
# The digest is printed to stdout — with `hermes cron create --no-agent`
# Hermes delivers stdout verbatim to the job's --deliver target.  It is not
# written into the memory repo (nothing left uncommitted).  Counts only, no
# entry content.  Silent when there was nothing stale to act on.
SUMMARY="scanned=$TOTAL_SCANNED deleted=$TOTAL_DELETED blocked=$TOTAL_BLOCKED pending=$TOTAL_PENDING notified=$TOTAL_NOTIFIED errors=$ERRORS dry_run=$DRY_RUN"
if [ "$TOTAL_DELETED" -gt 0 ] || [ "$TOTAL_BLOCKED" -gt 0 ] || [ "$ERRORS" -gt 0 ]; then
  echo "garvis-sweep digest — $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "$SUMMARY"
  if [ "$TOTAL_PENDING" -gt 0 ]; then
    echo "$TOTAL_PENDING delete request(s) awaiting approval in $APPROVAL_QUEUE_DIR/pending"
  fi
  if [ "${#NOTIFICATIONS[@]}" -gt 0 ]; then
    for n in "${NOTIFICATIONS[@]}"; do
      echo "notify: $n"
    done
  fi
fi

log "SWEEP SUMMARY: $SUMMARY"

if [ "$ERRORS" -gt 0 ]; then
  exit 1
fi
exit 0
