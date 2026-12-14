#!/usr/bin/env bash
# Guarded installer for one factory script from the repo to its installed copy under HERMES_HOME.
# Used by the post-merge self-install (factory/self_install.py, map: ops/hermes/installed-components.json)
# for the scripts that ops/install.sh copies (FILES table), so one of them can be updated without
# running the full install.
#
# Usage: install-factory-script.sh <src relative to repo root> <dest relative to HERMES_HOME> [--force-busy] [--dry-run]
#   1. refuses while the factory is busy (shared guard python -m factory.busy_guard, as in
#      install-factory-requests.sh; exit 3);
#   2. syntax check of the repo copy (.py: compile, .sh: bash -n; exit 4);
#   3. backup of the installed copy to $HERMES_HOME/backups/<name>.bak-<ts> (cp -p);
#   4. atomic copy (tmp + mv), then md5 of source and target must match (exit 5, backup restored).
# Only bin/, scripts/ and lib/ under HERMES_HOME are allowed destinations; plists, config.yaml, flags and
# anything else are refused (exit 2). HERMES_HOME overrides ~/.hermes (tests).
set -euo pipefail
HH="${HERMES_HOME:-$HOME/.hermes}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PY="${FACTORY_PYTHON:-$HOME/.venvs/factory/bin/python}"; [ -x "$PY" ] || PY=python3
FORCE=0; DRY=0; POS=()
for a in "$@"; do
  case "$a" in
    --force-busy) FORCE=1 ;;
    --dry-run) DRY=1 ;;
    -*) echo "unknown arg $a" >&2; exit 2 ;;
    *) POS+=("$a") ;;
  esac
done
[ "${#POS[@]}" -eq 2 ] || { echo "usage: $0 <src> <dest> [--force-busy] [--dry-run]" >&2; exit 2; }
SRC_REL="${POS[0]}"; DST_REL="${POS[1]}"
case "$SRC_REL$DST_REL" in *..*|/*) echo "refused: paths must be relative without '..'" >&2; exit 2 ;; esac
case "$DST_REL" in
  bin/*|scripts/*|lib/*) ;;
  *) echo "refused: destination must be under bin/, scripts/ or lib/: $DST_REL" >&2; exit 2 ;;
esac
case "$DST_REL" in *.plist|*config.yaml|*flags*|*.env) echo "refused: $DST_REL needs a manual install" >&2; exit 2 ;; esac
SRC="$REPO/$SRC_REL"; DST="$HH/$DST_REL"
[ -f "$SRC" ] || { echo "refused: no repo file $SRC_REL" >&2; exit 2; }
md5of(){ if command -v md5 >/dev/null 2>&1; then md5 -q "$1"; else md5sum "$1" | cut -d' ' -f1; fi; }

if [ "$FORCE" != 1 ]; then
  # Shared guard (factory/busy_guard.py): only the factory's own work counts; any failure => busy.
  brc=0; busy=$(cd "$REPO" && PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}" "$PY" -m factory.busy_guard 2>&1) || brc=$?
  if [ "$brc" != 0 ]; then echo "$busy"; exit 3; fi
fi
case "$SRC" in
  *.py) "$PY" -c 'import sys; compile(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1], "exec")' "$SRC" \
          || { echo "refused: syntax check failed for $SRC_REL" >&2; exit 4; } ;;
  *.sh) bash -n "$SRC" || { echo "refused: syntax check failed for $SRC_REL" >&2; exit 4; } ;;
esac
if [ -f "$DST" ] && cmp -s "$SRC" "$DST"; then echo "already installed (md5 $(md5of "$DST"))"; exit 0; fi
TS=$(date +%Y%m%d-%H%M%S)
BAK="$HH/backups/$(basename "$DST").bak-$TS"
if [ "$DRY" = 1 ]; then echo "dry-run: would back up $DST to $BAK and install $SRC_REL (md5 $(md5of "$SRC"))"; exit 0; fi
mkdir -p "$HH/backups" "$(dirname "$DST")"
if [ -f "$DST" ]; then cp -p "$DST" "$BAK"; echo "backup $BAK (md5 $(md5of "$BAK"))"; fi
cp -p "$SRC" "$DST.tmp-$TS" && chmod 755 "$DST.tmp-$TS" && mv -f "$DST.tmp-$TS" "$DST"
s=$(md5of "$SRC"); d=$(md5of "$DST")
if [ "$s" != "$d" ]; then
  echo "md5 mismatch after install ($s != $d); restoring backup" >&2
  if [ -f "$BAK" ]; then cp -p "$BAK" "$DST"; fi
  exit 5
fi
echo "installed $DST (md5 $d)"
