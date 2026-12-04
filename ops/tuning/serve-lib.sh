#!/bin/bash
# ops/tuning/serve-lib.sh — shared helpers for promote-adapter.sh and
# rollback-adapter.sh.  Source it; do not run it.
#
# Rapid-MLX has no --adapter-path, so :8000 serves an adapter as its fused
# copy (mlx_lm.fuse output under $FUSED_MODELS_DIR/<adapter-id>).  The base
# model is never modified; swapping models means changing the model argument
# of the com.example.rapidmlx LaunchAgent.
#
# Functions:
#   resolve_rapid_mlx_bin     → echo the rapid-mlx binary the LaunchAgent runs
#   require_rapid_mlx_bin     → fail closed if that binary is missing
#   backup_plist / restore_plist / drop_backup
#   current_model             → echo the model the plist serves now
#   rewrite_plist <model>     → serve <model> (fused dir or base model name)
#   reload_service            → bootout, wait for teardown, bootstrap (retried)
#   wait_healthy              → poll :$PORT/v1/models until it answers
#   serving_adapter <id>      → 0 if the RUNNING :$PORT server shows <id>
#   serving_any_adapter       → 0 if the RUNNING :$PORT server shows any adapter
#   stop_candidate            → stop the candidate LaunchAgent (only ours)
#   serving_state_get <key> / serving_state_set <key> <value>
#   fail_and_restore <msg>    → restore the previous plist, reload, exit 1
#
# Callers set: PORT, PLIST, LA_DIR, STATE_DIR.
# Python snippets use factory_python (FACTORY_PYTHON / GARVIS_VENV_PYTHON).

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

# Model- and host-specific names come from config/lora.yaml (factory.tuning.lora_config), not from
# this script: the LaunchAgent that serves :8000, and what the base model is served as.
_SERVE_LIB_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
if [ ! -f "$_SERVE_LIB_REPO/factory/tuning/job.py" ]; then  # a copy installed elsewhere: find the checkout
    for _r in "${FACTORY_ROOT:-}" "${HOME:-}/code/local-llm-software-factory"; do
        [ -n "$_r" ] && [ -f "$_r/factory/tuning/job.py" ] && { _SERVE_LIB_REPO="$_r"; break; }
    done
    unset _r
fi
lora_setting() {
    # A broken config/lora.yaml falls back to the built-in defaults here (with a warning on stderr), so
    # promote/rollback and the automatic rollback guard keep working.
    (cd "$_SERVE_LIB_REPO" && PYTHONPATH="$_SERVE_LIB_REPO${PYTHONPATH:+:$PYTHONPATH}" \
        "$(factory_python)" -W ignore -m factory.tuning.job config get "$1")
}
LABEL="${LORA_SERVE_LABEL:-$(lora_setting serve_launchagent_label || true)}"
if [ -z "$LABEL" ]; then
    echo "$0: serve_launchagent_label is not set (config/lora.yaml): which LaunchAgent serves :8000?" >&2
    exit 1
fi
CANDIDATE_LABEL="com.example.rapidmlx.candidate"  # the fused-candidate LaunchAgent (factory.tuning.job.CANDIDATE_LABEL)
# Empty when nothing is configured: only the commands that need it (a bare rollback, a plist built
# from scratch) say so.
BASE_SERVE_MODEL="${BASE_SERVE_MODEL:-$(lora_setting serve_model 2>/dev/null || true)}"
BASE_SERVE_MODEL="${BASE_SERVE_MODEL:-$(lora_setting base_model 2>/dev/null || true)}"
SERVE_CONTEXT_LENGTH="${SERVE_CONTEXT_LENGTH:-$(lora_setting serve_context_length 2>/dev/null || true)}"
export LORA_BASE_SERVE_MODEL="$BASE_SERVE_MODEL" LORA_SERVE_LABEL="$LABEL" LORA_SERVE_CONTEXT="${SERVE_CONTEXT_LENGTH:-262144}"
FUSED_MODELS_DIR="${FACTORY_LORA_FUSED_MODELS_DIR:-$HOME/.cache/factory-lora/fused}"
PLIST_BACKUP=""

# The binary the LaunchAgent execs.  launchd runs with a minimal PATH, so a
# bare `command -v rapid-mlx` in our shell is not proof of what it will run.
# Order: $RAPID_MLX_BIN, the binary named in the current plist, then
# ~/.local/bin/rapid-mlx.  Empty output means "not found" (callers fail closed).
resolve_rapid_mlx_bin() {
    if [ -n "${RAPID_MLX_BIN:-}" ]; then
        [ -x "$RAPID_MLX_BIN" ] && echo "$RAPID_MLX_BIN"
        return 0
    fi
    local from_plist=""
    if [ -f "$PLIST" ]; then
        from_plist="$("$(factory_python)" -c '
import plistlib, re, sys
try:
    with open(sys.argv[1], "rb") as f:
        args = plistlib.load(f).get("ProgramArguments", [])
except Exception:
    args = []
cmd = " ".join(str(a) for a in args)
m = re.search(r"(\S*rapid-mlx\S*)(?:\s+-[-\w]+)*\s+serve\b", cmd)  # launcher may be rapid-mlx-<x>, with global flags before serve
print(m.group(1) if m else "")
' "$PLIST" 2>/dev/null || true)"
    fi
    if [ -n "$from_plist" ] && [ "${from_plist#/}" != "$from_plist" ]; then
        [ -x "$from_plist" ] && echo "$from_plist"
        return 0
    fi
    if [ -x "$HOME/.local/bin/rapid-mlx" ]; then
        echo "$HOME/.local/bin/rapid-mlx"
    fi
}

