#!/bin/bash
# ops/setup/launchagents.sh — user LaunchAgents so the factory comes back by itself after a reboot (Card 28).
# Usage: ops/setup/launchagents.sh [--dry-run] [--with-chotu] [--with-rapidmlx]
# Generates from ops/setup/launchagents/*.plist.template into ~/Library/LaunchAgents:
#   com.example.factory-boot-recover  RunAtLoad: one ~/.hermes/bin/factory-boot-recover.sh pass per login
#   com.example.rapidmlx-chotu        RunAtLoad+KeepAlive: chotu Rapid-MLX on :8001; model id + serve_args come from
#                                      the config/model-endpoints.yaml endpoint whose base_url uses port 8001 —
#                                      skipped (with a message) when there is none; never guessed.
#                                      Opt-in since factory-63: only with --with-chotu (ops/install.sh
#                                      --with-chotu-launchagent); default skip, an existing plist is left alone.
#   com.example.rapidmlx / com.example.rapidmlx-inkling  RunAtLoad+KeepAlive: the main Rapid-MLX server on
#                                      :8000, from ops/setup/launchagents/rapidmlx.plist.template. The chosen
#                                      model (FACTORY_MODEL_ID / FACTORY_MODEL_CONTEXT from ~/.hermes/factory-model.env,
#                                      else the config/model-endpoints.yaml endpoint on port 8000) decides the label
#                                      and launcher: from factory.model.served.launchagent_for_model (a known
#                                      installer choice, else serve_launchagent_label in config/lora.yaml).
#                                      Only the chosen model's agent is created/validated; the other model's plist is
#                                      never touched. Opt-in (factory-103): only with --with-rapidmlx, and only
#                                      created when no plist exists; an existing one is never rewritten or reloaded.
#   com.example.factory-page         RunAtLoad+KeepAlive: the :8090 page server, an existing serve.py found under
#                                      ~/.hermes or this repo (SERVE_PY=<path> pins it); skipped when none/ambiguous
# and adds KeepAlive to the existing rapidmlx / hermes-dashboard / example-messages-mcp agents when it is missing.
# Any plist that changes is first copied to <plist>.bak-<timestamp>; no plist is ever deleted. Unchanged plists are
# left alone (idempotent). New/changed agents are (re)loaded with launchctl bootout/bootstrap gui/$UID.
# --dry-run prints the plan and writes/loads nothing.
# Overrides (tests/ops): LAUNCH_AGENTS_DIR LAUNCHCTL MODEL_ENDPOINTS SERVE_PY PY. When HOME is not the login home and
# LAUNCHCTL is not set, plists are written but nothing is loaded (protects the real launchd domain).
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
WITH_CHOTU=0
WITH_RAPIDMLX=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --with-chotu) WITH_CHOTU=1 ;;
    --with-rapidmlx) WITH_RAPIDMLX=1 ;;
    -h|--help) sed -n 2,24p "$0"; exit 0 ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
export DRY_RUN REPO_ROOT WITH_CHOTU WITH_RAPIDMLX
export TEMPLATES="$REPO_ROOT/ops/setup/launchagents"
export LA_DIR="${LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
export MODEL_ENDPOINTS="${MODEL_ENDPOINTS:-$REPO_ROOT/config/model-endpoints.yaml}"
export SERVE_PY="${SERVE_PY:-}"
LOAD=1
if [ -z "${LAUNCHCTL:-}" ]; then
  LAUNCHCTL=launchctl
  _py="$(factory_python)" || { echo "launchagents: no usable python3 (set FACTORY_PYTHON or GARVIS_VENV_PYTHON)" >&2; exit 1; }
  login_home="$("$_py" -c 'import os, pwd; print(pwd.getpwuid(os.getuid()).pw_dir)')"
  if [ "$HOME" != "$login_home" ]; then
    LOAD=0; echo "Note: HOME is not the login home; plists are written but not loaded."
  fi
fi
export LAUNCHCTL LOAD
if [ -z "${PY:-}" ] || [ ! -x "$PY" ]; then
  PY="$(factory_python)" || { echo "launchagents: no usable python3 (set FACTORY_PYTHON, GARVIS_VENV_PYTHON, or PY)" >&2; exit 1; }
