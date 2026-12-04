#!/usr/bin/env bash
# ops/hermes/export-config.sh — regenerate ops/hermes/config.example.yaml from the live
# ~/.hermes/config.yaml with every secret stripped (factory-77).
#
# Run it on the host, then read the diff by hand before committing:
#   ops/hermes/export-config.sh && git diff ops/hermes/config.example.yaml
#
# Verify an existing example without reading the live config:
#   ops/hermes/export-config.sh --check [FILE]
#
# The work is done by hermes_config_redact.py (stdlib python3, no pyyaml). It fails
# closed: unknown keys (not in export-allowlist.txt), YAML it cannot parse, or any
# secret-looking text left in the output make it exit 1 without touching OUTPUT.
# Errors name key paths and line numbers only, never values.
#
# Overrides (tests use these so they never read the live config or touch the repo copy):
#   EXPORT_INPUT      input config     (default: ~/.hermes/config.yaml)
#   EXPORT_OUTPUT     output example   (default: <repo>/ops/hermes/config.example.yaml)
#   EXPORT_ALLOWLIST  allowlist file   (default: ops/hermes/export-allowlist.txt)
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$HERE/../.." && pwd)"
REDACT="$HERE/hermes_config_redact.py"
PY="${PYTHON:-python3}"

if [ "${1:-}" = "--check" ]; then
    exec "$PY" "$REDACT" check "${2:-$REPO_ROOT/ops/hermes/config.example.yaml}"
fi
if [ $# -gt 0 ]; then
    echo "usage: $0 [--check [FILE]]" >&2
    exit 2
fi

INPUT="${EXPORT_INPUT:-$HOME/.hermes/config.yaml}"
OUTPUT="${EXPORT_OUTPUT:-$REPO_ROOT/ops/hermes/config.example.yaml}"
ALLOW="${EXPORT_ALLOWLIST:-$HERE/export-allowlist.txt}"

if [ ! -f "$INPUT" ]; then
    echo "ERROR: $INPUT not found — cannot export." >&2
    exit 1
fi

# Temp file outside the repo tree, so even a SIGKILL cannot leave a stray file to commit.
TMPFILE="$(mktemp "${TMPDIR:-/tmp}/hermes-config-export.XXXXXX")"
trap 'rm -f "$TMPFILE"' EXIT

"$PY" "$REDACT" export "$INPUT" "$TMPFILE" --allowlist "$ALLOW"
# Re-check the temp file as a separate pass before it goes anywhere near OUTPUT.
"$PY" "$REDACT" check "$TMPFILE" >/dev/null

cat "$TMPFILE" > "$OUTPUT"
echo "OK: wrote $OUTPUT — review the diff before committing."