require_rapid_mlx_bin() {
    if [ -z "$(resolve_rapid_mlx_bin)" ]; then
        echo "Error: rapid-mlx binary not found (checked \$RAPID_MLX_BIN, the LaunchAgent plist, ~/.local/bin/rapid-mlx). Failing closed (the plist is left unchanged)." >&2
        exit 1
    fi
}

backup_plist() {
    if [ -f "$PLIST" ]; then
        PLIST_BACKUP="$PLIST.bak.$$"
        cp -p "$PLIST" "$PLIST_BACKUP"
    fi
}

restore_plist() {
    if [ -n "$PLIST_BACKUP" ] && [ -f "$PLIST_BACKUP" ]; then
        mv -f "$PLIST_BACKUP" "$PLIST"
        PLIST_BACKUP=""
        return 0
    fi
    return 1
}

drop_backup() {
    if [ -n "$PLIST_BACKUP" ]; then
        rm -f "$PLIST_BACKUP"
        PLIST_BACKUP=""
    fi
}

# Shared by current_model and rewrite_plist.  argv: plist path, mode
# ("get" or "set"), new model (set only).  The serve command is rebuilt as
# `<bin> serve <model> <options>`: any --adapter-path is dropped, and
# --no-spec-decode / --context-length (plist value, else serve_context_length) are always kept.
_plist_model() {
    "$(factory_python)" -c '
import os, plistlib, re, shlex, sys

plist_path, mode = sys.argv[1], sys.argv[2]
new_model = sys.argv[3] if len(sys.argv) > 3 else ""
BOOL_FLAGS = {"--no-spec-decode"}

pl = {}
if os.path.exists(plist_path):
    try:
        with open(plist_path, "rb") as f:
            pl = plistlib.load(f)
    except Exception:
        pl = {}

args = pl.get("ProgramArguments", [])
if len(args) == 3 and args[0] == "/bin/sh" and args[1] == "-c":
    cmd = args[2]
else:
    # No usable LaunchAgent yet: serve the configured base model (LORA_BASE_SERVE_MODEL, from
    # config/lora.yaml), never a model id written in this script.
    base_arg = os.environ.get("LORA_BASE_SERVE_MODEL", "")
    if not base_arg:
        sys.stderr.write(f"Error: {plist_path} has no serve command and no base model is configured\n")
        sys.exit(1)
    cmd = ("mkdir -p /tmp/rapidmlx && exec "
           + os.path.expanduser("~/.local/bin/rapid-mlx")
           + " serve " + shlex.quote(base_arg) + " --port 8000 >> /tmp/rapidmlx/serve.log 2>&1")

head, sep, tail = cmd.partition(">>")
m = re.search(r"\S*rapid-mlx\S*(?:\s+-[-\w]+)*\s+serve\b", head)  # flags like --no-telemetry may precede serve
if not m:
    sys.stderr.write(f"Error: no rapid-mlx serve command in {plist_path}\n")
    sys.exit(1)
prefix, toks = head[:m.end()], shlex.split(head[m.end():])

model, opts, i = "", [], 0
while i < len(toks):
    t = toks[i]
    if t == "--adapter-path":
        i += 2
        continue
    if t.startswith("--adapter-path="):
        i += 1
        continue
    if t.startswith("-"):
        opts.append(t)
        takes_value = "=" not in t and t not in BOOL_FLAGS
        if takes_value and i + 1 < len(toks) and not toks[i + 1].startswith("-"):
            opts.append(toks[i + 1])
            i += 1
    elif not model:
        model = t
    else:
        opts.append(t)
    i += 1

if mode == "get":
    print(model)
    sys.exit(0)

if "--no-spec-decode" not in opts:
    opts.append("--no-spec-decode")
if not any(o == "--context-length" or o.startswith("--context-length=") for o in opts):
    opts += ["--context-length", os.environ.get("LORA_SERVE_CONTEXT") or "262144"]
cmd = " ".join([prefix, shlex.quote(new_model or model)] + [shlex.quote(o) for o in opts])
if sep:
    cmd = f"{cmd} {sep}{tail}"

pl.setdefault("Label", os.environ.get("LORA_SERVE_LABEL") or os.path.basename(plist_path)[: -len(".plist")])
pl.setdefault("KeepAlive", True)
pl["ProgramArguments"] = ["/bin/sh", "-c", cmd]
os.makedirs(os.path.dirname(plist_path), exist_ok=True)
with open(plist_path, "wb") as f:
    plistlib.dump(pl, f)
' "$@"
}

