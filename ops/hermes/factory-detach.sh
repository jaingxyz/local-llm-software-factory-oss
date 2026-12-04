#!/bin/bash
# factory-detach.sh <name> <cmd> [args...]
# Standard launcher for Hermes one-shot cron scripts (2026-11-16, t-ref follow-up).
# Starts <cmd> in a NEW SESSION (setsid + double fork, reparented to launchd), stdin=/dev/null,
# stdout/stderr appended to ~/.hermes/handoffs/jobs/<name>.detached.log, PID in <name>.pid, and
# returns within ~1s. The child is no longer a descendant of the Hermes cron runner, so the
# 3600s script timeout cannot kill it, while it keeps the gateway's GUI/keychain session
# (gh/claude creds). Refuses to start a second copy while <name>.pid is alive.
# Repo source of truth since factory-63 (ops/hermes; installed to ~/.hermes/bin by ops/install.sh).
# Every fj-*.sh wrapper written by factory-job.sh / new-round.sh / the orchestrator calls it (docs/runner-wrappers.md).
set -u
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
[ $# -ge 2 ] || { echo "usage: factory-detach.sh <name> <cmd> [args...]" >&2; exit 2; }
name=$1; shift
case "$name" in *[!A-Za-z0-9_.-]*) echo "bad name" >&2; exit 2;; esac
J="$HOME/.hermes/handoffs/jobs"; mkdir -p "$J"
log="$J/$name.detached.log"; pidf="$J/$name.pid"
if [ -f "$pidf" ] && kill -0 "$(cat "$pidf" 2>/dev/null)" 2>/dev/null; then
  echo "factory-detach: $name already running pid=$(cat "$pidf") log=$log"; exit 0
fi
rm -f "$pidf"
echo "$(date '+%F %T %Z') factory-detach: starting $name: $*" >> "$log"
python3 - "$log" "$pidf" "$@" <<'PY'
import os, sys
log, pidf, argv = sys.argv[1], sys.argv[2], sys.argv[3:]
pid = os.fork()
if pid:
    os.waitpid(pid, 0)
    sys.exit(0)
os.setsid()
pid2 = os.fork()
if pid2:
    with open(pidf, "w") as f:
        f.write(f"{pid2}\n")
    os._exit(0)
nul = os.open("/dev/null", os.O_RDONLY)
os.dup2(nul, 0)
out = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
os.dup2(out, 1); os.dup2(out, 2)
os.closerange(3, 1024)
os.execvp(argv[0], argv)
PY
for _ in 1 2 3 4 5; do [ -s "$pidf" ] && break; sleep 0.2; done
echo "factory-detach: $name pid=$(cat "$pidf" 2>/dev/null || echo '?') log=$log"
exit 0
