#!/bin/bash
# factory-104: Hermes no-agent cron "factory-requests" (every 5 min) -> the request processor installed at
# ~/.hermes/bin/factory-requests.py (repo copy ops/hermes/factory-requests.py, docs/SETUP.md section 4.5).
# ops/install.sh copies this wrapper to ~/.hermes/scripts/ when it creates the cron. Policy switches such as
# FACTORY_AUTO_CAP_RAISE=0 (docs/auto-cap-raise.md) go on the exec line as environment.
# The processor needs PyYAML, so it runs under the factory venv python (system python3 only as a fallback).
# Silent when idle: stdout is discarded, stderr goes to ~/.hermes/handoffs/requests/state/requests.err.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
PY="${FACTORY_PYTHON:-$HOME/.venvs/factory/bin/python}"; [ -x "$PY" ] || PY=python3
ERR="$HOME/.hermes/handoffs/requests/state"
mkdir -p "$ERR" 2>/dev/null || ERR=/tmp
exec "$PY" "$HOME/.hermes/bin/factory-requests.py" "$@" >/dev/null 2>>"$ERR/requests.err"
