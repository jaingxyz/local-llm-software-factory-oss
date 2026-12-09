"""Factory Hermes builder profile and session resume (factory-90, docs/s2-coding-engine.md).

Why: Hermes chat always runs through a gateway. On the default profile that gateway also carries
the maintainer's MCP servers, plugins and messaging adapters, its loop-liveness watchdog exits 75 when a
long local prefill starves the event loop, and the CLI then reports an "empty" round although the
session made tool calls (factory-83b r1: 23 tool calls, then "Gateway disconnected").

This module gives factory build rounds:

1. A factory-only Hermes profile ``factory-builder`` (``~/.hermes/profiles/factory-builder``):
   standalone gateway (never the default multiplexer), no MCP servers, no plugins, no memory
   writes, reasoning_effort low, the served model and its window (131072 for the reference 35B
   host; factory-119: FACTORY_MODEL_ID or GET /v1/models for another model), and a longer
   loop-watchdog tolerance. the maintainer's ``~/.hermes/config.yaml`` is never read or written here.
   ``install`` writes the profile config (backup first); ``disable`` moves it aside (rollback:
   the scope launcher falls back to the legacy default-profile command).
2. Builder argv: slim toolsets (file, terminal, todo), ``--reasoning low``; token proxy route
   (flag ``hermes_builder_proxy``, on since factory-91) via ``--provider custom --base-url`` with the
   tagged URL ``/tag/hermes/<card>/<round>/v1`` when :18000 answers (``builder_route``).
3. Resume classification from the engine output and a read-only look at the profile's
   ``state.db``: a session that made progress before a gateway disconnect / watchdog exit is
   resumed (``--resume <id>``) instead of being reported as an empty round. factory-91: with
   ``degrade`` a model OOM classifies as ``degrade`` (fresh smaller session, see memory_degrade).
4. Scoped launch (factory-114, docs/engine-scope.md): the runtime command is resolved outside
   the sandbox (``resolve_runtime``); an activation holder runs its hermes_bootstrap part
   (install prepare, locks, generation lease) outside the sandbox for the whole round
   (``activate_outside``); the sandboxed gateway and client run an entry of the same interpreter
   that imports hermes_bootstrap with its install hooks stubbed (``entry_argv``). The round gets its own Hermes home under /private/tmp
   (``prepare_scoped_home``: socket, state.db, logs; only the profile's config.yaml copied), so
   nothing sandboxed writes ~/.hermes/{installs,gateway*,profiles} or needs a unix socket under
   $HOME. The Seatbelt profile is unchanged. factory-114c: the scoped gateway is started with
   sandboxed ``gateway run --quiet --idle-exit`` (not ``gateway ensure``, which probes launchd
   via launchctl and fail-closes with state=inaccessible / service_manager_unavailable).

CLI::

    python -m factory.runner.hermes_builder status
    python -m factory.runner.hermes_builder install [--dry-run]
    python -m factory.runner.hermes_builder disable
    python -m factory.runner.hermes_builder classify --log FILE [--rc N] [--state-db DB]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import tempfile
import stat
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from factory.model import served

PROFILE = "factory-builder"
TOOLSETS = "file,terminal,todo"
REASONING = "low"
# Defaults for the reference host (35B, 131072 window). factory-119: ``install`` writes the
# served model instead (FACTORY_MODEL_ID[/FACTORY_MODEL_CONTEXT], else GET /v1/models on :8000;
# factory.model.served), so a small model on a test VM needs no hand edit.
CONTEXT_LENGTH = served.DEFAULT_CONTEXT
MODEL = served.DEFAULT_MODEL
DIRECT_BASE_URL = "http://127.0.0.1:8000/v1"
PROXY_BASE_URL = "http://127.0.0.1:18000/v1"
MAX_TURNS = 120
RUN_BUDGET_S = 2700
# Resume policy (default on): at most MAX_RESUMES extra launches per round, only while at least
# MIN_RESUME_S of the round's run budget is left.
MAX_RESUMES = 2
MIN_RESUME_S = 300


def run_budget_s(env: Optional[Dict[str, str]] = None) -> int:
    """Seconds for ``--run-budget`` on a local Hermes coding round.

    ``FACTORY_RUN_BUDGET`` (seconds), when set to an integer >= MIN_RESUME_S, overrides
    the repo default (RUN_BUDGET_S, 2700). The host file
    ``~/.hermes/config/factory-stall.env`` is sourced by factory-run-round.sh, so a
    trial budget does not require a code edit to undo. Invalid or too-small values
    are ignored. Claude and other engines do not use this.
    """
    src = env if env is not None else os.environ
    raw = src.get("FACTORY_RUN_BUDGET")
    if raw is None or raw == "":
        return int(RUN_BUDGET_S)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return int(RUN_BUDGET_S)
    if val < MIN_RESUME_S:
        return int(RUN_BUDGET_S)
    return val


GATEWAY_RESTART_RC = 75
# The profile config carries this first line; a config without it is not ours (never overwritten
# silently, never treated as installed).
MARKER = "# factory-90 factory-builder profile (generated by factory/runner/hermes_builder.py; do not edit by hand)"
DISCONNECT_MARKERS = ("Gateway disconnected", "Gateway connection failed")
NOT_FOUND_MARKERS = ("No session found matching",)
# Hermes refuses the resume itself (changed launch flags): retrying the same resume cannot help.
RESUME_REFUSED_MARKERS = ("Resume retains gateway session policy", "creation overrides are unsupported on resume")
# factory-114: a scoped (sandboxed) round runs with its own Hermes home here, outside ~/.hermes,
# so its gateway socket and session state sit in a path the factory-64 Seatbelt profile already
# allows (writes: DEFAULT_TEMP_DIRS; unix sockets: UNIX_SOCKET_ALLOW_RE). Short on purpose:
# AF_UNIX paths are limited to 104 bytes on macOS.
SCOPED_HOME_ROOT = "/private/tmp"
SOCKET_PATH_MAX = 103
RUNTIME_FLAG = "--print-runtime-command"
INSTALL_LOCK_MARKERS = ("install state is not writable",)
_ENV_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SESSION_RE = re.compile(r"^Session:\s+(\S+)\s*$", re.M)
_RESUME_HINT_RE = re.compile(r"hermes\s+--resume\s+(\S+)")

RESUME_PROMPT = (
    "Your previous turn in this session was interrupted before it finished (the Hermes gateway "
    "restarted or the model call failed). Do not start over and do not redo finished work. First run "
    "`git status` and `git log --oneline -5` in the worktree to see what is already done, then continue "
    "the task from where you stopped. Run the tests and commit your work on this branch "
    "(git add/commit only; never push, never switch branches)."
)


# --- profile ------------------------------------------------------------------------------

def profile_home(home: Optional[str] = None) -> str:
    return os.path.join(home or os.path.expanduser("~"), ".hermes", "profiles", PROFILE)


def config_path(home: Optional[str] = None) -> str:
    return os.path.join(profile_home(home), "config.yaml")


def render_config(model_id: str = MODEL, context_length: int = CONTEXT_LENGTH) -> str:
    """The builder profile's config.yaml (stable text; no credentials: Rapid-MLX on loopback
    needs no key, the placeholder is not a secret). *model_id* / *context_length*: the served
    model (``served_model``); the defaults are the reference host's 35B values."""
    return "\n".join([
        MARKER,
        "# Factory build rounds only (ops/hermes/factory-job.sh -> factory/runner/scope.py).",
        "# the maintainer's interactive Hermes uses ~/.hermes/config.yaml, which this profile never touches.",
        "model:",
        "  provider: custom",
        f"  default: {model_id}",
        f"  base_url: {DIRECT_BASE_URL}",
        "  api_key: local-no-auth",
        f"  context_length: {context_length}",
        "agent:",
        f"  reasoning_effort: {REASONING}",
        f"  context_length: {context_length}",
        f"  max_turns: {MAX_TURNS}",
        "toolsets: [file, terminal, todo]",
        "mcp_servers: {}",
        "plugins:",
        "  enabled: []",
        "memory:",
        "  memory_enabled: false",
        "  user_profile_enabled: false",
        "gateway:",
        "  # Own idle-exit daemon, never served by the default multiplexer (no MCP discovery, no",
        "  # messaging adapters). Loop watchdog: 30 s probes, 30 s timeout, 20 strikes (~10-20 min",
        "  # of a starved loop during a long local prefill) instead of the default 3 x 10 s.",
        "  standalone: true",
        "  loop_watchdog_probe_interval_s: 30",
        "  loop_watchdog_probe_timeout_s: 30",
        "  loop_watchdog_max_strikes: 20",
        "",
    ])