current_model() {
    _plist_model "$PLIST" get
}

rewrite_plist() {
    _plist_model "$PLIST" set "$1"
}

# bootout, wait until launchd has torn the service down, then bootstrap with
# retries.  Returns non-zero if the service could not be bootstrapped.
reload_service() {
    if ! command -v launchctl >/dev/null 2>&1; then
        echo "Error: launchctl not found; cannot reload $LABEL." >&2
        return 1
    fi
    local domain="gui/$(id -u)"
    local target="$domain/$LABEL"
    launchctl bootout "$target" 2>/dev/null || true
    local waited=0
    local wait_max="${BOOTOUT_WAIT_S:-30}"
    while launchctl print "$target" >/dev/null 2>&1; do
        if [ "$waited" -ge "$wait_max" ]; then
            echo "Error: $LABEL still loaded ${wait_max}s after bootout." >&2
            return 1
        fi
        sleep 1
        waited=$((waited + 1))
    done
    local attempt
    for attempt in 1 2 3; do
        if launchctl bootstrap "$domain" "$PLIST" 2>/dev/null; then
            return 0
        fi
        sleep "${BOOTSTRAP_RETRY_S:-2}"
    done
    echo "Error: launchctl bootstrap $domain $PLIST failed 3 times." >&2
    return 1
}

# Health check.  Loading a 35B model takes minutes: SERVER_TIMEOUT_S, default 900s.
wait_healthy() {
    local timeout="${SERVER_TIMEOUT_S:-900}"
    local elapsed=0
    while [ "$elapsed" -lt "$timeout" ]; do
        if curl -s -f "http://127.0.0.1:${PORT}/v1/models" >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
        elapsed=$((elapsed + 1))
    done
    echo "Error: server failed to become healthy on port $PORT after ${timeout}s." >&2
    return 1
}

# Running rapid-mlx servers on :$PORT only (not the candidate port).
_running_serve_args() {
    ps -axo args 2>/dev/null | grep "[r]apid-mlx.* serve" | grep -E -e "--port ${PORT}( |$)" \
        | grep -v -e pytest -e 'grep ' || true
}

# Only evidence from the running server counts — never the plist we just wrote.
serving_adapter() {
    local id="$1"
    curl -s -f "http://127.0.0.1:${PORT}/v1/models" 2>/dev/null | grep -q -- "$id" && return 0
    _running_serve_args | grep -q -- "serve [^ ]*$id" && return 0
    return 1
}

serving_any_adapter() {
    curl -s -f "http://127.0.0.1:${PORT}/v1/models" 2>/dev/null | grep -q -- 'adapter-[0-9]\{8\}-[0-9]' && return 0
    _running_serve_args | grep -q -- 'serve [^ ]*adapter-[0-9]\{8\}-[0-9]' && return 0
    return 1
}

# Stop the candidate server, but only if its LaunchAgent plist (written by
# factory.tuning.serve_candidate) exists: never touch a process we didn't start.
stop_candidate() {
    local cplist="$LA_DIR/$CANDIDATE_LABEL.plist"
    [ -f "$cplist" ] || return 0
    local target="gui/$(id -u)/$CANDIDATE_LABEL"
    if ! launchctl bootout "$target" 2>/dev/null; then
        if launchctl print "$target" >/dev/null 2>&1; then
            echo "Error: candidate server $CANDIDATE_LABEL still loaded after bootout." >&2
            return 1
        fi
    fi
    rm -f "$cplist"
    echo "Stopped candidate server ($CANDIDATE_LABEL)."
}

# Which models :8000 served before, for rollback ($STATE_DIR/lora-serving-state.json).
serving_state_get() {
    "$(factory_python)" -c '
import json, sys
try:
    print(json.load(open(sys.argv[1], encoding="utf-8")).get(sys.argv[2]) or "")
except Exception:
    print("")
' "$STATE_DIR/lora-serving-state.json" "$1"
}

serving_state_set() {
    "$(factory_python)" -c '
import json, os, sys
path, key, value = sys.argv[1:4]
data = {}
if os.path.exists(path):
    try:
        data = json.load(open(path, encoding="utf-8"))
    except Exception:
        data = {}
data[key] = value
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
' "$STATE_DIR/lora-serving-state.json" "$1" "$2"
}

# Put the previous plist back and reload it so :$PORT is not left down.
fail_and_restore() {
    echo "Error: $1" >&2
    if restore_plist; then
        echo "Restoring previous LaunchAgent plist and reloading $LABEL." >&2
        if reload_service && wait_healthy; then
            echo "Previous configuration restored and healthy on :$PORT." >&2
        else
            echo "Error: previous configuration did not come back healthy on :$PORT — run ops/tuning/rollback-adapter.sh." >&2
        fi
    else
        echo "No previous plist to restore." >&2
    fi
    exit 1
}
