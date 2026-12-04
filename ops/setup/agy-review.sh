#!/bin/bash
# ops/setup/agy-review.sh — Configure Antigravity CLI (agy) permissions for headless read-only review
# Idempotently ensures ~/.gemini/antigravity-cli/settings.json contains allow rules
# for read-only commands needed by the agy reviewer (git, pytest, cat, ls) without
# granting unrestricted permissions (--dangerously-skip-permissions).
# Usage: ops/setup/agy-review.sh [--dry-run] [settings_file]
set -euo pipefail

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

DRY_RUN=0
SETTINGS_FILE=""

for arg in "$@"; do
  case "$arg" in
    --dry-run)
      DRY_RUN=1
      ;;
    -h|--help)
      echo "Usage: ops/setup/agy-review.sh [--dry-run] [settings_file]"
      exit 0
      ;;
    *)
      if [ -z "$SETTINGS_FILE" ]; then
        SETTINGS_FILE="$arg"
      else
        echo "Unknown argument: $arg" >&2
        exit 2
      fi
      ;;
  esac
done

SETTINGS_FILE="${SETTINGS_FILE:-$HOME/.gemini/antigravity-cli/settings.json}"
BACKUP_BASE="${HOME}/factory-backups"

PY="$(factory_python)" || { echo "Error: no usable python3 (set FACTORY_PYTHON or GARVIS_VENV_PYTHON)" >&2; exit 1; }
"$PY" - "$SETTINGS_FILE" "$DRY_RUN" "$BACKUP_BASE" "$HOME" <<'EOF'
import datetime
import json
import os
import shutil
import sys

settings_path = sys.argv[1]
dry_run = sys.argv[2] == "1"
backup_base = sys.argv[3]
home_dir = sys.argv[4]

factory_python = os.path.join(home_dir, ".venvs", "factory", "bin", "python")

REQUIRED_ALLOWS = [
    "command(git status)",
    "command(git status:*)",
    "command(git log)",
    "command(git log:*)",
    "command(git diff)",
    "command(git diff:*)",
    "command(git show)",
    "command(git show:*)",
    "command(cat)",
    "command(cat:*)",
    "command(ls)",
    "command(ls:*)",
    "command(pytest)",
    "command(pytest:*)",
    f"command({factory_python} -m pytest:*)",
    f"command(PYTHONDONTWRITEBYTECODE=1 {factory_python} -m pytest:*)",
]

data = {}
if os.path.isfile(settings_path):
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print(f"[setup-agy-review] Error: could not parse existing JSON in {settings_path}: {e}", file=sys.stderr)
        print("[setup-agy-review] Refusing to overwrite invalid or corrupt JSON file. Please fix syntax or restore from backup.", file=sys.stderr)
        sys.exit(1)

permissions = data.setdefault("permissions", {})
current_allow = permissions.setdefault("allow", [])

added = []
for rule in REQUIRED_ALLOWS:
    if rule not in current_allow:
        current_allow.append(rule)
        added.append(rule)

if added:
    print(f"[setup-agy-review] Adding {len(added)} permission rule(s) to {settings_path}:")
    for r in added:
        print(f"  + {r}")
else:
    print(f"[setup-agy-review] All required read-only rules already present in {settings_path}")

if dry_run:
    print("[setup-agy-review] [DRY RUN] No files written.")
    sys.exit(0)

if added or not os.path.exists(settings_path):
    if os.path.isfile(settings_path):
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_dir = os.path.join(backup_base, f"{ts}-agy-settings")
        os.makedirs(backup_dir, exist_ok=True)
        backup_file = os.path.join(backup_dir, os.path.basename(settings_path))
        shutil.copy2(settings_path, backup_file)
        print(f"[setup-agy-review] Backed up existing settings to {backup_file}")

    os.makedirs(os.path.dirname(os.path.abspath(settings_path)), exist_ok=True)
    tmp_path = settings_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp_path, settings_path)
    print(f"[setup-agy-review] Updated {settings_path} successfully.")
EOF