def installed(home: Optional[str] = None) -> bool:
    """True when the builder profile config exists and is ours (first line is MARKER)."""
    try:
        with open(config_path(home), encoding="utf-8") as fh:
            return fh.readline().rstrip("\n") == MARKER
    except OSError:
        return False


def _fetch_served(base_url: str) -> list:
    return served.fetch_models(base_url, user_agent="factory-builder-install")


def served_model(env: Optional[dict] = None,
                 fetch: Optional[Callable[[str], list]] = None) -> Tuple[str, int, str]:
    """(model id, context length, source) for the profile (factory-119, factory.model.served):
    FACTORY_MODEL_ID[/FACTORY_MODEL_CONTEXT], else what :8000 serves, else the 35B default. The
    35B model is always written as MODEL / CONTEXT_LENGTH (today's profile, unchanged)."""
    sm = served.resolve_served_model(DIRECT_BASE_URL, env=env, fetch=fetch or _fetch_served)
    if sm.is_default and sm.source != "env":
        return MODEL, CONTEXT_LENGTH, sm.source
    return sm.model_id, sm.context_length, sm.source


def _backup_dir(home: Optional[str]) -> str:
    return os.path.join(home or os.path.expanduser("~"), ".hermes", "backups")


def _install_local_factory_skill(home: Optional[str], dry_run: bool, out) -> int:
    """Install the default local-factory skill next to this profile. Never
    touches ~/.hermes/config.yaml. A failure here is reported but does not
    undo a successful profile write."""
    try:
        from factory.flags import FLAGS_PATH
        from factory.learn.local_factory_skill import install as install_skill
        flags = FLAGS_PATH if os.path.isfile(FLAGS_PATH) else None
        return install_skill(home=home, dry_run=dry_run, out=out, flags_path=flags)
    except Exception as e:  # noqa: BLE001 — profile install must still succeed
        print(f"local-factory skill: skipped ({type(e).__name__}: {e})", file=out)
        return 0


def install(home: Optional[str] = None, dry_run: bool = False, now: Optional[str] = None,
            out=None, env: Optional[dict] = None,
            fetch: Optional[Callable[[str], list]] = None) -> int:
    """Write the builder profile config (0600, dir 0700) for the served model (``served_model``).
    An existing config.yaml is copied to ~/.hermes/backups/ first; re-running after a model
    change rewrites it. Never touches ~/.hermes/config.yaml."""
    out = out or sys.stdout
    ph, cp = profile_home(home), config_path(home)
    try:
        model_id, context_length, source = served_model(env=env, fetch=fetch)
    except ValueError as e:
        print(f"factory-builder install refused: {e}", file=out)
        return 2
    print(f"model {model_id} context_length {context_length} (from {source})", file=out)
    text = render_config(model_id, context_length)
    stamp = now or time.strftime("%Y%m%d-%H%M%S")
    if os.path.exists(cp):
        with open(cp, encoding="utf-8") as fh:
            if fh.read() == text:
                print(f"factory-builder profile up to date: {cp}", file=out)
                return _install_local_factory_skill(home, dry_run, out)
        bak = os.path.join(_backup_dir(home), f"factory-builder-config.yaml.{stamp}")
        print(f"backup {cp} -> {bak}", file=out)
        if not dry_run:
            os.makedirs(os.path.dirname(bak), exist_ok=True)
            shutil.copy2(cp, bak)
    print(f"write {cp}", file=out)
    if dry_run:
        return _install_local_factory_skill(home, True, out)
    os.makedirs(ph, mode=0o700, exist_ok=True)
    # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions -- intended mode for a private dir or an executable the factory runs
    os.chmod(ph, 0o700)
    tmp = cp + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, cp)
    return _install_local_factory_skill(home, False, out)


def disable(home: Optional[str] = None, now: Optional[str] = None, out=None) -> int:
    """Rollback: move the profile config to ~/.hermes/backups/ so rounds use the legacy command."""
    out = out or sys.stdout
    cp = config_path(home)
    if not os.path.exists(cp):
        print("factory-builder profile not installed", file=out)
        return 0
    bak = os.path.join(_backup_dir(home), f"factory-builder-config.yaml.disabled-{now or time.strftime('%Y%m%d-%H%M%S')}")
    os.makedirs(os.path.dirname(bak), exist_ok=True)
    shutil.move(cp, bak)
    print(f"disabled: {cp} -> {bak}", file=out)
    return 0


# --- scoped launch (factory-114) ------------------------------------------------------------

def scoped_home(card: str, round_num: int, home: Optional[str] = None,
                root: Optional[str] = None) -> str:
    """Per card+round Hermes home for a sandboxed build round (outside ~/.hermes). The round's
    gateway, its chat client and its resumes all use this home."""
    seed = f"{home or os.path.expanduser('~')}\0{card}\0{round_num}"
    key = hashlib.sha256(seed.encode()).hexdigest()[:12]
    return os.path.join(root or SCOPED_HOME_ROOT, f"factory-hermes-{key}")


def gateway_socket_path(hermes_home: str) -> str:
    """The control socket a gateway / chat client with HERMES_HOME=*hermes_home* uses
    (Hermes ``control_socket.resolve_server_socket_path``: ``$HERMES_HOME/gateway.sock``)."""
    return os.path.join(os.path.realpath(hermes_home), "gateway.sock")