fi
exec "$PY" - <<'PY'
import glob, os, plistlib, re, shlex, subprocess, time
from urllib.parse import urlparse
from xml.sax.saxutils import escape
DRY, LOAD = os.environ["DRY_RUN"] == "1", os.environ["LOAD"] == "1"
LA, TPL, REPO = os.environ["LA_DIR"], os.environ["TEMPLATES"], os.environ["REPO_ROOT"]
LAUNCHCTL, HOME, UID = os.environ["LAUNCHCTL"], os.path.expanduser("~"), os.getuid()
TS = time.strftime("%Y%m%d-%H%M%S")
CHOTU_PORT, MAIN_PORT, PAGE_PORT = 8001, 8000, 8090
MAIN_LABEL = "com.example.rapidmlx"
INK_LABEL = "com.example.rapidmlx-inkling"
OTHER_LABELS = ("com.example.hermes-dashboard", "com.example-messages-mcp.daemon")
SAFE = re.compile(r"^[A-Za-z0-9._:/=@+,-]+$")
P = "[dry-run] " if DRY else ""

def chosen_model():
    """(model_id, context, source) from FACTORY_MODEL_ID / FACTORY_MODEL_CONTEXT (env wins, then
    ~/.hermes/factory-model.env). Both values come from the same source; empty strings when unknown."""
    env_id = (os.environ.get("FACTORY_MODEL_ID") or "").strip()
    env_ctx = (os.environ.get("FACTORY_MODEL_CONTEXT") or "").strip()
    if env_id or env_ctx:
        return env_id, env_ctx, "env"
    env_file = os.path.join(HOME, ".hermes", "factory-model.env")
    file_id, file_ctx = "", ""
    try:
        for line in open(env_file):
            line = line.strip()
            if line.startswith("FACTORY_MODEL_ID="):
                file_id = line.split("=", 1)[1].strip().strip("'\"")
            elif line.startswith("FACTORY_MODEL_CONTEXT="):
                file_ctx = line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    if file_id or file_ctx:
        return file_id, file_ctx, "env file"
    return "", "", "endpoint"

def chosen_agent():
    """(label, launcher, log_file, model_id, context) for the chosen model's agent.

    Label comes from factory.model.served.launchagent_for_model: a known installer
    choice (FACTORY_MODEL_ID) has a fixed label; otherwise config/lora.yaml
    serve_launchagent_label is used. No substring match on the model id.
    """
    mid, mctx, _src = chosen_model()
    try:
        import sys
        sys.path.insert(0, REPO)
        from factory.model.served import launchagent_for_model, launchagent_launcher
        label = launchagent_for_model(mid or None)
        launcher, log_file = launchagent_launcher(label)
        return label, launcher, log_file, mid, mctx
    except Exception:
        # config unreadable: keep the two known labels, prefer Inkling only via served helpers
        if mid and "inkling" in mid.lower():
            return INK_LABEL, "rapid-mlx-inkling", "serve-inkling.log", mid, mctx
        return MAIN_LABEL, "rapid-mlx", "serve.log", mid, mctx

def render(label, template=None, **subs):
    text = open(os.path.join(TPL, f"{template or label}.plist.template")).read()
    for k, v in dict(HOME=HOME, **subs).items():
        text = text.replace(f"@{k}@", escape(str(v)))
    assert not re.search(r"@[A-Z_]+@", text), f"unfilled placeholder in {label}"
    plistlib.loads(text.encode())  # must be a valid plist
    return text.encode()

def endpoint_on(port):
    """((name, endpoint), None) for the single model-endpoints.yaml endpoint on `port`, or (None, reason)."""
    try:
        import yaml
    except ImportError:
        return None, "PyYAML unavailable (set PY to the factory venv python)"
    try:
        eps = (yaml.safe_load(open(os.environ["MODEL_ENDPOINTS"])) or {}).get("endpoints") or {}
    except Exception as e:
        return None, f"cannot read {os.environ['MODEL_ENDPOINTS']} ({type(e).__name__})"
    hits = [(n, e) for n, e in eps.items() if isinstance(e, dict) and urlparse(str(e.get("base_url", ""))).port == port]
    if not hits:
        return None, f"no endpoint with port {port} in config/model-endpoints.yaml (model id unknown)"
    if len(hits) > 1:
        return None, f"several :{port} endpoints in model-endpoints.yaml ({', '.join(n for n, _ in hits)})"
    return hits[0], None

