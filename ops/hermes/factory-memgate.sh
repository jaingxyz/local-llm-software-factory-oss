#!/bin/bash
# factory-memgate (2026-11-02 host hotfix; repo source of truth since factory-63, installed to ~/.hermes/bin).
# factory-job.sh calls it before a round starts and defers the round while it says low (docs/runner-wrappers.md).
# Thresholds: local engines (hermes/strands) 12 GB free or 25 %; cloud engines 6 GB or 12 % (MEMGATE_* overrides).
# Usage: factory-memgate.sh <engine>  -> exit 0 if enough memory, 1 if low. Disable: touch ~/.hermes/memgate.disabled
[ -f "$HOME/.hermes/memgate.disabled" ] && { echo "memgate: disabled"; exit 0; }
eng=$1
pg=$(vm_stat | awk '/page size of/{print $8}')
av=$(vm_stat | awk -v p="$pg" '/Pages (free|inactive|speculative):/{gsub("\\.","",$NF); s+=$NF} END{printf "%d", s*p/1073741824}')
pct=$(memory_pressure 2>/dev/null | awk -F': ' '/free percentage/{gsub("%","",$2); print $2+0}')
case "$eng" in strands|hermes) GB=${MEMGATE_LOCAL_GB:-12}; PCT=${MEMGATE_LOCAL_PCT:-25};; *) GB=${MEMGATE_CLOUD_GB:-6}; PCT=${MEMGATE_CLOUD_PCT:-12};; esac
echo "memgate: engine=$eng avail=${av}GB free=${pct:-?}% need>=${GB}GB or >=${PCT}%"
[ "$av" -ge "$GB" ] && exit 0
[ -n "$pct" ] && [ "$pct" -ge "$PCT" ] && exit 0
exit 1