def prepare_scoped_home(card: str, round_num: int, home: Optional[str] = None,
                        root: Optional[str] = None) -> str:
    """Create the round's scoped Hermes home (0700, owned by us, not a symlink: the root is a
    shared temp dir) and copy the builder profile's config.yaml into it (0600). Only config.yaml
    is copied (no credentials; ``api_key: local-no-auth``), never ~/.hermes/config.yaml. Returns
    the resolved home. Raises ValueError when the home is unsafe or the profile is not ours."""
    if not installed(home):
        raise ValueError(f"builder profile not installed: {config_path(home)}")
    hh = scoped_home(card, round_num, home, root)
    try:
        os.mkdir(hh, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(hh)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError(f"scoped Hermes home is not a private directory of this user: {hh}")
    hh = os.path.realpath(hh)
    sock = gateway_socket_path(hh)
    if len(sock.encode()) > SOCKET_PATH_MAX:
        raise ValueError(f"gateway socket path too long for AF_UNIX: {sock}")
    with open(config_path(home), "rb") as fh:
        text = fh.read()
    dst = os.path.join(hh, "config.yaml")
    tmp = dst + ".tmp"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(text)
    os.replace(tmp, dst)
    seed_scratch_stamp(hh)
    return hh


# Hermes prunes <home>/cache/scratch at start-up (hermes_constants._prune_scratch_dir_once): a detached
# child walks EVERY same-user process (psutil cwd) to find ones living in a doomed scratch entry. Inside
# the round sandbox that walk stats the cwd of other apps (~/Library/Containers/<id>/Data widgets, other
# repos under ~/code) and Seatbelt logs ~115 read denials in the first second of every round. The scan
# is not the model walking the host: the round's tool calls never leave the worktree (factory-156 a-b r1:
# 176 tool calls, 0 outside it). A scoped home is private to one round and holds nothing to prune, so
# its prune stamp is set in the future; Hermes skips the pass while the stamp is newer than an hour.
SCRATCH_STAMP_REL = os.path.join("cache", "scratch", ".last_prune")


def seed_scratch_stamp(hh: str, now: Optional[float] = None) -> None:
    """Best-effort: mark the scoped home's scratch dir as just pruned (and for the life of the home)."""
    stamp = os.path.join(hh, SCRATCH_STAMP_REL)
    when = (time.time() if now is None else now) + SCOPED_HOME_MAX_AGE_S
    try:
        os.makedirs(os.path.dirname(stamp), mode=0o700, exist_ok=True)
        with open(stamp, "a"):
            pass
        os.utime(stamp, (when, when))
    except OSError:
        pass


def parse_runtime_command(text: str) -> Tuple[Optional[List[str]], Dict[str, str]]:
    """Parse ``hermes --print-runtime-command`` output: a JSON list, a JSON object with
    ``argv``/``command``/``cmd`` (+ optional ``env``), or a shell command line (last non-empty
    line; a leading ``env`` and ``KEY=VALUE`` words become environment). -> (argv or None, env)."""
    text = (text or "").strip()
    if not text:
        return None, {}
    env: Dict[str, str] = {}
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, list):
        argv = data
    elif isinstance(data, dict):
        argv = next((data[k] for k in ("argv", "command", "cmd") if k in data), None)
        if isinstance(argv, str):
            argv = shlex.split(argv)
        if isinstance(data.get("env"), dict):
            env = {str(k): str(v) for k, v in data["env"].items()}
    else:
        line = [l for l in text.splitlines() if l.strip()][-1]
        try:
            argv = shlex.split(line)
        except ValueError:
            return None, {}
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        return None, {}
    argv = list(argv)
    if argv and os.path.basename(argv[0]) == "env":
        argv = argv[1:]
    while argv and _ENV_TOKEN_RE.match(argv[0]):
        k, v = argv.pop(0).split("=", 1)
        env[k] = v
    return (argv or None), env