def chotu():
    """(serve args, note) from the :8001 endpoint in model-endpoints.yaml, or (None, reason)."""
    hit, err = endpoint_on(CHOTU_PORT)
    if not hit:
        return None, err + ("; add one with model + serve_args" if err.startswith("no endpoint") else "")
    name, ep = hit
    extra = ep.get("serve_args") or []
    args = [str(ep.get("model") or ""), "--port", str(CHOTU_PORT)] + [str(a) for a in extra]
    if not args[0] or not all(SAFE.match(a) for a in args):
        return None, f"endpoint {name}: model/serve_args missing or contain unsupported characters"
    return args, f"endpoint {name}" + ("" if extra else "; no serve_args in config, rapid-mlx defaults")

def main_server():
    """(label, launcher, log_file, args, note) for the chosen model's agent, or (None, reason).
    Chosen model from FACTORY_MODEL_ID / FACTORY_MODEL_CONTEXT (env, then ~/.hermes/factory-model.env);
    falls back to the model-endpoints.yaml endpoint on :8000."""
    label, launcher, log_file, mid, mctx = chosen_agent()
    hit, err = endpoint_on(MAIN_PORT)
    name, ep = hit if hit else (None, None)
    model = mid or (str(ep.get("model") or "") if ep else "")
    default_ctx = ""
    if model:
        try:
            import sys
            sys.path.insert(0, REPO)
            from factory.model.served import MODEL_CHOICES, _ids_match
            for _tok, (choice_id, c) in MODEL_CHOICES.items():
                if _ids_match(model, choice_id):
                    default_ctx = str(c)
                    break
        except Exception:
            default_ctx = ""
    # Explicit FACTORY_MODEL_ID uses the known-choice window; a model taken only from
    # the endpoint keeps that endpoint's context_limit (do not override it with a choice default).
    if mctx.isdigit():
        ctx = mctx
    elif mid and default_ctx:
        ctx = default_ctx
    else:
        ctx = (str(ep.get("context_limit") or "") if ep else "") or default_ctx
    why = f"chosen model {mid!r}" if mid else (f"endpoint {name}" if name else "no model id")
    if not model or not ctx.isdigit():
        return None, f"{why}: model/context missing or contain unsupported characters"
    args = [model, "--port", str(MAIN_PORT), "--no-spec-decode", "--context-length", ctx]
    if not all(SAFE.match(a) for a in args):
        return None, f"{why}: model/context contain unsupported characters"
    note = f"chosen model {model}" if mid else f"endpoint {name}"
    return label, launcher, log_file, args, note

def find_serve_py():
    if os.environ.get("SERVE_PY"):
        p = os.path.abspath(os.path.expanduser(os.environ["SERVE_PY"]))
        return ([p], None) if os.path.isfile(p) else ([], f"SERVE_PY={p} does not exist")
    prune = {"hermes-agent", "venv", ".venv", "node_modules", "site-packages", ".git", "sessions", "cache",
             "audio_cache", "image_cache", "sandboxes", "logs", "backups", "secrets", "memories"}
    found = []
    for root in (os.path.join(HOME, ".hermes"), REPO):
        base = root.rstrip(os.sep).count(os.sep)
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if x not in prune and d.count(os.sep) - base < 5]
            if "serve.py" in files: found.append(os.path.join(d, "serve.py"))
    return sorted(set(found)), None

def loaded(label):
    return subprocess.run([LAUNCHCTL, "print", f"gui/{UID}/{label}"], capture_output=True).returncode == 0

def apply(label, data, why):
    path = os.path.join(LA, f"{label}.plist")
    old = open(path, "rb").read() if os.path.exists(path) else None
    if old == data:
        print(f"{label}: unchanged ({why})")
        if LOAD and not DRY and not loaded(label):
            r = subprocess.run([LAUNCHCTL, "bootstrap", f"gui/{UID}", path], capture_output=True, text=True)
            print(f"{label}: loaded" if r.returncode == 0 else f"{label}: bootstrap failed rc={r.returncode} {r.stderr.strip()[:200]}")
        return
    if DRY:
        print(f"{P}{label}: would {'update (backup ' + path + '.bak-' + TS + ')' if old else 'create'} {path} ({why})"); return
    os.makedirs(LA, exist_ok=True)
    if old is not None:
        with open(f"{path}.bak-{TS}", "wb") as f: f.write(old)
        print(f"{label}: backed up to {path}.bak-{TS}")
    with open(path + ".tmp", "wb") as f: f.write(data)
    os.replace(path + ".tmp", path)
    print(f"{label}: {'updated' if old else 'created'} {path} ({why})")
    if not LOAD: return
    if loaded(label):
        subprocess.run([LAUNCHCTL, "bootout", f"gui/{UID}/{label}"], capture_output=True)
    r = subprocess.run([LAUNCHCTL, "bootstrap", f"gui/{UID}", path], capture_output=True, text=True)
    print(f"{label}: loaded" if r.returncode == 0 else f"{label}: bootstrap failed rc={r.returncode} {r.stderr.strip()[:200]}")

