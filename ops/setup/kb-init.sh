#!/usr/bin/env bash
# kb-init.sh — Create a local KB repo outside this repository.
#
# Usage:
#   ops/setup/kb-init.sh [KB_ROOT]
#
# Creates a git-backed Markdown knowledge-base at *KB_ROOT* (default:
# ~/code/garvis-memory) with five memory-type directories.
#
# Feature flag: kb_mcp: off  (set to 'on' to activate).
# Rollback: set flag to off; KB repo stays local untouched.
#
# Personal data: class P — local engines only (strands, hermes).
# No personal data is committed to this repository.

set -euo pipefail

# Python/Git resolution: ops/lib/toolchain.sh (FACTORY_PYTHON, GARVIS_VENV_PYTHON, FACTORY_GIT).
_d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Repo-relative only: a setup script must not load another checkout's resolver.
[ -f "$_d/../lib/toolchain.sh" ] && . "$_d/../lib/toolchain.sh"
unset _d
if [ -z "${_FACTORY_TOOLCHAIN_LOADED:-}" ]; then
  echo "$0: toolchain.sh not found" >&2
  exit 1
fi
factory_install_git || { echo "ERROR: no usable git (set FACTORY_GIT)" >&2; exit 1; }

# Resolve script directory (physical path)
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"

# normalize_path PATH — print an absolute, physical form of PATH.
# Relative paths resolve against $PWD.  "." and ".." are collapsed
# lexically (no loop), then the deepest existing ancestor is resolved
# with `pwd -P` so symlinks cannot hide a path inside the repo.  PATH
# itself does not need to exist.
normalize_path() {
    local in="$1" part norm="" prefix rest="" base
    case "$in" in
        /*) ;;
        *)  in="$PWD/$in" ;;
    esac
    local IFS='/'
    set -f
    for part in $in; do
        case "$part" in
            ''|.) ;;
            ..) norm="${norm%/*}" ;;
            *)  norm="$norm/$part" ;;
        esac
    done
    set +f
    prefix="$norm"
    while [ -n "$prefix" ] && [ ! -d "$prefix" ]; do
        rest="/${prefix##*/}$rest"
        prefix="${prefix%/*}"
    done
    base="$(cd "${prefix:-/}" && pwd -P)"
    base="${base%/}$rest"
    printf '%s\n' "${base:-/}"
}

KB_ROOT="$(normalize_path "${1:-$HOME/code/garvis-memory}")"

# Guard: KB_ROOT must not be inside this repository.
# REPO_ROOT comes from the script's own location, never from CWD.
if TOP="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel 2>/dev/null)"; then
    REPO_ROOT="$(normalize_path "$TOP")"
else
    REPO_ROOT="$(normalize_path "$SCRIPT_DIR/../..")"
fi

# Also catch KB_ROOT == REPO_ROOT exactly
if [ "$KB_ROOT" = "$REPO_ROOT" ]; then
    echo "ERROR: KB_ROOT ($KB_ROOT) is inside this repository ($REPO_ROOT)." >&2
    echo "The KB repo must live outside this repository." >&2
    exit 1
fi

case "$KB_ROOT" in
    "$REPO_ROOT"/*)
        echo "ERROR: KB_ROOT ($KB_ROOT) is inside this repository ($REPO_ROOT)." >&2
        echo "The KB repo must live outside this repository." >&2
        exit 1
        ;;
esac

# Create the KB root directory
mkdir -p "$KB_ROOT"

# Create the five memory-type directories
for TYPE in policy preference fact episodic trace; do
    mkdir -p "$KB_ROOT/$TYPE"
done

# Initialize git repo (if not already)
if [ ! -d "$KB_ROOT/.git" ]; then
    cd "$KB_ROOT"
    git init
    git config user.name "factory"
    git config user.email "factory@local"
fi

# Create a .gitignore to exclude lock files and temp files (only if missing)
if [ ! -f "$KB_ROOT/.gitignore" ]; then
    cat > "$KB_ROOT/.gitignore" <<'EOF'
.kb_lock
*.tmp
*.swp
*~
EOF
fi

# Create an initial README (only if missing)
if [ ! -f "$KB_ROOT/README.md" ]; then
    cat > "$KB_ROOT/README.md" <<'EOF'
# Personal Knowledge Base

Git-backed Markdown knowledge-base with five memory types:

| Type       | Directory      | Description                              |
|------------|----------------|------------------------------------------|
| policy     | `policy/`      | Rules & constraints                      |
| preference | `preference/`  | User preferences                         |
| fact       | `fact/`        | Factual knowledge                        |
| episodic   | `episodic/`    | Life events / interactions               |
| trace      | `trace/`       | Reasoning traces                         |

## Feature flag

`kb_mcp: off` (default).  Rollback: set flag to `off`, KB repo stays
local untouched.

## Personal data

Class P — local engines only (strands, hermes).  No personal data is
committed to this repository.

## Costs

$0 (local filesystem operations only).
EOF
fi

# Initial commit (ignore "nothing to commit" if files unchanged)
cd "$KB_ROOT"
git add .
if git diff --cached --quiet; then
    echo "KB repo already committed at $KB_ROOT"
else
    git commit -m "S6/M3: initialize KB repo with five memory types"
fi

echo "KB repo initialized at $KB_ROOT"