def resolve_runtime(env: Dict[str, str], timeout: int = 120,
                    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run
                    ) -> Tuple[Optional[List[str]], Dict[str, str], str]:
    """Outside the sandbox: ask the ``hermes`` wrapper for the runtime command (selected-generation
    interpreter, ``hermes_cli._launchers.runtime_command``). That command runs hermes_bootstrap's
    install hooks, so it is never exec'd inside the sandbox as is: activate_outside / entry_argv
    split it. -> (argv or None, extra env, detail). The wrapper itself is never accepted."""
    try:
        cp = runner(["hermes", RUNTIME_FLAG], env=env, capture_output=True, text=True,
                    timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return None, {}, f"runtime-error={type(e).__name__}"
    if cp.returncode != 0:
        return None, {}, f"runtime-rc={cp.returncode}"
    argv, extra = parse_runtime_command(cp.stdout)
    if not argv or not os.path.isabs(argv[0]) or not os.access(argv[0], os.X_OK):
        return None, {}, "runtime-unparsed"
    wrapper = shutil.which("hermes", path=env.get("PATH"))
    if wrapper and os.path.realpath(wrapper) == os.path.realpath(argv[0]):
        return None, {}, "runtime-is-wrapper"
    return argv, extra, f"runtime={argv[0]}"


# --- activation outside, hook-stubbed bootstrap inside (factory-114 r2/r3) -----------------
#
# Hermes' runtime command (hermes_cli._launchers.runtime_command) is
#   [store_python, "-I", "-c", "import ...; import hermes_bootstrap; ...; runpy.run_module('hermes_cli.main', ...)"]
# and importing hermes_bootstrap runs prepare_launch + activate_dependencies, which take
# installs/<key>/pm-runtime/.prepare.lock, .install.lock and a generation lease. Those writes are
# denied inside the sandbox by design. So the launcher splits the command:
#
# * activation holder (outside the sandbox, as the install owner): the command's own code up to
#   the runpy.run_module statement (so hermes_bootstrap prepares, locks and leases normally), then
#   it prints the activated sys.path and environment changes and blocks on stdin. It lives for the
#   whole round, so the generation lease is held exactly as a normal Hermes process holds it.
# * sandbox entry: the same interpreter and flags with code that restores that sys.path and then
#   imports hermes_bootstrap with its *install* hooks replaced by no-ops (BOOTSTRAP_STUBS). The
#   module still loads, so its helpers stay importable (hermes_cli/main.py and gateway/run.py
#   import it; agent/process_bootstrap.py does ``from hermes_bootstrap import ...``) and its
#   per-process setup (happy-eyeballs connect, scratch tmp env) still runs. A Python audit hook
#   refuses any write under ~/.hermes/installs with INSTALL_WRITE_REFUSED_MARKER, so a hook missing
#   from BOOTSTRAP_STUBS fails closed with a clear message (Seatbelt stays the boundary). Hermes'
#   own self-spawns (runtime_command) are routed back to this entry, then the same module runs.
ACTIVATED_MARK = "FACTORY-HERMES-ACTIVATED "
BOOTSTRAP_MODULE = "hermes_bootstrap"
INSTALL_WRITE_REFUSED_MARKER = "factory-114 scoped launch: install write refused inside the sandbox"
# (module, attribute, kind) install side effects hermes_bootstrap reaches at import, plus
# state.db holder-scan hooks that must not run inside the Seatbelt sandbox:
#   "none" -> a no-op returning None
#   "ctx" -> a no-op context manager
#   "empty" -> a no-op returning [] (iterator- and list-safe)
#   "holders" -> report the live scoped gateway (or an unknown holder); never walk fds
# Missing modules/names are skipped (the audit hook still refuses install writes).
# A Hermes that adds an install hook needs a line here.
#
# The three persistence.sqlite._state stubs stop Hermes from enumerating every process's
# open file descriptors (libproc proc_pidfdinfo / psutil.open_files) during a sandboxed
# round. That walk stats other apps' files under $HOME (Chrome, Mail, WhatsApp, Photos,
# ...), which Seatbelt correctly denies -- factory-126 r1 logged 833 unique home-Library
# denials and then hit the 50-minute watchdog; the same burst shows up on later Hermes
# rounds from the first second. Do not widen Seatbelt to $HOME/Library to "fix" those
# denials.
#
# The scan exists so VACUUM / FTS rebuild / doctor can refuse when another process holds
# state.db. A scoped round's state.db is unique to the round, but the gateway, the chat
# client and resumes share that file under /private/tmp/factory-hermes-*. The "holders"
# stub parses $HERMES_HOME/gateway.pid as Hermes writes it (JSON {"pid": N, ...}, with a
# bare-integer fallback) and returns that live pid when it is not the caller. Self, a
# dead pid, a missing or unreadable pid file, or an unset HERMES_HOME all return an
# unknown holder (-1, "scoped holder scan skipped"): the stub cannot see chat-client
# holders, so it must not return [] and let the gateway treat the store as quiet.
# Maintenance in a throwaway scoped home then stays deferred, the same way a real scan
# failure does. The other two iterators stay empty, so count_db_holders (len of
# _iter_darwin_fd_targets) may report 0 rather than unknown.
BOOTSTRAP_STUBS = (
    ("hermes_cli.venv_sync", "prepare_launch", "none"),
    ("hermes_cli.venv_sync", "recover_if_needed", "none"),
    ("pm.environments", "activate_dependencies", "none"),
    ("pm.environments", "recover_if_needed", "none"),
    ("hermes_cli.runtime_state", "recover_if_needed", "none"),
    ("hermes_cli.runtime_state", "runtime_lock", "ctx"),
    ("persistence.sqlite._state.holders", "foreign_state_db_holders", "holders"),
    ("persistence.sqlite._state.dbfile", "_iter_darwin_fd_targets", "empty"),
    ("persistence.sqlite._state.dbfile", "iter_deleted_sqlite_sidecar_holders", "empty"),
)
ACTIVATE_TIMEOUT_S = 300
SCOPED_HOME_MAX_AGE_S = 3 * 86400
_RUN_MODULE_RE = re.compile(r"""runpy\.run_module\(\s*['"]([A-Za-z_][\w.]*)['"]""")
_SCOPED_NAME_RE = re.compile(r"^factory-hermes-[0-9a-f]{12}$")

_HOLDER_HEAD = "import os as _fo, sys as _fs, json as _fj\n_fb = dict(_fo.environ)\n"
_HOLDER_TAIL = r'''
_fe = {k: v for k, v in _fo.environ.items() if _fb.get(k) != v}
_fs.stdout.write("FACTORY-HERMES-ACTIVATED " + _fj.dumps({"sys_path": list(_fs.path), "env": _fe}) + "\n")
_fs.stdout.flush()
_fs.stdin.read()
'''

ENTRY_TEMPLATE = r'''
import contextlib, importlib, json, os, runpy, sys
sys.dont_write_bytecode = True
_S = json.loads(__factory_state__)
sys.path[:] = _S["sys_path"]
os.environ["FACTORY_HERMES_SCOPED"] = "1"
__factory_code__ = "__factory_state__ = %r\n__factory_template__ = %r\nexec(__factory_template__)\n" % (__factory_state__, __factory_template__)
_FMSG = "factory-114 scoped launch: install write refused inside the sandbox"
_FI = [os.path.normpath(p) for p in _S.get("installs") or []]
_FW = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_FEV = {"os.mkdir", "os.remove", "os.rmdir", "os.rename", "os.replace", "os.symlink", "os.link",
        "os.truncate", "os.chmod", "os.chown", "os.utime", "shutil.rmtree", "shutil.move"}


def _factory_under(p):
    if p is None or isinstance(p, int):
        return None
    try:
        p = os.path.normpath(os.path.abspath(os.fsdecode(p)))
    except (TypeError, ValueError):
        return None
    for r in _FI:
        if p == r or p.startswith(r + os.sep):
            return p
    return None


def _factory_audit(event, args):
    if event == "open":
        path, mode, flags = (tuple(args) + (None, None, None))[:3]
        w = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (isinstance(flags, int) and flags & _FW)
        hit = _factory_under(path) if w else None
    elif event in _FEV:
        hit = next((h for h in map(_factory_under, tuple(args)[:2]) if h), None)
    else:
        return
    if hit:
        try:
            sys.stderr.write("hermes: %s: %s\n" % (_FMSG, hit))
        except Exception:
            pass
        raise PermissionError(13, _FMSG, hit)


if _FI:
    sys.addaudithook(_factory_audit)


def _factory_none(*a, **k):
    return None


def _factory_empty(*a, **k):
    return []


def _factory_scoped_holders(*a, **k):
    # Gateway, chat client and resumes share the scoped state.db. Never walk
    # other processes' fds. Hermes writes JSON {"pid": N, ...}; accept a
    # bare integer too. Report a live *sibling* gateway. Self, a dead pid,
    # a missing/unreadable file, or an unset HERMES_HOME fail closed with an
    # unknown holder — the stub cannot see chat-client holders, so [] would
    # let the gateway treat the store as quiet.
    home = os.environ.get("HERMES_HOME") or ""
    if not home:
        return [(-1, "scoped holder scan skipped")]
    try:
        with open(os.path.join(home, "gateway.pid")) as _pf:
            raw = _pf.read().strip()
        try:
            rec = json.loads(raw)
        except ValueError:
            rec = None
        if isinstance(rec, dict) and rec.get("pid") is not None:
            pid = int(rec["pid"])
        else:
            pid = int(raw)
    except (OSError, ValueError, TypeError, KeyError):
        return [(-1, "scoped holder scan skipped")]
    if pid <= 0 or pid == os.getpid():
        return [(-1, "scoped holder scan skipped")]
    try:
        os.kill(pid, 0)
    except OSError:
        return [(-1, "scoped holder scan skipped")]
    return [(pid, "scoped gateway")]


def _factory_ctx(*a, **k):
    return contextlib.nullcontext()


_FSTUB = {"ctx": _factory_ctx, "empty": _factory_empty, "holders": _factory_scoped_holders}
_fstubbed = []
for _fm, _fn, _fk in _S.get("stubs") or []:
    try:
        _fmod = importlib.import_module(_fm)
    except Exception:
        continue
    if hasattr(_fmod, _fn):
        setattr(_fmod, _fn, _FSTUB.get(_fk, _factory_none))
        _fstubbed.append(_fm + "." + _fn)
os.environ["FACTORY_HERMES_STUBBED"] = ",".join(_fstubbed)
try:
    import hermes_bootstrap  # noqa: F401  helpers + per-process setup; its install hooks are stubbed
except ModuleNotFoundError as _fe:
    if _fe.name != "hermes_bootstrap":
        raise


def _factory_self(cmd):
    if isinstance(cmd, (list, tuple)) and "-c" in cmd:
        i = list(cmd).index("-c")
        if i + 1 < len(cmd) and "hermes_bootstrap" in str(cmd[i + 1]):
            cmd = list(cmd)
            cmd[i + 1] = __factory_code__
    return cmd


try:
    import hermes_cli._launchers as _fl
    _fl_orig = _fl.runtime_command

    def _fl_runtime_command(*a, **k):
        return _factory_self(_fl_orig(*a, **k))
    _fl.runtime_command = _fl_runtime_command
except Exception:
    pass
runpy.run_module(_S["module"], run_name="__main__", alter_sys=True)
'''


def split_runtime(runtime: List[str]) -> Optional[Tuple[int, str, str]]:
    """-> (index of the ``-c`` code in *runtime*, bootstrap prefix code, module name), or None
    when the command is not the expected ``python ... -c <bootstrap; runpy.run_module(m)>`` shape
    (the launcher then refuses the scoped round instead of guessing)."""
    if "-c" not in runtime:
        return None
    i = runtime.index("-c") + 1
    if i >= len(runtime):
        return None
    code = runtime[i]
    m = _RUN_MODULE_RE.search(code)
    if not m:
        return None
    cut = max(code.rfind(";", 0, m.start()), code.rfind("\n", 0, m.start()))
    prefix = code[:cut + 1] if cut >= 0 else ""
    if BOOTSTRAP_MODULE not in prefix:
        return None
    return i, prefix, m.group(1)


def holder_argv(runtime: List[str]) -> Optional[List[str]]:
    """The activation holder command (run outside the sandbox), or None (unexpected shape)."""
    sp = split_runtime(runtime)
    if not sp:
        return None
    i, prefix, _ = sp
    argv = list(runtime)
    argv[i] = _HOLDER_HEAD + prefix + "\n" + _HOLDER_TAIL
    return argv


def entry_code(state: Dict[str, object]) -> str:
    """The sandbox entry's ``-c`` code for *state*: sys_path, module, installs (paths no sandboxed
    process may write) and stubs (default BOOTSTRAP_STUBS). Self-reproducing: the entry re-emits
    exactly this code for Hermes' own self-spawns."""
    data = {"sys_path": list(state["sys_path"]), "module": state["module"],
            "installs": [str(p) for p in state.get("installs") or []],
            "stubs": [list(x) for x in state.get("stubs", BOOTSTRAP_STUBS)]}
    return "__factory_state__ = %r\n__factory_template__ = %r\nexec(__factory_template__)\n" % (
        json.dumps(data), ENTRY_TEMPLATE)


def entry_argv(runtime: List[str], state: Dict[str, object]) -> List[str]:
    """Same interpreter and flags as *runtime*, entry code (see ENTRY_TEMPLATE)."""
    sp = split_runtime(runtime)
    if not sp:
        raise ValueError("runtime command has no bootstrap/run_module code")
    argv = list(runtime)
    argv[sp[0]] = entry_code(dict(state, module=sp[2]))
    return argv


class Activation:
    """A running activation holder (outside the sandbox) and what it activated."""

    def __init__(self, proc, sys_path: List[str], env: Dict[str, str]):
        self.proc, self.sys_path, self.env = proc, sys_path, env

    def release(self, timeout: float = 10) -> None:
        """End the holder (closes its stdin; Hermes' own exit handlers release the lease)."""
        p = self.proc
        if p is None or p.poll() is not None:
            return
        try:
            if p.stdin:
                p.stdin.close()
            p.wait(timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            p.kill()
            p.wait()


def activate_outside(runtime: List[str], env: Dict[str, str], log_path: str,
                     timeout: float = ACTIVATE_TIMEOUT_S,
                     popen: Callable[..., subprocess.Popen] = subprocess.Popen) -> Activation:
    """Start the activation holder outside the sandbox and wait for its activated state. Raises
    ValueError (holder exited, timed out or the command has the wrong shape)."""
    import select
    argv = holder_argv(runtime)
    if not argv:
        raise ValueError("runtime command is not python -c <hermes_bootstrap; runpy.run_module(...)>")
    with open(log_path, "ab") as log:
        proc = popen(argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                     start_new_session=True)
    deadline = time.monotonic() + timeout
    buf = b""
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise ValueError(f"activation timed out after {int(timeout)}s (log {log_path})")
            r, _, _ = select.select([proc.stdout], [], [], min(left, 1.0))
            if not r:
                if proc.poll() is not None:
                    raise ValueError(f"activation exited rc={proc.returncode} (log {log_path})")
                continue
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                proc.wait(timeout=10)
                raise ValueError(f"activation exited rc={proc.returncode} (log {log_path})")
            *lines, buf = (buf + chunk).split(b"\n")
            for line in lines:
                if line.startswith(ACTIVATED_MARK.encode()):
                    data = json.loads(line[len(ACTIVATED_MARK):].decode())
                    sys_path = [str(p) for p in data.get("sys_path") or []]
                    aenv = {str(k): str(v) for k, v in (data.get("env") or {}).items()}
                    if not sys_path:
                        raise ValueError("activation reported no sys.path")
                    return Activation(proc, sys_path, aenv)
                with open(log_path, "ab") as log:
                    log.write(line + b"\n")  # bootstrap's own stdout chatter
    except BaseException:
        Activation(proc, [], {}).release(timeout=5)
        raise


def write_shim(hermes_home: str, entry: List[str]) -> str:
    """``<home>/bin/hermes`` -> the sandbox entry, so a ``hermes`` spawned inside the sandbox (for
    example a gateway daemon started by ``gateway ensure``) never runs the bootstrap's install hooks. -> bin dir."""
    bin_dir = os.path.join(hermes_home, "bin")
    os.makedirs(bin_dir, mode=0o700, exist_ok=True)
    path = os.path.join(bin_dir, "hermes")
    tmp = path + ".tmp"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\n# factory-114: scoped Hermes entry (bootstrap install hooks stubbed)\n")
        fh.write("exec " + " ".join(shlex.quote(a) for a in entry) + ' "$@"\n')
    os.replace(tmp, path)
    return bin_dir


def install_write_refused(text: str) -> bool:
    """The scoped entry's audit hook refused a write under ~/.hermes/installs (an unstubbed hook)."""
    return INSTALL_WRITE_REFUSED_MARKER in (text or "")


def installs_roots(home: Optional[str] = None) -> List[str]:
    """~/.hermes/installs (as given and resolved): no sandboxed Hermes process may write there."""
    p = os.path.join(home or os.path.expanduser("~"), ".hermes", "installs")
    return sorted({p, os.path.realpath(p)})


def prune_scoped_homes(root: Optional[str] = None, keep: Optional[str] = None,
                       max_age_s: float = SCOPED_HOME_MAX_AGE_S, now: Optional[float] = None) -> List[str]:
    """Remove this user's old scoped homes (state.db and session logs of finished rounds) from the
    shared temp root: only ``factory-hermes-<hash>`` dirs owned by us, never symlinks, never
    *keep*, untouched for *max_age_s*. -> removed paths."""
    root = root or SCOPED_HOME_ROOT
    now = time.time() if now is None else now
    removed: List[str] = []
    keep_real = os.path.realpath(keep) if keep else None
    try:
        names = os.listdir(root)
    except OSError:
        return removed
    for name in names:
        if not _SCOPED_NAME_RE.match(name):
            continue
        p = os.path.join(root, name)
        try:
            st = os.lstat(p)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or os.path.realpath(p) == keep_real:
                continue
            newest = max([st.st_mtime] + [os.lstat(os.path.join(p, n)).st_mtime for n in os.listdir(p)])
            if now - newest < max_age_s:
                continue
            shutil.rmtree(p)
            removed.append(p)
        except OSError:
            continue
    return removed


def proxy_enabled(flags_path: Optional[str] = None) -> bool:
    """Flag ``hermes_builder_proxy`` (installed checkout; default off)."""
    from factory.flags import get_flag, installed_flags_path
    return get_flag("hermes_builder_proxy", default="off", path=flags_path or installed_flags_path(),
                    allowed=("off", "on")) == "on"


def proxy_url(card: Optional[str] = None, round_num: Optional[int] = None) -> str:
    """Token proxy base URL; with a card, tagged ``/tag/hermes/<card>/<round>/v1`` so the ledger
    attributes the call and the factory-91 memory admission may compact its old tool output."""
    if not card:
        return PROXY_BASE_URL
    return f"http://127.0.0.1:18000/tag/hermes/{card}/{round_num if round_num is not None else '-'}/v1"


def proxy_up(host: str = "127.0.0.1", port: int = 18000, timeout: float = 0.5) -> bool:
    """The token proxy accepts connections (else the builder goes to :8000 directly)."""
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def builder_route(card: Optional[str] = None, round_num: Optional[int] = None,
                  flags_path: Optional[str] = None, up: Callable[[], bool] = proxy_up) -> Optional[str]:
    """Base URL override for a build round: the tagged token-proxy URL when flag
    ``hermes_builder_proxy`` is on and :18000 answers (factory-91: memory admission lives there),
    else None (profile default, Rapid-MLX :8000 directly)."""
    if proxy_enabled(flags_path) and up():
        return proxy_url(card, round_num)
    return None


def builder_argv(prompt_file: str, worktree: str, run_budget: int = RUN_BUDGET_S,
                 resume: Optional[str] = None, proxy: bool = False,
                 base_url: Optional[str] = None, runtime: Optional[List[str]] = None) -> List[str]:
    """*runtime* (factory-114, scoped launch): the resolved runtime command replaces
    ``hermes -p factory-builder``; the home then comes from HERMES_HOME (the scoped home)."""
    head = list(runtime) if runtime else ["hermes", "-p", PROFILE]
    argv = head + ["chat", "--query-file", prompt_file, "--oneshot", "--yolo",
            "--max-turns", str(MAX_TURNS), "--run-budget", str(int(run_budget)), "--in", worktree,
            "-t", TOOLSETS, "--reasoning", REASONING]
    if resume:
        argv += ["--resume", resume]
    if proxy:
        argv += ["--provider", "custom", "--base-url", base_url or PROXY_BASE_URL]
    return argv


# Pinned from hermes_cli/gateway_runtime_start.py (Hermes agent). A scoped `gateway run`
# must not inherit these: factory jobs often run under a launchd-supervised Hermes cron, and
# a child that still has them skips --idle-exit and may treat itself as the host supervisor
# (factory-114c review of PR #169). Do not import hermes_cli from the install at runtime.
GATEWAY_SUPERVISOR_MARKER_ENV = (
    "INVOCATION_ID", "JOURNAL_STREAM",
    "XPC_SERVICE_NAME", "LAUNCHD_SOCKET", "HERMES_LAUNCHD_LABEL",
    "HERMES_GATEWAY_EXTERNAL_SUPERVISOR", "HERMES_SUPERVISED_CHILD",
    "NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID",
)
GATEWAY_DAEMON_STRIPPED_ENV = (
    "HERMES_PROFILE", "HERMES_YOLO_MODE", "HERMES_IGNORE_RULES", "HERMES_SAFE_MODE",
    "HERMES_IGNORE_USER_CONFIG", "HERMES_ACCEPT_HOOKS", "HERMES_SESSION_SOURCE", "TERMINAL_CWD",
    "HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE", "HERMES_KANBAN_BRANCH", "HERMES_KANBAN_RUN_ID",
    "HERMES_KANBAN_CLAIM_LOCK", "HERMES_KANBAN_CLAIM_TTL_SECONDS", "HERMES_KANBAN_GOAL_MODE",
    "HERMES_KANBAN_GOAL_MAX_TURNS", "HERMES_KANBAN_DB", "HERMES_KANBAN_WORKSPACES_ROOT",
    "HERMES_KANBAN_BOARD", "HERMES_TENANT", "HERMES_SESSION_SOURCE_EXPLICIT", "HERMES_TURN_AUTHOR",
    "HERMES_INTERACTIVE", "HERMES_GATEWAY_SESSION", "HERMES_SINGLE_QUERY_SESSION",
    "HERMES_EPHEMERAL_SYSTEM_PROMPT", "HERMES_PREFILL_MESSAGES_FILE", "HERMES_INFERENCE_PROVIDER",
    "HERMES_ENABLE_PROJECT_PLUGINS", "HERMES_TUI_CLIENT_ENV",
) + GATEWAY_SUPERVISOR_MARKER_ENV


def scoped_gateway_env(env: Optional[Dict[str, str]]) -> Dict[str, str]:
    """Env for a sandboxed unmanaged `gateway run`: drop supervisor/per-launch pins, mark detached."""
    out = dict(env or {})
    for key in GATEWAY_DAEMON_STRIPPED_ENV:
        out.pop(key, None)
    out["HERMES_GATEWAY_DETACHED"] = "1"
    out["PYTHONIOENCODING"] = "utf-8"
    return out


def gateway_socket_ready(path: str) -> bool:
    """True when *path* is a connectable AF_UNIX socket (the scoped gateway is listening)."""
    try:
        c = socket.socket(socket.AF_UNIX)
        try:
            c.settimeout(0.2)
            c.connect(path)
        finally:
            c.close()
        return True
    except OSError:
        return False


def ensure_gateway(env: Optional[Dict[str, str]] = None, timeout: int = 120,
                   runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                   prefix: Optional[List[str]] = None,
                   runtime: Optional[List[str]] = None,
                   popen: Callable[..., object] = subprocess.Popen,
                   ready: Optional[Callable[[str], bool]] = None,
                   clock: Callable[[], float] = time.monotonic,
                   sleep: Callable[[float], None] = time.sleep,
                   cwd: Optional[str] = None) -> Tuple[bool, str]:
    """Start (or find) the builder's own gateway from the launcher before each launch (a client
    whose gateway exited cannot restart it).

    Unscoped launch: ``hermes -p factory-builder gateway ensure``. factory-124: when that
    exits non-zero with ``state=inaccessible`` (headless macOS: no GUI login, so no launchd
    user domain, ``service_manager_unavailable``), start the profile's unmanaged
    ``gateway run --quiet --idle-exit`` and wait (bounded by *timeout*) for
    ``~/.hermes/profiles/factory-builder/gateway.sock``; the detail names the reason.

    Scoped launch (factory-114 / factory-114c): *prefix* is the round's sandbox-exec prefix,
    *runtime* the sandbox entry, and ``HERMES_HOME`` in *env* the scoped home. Hermes chat
    runs the agent's turns and tools in the gateway, so an unsandboxed gateway would run
    those tools outside Seatbelt. Do not start it unsandboxed and do not ask launchd
    (``launchctl`` / ``osascript`` are denied by the factory-64 profile).

    Real ``hermes gateway ensure`` on macOS probes launchd with ``launchctl print`` first.
    A denied or non-113 launchctl status is ``state=inaccessible``
    ``reason_code=service_manager_unavailable`` exit 7, and Hermes never reaches
    ``spawn_unmanaged_gateway`` (factory-smoke-hermes-114b on 0702ac3). So the scoped
    path starts ``gateway run --quiet --idle-exit`` under the same sandbox prefix and
    waits for the scoped ``gateway.sock``. The process inherits Seatbelt; ``--idle-exit``
    lets it leave when the client is gone.

    factory-job's ``scope_launch`` runs the launcher with cwd set to SCOPE_ROOT (the
    installed checkout ``$R``). The Seatbelt profile allows the card worktree and
    ``$R/.git`` but not ``$R`` itself, so a sandboxed child that inherits the launcher
    cwd dies at ``hermes_bootstrap`` import: ``os.getcwd()`` raises ``PermissionError``
    (the bootstrap only catches ``FileNotFoundError``). The process exits 1
    (``state=exited``) and the client then reports ``service_manager_unavailable``
    (factory-112 r1 on b06de84). The scoped start therefore passes *cwd* (the card
    worktree) to ``Popen``, falling back to the scoped home; it must not inherit the
    launcher cwd.
    """
    if prefix and runtime:
        return _ensure_scoped_gateway(env, timeout, prefix, runtime, popen,
                                      ready or gateway_socket_ready, clock, sleep, cwd)
    head = list(runtime) if runtime else ["hermes", "-p", PROFILE]
    cmd = list(prefix or []) + head + ["gateway", "ensure", "--timeout", str(timeout)]
    try:
        with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as fh:
            cp = runner(cmd, env=env, stdout=fh, stderr=subprocess.STDOUT, text=True,
                        timeout=timeout + 30, stdin=subprocess.DEVNULL)
            fh.seek(0)
            text_out = cp.stdout if cp.stdout is not None else fh.read()
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"ensure-error={type(e).__name__}"
    m = re.search(r'"state"\s*:\s*"([a-z_]+)"', text_out or "")
    state = m.group(1) if m else "?"
    # factory-124: on a headless machine (no GUI login, so no launchd user domain) `gateway
    # ensure` exits 7 state=inaccessible (service_manager_unavailable). Start the profile's
    # unmanaged `gateway run --quiet --idle-exit` instead, as the scoped path does (factory-114c).
    # Only the unscoped launch gets here (the SCOPE UNAVAILABLE fallback), which is unsandboxed anyway.
    if cp.returncode != 0 and state == "inaccessible" and not prefix:
        home = profile_home()
        ok, detail = _spawn_gateway(head + ["gateway", "run", "--quiet", "--idle-exit"],
                                    scoped_gateway_env(env), cwd or home,
                                    gateway_socket_path(home), os.path.join(home, "logs"),
                                    timeout, popen, ready or gateway_socket_ready, clock, sleep)
        return ok, (f"ensure-rc={cp.returncode} state={state} headless (no launchd user domain): "
                    f"unmanaged gateway run --idle-exit {detail}")
    return cp.returncode == 0, f"ensure-rc={cp.returncode} state={state}"


def _spawn_gateway(cmd: List[str], env: Dict[str, str], cwd: str, sock: str, log_dir: str,
                   timeout: int, popen: Callable[..., object], ready: Callable[[str], bool],
                   clock: Callable[[], float],
                   sleep: Callable[[float], None]) -> Tuple[bool, str]:
    """Start an unmanaged ``gateway run`` (*cmd*) and wait up to *timeout* s for *sock*.
    Returns at once when *sock* is already connectable; terminates the child on timeout."""
    if ready(sock):
        return True, "ensure-rc=0 state=ready"
    try:
        os.makedirs(log_dir, mode=0o700, exist_ok=True)
        logf = open(os.path.join(log_dir, "gateway-stdio.log"), "ab", buffering=0)
    except OSError as e:
        return False, f"ensure-error={type(e).__name__}"
    try:
        proc = popen(cmd, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=logf,
                     stderr=subprocess.STDOUT, start_new_session=True)
    except (OSError, ValueError) as e:
        logf.close()
        return False, f"ensure-error={type(e).__name__}"
    deadline = clock() + max(0.0, float(timeout))
    try:
        while True:
            if ready(sock):
                return True, "ensure-rc=0 state=ready"
            rc = proc.poll() if hasattr(proc, "poll") else None
            if rc is not None:
                return False, f"ensure-rc={rc} state=exited"
            if clock() >= deadline:
                if hasattr(proc, "terminate"):
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    if hasattr(proc, "wait"):
                        try:
                            proc.wait(timeout=2)
                        except (OSError, subprocess.TimeoutExpired, TypeError):
                            if hasattr(proc, "kill"):
                                try:
                                    proc.kill()
                                except OSError:
                                    pass
                return False, "ensure-rc=timeout state=starting"
            sleep(0.05)
    finally:
        try:
            logf.close()
        except OSError:
            pass


def scoped_gateway_cwd(home: str, cwd: Optional[str] = None) -> str:
    """Directory the sandboxed ``gateway run`` may getcwd() and that tools should start in.

    Prefer the card worktree (*cwd*) when it exists; otherwise the scoped *home* under
    /private/tmp (allowed by UNIX_SOCKET_ALLOW_RE). Never inherit the launcher cwd.
    """
    if cwd:
        try:
            path = os.path.realpath(cwd)
            if os.path.isdir(path):
                return path
        except OSError:
            pass
    return home


def _ensure_scoped_gateway(env: Optional[Dict[str, str]], timeout: int, prefix: List[str],
                           runtime: List[str], popen: Callable[..., object],
                           ready: Callable[[str], bool], clock: Callable[[], float],
                           sleep: Callable[[float], None],
                           cwd: Optional[str] = None) -> Tuple[bool, str]:
    env = scoped_gateway_env(env)
    home = env.get("HERMES_HOME")
    if not home:
        return False, "ensure-error=no-HERMES_HOME"
    cmd = list(prefix) + list(runtime) + ["gateway", "run", "--quiet", "--idle-exit"]
    return _spawn_gateway(cmd, env, scoped_gateway_cwd(home, cwd), gateway_socket_path(home),
                          os.path.join(home, "logs"), timeout, popen, ready, clock, sleep)


# --- resume classification ----------------------------------------------------------------

def parse_session_id(text: str) -> Optional[str]:
    m = _SESSION_RE.findall(text or "")
    if m:
        return m[-1]
    m = _RESUME_HINT_RE.findall(text or "")
    return m[-1] if m else None


def disconnected(text: str) -> bool:
    return any(s in (text or "") for s in DISCONNECT_MARKERS)


def install_lock_failure(text: str) -> bool:
    """Hermes refused to start because it tried to write ~/.hermes/installs (a sandbox deny)."""
    return any(s in (text or "") for s in INSTALL_LOCK_MARKERS)


def state_db_path(home: Optional[str] = None, builder: bool = True) -> str:
    if builder:
        return os.path.join(profile_home(home), "state.db")
    return os.path.join(home or os.path.expanduser("~"), ".hermes", "state.db")


def session_progress(state_db: str, session_id: Optional[str]) -> Optional[Dict[str, object]]:
    """Read-only: tool calls and messages Hermes stored for *session_id* (None if unknown)."""
    if not session_id or not os.path.exists(state_db):
        return None
    try:
        con = sqlite3.connect(Path(state_db).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        row = con.execute("SELECT message_count, tool_call_count, end_reason FROM sessions WHERE id = ?",
                          (session_id,)).fetchone()
        if row is None:
            return None
        tools = con.execute("SELECT COUNT(*) FROM messages WHERE session_id = ? AND role = 'tool'",
                            (session_id,)).fetchone()[0]
        return {"messages": int(row[0] or 0), "tool_calls": max(int(row[1] or 0), int(tools or 0)),
                "end_reason": row[2] or ""}
    except sqlite3.Error:
        return None
    finally:
        con.close()


_HOME_REF_RE = re.compile(r"""(?<![\w/.\-])(~|\$HOME|\$\{HOME\}|/Users/[^/\s"'\\;|&)<>]+)((?:/[^\s"'\\;|&)<>]*)?)""")
_LIBRARY_RE = re.compile(r"(?:^|[/~}\s\"'])Library/(?:Containers|Group Containers|Caches|Application Support|Mail|Messages)")


def tool_call_audit(state_db: str, worktree: str, home: Optional[str] = None) -> Optional[Dict[str, int]]:
    """Read-only: what the model's own tool calls named. -> {total, outside_worktree, library} or None.

    ``outside_worktree`` counts calls whose arguments name a path under $HOME (``~``, ``$HOME``,
    ``/Users/<me>``) that is not inside *worktree* (``~/.venvs`` is allowed); ``library`` counts calls
    naming ``~/Library`` app data. Sandbox read denials alone cannot say who made them: Hermes' own
    start-up scans trigger a burst of them (see :func:`seed_scratch_stamp`), so a reviewer needs this
    count to tell a model that walked the host from a runtime that probed it."""
    if not state_db or not os.path.exists(state_db):
        return None
    home = os.path.realpath(home or os.path.expanduser("~"))
    wt = os.path.realpath(worktree)
    try:
        con = sqlite3.connect(Path(state_db).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    total = outside = library = 0
    try:
        for (raw,) in con.execute("SELECT tool_calls FROM messages WHERE tool_calls IS NOT NULL AND tool_calls != ''"):
            try:
                calls = json.loads(raw)
            except ValueError:
                continue
            for call in calls if isinstance(calls, list) else []:
                args = str(((call or {}).get("function") or {}).get("arguments") or "")
                total += 1
                if _LIBRARY_RE.search(args):
                    library += 1
                for m in _HOME_REF_RE.finditer(args):
                    base = home if m.group(1) in ("~", "$HOME", "${HOME}") else m.group(1)
                    path = os.path.normpath(base + m.group(2))
                    if path == wt or path.startswith(wt + os.sep) or path.startswith(os.path.join(home, ".venvs")):
                        continue
                    outside += 1
                    break
    except sqlite3.Error:
        return None
    finally:
        con.close()
    return {"total": total, "outside_worktree": outside, "library": library}


def audit_line(audit: Optional[Dict[str, int]]) -> str:
    """The job-log line for :func:`tool_call_audit` (empty when the store could not be read)."""
    if not audit:
        return ""
    return (f"HERMES TOOLCALLS total={audit['total']} outside_worktree={audit['outside_worktree']} "
            f"library={audit['library']} (the model's own tool calls; sandbox read denials at launch come from "
            "Hermes' runtime, not from these)")


def classify(rc: int, text: str, progress: Optional[Dict[str, object]],
             degrade: bool = False) -> Tuple[str, str]:
    """-> (action, reason). action: done | degrade | resume | restart | stop.

    degrade = (factory-91, only with *degrade*) the session ended in a model OOM / memory refusal:
              checkpoint and continue in a fresh, smaller session (resuming would reload the same
              over-full context). Checked first.
    resume  = the session made tool calls before a disconnect / non-zero exit: continue it.
    restart = the gateway went away (disconnect, rc 75, resume target not found) before the
              session made any tool call: nothing happened yet, launch the round again.
    stop    = a non-zero exit with no progress and no gateway failure (model/config error), or
              Hermes refused the resume itself (retrying the same resume cannot help).
    """
    disc = disconnected(text)
    tc = int((progress or {}).get("tool_calls", 0) or 0)
    base = f"rc={rc} disconnected={int(disc)} tool_calls={tc}"
    if degrade:
        from factory.runner import memory_degrade
        if memory_degrade.session_oom(rc, text):
            return "degrade", base + " model-oom"
    if rc == 0 and not disc:
        return "done", "rc=0"
    sid = parse_session_id(text)
    if any(s in (text or "") for s in NOT_FOUND_MARKERS):
        return "restart", base + " resume-target-not-found"
    if any(s in (text or "") for s in RESUME_REFUSED_MARKERS):
        return "stop", base + " resume-refused"
    if sid and tc > 0:
        return "resume", base
    if disc or rc == GATEWAY_RESTART_RC:
        return "restart", base + " no-progress"
    return "stop", base + " no-progress"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="factory-90 Hermes builder profile")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    ins = sub.add_parser("install")
    ins.add_argument("--dry-run", action="store_true")
    sub.add_parser("disable")
    cl = sub.add_parser("classify")
    cl.add_argument("--log", required=True)
    cl.add_argument("--rc", type=int, default=1)
    cl.add_argument("--state-db", default=None)
    cl.add_argument("--degrade", action="store_true", help="factory-91: classify a model OOM as degrade")
    ns = ap.parse_args(argv)
    if ns.cmd == "status":
        print(f"profile={PROFILE} home={profile_home()} installed={int(installed())} "
              f"proxy={'on' if proxy_enabled() else 'off'}")
        return 0
    if ns.cmd == "install":
        return install(dry_run=ns.dry_run)
    if ns.cmd == "disable":
        return disable()
    with open(ns.log, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    sid = parse_session_id(text)
    prog = session_progress(ns.state_db or state_db_path(builder=installed()), sid)
    action, reason = classify(ns.rc, text, prog, degrade=ns.degrade)
    print(f"{action} session={sid or '-'} {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