print(f"=== {P}LaunchAgents -> {LA} ===")
if not os.path.exists(os.path.join(HOME, ".hermes", "bin", "factory-boot-recover.sh")):
    print("Note: ~/.hermes/bin/factory-boot-recover.sh not installed yet (run ops/install.sh)")
apply("com.example.factory-boot-recover", render("com.example.factory-boot-recover"), "RunAtLoad")

args, note = chotu() if os.environ["WITH_CHOTU"] == "1" else (None, "opt-in (pass --with-chotu, or ops/install.sh --with-chotu-launchagent)")
if args:
    apply("com.example.rapidmlx-chotu", render("com.example.rapidmlx-chotu", PORT=CHOTU_PORT,
          SERVE_ARGS=" ".join(shlex.quote(a) for a in args)), f"model {args[0]} on :{CHOTU_PORT}; {note}")
else:
    print(f"com.example.rapidmlx-chotu: SKIPPED — {note}; see docs/reboot-recovery.md")

res = main_server()
if isinstance(res, tuple) and res[0] is None:
    chosen_label, _, _, _, _ = chosen_agent()
    if os.environ["WITH_RAPIDMLX"] != "1":
        print(f"{chosen_label}: SKIPPED — opt-in (pass --with-rapidmlx on a fresh install); see docs/SETUP.md section 3")
    elif os.path.exists(os.path.join(LA, f"{chosen_label}.plist")):
        print(f"{chosen_label}: exists; left alone (--with-rapidmlx only creates a missing plist, never rewrites or reloads one)")
    else:
        print(f"{chosen_label}: SKIPPED — {res[1]}; see docs/SETUP.md section 3")
else:
    label, launcher, log_file, args, note = res
    main_path = os.path.join(LA, f"{label}.plist")
    if os.environ["WITH_RAPIDMLX"] != "1":
        print(f"{label}: SKIPPED — opt-in (pass --with-rapidmlx on a fresh install); see docs/SETUP.md section 3")
    elif os.path.exists(main_path):
        print(f"{label}: exists; left alone (--with-rapidmlx only creates a missing plist, never rewrites or reloads one)")
    else:
        launcher_path = os.path.join(HOME, ".local", "bin", launcher)
        if not os.path.exists(launcher_path):
            print(f"WARNING: {launcher_path} not found — the agent is written but the chosen Rapid-MLX version may not be installed")
        apply(label, render(label, template="rapidmlx", LABEL=label, PORT=MAIN_PORT,
              LAUNCHER=launcher, LOG_FILE=log_file,
              SERVE_ARGS=" ".join(shlex.quote(a) for a in args)),
              f"model {args[0]} on :{MAIN_PORT}; {note}")

found, err = find_serve_py()
if len(found) == 1:
    sp = found[0]
    apply("com.example.factory-page", render("com.example.factory-page", PORT=PAGE_PORT, SERVE_DIR=os.path.dirname(sp),
          SERVE_CMD=f"/usr/bin/python3 {shlex.quote(sp)}"), f"{sp} on :{PAGE_PORT}")
else:
    why = err or ("no serve.py under ~/.hermes or the repo" if not found else "several serve.py found: " + ", ".join(found))
    print(f"com.example.factory-page: SKIPPED — {why}; set SERVE_PY=<path> and re-run; see docs/reboot-recovery.md")

chosen_label, _, _, _, _ = chosen_agent()
for label in (chosen_label,) + OTHER_LABELS:
    path = os.path.join(LA, f"{label}.plist")
    if not os.path.exists(path):
        print(f"{label}: not installed; skipped"); continue
    try:
        d = plistlib.load(open(path, "rb"))
    except Exception as e:
        print(f"{label}: unreadable plist ({type(e).__name__}); left untouched"); continue
    if d.get("KeepAlive"):
        print(f"{label}: KeepAlive already set"); continue
    d["KeepAlive"] = True
    apply(label, plistlib.dumps(d), "add KeepAlive")
print(f"=== {P}LaunchAgents done ===")
PY
