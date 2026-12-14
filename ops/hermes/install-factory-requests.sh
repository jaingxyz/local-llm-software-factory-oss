#!/bin/bash
# factory-80: install the repo copy of the Hermes request processor to ~/.hermes/bin/factory-requests.py.
# Usage: install-factory-requests.sh [--force-busy] [--dry-run] [--with-skill]
#   1. refuses while the factory is busy (shared guard python -m factory.busy_guard: factory-job.sh,
#      factory-merge-pr.sh, strands_session.py or a factory-runners/ runner; a person's own agy or
#      claude session never counts; the refusal names pid, start time and command; exit 3);
#   2. syntax check (py_compile) of the repo copy;
#   3. backup of the installed copy to ~/.hermes/backups/factory-requests.py.bak-<ts> (cp -p);
#   4. atomic copy (tmp + mv), then md5 of source and target must match;
#   5. --with-skill: apply-skill-cap-policy.py writes the policy into the software-factory-ops skill and
#      lessons (backs both up to ~/.hermes/backups first; idempotent).
# Rollback: cp -p <backup printed below> ~/.hermes/bin/factory-requests.py
# HERMES_HOME overrides ~/.hermes (tests). Never touches config.yaml, flags or secrets.
set -euo pipefail
HH="${HERMES_HOME:-$HOME/.hermes}"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/factory-requests.py"
REPO="$(cd "$(dirname "$SRC")/../.." && pwd)"
DST="$HH/bin/factory-requests.py"
PY="${FACTORY_PYTHON:-$HOME/.venvs/factory/bin/python}"; [ -x "$PY" ] || PY=python3
FORCE=0; DRY=0; SKILL=0
for a in "$@"; do case "$a" in --force-busy) FORCE=1;; --dry-run) DRY=1;; --with-skill) SKILL=1;; *) echo "unknown arg $a" >&2; exit 2;; esac; done
md5of(){ if command -v md5 >/dev/null 2>&1; then md5 -q "$1"; else md5sum "$1" | cut -d' ' -f1; fi; }

if [ "$FORCE" != 1 ]; then
  # Shared guard (factory/busy_guard.py): only the factory's own work counts; any failure => busy.
  brc=0; busy=$(cd "$REPO" && PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}" "$PY" -m factory.busy_guard 2>&1) || brc=$?
  if [ "$brc" != 0 ]; then echo "$busy"; exit 3; fi
fi
"$PY" -c 'import sys; compile(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1], "exec")' "$SRC" \
  || { echo "refused: syntax check failed for $SRC" >&2; exit 4; }
skill(){ [ "$SKILL" = 1 ] || return 0; HERMES_HOME="$HH" "$PY" "$(dirname "$SRC")/apply-skill-cap-policy.py" $([ "$DRY" = 1 ] && echo --dry-run); }
if [ -f "$DST" ] && cmp -s "$SRC" "$DST"; then echo "already installed (md5 $(md5of "$DST"))"; skill; exit 0; fi
TS=$(date +%Y%m%d-%H%M%S)
BAK="$HH/backups/factory-requests.py.bak-$TS"
if [ "$DRY" = 1 ]; then echo "dry-run: would back up $DST to $BAK and install $SRC (md5 $(md5of "$SRC"))"; skill; exit 0; fi
mkdir -p "$HH/backups" "$HH/bin"
[ -f "$DST" ] && cp -p "$DST" "$BAK" && echo "backup $BAK (md5 $(md5of "$BAK"))"
cp -p "$SRC" "$DST.tmp-$TS" && chmod 755 "$DST.tmp-$TS" && mv -f "$DST.tmp-$TS" "$DST"
s=$(md5of "$SRC"); d=$(md5of "$DST")
if [ "$s" != "$d" ]; then
  echo "md5 mismatch after install ($s != $d); restoring backup" >&2
  [ -f "$BAK" ] && cp -p "$BAK" "$DST"
  exit 5
fi
echo "installed $DST (md5 $d)"
skill
