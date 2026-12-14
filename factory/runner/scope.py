"""Per-card engine scope enforcement (factory-64, docs/engine-scope.md).

The build engines ``ops/hermes/factory-job.sh`` runs through this launcher are claude, strands
and hermes (agy is dispatched before it and keeps its factory-62 safe-mode settings). Each is
launched through :func:`run_engine`, which

1. refuses to start unless the launch cwd is inside the card's canonical worktree
   (``$HOME/code/factory-wt/<card>``) and ``FACTORY_WORKTREE`` (when set) matches it;
2. starts the engine with cwd = that worktree under a macOS ``sandbox-exec`` (Seatbelt)
   profile generated for the card: reads under ``$HOME`` deny-by-default with an allowlist
   (worktree, repo ``.git``, toolchains, git config, the engine's own state dir, the card's
   job files) and the secrets list denied last; writes only to the worktree, the card's git
   objects/card-ref/admin dir and (Claude only) origin remote-tracking refs (never hooks, config or $WT/.git), the card's own job files, temp dirs
   and the engine's runtime state (never anything a later unsandboxed process loads or runs:
   claude settings/hooks/plugins/binaries, hermes tools/cron/skills/memories); network limited
   per engine (claude: TCP 443 + loopback; strands/hermes: loopback only; no unix sockets
   under $HOME); no exec of open/osascript/launchctl;
3. for claude, replaces the permission-skip flag with a per-card ``--settings`` file
   (tool/command/path allowlist, no WebFetch/WebSearch) loaded with ``--setting-sources ""``;
   for hermes, limits toolsets to file/terminal/todo;
   for strands, the in-process path/command guards record their refusals;
4. after the engine exits, collects every refusal (Seatbelt kernel denials tagged with
   ``factory-scope:<card>:r<round>``, claude ``permission_denials``, strands refusals)
   and writes them to the job log (``SCOPEDENIED:`` lines) and to a card report in
   ``~/.hermes/handoffs/reports/``.

CLI::

    python -m factory.runner.scope check --worktree WT [--cwd CWD]
    python -m factory.runner.scope report --worktree WT --reason REASON [--log LOG]
    python -m factory.runner.scope run --card C --round N --engine E --prompt-file P \\
        --python PY --jobs-dir J --repo R [--cwd CWD] [--log LOG]
    python -P factory/runner/scope.py exec --card C --round N --step tests|docs|review-tests \\
        --python PY --jobs-dir J --repo R [--worktree WT] [--log LOG] -- CMD...

``exec`` runs a job step that executes engine-written code under the ``job`` profile
(:func:`run_step`), so nothing the engine wrote runs unsandboxed after it.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
LOG_BIN = "/usr/bin/log"
ENGINES = ("claude", "strands", "hermes")
# Permission-skip flags the launcher never passes to claude (hermes keeps its pre-existing
# --yolo approval bypass; the sandbox is what bounds it).
SKIP_FLAGS = ("--dangerously-skip-permissions", "--skip-permissions", "--bypass-permissions")
HERMES_TOOLSETS = "file,terminal,todo"
# Home-relative paths no engine may read (secrets, keys, keychain files, credentials). Reads under
# $HOME are deny-by-default anyway; this list is re-applied last so it also wins inside an allowed
# state dir (e.g. ~/.hermes/secrets for hermes).
SECRET_READ_DENY = (".hermes/secrets", ".ssh", ".aws", ".gnupg", ".config/gh", ".config/gcloud",
                    ".netrc", ".git-credentials", ".npmrc", ".pypirc", ".kube", ".docker",
                    ".password-store", "Library/Keychains", ".gemini/oauth_creds.json",
                    ".cache/huggingface/token", ".cargo/credentials", ".cargo/credentials.toml")
# Hermes' own credentials: readable by hermes only.
HERMES_ONLY_SECRETS = (".hermes/.env", ".hermes/auth.json", ".hermes/vault")
# Home-relative toolchains every engine may read (interpreters, venvs, launchers; no credentials).
# ~/.hermes/tools holds the base Python of ~/.venvs/factory.
TOOLCHAIN_READ = (".venvs", ".hermes/tools", ".hermes/python-overlays", ".local/bin", ".local/share/uv", ".pyenv", ".nvm",
                  ".rustup", ".cargo/bin", ".cargo/registry", ".cargo/git", ".cargo/env",
                  ".config/git")
# cargo's cache locks (written even offline); no write to the registry sources themselves.
CARGO_LOCK_RE = r"\.cargo/\.(package-cache|package-cache-mutate|global-cache)(-journal|-wal|-shm)?$"
# Hermes state the engine may read but never write: credentials, config, code and anything a
# later unsandboxed hermes/factory process loads or runs (tools = base Python of the factory
# venv, cron jobs, skills, memories, plugins, hooks, profiles, the kanban control plane).
HERMES_WRITE_DENY = ("secrets", "scripts", "bin", "lib", "config", "config.yaml", "handoffs",
                     "tools", "cron", "skills", "memories", "plugins", "plugin-data", "hooks",
                     "profiles", "hermes-agent", "python-overlays", "vm-tools", "sandboxes",
                     "platforms", "pairing", "installs", "gateway", "kanban", "vault", ".env",
                     "auth.json", "SOUL.md")
# Regex (relative to ~/.hermes) re-denied on top: anything named like the entries above
# (kanban.db*, SOUL.md.bak*, config.yaml.bak*, gateway.*) and every top-level script.
HERMES_WRITE_DENY_RE = r"(kanban|SOUL\.md|config\.yaml|gateway)[^/]*|[^/]*\.(sh|py|pth|command)"
# Claude state read by claude only. Writes are narrower (CLAUDE_WRITE*): nothing a later
# unsandboxed claude (the reviewer, an interactive session, Chrome's native host) loads or runs
# is writable -- no settings*.json, CLAUDE.md, hooks/, commands/, agents/, skills/, plugins/,
# chrome/, scheduled-tasks/, no ~/.local/share/claude (the claude binaries).
CLAUDE_STATE = (".claude", ".config/claude", ".local/state/claude", ".local/share/claude",
                "Library/Caches/claude-cli-nodejs", ".cache/claude")
CLAUDE_WRITE_DIRS = ("todos", "shell-snapshots", "statsig", "file-history", "session-env", "sessions",
                     "debug", "plans", "paste-cache", "telemetry", "cache", "tasks")
CLAUDE_WRITE_TOP_RE = r"(\.credentials|\.last-|\.oauth_refresh|mcp-needs-auth-cache)[^/]*"
CLAUDE_WRITE_OTHER = (".local/state/claude", "Library/Caches/claude-cli-nodejs", ".cache/claude")
# Per-session claude dirs: only this round's own --session-id entries are readable.
CLAUDE_SESSION_DIRS = ("file-history", "todos", "session-env", "debug", "paste-cache")
# ~/.claude.json keys that make a later claude start a server or skip a prompt; the launcher
# reverts any change to them after the round and logs it.
CLAUDE_JSON_GUARDED = ("mcpServers", "enabledMcpjsonServers", "disabledMcpjsonServers",
                       "enableAllProjectMcpServers", "hasTrustDialogAccepted", "allowedTools")
ENGINE_STATE = {"claude": CLAUDE_STATE, "hermes": (".hermes",), "strands": ()}
# Execs that hand work to processes outside the sandbox (LaunchServices, AppleScript, launchd).
HANDOFF_EXEC_DENY = ("/usr/bin/open", "/usr/bin/osascript", "/bin/launchctl", "/usr/bin/shortcuts",
                     "/usr/bin/automator")
UNIX_SOCKET_ALLOW_RE = r"^/private/(var/run|tmp|var/folders)/"
UNIX_SOCKET_DENY_RE = r"^/private/tmp/com\.apple\.launchd\."
DEFAULT_TEMP_DIRS = ("/private/tmp", "/private/var/folders")
MAX_LOG_LINES = 40  # job-log cap per round; the card report keeps every denial
ALLOWED_GIT = ("status", "diff", "log", "show", "add", "commit", "rev-parse", "ls-files", "fetch", "merge")


class ScopeError(RuntimeError):
    """Raised when a launch would leave the card's scope."""


def _resolve(path: str) -> str:
    """Return the real (symlink-resolved) absolute path, or the empty string."""
    try:
        return os.path.realpath(os.path.expanduser(path)) if path else ""
    except (OSError, ValueError):
        return ""


def check_worktree(worktree: str, cwd: Optional[str] = None) -> bool:
    """Return True if *cwd* (default: the process cwd) is inside (or equal to) *worktree*."""
    wt = _resolve(worktree)
    if not wt:
        return False
    cw = _resolve(cwd if cwd is not None else os.getcwd())
    if not cw:
        return False
    return cw == wt or cw.startswith(wt + os.sep)


def canonical_worktree(card: str, home: Optional[str] = None, target: str = "") -> str:
    """``~/code/factory-wt/<card>``; a listed non-default target (factory-155, config/targets.yaml)
    builds in ``~/code/factory-wt/<target>/<card>``."""
    base = os.path.join(home or os.path.expanduser("~"), "code", "factory-wt")
    if not target:
        return os.path.join(base, card)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", target) or target in (".", ".."):
        raise ValueError(f"invalid target name {target!r}")
    return os.path.join(base, target, card)


@dataclass
class Spec:
    card: str
    round: int
    engine: str
    worktree: str
    jobs_dir: str
    repo: str
    python: str
    home: str = field(default_factory=lambda: os.path.expanduser("~"))
    # Writable temp dirs; None = DEFAULT_TEMP_DIRS + $TMPDIR (tests pass () to prove the
    # remaining write allows under the real sandbox).
    temp_dirs: Optional[Sequence[str]] = None
    # Claude --session-id: only this session's per-session state is readable.
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    # Job step run under the "job" profile (tests, docs); "" for the engine itself.
    step: str = ""
    # factory-155: a listed non-default target. target = its name (nested canonical worktree);
    # git_repo = its checkout, whose .git the engine reads and commits through. "" = this repo.
    target: str = ""
    git_repo: str = ""

    @property
    def tag(self) -> str:
        return f"factory-scope:{self.card}:r{self.round}" + (f":{self.step}" if self.step else "")

    @property
    def stem(self) -> str:
        return os.path.join(self.jobs_dir, f"{self.card}.r{self.round}")


# --- denial recording ----------------------------------------------------------------------

def build_scope_report(worktree: str, reason: str, log: Optional[str] = None) -> str:
    parts = [f"scope-denied worktree={_resolve(worktree) or worktree} reason={reason}"]
    if log:
        parts.append(f"log={log}")
    return " ".join(parts)


def reports_dir(home: Optional[str] = None) -> str:
    return os.environ.get("FACTORY_REPORTS_DIR") or os.path.join(
        home or os.path.expanduser("~"), ".hermes", "handoffs", "reports")


def write_card_report(card: str, round_num: int, engine: str, denials: Sequence[str],
                      home: Optional[str] = None, now: Optional[_dt.datetime] = None) -> str:
    """Write ``<reports>/<ts>-<card>-r<N>-scope-denials.md`` and return its path."""
    now = now or _dt.datetime.now()
    d = reports_dir(home)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{now:%Y%m%d-%H%M%S}-{card}-r{round_num}-scope-denials.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"# {card} r{round_num}: {len(denials)} out-of-scope action(s) refused\n\n")
        fh.write(f"Engine: {engine}. Gate: factory-64 per-card engine scope (docs/engine-scope.md).\n\n")
        fh.write("Read denials are not proof the model made them: Hermes' own start-up scans probe the host too. "
                 "For Hermes rounds the job log's `HERMES TOOLCALLS` line counts what the model's tool calls "
                 "actually named.\n\n")
        for line in denials:
            fh.write(f"- {line}\n")
    return path


def record_denials(spec: Spec, denials: Sequence[str], log: Optional[str] = None,
                   out=None) -> Optional[str]:
    """Print each denial as a ``SCOPEDENIED:`` line (stdout is the job log in factory-job.sh),
    append them to *log* if given, and write the card report. Returns the report path."""
    if not denials:
        return None
    out = out or sys.stdout
    lines = [f"SCOPEDENIED: {spec.tag} engine={spec.engine} {d}" for d in denials]
    shown = lines[:MAX_LOG_LINES]
    if len(lines) > MAX_LOG_LINES:
        shown.append(f"SCOPEDENIED: {spec.tag} engine={spec.engine} (+{len(lines) - MAX_LOG_LINES} more "
                     "in the card report)")
    for line in shown:
        print(line, file=out)
    out.flush()
    if log:
        try:
            with open(log, "a", encoding="utf-8") as fh:
                fh.write("".join(l + "\n" for l in shown))
        except OSError:
            pass
    rp = write_card_report(spec.card, spec.round, spec.engine, denials, home=spec.home)
    print(f"SCOPE REPORT {rp}", file=out)
    return rp


def report_scope_denial(worktree: str, reason: str, log: Optional[str] = None) -> str:
    """Append one ``SCOPEDENIED:`` line to *log* (if writable) and return the report string."""
    report = build_scope_report(worktree, reason, log)
    if log:
        try:
            Path(log).parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(f"SCOPEDENIED: {report}\n")
        except OSError:
            pass
    return report


# --- policy builders -----------------------------------------------------------------------

def _q(path: str) -> str:
    return json.dumps(path)  # SBPL string literal (backslash/quote escaped)


def claude_project_dir(worktree: str) -> str:
    """Name of Claude Code's per-cwd transcript dir under ``~/.claude/projects``."""
    return re.sub(r"[^A-Za-z0-9]", "-", worktree)


def _ancestors(path: str, home: str) -> List[str]:
    """``home`` and every directory between it and *path* (exclusive), for stat/lookup."""
    out, cur = [], os.path.dirname(path)
    while cur.startswith(home + os.sep):
        out.append(cur)
        cur = os.path.dirname(cur)
    return [home] + out[::-1]


def read_allow_paths(spec: Spec) -> List[str]:
    """Absolute paths (subtrees) under/outside $HOME the engine may read, besides its card's
    ``$J/<card>.*`` files. Everything else under $HOME is denied."""
    h = spec.home
    paths = [_resolve(spec.worktree), os.path.join(_resolve(spec.git_repo or spec.repo), ".git")]
    paths += [os.path.join(h, t) for t in TOOLCHAIN_READ]
    paths += [os.path.join(h, s) for s in ENGINE_STATE.get(spec.engine, ())]
    if spec.engine == "claude":
        paths.append(os.path.join(h, "Library", "Keychains"))  # login keychain auth (residual risk)
    return paths


def git_dirs(spec: Spec) -> tuple:
    """(common git dir, this worktree's admin dir). A linked worktree's ``.git`` file names its
    admin dir; a plain checkout's admin dir is ``$WT/.git`` itself."""
    wt = _resolve(spec.worktree)
    common = os.path.join(_resolve(spec.git_repo or spec.repo), ".git")
    dotgit = os.path.join(wt, ".git")
    if os.path.isdir(dotgit):
        return dotgit, dotgit
    admin = os.path.join(common, "worktrees", os.path.basename(wt))
    try:
        line = Path(dotgit).read_text(encoding="utf-8").strip()
        if line.startswith("gitdir:"):
            cand = _resolve(os.path.join(wt, line[len("gitdir:"):].strip()))
            if cand.startswith(os.path.join(common, "worktrees") + os.sep):
                admin = cand
    except OSError:
        pass
    return common, admin


def ensure_ref_dirs(spec: Spec) -> List[str]:
    """Create (outside the sandbox) the parent directories of the card's branch ref and reflog in
    the common git dir (``refs/heads/card``, ``logs/refs/heads/card``). The profile below allows the
    ref file and its ``.lock`` by exact path, not creating a missing directory, and git prunes empty
    ref dirs once the branch lives only in packed-refs (``git pack-refs`` / gc), so a round whose
    ``git commit`` needed ``refs/heads/card/`` failed with "cannot lock ref ... unable to create
    directory" and could never commit. ``mkdir -p`` is additive and idempotent; errors are ignored
    (the launch proceeds exactly as before). Returns the directories that exist afterwards."""
    common = git_dirs(spec)[0]
    ref = "refs/heads/card/" + spec.card
    made = []
    for base in (common, os.path.join(common, "logs")):
        d = os.path.dirname(os.path.join(base, ref))
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            continue
        made.append(d)
    return made


def git_write_rules(spec: Spec, msg: str) -> List[str]:
    """Writes into git metadata: objects, this card's branch ref + reflog, this worktree's admin
    dir, and (Claude only) origin remote-tracking refs so `git fetch origin` can update them.
    Never hooks/, config, info/, other refs (including refs/heads/main), or the files that
    point git elsewhere ($WT/.git, commondir, gitdir) -- the job runs git unsandboxed after
    the engine."""
    common, admin = git_dirs(spec)
    wt = _resolve(spec.worktree)
    ref = "refs/heads/card/" + spec.card
    rx = lambda p: '(regex #"^' + re.escape(p).replace('"', '\\"') + '(\\.lock)?$")'
    allow = [f"(subpath {_q(os.path.join(common, 'objects'))})", rx(os.path.join(common, ref)),
             rx(os.path.join(common, "logs", ref)), f"(subpath {_q(admin)})"]
    # The ref's parent dirs (refs/heads/card, logs/refs/heads/card) are NOT allowed here: a write
    # allow on a directory path also permits rmdir / rename / symlink of it, which would let a
    # round redirect every card's branch refs. ensure_ref_dirs creates them before launch instead.
    # Origin remote-tracking refs: minimum write set for `git fetch origin` (loose refs +
    # reflogs). Claude is the only engine that can fetch (TCP 443). Other engines and the
    # job step must not be able to forge refs/remotes/origin/* that later unsandboxed
    # scripts trust. packed-refs, hooks, config, and other refs stay denied.
    if spec.engine == "claude":
        origin = os.path.join("refs", "remotes", "origin")
        allow += [f"(subpath {_q(os.path.join(common, origin))})",
                  f"(subpath {_q(os.path.join(common, 'logs', origin))})"]
    deny = [f"(literal {_q(os.path.join(wt, '.git'))})"] if admin != os.path.join(wt, ".git") else []
    for d in {common, admin}:
        deny += [f"(subpath {_q(os.path.join(d, n))})" for n in
                 ("hooks", "config", "config.worktree", "commondir", "gitdir", "info", "locked")]
    return ["(allow file-write* " + " ".join(allow) + ")",
            "(deny file-write* " + " ".join(sorted(set(deny))) + f" {msg})"]


def seatbelt_profile(spec: Spec) -> str:
    """Seatbelt (sandbox-exec) profile for one card round. Later rules win over earlier ones.

    Reads under $HOME are deny-by-default with an explicit allowlist (worktree, repo .git,
    toolchains, git config, the engine's own state dir, the card's job files); the secrets list
    is re-denied last. Writes are deny-by-default everywhere. Network is loopback (+ HTTPS for
    claude). Execs that hand work to unsandboxed processes (open/osascript/launchctl) are denied."""
    h, wt, tag = spec.home, _resolve(spec.worktree), spec.tag
    msg = f"(with message {_q(tag)})"
    jobs = _resolve(spec.jobs_dir)
    job_re = "^" + re.escape(os.path.join(jobs, spec.card + ".")).replace('"', '\\"')
    claude_json_re = "^" + re.escape(os.path.join(h, ".claude.json"))
    gitconfig_re = "^" + re.escape(os.path.join(h, ".gitconfig")) + "(-[^/]*)?$"
    L: List[str] = ["(version 1)", "(allow default)",
                    f";; factory-64 scope for {spec.card} r{spec.round} engine={spec.engine}"]
    # --- reads: deny $HOME, then allow the card's paths --------------------------------------
    L.append(f"(deny file-read* (subpath {_q(h)}) {msg})")
    allow_r = read_allow_paths(spec)
    meta = sorted({a for p in allow_r + [jobs] if p.startswith(h + os.sep) for a in _ancestors(p, h)}
                  | ({jobs} if jobs.startswith(h + os.sep) else set()))
    L.append("(allow file-read-metadata " + " ".join(f"(literal {_q(m)})" for m in meta) + ")")
    rr = [f"(subpath {_q(p)})" for p in allow_r] + [f'(regex #"{job_re}")', f'(regex #"{gitconfig_re}")',
                                                    f'(regex #"^{re.escape(h)}/{CARGO_LOCK_RE}")']
    if spec.engine == "claude":
        rr.append(f'(regex #"{claude_json_re}")')
    L.append("(allow file-read* " + " ".join(rr) + ")")
    if spec.engine == "claude":
        # Other sessions' transcripts and prompt history stay unreadable; this worktree's own
        # transcript dir is allowed.
        projects = os.path.join(h, ".claude", "projects")
        L.append(f"(deny file-read* (subpath {_q(projects)}) "
                 f"(literal {_q(os.path.join(h, '.claude', 'history.jsonl'))}) {msg})")
        L.append(f"(allow file-read* (literal {_q(projects)}) "
                 f"(subpath {_q(os.path.join(projects, claude_project_dir(wt)))}))")
        # Other sessions' file history, todos, env and pastes: only this --session-id's own.
        cdirs = [os.path.join(h, ".claude", d) for d in CLAUDE_SESSION_DIRS]
        L.append("(deny file-read* " + " ".join(f"(subpath {_q(d)})" for d in cdirs) + f" {msg})")
        sid = re.escape(spec.session_id)
        L.append("(allow file-read* " + " ".join(
            f"(literal {_q(d)}) (regex #\"^{re.escape(d)}/{sid}[^/]*(/.*)?$\")" for d in cdirs) + ")")
    if spec.engine == "hermes":
        # ~/.hermes is hermes' state dir, but other cards' handoffs (jobs, reports) are not.
        L.append(f"(deny file-read* (subpath {_q(os.path.join(h, '.hermes', 'handoffs'))}) {msg})")
        L.append("(allow file-read-metadata " + " ".join(
            f"(literal {_q(m)})" for m in meta if m.startswith(os.path.join(h, ".hermes", "handoffs")))
                 + f" (literal {_q(jobs)}))")
        L.append(f'(allow file-read* (regex #"{job_re}"))')
    secrets = [s for s in SECRET_READ_DENY
               if not (spec.engine == "claude" and s == "Library/Keychains")]
    if spec.engine != "hermes":
        secrets += list(HERMES_ONLY_SECRETS)
    L.append("(deny file-read* " + " ".join(f"(subpath {_q(os.path.join(h, s))})" for s in secrets)
             + f" {msg})")
    # --- writes: deny everywhere, then allow the card's own paths ----------------------------
    L.append(f"(deny file-write* {msg})")
    allow_w = [f"(subpath {_q(wt)})", f'(regex #"{job_re}")', '(subpath "/dev")',
               f'(regex #"^{re.escape(h)}/{CARGO_LOCK_RE}")']
    if spec.temp_dirs is None:
        temps = list(DEFAULT_TEMP_DIRS) + ([os.environ["TMPDIR"]] if os.environ.get("TMPDIR") else [])
    else:
        temps = list(spec.temp_dirs)
    allow_w += [f"(subpath {_q(_resolve(t))})" for t in temps if _resolve(t)]
    if spec.engine == "claude":
        c = os.path.join(h, ".claude")
        allow_w += [f"(subpath {_q(os.path.join(c, d))})" for d in CLAUDE_WRITE_DIRS]
        allow_w.append(f"(subpath {_q(os.path.join(c, 'projects', claude_project_dir(wt)))})")
        allow_w.append(f'(regex #"^{re.escape(c)}/{CLAUDE_WRITE_TOP_RE}$")')
        allow_w += [f"(subpath {_q(os.path.join(h, p))})" for p in CLAUDE_WRITE_OTHER]
        allow_w.append(f'(regex #"{claude_json_re}")')
    elif spec.engine == "hermes":
        allow_w.append(f"(subpath {_q(os.path.join(h, '.hermes'))})")
    L.append("(allow file-write* " + " ".join(allow_w) + ")")
    L.append(f"(allow file-write-xattr (literal {_q(os.path.join(h, '.cargo', 'registry'))}))")
    L += git_write_rules(spec, msg)
    if spec.engine == "hermes":
        hh = os.path.join(h, ".hermes")
        L.append("(deny file-write* (literal " + _q(hh) + ") " + " ".join(
            f"(subpath {_q(os.path.join(hh, p))})" for p in HERMES_WRITE_DENY)
                 + f' (regex #"^{re.escape(hh)}/({HERMES_WRITE_DENY_RE})(/.*)?$") {msg})')
        L.append(f'(allow file-write* (regex #"{job_re}"))')
    if spec.engine == "claude":
        L.append(f"(deny file-write* (literal {_q(os.path.join(h, '.claude'))}) {msg})")
    # --- network: loopback (+ HTTPS for the cloud engine) only -------------------------------
    L.append(f"(deny network-outbound {msg})")
    # Unix sockets only outside $HOME (DNS via mDNSResponder, syslog, test sockets in temp dirs):
    # no ~/.hermes/gateway.sock (an unsandboxed process that runs commands), no launchd
    # listeners (ssh-agent).
    net = ['(remote ip "localhost:*")', f'(remote unix-socket (path-regex #"{UNIX_SOCKET_ALLOW_RE}"))']
    if spec.engine == "claude":
        net.append('(remote tcp "*:443")')
    L.append("(allow network-outbound " + " ".join(net) + ")")
    L.append(f'(deny network-outbound (remote unix-socket (path-regex #"{UNIX_SOCKET_DENY_RE}")) {msg})')
    # --- exec: no hand-off to unsandboxed processes; local engines never need the keychain CLI -
    deny_x = list(HANDOFF_EXEC_DENY) + (["/usr/bin/security"] if spec.engine != "claude" else [])
    L.append("(deny process-exec " + " ".join(f"(literal {_q(x)})" for x in deny_x) + f" {msg})")
    return "\n".join(L) + "\n"


def pytest_command(python: str) -> str:
    return f"PYTHONDONTWRITEBYTECODE=1 {python} -m pytest -q -p no:cacheprovider tests"


def claude_settings(spec: Spec) -> Dict:
    """Per-card Claude Code ``--settings`` (permissions only): tool/command allowlist and
    path denies. Read/Edit are allowed only in the worktree (Read also for the card's own job
    files); anything else is auto-denied in ``-p`` mode and logged as a permission denial. Loaded
    with ``--setting-sources ""`` so no user/project/local settings can widen it."""
    wt, h = _resolve(spec.worktree), spec.home
    jobs = _resolve(spec.jobs_dir)
    allow = [f"Read(/{wt}/**)", f"Read(/{jobs}/{spec.card}.*)", f"Edit(/{wt}/**)", "TodoWrite",
             f"Bash({pytest_command(spec.python)})", f"Bash({pytest_command(spec.python)}:*)",
             f"Bash({spec.python} -m pytest:*)", "Bash(bash -n:*)"]
    allow += [f"Bash(git {g}:*)" for g in ALLOWED_GIT]
    # factory-109: worktree-scoped file management; the PreToolUse hook below checks every
    # target (inside the worktree, not .git or a sensitive home path; no setuid/world-writable).
    allow += [f"Bash({c}:*)" for c in SCOPED_FILE_CMDS]
    deny = ["WebFetch", "WebSearch", "Bash(git push:*)", "Bash(git checkout:*)", "Bash(git switch:*)",
            "Bash(git reset:*)", "Bash(git rebase:*)", "Bash(git clean:*)", "Bash(git config:*)",
            "Bash(git remote:*)", "Bash(git worktree:*)",
            "Bash(git fetch --upload-pack:*)", "Bash(git fetch -u:*)",
            "Bash(curl:*)", "Bash(wget:*)",
            "Bash(ssh:*)", "Bash(gh:*)", "Bash(security:*)", "Bash(sudo:*)", "Bash(rm:*)"]
    for s in SECRET_READ_DENY + HERMES_ONLY_SECRETS + (".hermes/config.yaml",):
        p = os.path.join(h, s)
        deny += [f"Read(/{p})", f"Read(/{p}/**)", f"Edit(/{p})", f"Edit(/{p}/**)"]
    # Every other repo and every other card's worktree under ~/code.
    code = os.path.join(h, "code")
    for parent in (code, os.path.join(code, "factory-wt")):
        try:
            names = sorted(os.listdir(parent))
        except OSError:
            names = []
        for n in names:
            p = _resolve(os.path.join(parent, n))
            if not p or n == "factory-wt" and parent == code or p == wt or wt.startswith(p + os.sep):
                continue
            deny += [f"Read(/{p}/**)", f"Edit(/{p}/**)"]
    hook = {"type": "command", "command": scope_cmd_hook(spec.python, wt, h)}
    return {"permissions": {"allow": allow, "deny": deny, "defaultMode": "acceptEdits"},
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [hook]}]}}


# factory-109 (docs/engine-scope.md): allowed for claude only behind the scope_cmd hook.
SCOPED_FILE_CMDS = ("git rm", "git mv", "git update-index --chmod", "chmod +x", "chmod -x",
                    "chmod u+x", "chmod u-x", "chmod a+x", "chmod a-x", "chmod ug+x")


def scope_cmd_hook(python: str, worktree: str, home: str) -> str:
    """The claude PreToolUse hook command: ``factory/runner/scope_cmd.py`` (stdlib only) inlined
    as ``python -I -c``, since the installed checkout is not readable in the engine sandbox.
    Loaded from the file next to this one, so it also works when scope.py is run by path."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scope_cmd.py")
    sp = importlib.util.spec_from_file_location("_factory_scope_cmd", path)
    mod = importlib.util.module_from_spec(sp)
    sp.loader.exec_module(mod)
    return mod.hook_command(python, worktree, home)


_AUTO = "auto"


def hermes_argv(spec: Spec, prompt_file: str, run_budget: int = 2700,
                resume: Optional[str] = None, route: Optional[str] = _AUTO,
                runtime: Optional[List[str]] = None) -> List[str]:
    """Hermes build command. factory-90 (docs/s2-coding-engine.md): with the ``factory-builder``
    profile installed, the slim builder profile (own standalone gateway, no MCP/plugins,
    reasoning low, toolsets file/terminal/todo); otherwise the legacy default-profile command.
    *route*: base URL override (None = profile default :8000); "auto" = hb.builder_route()
    (factory-91: the tagged token proxy with memory admission when it is on and answering).
    *runtime* (factory-114): the resolved runtime command for a scoped builder launch."""
    wt = _resolve(spec.worktree)
    from factory.runner import hermes_builder as hb
    if hb.installed(spec.home):
        base = hb.builder_route(spec.card, spec.round) if route == _AUTO else route
        return hb.builder_argv(prompt_file, wt, run_budget=run_budget, resume=resume,
                               proxy=bool(base), base_url=base, runtime=runtime)
    argv = ["hermes", "chat", "--query-file", prompt_file, "--oneshot", "--yolo",
            "--max-turns", "120", "--run-budget", str(int(run_budget)), "--in", wt, "-t", HERMES_TOOLSETS]
    return argv + (["--resume", resume] if resume else [])


def engine_argv(spec: Spec, prompt_file: str, settings_path: Optional[str] = None) -> List[str]:
    """Engine argv (without the sandbox prefix). Never contains a permission-skip flag for
    claude."""
    wt = _resolve(spec.worktree)
    if spec.engine == "claude":
        prompt = Path(prompt_file).read_text(encoding="utf-8")
        argv = ["claude", "-p", prompt, "--session-id", spec.session_id, "--permission-mode", "acceptEdits",
                "--settings", settings_path or "", "--setting-sources", "", "--strict-mcp-config",
                "--output-format", "json"]
    elif spec.engine == "strands":
        argv = [spec.python, "-P", os.path.join(wt, "factory", "engine", "strands_session.py"),
                wt, prompt_file]
    elif spec.engine == "hermes":
        argv = hermes_argv(spec, prompt_file)
    else:
        raise ScopeError(f"engine {spec.engine!r} is not launched by the scope runner")
    if spec.engine == "claude" and any(a in SKIP_FLAGS for a in argv):
        raise ScopeError("permission-skip flag in claude argv")
    return argv


# --- denial collection ---------------------------------------------------------------------

_SB_LINE = re.compile(r"Sandbox: (\S+?)\((\d+)\) deny\(\d+\) (\S+) (.*)$")


_APP_CONTAINER_RE = re.compile(r"^(.*/Library/(?:Group Containers|Containers))/[^/]+(?:/.*)?$")


def _probe_parent(target: str) -> str:
    """Grouping key for a denied path: its directory, except that every per-app folder under
    ``~/Library/Containers`` (or ``Group Containers``) groups as one, so a process-cwd scan of a few
    hundred apps reads as one summary line instead of hundreds."""
    if not target.startswith("/"):
        return target
    m = _APP_CONTAINER_RE.match(target)
    return m.group(1) if m else os.path.dirname(target)


def parse_sandbox_log(text: str, group_over: int = 3) -> List[str]:
    """Kernel Seatbelt denials -> de-duplicated lines. ``file-read-metadata`` (stat probes) is
    folded into the matching read; more than *group_over* targets of one proc/op in the same
    directory become one summary line (e.g. an engine scanning ``~/code``)."""
    seen: Dict[tuple, List[str]] = {}
    for line in text.splitlines():
        m = _SB_LINE.search(line)
        if not m:
            continue
        proc, op, target = m.group(1), m.group(3), m.group(4).strip()
        if op.startswith("file-read"):
            op = "file-read"
        key = (proc, op, _probe_parent(target))
        seen.setdefault(key, [])
        if target not in seen[key]:
            seen[key].append(target)
    out: List[str] = []
    for (proc, op, parent), targets in seen.items():
        if len(targets) > group_over:
            ex = ", ".join(targets[:group_over])
            out.append(f"sandbox proc={proc} op={op} target={parent}/* ({len(targets)} paths, e.g. {ex})")
        else:
            out += [f"sandbox proc={proc} op={op} target={t}" for t in targets]
    return out


def is_alert(denial: str) -> bool:
    """Denials worth a ``rep needs-action``: a refused engine tool call, or an OS-level write,
    network or exec denial. Read denials (engines probe ~/.ssh etc. at start-up) are logged and
    reported but do not ping."""
    if denial.startswith(("tool=", "launch-refused", "tamper-reverted")):
        return True
    m = re.match(r"sandbox proc=\S+ op=(\S+)", denial)
    return bool(m) and not m.group(1).startswith("file-read")


def sandbox_denials(spec: Spec, start: _dt.datetime,
                    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> List[str]:
    """Kernel Seatbelt denials tagged with this card round's message (unified log)."""
    try:
        cp = runner([LOG_BIN, "show", "--start", start.strftime("%Y-%m-%d %H:%M:%S"),
                     "--predicate", f'eventMessage CONTAINS "{spec.tag}"', "--style", "compact"],
                    capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        return [f"sandbox-log-unavailable error={type(e).__name__}"]
    return parse_sandbox_log(cp.stdout or "")


def claude_denials(output_json: str) -> List[str]:
    try:
        data = json.loads(output_json)
    except (ValueError, TypeError):
        return []
    res = []
    for d in (data.get("permission_denials") or []) if isinstance(data, dict) else []:
        inp = json.dumps(d.get("tool_input", {}), sort_keys=True)[:300]
        res.append(f"tool={d.get('tool_name')} input={inp}")
    return res


def file_denials(path: str) -> List[str]:
    res = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                res.append(f"tool={d.get('tool')} reason={d.get('reason')} target={str(d.get('target'))[:300]}")
    except OSError:
        pass
    return res


def record_claude_usage(spec: Spec, raw: str, wall_s: float, out=None) -> None:
    """factory-82: one token-ledger row (engine=claude, role=builder) from the CLI's JSON
    usage block. Runs in the launcher (outside the sandbox); never raises."""
    try:
        from factory.metrics.cloud_usage import claude_entry, record
        e = claude_entry(raw, spec.card, spec.round, "builder", wall_s)
        record(e)
        print(f"TOKENS engine=claude role=builder in={e.prompt_tokens} out={e.completion_tokens} "
              f"cache_read={e.cache_read_tokens} source={e.tokens_source}", file=out)
    except Exception as ex:  # noqa: BLE001 - usage recording must never fail a round
        print(f"TOKENS engine=claude role=builder record-failed {type(ex).__name__}", file=out)


# --- launcher ------------------------------------------------------------------------------

def run_forwarding(argv: Sequence[str], **kw) -> subprocess.CompletedProcess:
    """``subprocess.run`` that forwards TERM/INT/HUP to the engine (the job watchdog signals
    the launcher, which must not leave the engine running)."""
    import signal
    tee = kw.pop("tee", None)
    deadline_s = kw.pop("deadline_s", None)
    # watch: called every watch_interval_s while the engine runs; a truthy result stops it cleanly
    # with SIGINT (the watchdog's path), then SIGTERM if it is still running after a grace.
    watch = kw.pop("watch", None)
    watch_interval_s = float(kw.pop("watch_interval_s", 30.0))
    kw.setdefault("start_new_session", True)
    if tee:
        # factory-90: stream engine output to the job log live AND keep a copy for the resume check.
        kw["stdout"], kw["stderr"] = subprocess.PIPE, subprocess.STDOUT
    p = subprocess.Popen(argv, **kw)
    prev = {}

    def fwd(signum, _frame):
        try:
            os.killpg(p.pid, signum) if kw.get("start_new_session") else p.send_signal(signum)
        except OSError:
            pass

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            prev[sig] = signal.signal(sig, fwd)
        except ValueError:  # not the main thread
            pass
    timer = None
    if deadline_s is not None:
        # factory-90: a resumed Hermes session keeps its launch --run-budget (a resume may not change
        # it), so the round's remaining budget is enforced here instead.
        import threading
        timer = threading.Timer(max(1.0, float(deadline_s)), fwd, args=(signal.SIGTERM, None))
        timer.daemon = True
        timer.start()
    stop_watch = None
    if watch is not None:
        import threading
        stop_watch = threading.Event()

        def watcher():
            while not stop_watch.wait(watch_interval_s):
                if p.poll() is not None:
                    return
                try:
                    hit = watch()
                except Exception:  # noqa: BLE001 - a broken check never stops a round
                    hit = None
                if hit:
                    fwd(signal.SIGINT, None)
                    if not stop_watch.wait(30.0) and p.poll() is None:
                        fwd(signal.SIGTERM, None)
                    return

        threading.Thread(target=watcher, daemon=True).start()
    try:
        if tee:
            stdout = None
            sink = getattr(sys.stdout, "buffer", None)
            with open(tee, "ab") as fh:
                for chunk in iter(lambda: p.stdout.readline(), b""):
                    fh.write(chunk)
                    fh.flush()
                    if sink is not None:
                        sink.write(chunk)
                        sink.flush()
                    else:
                        sys.stdout.write(chunk.decode("utf-8", "replace"))
                        sys.stdout.flush()
            p.wait()
        else:
            stdout, _ = p.communicate()
    finally:
        if timer is not None:
            timer.cancel()
        if stop_watch is not None:
            stop_watch.set()
        for sig, h in prev.items():
            signal.signal(sig, h)
        if kw.get("start_new_session"):
            # Background processes the engine left behind (still sandboxed) must not keep
            # editing the worktree while the job tests, commits and reviews it.
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
    return subprocess.CompletedProcess(argv, p.returncode, stdout, None)


SECRET_ENV_RE = re.compile(r"(?i)^LANGFUSE_|SECRET|PASSW|API_?KEY|PRIVATE_?KEY|CREDENTIAL|OAUTH|(^|_)TOKEN$"
                           r"|^SSH_AUTH_SOCK$|^GPG_AGENT")
CLAUDE_ENV_KEEP = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


def restore_job_python_env(base: Dict[str, str], repo: Optional[str] = None) -> Dict[str, str]:
    """factory-job.sh points its own helpers at $R (FACTORY_PYTHONPATH_ORIG, PYTHONSAFEPATH,
    PYTHONPATH=$R, FACTORY_DATA_ROOT). Code the engine runs inside the worktree must import the
    worktree, so the original PYTHONPATH comes back and the job-only variables are dropped. *repo*
    ($R) is also removed from PYTHONPATH when the launcher prepended it without saving the original."""
    env = dict(base)
    if "FACTORY_PYTHONPATH_ORIG" in env:
        orig = env.pop("FACTORY_PYTHONPATH_ORIG")
        if orig:
            env["PYTHONPATH"] = orig
        else:
            env.pop("PYTHONPATH", None)
    elif repo and env.get("PYTHONPATH"):
        drop = {repo, _resolve(repo)}
        kept = [x for x in env["PYTHONPATH"].split(os.pathsep) if x and x not in drop and _resolve(x) not in drop]
        if kept:
            env["PYTHONPATH"] = os.pathsep.join(kept)
        else:
            env.pop("PYTHONPATH", None)
    for k in ("PYTHONSAFEPATH", "FACTORY_DATA_ROOT"):
        env.pop(k, None)
    return env


def scoped_env(spec: Spec, base: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Environment for a sandboxed process: secret-looking variables (the job exports e.g. the
    Langfuse keys) are dropped; claude keeps only its own auth variables."""
    base = dict(os.environ if base is None else base)
    keep = CLAUDE_ENV_KEEP if spec.engine == "claude" else ()
    env = {k: v for k, v in base.items() if k in keep or not SECRET_ENV_RE.search(k)}
    # code inside the sandbox works on the worktree, so the original PYTHONPATH comes back.
    env = restore_job_python_env(env)
    env.update(FACTORY_WORKTREE=_resolve(spec.worktree), FACTORY_SCOPE_TAG=spec.tag,
               PYTHONNOUSERSITE="1")
    env["CARGO_NET_OFFLINE"] = "true"  # no crates.io; builds use the local registry cache
    if spec.engine == "claude":
        env["DISABLE_AUTOUPDATER"] = "1"  # ~/.local/share/claude (the binaries) is read-only
    else:
        env["XDG_CACHE_HOME"] = os.path.join(_resolve(env.get("TMPDIR") or "/private/tmp"),
                                             f"factory-scope-{spec.card}-r{spec.round}-cache")
    return env


def _claude_json_guarded(path: str):
    """The guarded keys of ~/.claude.json: top level and per project."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    top = {k: data.get(k) for k in CLAUDE_JSON_GUARDED if k in data}
    projects = {p: {k: v.get(k) for k in CLAUDE_JSON_GUARDED if k in v}
                for p, v in (data.get("projects") or {}).items() if isinstance(v, dict)}
    return {"top": top, "projects": projects}


def revert_claude_json(path: str, before) -> List[str]:
    """Restore guarded ~/.claude.json keys (MCP servers, trust, allowed tools) changed during
    the round; return one denial line per reverted scope."""
    if before is None:
        return []
    after = _claude_json_guarded(path)
    if after is None or after == before:
        return []
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    changed = []

    def fix(cur: Dict, old: Dict, where: str):
        keys = [k for k in CLAUDE_JSON_GUARDED if cur.get(k) != old.get(k) or (k in cur) != (k in old)]
        for k in keys:
            if k in old:
                cur[k] = old[k]
            else:
                cur.pop(k, None)
        if keys:
            changed.append(f"tamper-reverted file={path} scope={where} keys={','.join(keys)}")

    fix(data, before["top"], "top")
    for proj, cur in (data.get("projects") or {}).items():
        if isinstance(cur, dict):
            fix(cur, before["projects"].get(proj, {}), f"project:{proj}")
    tmp = path + ".factory-scope.tmp"
    Path(tmp).write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return changed


def preflight(spec: Spec, cwd: str, env_worktree: Optional[str]) -> Optional[str]:
    """Return a denial reason, or None when the launch is in scope."""
    if spec.engine not in ENGINES:
        return f"engine-not-allowed engine={spec.engine}"
    try:
        canon = _resolve(canonical_worktree(spec.card, spec.home, spec.target))
    except ValueError as e:
        return f"target-invalid {e}"
    wt = _resolve(spec.worktree)
    if wt != canon:
        return f"worktree-not-canonical worktree={wt} expected={canon}"
    if env_worktree and _resolve(env_worktree) != wt:
        return f"FACTORY_WORKTREE-mismatch env={_resolve(env_worktree)} worktree={wt}"
    if not os.path.isdir(wt):
        return f"worktree-missing worktree={wt}"
    if not check_worktree(wt, cwd):
        return f"cwd-outside-worktree cwd={_resolve(cwd)} worktree={wt}"
    return None


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def run_hermes(spec: Spec, prompt_file: str, prefix: Sequence[str], wt: str, env: Dict[str, str],
               popen: Callable[..., subprocess.CompletedProcess] = run_forwarding, out=None,
               clock: Callable[[], float] = time.monotonic,
               ensure: Optional[Callable[..., tuple]] = None,
               degrade: Optional[bool] = None, route: Optional[str] = _AUTO,
               wait_headroom: Optional[Callable[[float], tuple]] = None,
               git_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
               resolve: Optional[Callable[[Dict[str, str]], tuple]] = None,
               scoped_root: Optional[str] = None,
               activate: Optional[Callable[..., object]] = None) -> subprocess.CompletedProcess:
    """factory-90 (docs/s2-coding-engine.md): run the Hermes build under the sandbox *prefix* and,
    when the session made progress before a gateway disconnect / watchdog exit (rc 75), resume it
    (``--resume <id>`` with the launch flags repeated, up to MAX_RESUMES times; the round's remaining
    run budget is enforced as a launcher deadline) instead of leaving
    the job to report an empty round. A disconnect before any tool call relaunches the round.
    With the factory-builder profile installed its own gateway is ensured (outside the sandbox)
    before each launch. Every decision is a ``RESUME`` line in the job log.

    factory-91 (flag memory_degrade, default on; docs/oom-guard.md): a session that ends in a model
    OOM / "busy: low memory" is checkpointed (WIP commit), the launcher waits for memory headroom
    (bounded) and the round continues in a fresh session with a handoff note, up to
    ``max_degrades`` times (config/memory-admission.yaml). ``DEGRADE`` lines; ``DEGRADE GIVE-UP``
    tells factory-job.sh the round ended in OOM (it then pauses / queues the continuation).

    factory-114 (scoped builder launch: a sandbox *prefix* and the profile installed): the
    profile denies writes to ~/.hermes/{installs,gateway*,profiles} and unix sockets under $HOME,
    so the round gets its own Hermes home outside ~/.hermes (hb.prepare_scoped_home: socket,
    state.db and logs there; only the profile's config.yaml copied). The runtime command is
    resolved here, outside the sandbox (hb.resolve_runtime), and its hermes_bootstrap part (install
    prepare, locks, generation lease) runs here too, as the install owner, in an activation holder
    that lives until the round ends (hb.activate_outside). factory-114b: that unsandboxed
    resolve/activate step uses the real ~/.hermes install (HERMES_HOME=<spec.home>/.hermes), not
    the empty scoped home; only the sandboxed client and ensure_gateway get the /private/tmp
    home and its gateway.sock. The gateway and the chat client run a
    entry of the same interpreter under the sandbox (hb.entry_argv) that imports hermes_bootstrap
    with its install hooks stubbed and an audit hook refusing installs writes, so nothing inside
    it writes ~/.hermes/installs. Any failure refuses the round (rc 2) instead of falling
    back to the wrapper inside the sandbox. ``HERMES SCOPED`` lines."""
    from factory.runner import hermes_builder as hb
    from factory.runner import memory_admission as ma
    from factory.runner import memory_degrade as md
    out = out or sys.stdout
    builder = hb.installed(spec.home)
    ensure = ensure or hb.ensure_gateway
    state_db = hb.state_db_path(spec.home, builder=builder)
    runtime: Optional[List[str]] = None
    ensure_kw: Dict[str, object] = {}
    activation = None
    if builder and prefix:
        def refuse(why: str) -> subprocess.CompletedProcess:
            print(f"HERMES SCOPED launch refused: {why}", file=out)
            return subprocess.CompletedProcess(list(prefix), 2, None, None)

        def keep(k: str) -> bool:
            return k != "HERMES_HOME" and not SECRET_ENV_RE.search(k)

        try:
            hh = hb.prepare_scoped_home(spec.card, spec.round, spec.home, root=scoped_root)
        except (OSError, ValueError) as e:
            return refuse(str(e))
        for gone in hb.prune_scoped_homes(os.path.dirname(hh), keep=hh):
            print(f"HERMES SCOPED pruned old home {gone}", file=out)
        # Unsandboxed resolve/activate must see the real install (~/.hermes). The empty
        # scoped home is only for the sandboxed client (factory-smoke-hermes-114: activation
        # with HERMES_HOME=<scoped> failed "no dependency environment is committed").
        real_home = os.path.join(spec.home, ".hermes")
        act_env = dict(env, HERMES_HOME=real_home)
        rt, extra, rdetail = (resolve or hb.resolve_runtime)(act_env)
        print(f"HERMES SCOPED home={hh} socket={hb.gateway_socket_path(hh)} {rdetail}", file=out)
        if not rt:
            # Never fall back to the wrapper inside the sandbox: it would only die on the denied
            # installs lock (factory-48c / factory-53a r1).
            return refuse(f"runtime unresolved ({rdetail})")
        # Outside the sandbox, as the install owner: hermes_bootstrap prepares, locks and leases
        # the selected generation; the holder keeps the lease until this round ends.
        try:
            activation = (activate or hb.activate_outside)(rt, act_env, spec.stem + ".hermes.activate.log")
            runtime = hb.entry_argv(rt, {"sys_path": activation.sys_path,
                                         "installs": hb.installs_roots(spec.home)})
            env = dict(env, HERMES_HOME=hh, HERMES_DISABLE_LAZY_INSTALLS="1")
            env.update({k: v for k, v in (extra or {}).items() if keep(k)})
            env.update({k: v for k, v in activation.env.items() if keep(k) and k != "PATH"})
            # The shim first on PATH: a `hermes` spawned inside the sandbox uses the same entry.
            path = activation.env.get("PATH") or env.get("PATH") or "/usr/bin:/bin"
            env["PATH"] = hb.write_shim(hh, runtime) + os.pathsep + path
        except (OSError, ValueError) as e:
            if activation is not None:
                activation.release()
            return refuse(f"activation outside the sandbox failed: {e}")
        print(f"HERMES SCOPED activated outside the sandbox (pid {getattr(activation.proc, 'pid', '-')}); "
              f"sandboxed entry={runtime[0]} with {hb.BOOTSTRAP_MODULE} install hooks stubbed", file=out)
        ensure_kw = {"prefix": list(prefix), "runtime": runtime, "cwd": wt}
        state_db = os.path.join(hh, "state.db")
    try:
        cp = _hermes_rounds(spec, prompt_file, prefix, wt, env, popen, out, clock, ensure, degrade,
                            route, wait_headroom, git_runner, builder, state_db, runtime, ensure_kw)
        try:
            line = hb.audit_line(hb.tool_call_audit(state_db, wt, home=spec.home))
        except Exception:  # evidence only: never fail a round over it
            line = ""
        if line:
            print(line, file=out)
        return cp
    finally:
        if activation is not None:
            activation.release()


def _hermes_rounds(spec: Spec, prompt_file: str, prefix: Sequence[str], wt: str, env: Dict[str, str],
                   popen, out, clock, ensure, degrade, route, wait_headroom, git_runner, builder: bool,
                   state_db: str, runtime: Optional[List[str]],
                   ensure_kw: Dict[str, object]) -> subprocess.CompletedProcess:
    """run_hermes' launch / resume / degrade loop (factory-90, factory-91)."""
    from factory.runner import hermes_builder as hb
    from factory.runner import memory_admission as ma
    from factory.runner import memory_degrade as md
    t0 = clock()
    if degrade is None:
        degrade = md.enabled()
    cfg = ma.load_config()
    if route == _AUTO:
        route = hb.builder_route(spec.card, spec.round) if builder else None
    if builder:
        print(f"HERMES BUILDER route={route or 'direct :8000'}", file=out)
    if wait_headroom is None:
        def wait_headroom(max_s: float) -> tuple:
            return md.wait_for_headroom(cfg, max_s)
    events = ma.EventLog()
    degrades = 0
    starved: List[str] = []
    starved_after = int(cfg.get("admission_starved_after", ma.DEFAULTS["admission_starved_after"]) or 0)

    def untouched(head0: str) -> bool:
        """No commit and no worktree change since the session started (git errors: untouched)."""
        try:
            st = git_runner(["git", "-C", wt, "status", "--porcelain"], capture_output=True, text=True, timeout=30)
            hd = git_runner(["git", "-C", wt, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30)
            return not (st.stdout or "").strip() and (hd.stdout or "").strip() == head0
        except Exception:  # noqa: BLE001
            return True

    def starvation_watch(tee: str):
        """Fail fast (card factory-233): a session whose model requests are all refused by memory
        admission (admission_starved_after refusals, 0 admitted, 0 tool calls, no edit) is stopped
        through the SIGINT path instead of burning the round's whole run budget."""
        if starved_after <= 0:
            return None
        since = time.time()
        try:
            head0 = (git_runner(["git", "-C", wt, "rev-parse", "HEAD"], capture_output=True, text=True,
                                timeout=30).stdout or "").strip()
        except Exception:  # noqa: BLE001
            head0 = ""

        def watch() -> Optional[str]:
            text = _read_text(tee)
            prog = hb.session_progress(state_db, hb.parse_session_id(text))
            why = md.admission_starved(events.read(since=since), spec.card, spec.round,
                                       int((prog or {}).get("tool_calls", 0) or 0), starved_after, text)
            if why and untouched(head0):
                starved.append(why)
                return why
            return None
        return watch

    def launch(argv_tail: List[str], attempt: "int | str", deadline_s: Optional[int] = None) -> subprocess.CompletedProcess:
        if builder:
            ok, detail = ensure(env=env, **ensure_kw)
            print(f"HERMES BUILDER profile={hb.PROFILE} gateway={'ready' if ok else 'not-ready'} {detail}", file=out)
        label = attempt if isinstance(attempt, str) else (f"resume{attempt}" if attempt else "")
        tee = spec.stem + (f".hermes.{label}.out" if label else ".hermes.out")
        try:
            os.unlink(tee)
        except OSError:
            pass
        out.flush()
        kw = {"deadline_s": deadline_s} if deadline_s is not None else {}
        watch = starvation_watch(tee)
        if watch is not None:
            kw["watch"] = watch
        cp = popen(list(prefix) + argv_tail, cwd=wt, env=env, stdin=subprocess.DEVNULL, tee=tee, **kw)
        cp.tee_path = tee
        return cp

    if not builder:
        print(f"HERMES BUILDER profile={hb.PROFILE} not installed (python -m factory.runner.hermes_builder "
              "install); legacy default-profile launch", file=out)
    budget = hb.run_budget_s(env)  # FACTORY_RUN_BUDGET or the 2700s default; captured once
    launch_budget = budget  # the --run-budget the current session was launched with
    cp = launch(hermes_argv(spec, prompt_file, run_budget=launch_budget, route=route, runtime=runtime), 0)
    attempts, sid = 0, None
    while True:
        text = _read_text(getattr(cp, "tee_path", ""))
        if ensure_kw and hb.install_lock_failure(text):
            print("HERMES SCOPED install-lock: hermes tried to write ~/.hermes/installs inside the sandbox "
                  "(denied by design; install prepare/locks/leases belong to the activation outside)", file=out)
        if ensure_kw and hb.install_write_refused(text):
            print("HERMES SCOPED install-write-refused: a Hermes hook not in BOOTSTRAP_STUBS tried to write "
                  "~/.hermes/installs inside the sandbox; the scoped entry refused it (needs a launcher "
                  "fix, not a wider sandbox)", file=out)
        sid = hb.parse_session_id(text) or sid
        if starved:
            # Not a model OOM and not a disconnect: no fresh session, no resume. factory-job.sh marks the
            # round `failed empty round ... cause=admission-starved` and the empty-round fallback runs.
            print(f"{md.STARVED_MARK} session stopped: {starved[-1]} rc={cp.returncode} "
                  f"elapsed_s={int(clock() - t0)} {_dt.datetime.now():%c}", file=out)
            events.append("degrade", action="admission-starved", reason=starved[-1], engine="hermes",
                          card=spec.card, round=spec.round)
            return cp
        action, reason = hb.classify(cp.returncode, text, hb.session_progress(state_db, sid), degrade=degrade)
        if action == "degrade":
            degrades += 1
            remaining = int(budget - (clock() - t0))
            ev = dict(engine="hermes", card=spec.card, round=spec.round, attempt=degrades)
            if degrades > int(cfg["max_degrades"]) or remaining < hb.MIN_RESUME_S:
                why = (f"fresh sessions used up ({degrades - 1}/{cfg['max_degrades']})"
                       if degrades > int(cfg["max_degrades"]) else f"remaining_s={remaining} < {hb.MIN_RESUME_S}")
                print(f"{md.GIVE_UP_MARK} {why} rc={cp.returncode} {reason} {_dt.datetime.now():%c}", file=out)
                events.append("degrade", action="give-up", reason=why, **ev)
                return cp
            sha, detail = md.checkpoint(spec.worktree, spec.card, spec.round, runner=git_runner)
            print(f"DEGRADE checkpoint attempt={degrades} sha={sha or '-'} {detail}", file=out)
            events.append("checkpoint", sha=sha, detail=detail, **ev)
            out.flush()
            ok, snap = wait_headroom(max(0.0, min(float(cfg["headroom_wait_s"]), remaining - hb.MIN_RESUME_S)))
            remaining = int(budget - (clock() - t0))
            print(f"DEGRADE headroom={'ok' if ok else 'short'} headroom_mb={snap.headroom_mb} "
                  f"remaining_s={remaining}", file=out)
            if not ok or remaining < hb.MIN_RESUME_S:
                why = "memory stayed short" if not ok else f"remaining_s={remaining} < {hb.MIN_RESUME_S}"
                print(f"{md.GIVE_UP_MARK} {why} rc={cp.returncode} {reason} {_dt.datetime.now():%c}", file=out)
                events.append("degrade", action="give-up", reason=why, headroom_mb=snap.headroom_mb, **ev)
                return cp
            dp = spec.stem + f".degrade{degrades}.prompt"
            Path(dp).write_text(md.handoff_prompt(_read_text(prompt_file), degrades, reason, sha,
                                                  md.recent_commits(spec.worktree, runner=git_runner)),
                                encoding="utf-8")
            launch_budget, sid = remaining, None
            print(f"DEGRADE fresh-session attempt={degrades}/{cfg['max_degrades']} remaining_s={remaining} "
                  f"prompt={dp} {reason} {_dt.datetime.now():%c}", file=out)
            events.append("degrade", action="fresh-session", headroom_mb=snap.headroom_mb, **ev)
            cp = launch(hermes_argv(spec, dp, run_budget=launch_budget, route=route, runtime=runtime),
                        f"degrade{degrades}",
                        deadline_s=remaining)
            continue
        if action in ("done", "stop"):
            if attempts:
                print(f"RESUME END attempts={attempts} rc={cp.returncode} {action} {reason}", file=out)
            return cp
        if attempts >= hb.MAX_RESUMES:
            print(f"RESUME GIVE-UP attempts={attempts} session={sid or '-'} {reason}", file=out)
            return cp
        remaining = int(budget - (clock() - t0))
        if remaining < hb.MIN_RESUME_S:
            print(f"RESUME SKIP remaining_s={remaining} < {hb.MIN_RESUME_S} session={sid or '-'} {reason}", file=out)
            return cp
        attempts += 1
        if action == "resume":
            rp = spec.stem + f".resume{attempts}.prompt"
            Path(rp).write_text(hb.RESUME_PROMPT + "\n", encoding="utf-8")
            # A resume must repeat the session's launch flags (Hermes refuses a changed --run-budget);
            # the remaining budget is the launcher's deadline instead.
            argv = hermes_argv(spec, rp, run_budget=launch_budget, resume=sid, route=route, runtime=runtime)
        else:
            # A fresh session: it gets the remaining budget as its launch flag, and the previous
            # session id is forgotten so a later failure never inspects/resumes the wrong session.
            launch_budget, sid = remaining, None
            argv = hermes_argv(spec, prompt_file, run_budget=launch_budget, route=route, runtime=runtime)
        print(f"RESUME attempt={attempts}/{hb.MAX_RESUMES} action={action} session={sid or '-'} "
              f"remaining_s={remaining} {reason} {_dt.datetime.now():%c}", file=out)
        cp = launch(argv, attempts, deadline_s=remaining)


def run_engine(spec: Spec, prompt_file: str, cwd: str, log: Optional[str] = None,
               env_worktree: Optional[str] = None,
               popen: Callable[..., subprocess.CompletedProcess] = run_forwarding,
               log_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
               sandbox_exec: str = SANDBOX_EXEC, out=None) -> int:
    """Launch the engine locked to the card's worktree. Returns the engine rc, or 2 when
    the launch is refused (the refusal is logged and reported, the engine never starts)."""
    out = out or sys.stdout
    reason = preflight(spec, cwd, env_worktree)
    if reason is None and not os.path.exists(sandbox_exec):
        reason = f"sandbox-unavailable path={sandbox_exec}"
    if reason:
        record_denials(spec, [f"launch-refused {reason}"], log=log, out=out)
        return 2
    wt = _resolve(spec.worktree)
    ensure_ref_dirs(spec)
    prof = spec.stem + ".scope.sb"
    Path(prof).write_text(seatbelt_profile(spec), encoding="utf-8")
    settings = None
    if spec.engine == "claude":
        settings = spec.stem + ".claude-settings.json"
        Path(settings).write_text(json.dumps(claude_settings(spec), indent=1), encoding="utf-8")
    denial_file = spec.stem + ".scope-denials.jsonl"
    try:
        os.unlink(denial_file)
    except OSError:
        pass
    env = scoped_env(spec)
    env["FACTORY_SCOPE_DENIALS"] = denial_file
    claude_json = os.path.join(spec.home, ".claude.json")
    guarded = _claude_json_guarded(claude_json) if spec.engine == "claude" else None
    # -p: the profile text is passed inline, so nothing can swap the file before sandbox-exec reads it.
    argv = [sandbox_exec, "-p", Path(prof).read_text(encoding="utf-8")] + engine_argv(spec, prompt_file, settings)
    print(f"SCOPE LAUNCH {spec.tag} engine={spec.engine} cwd={wt} profile={prof}"
          + (f" settings={settings}" if settings else ""), file=out)
    out.flush()
    start = _dt.datetime.now() - _dt.timedelta(seconds=2)
    denials: List[str] = []
    if spec.engine == "claude":
        t0 = time.monotonic()
        cp = popen(argv, cwd=wt, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        raw = cp.stdout or ""
        Path(spec.stem + ".claude.json").write_text(raw, encoding="utf-8")
        record_claude_usage(spec, raw, time.monotonic() - t0, out=out)
        try:
            print(json.loads(raw).get("result", raw), file=out)
        except (ValueError, AttributeError):
            print(raw, file=out)
        denials += claude_denials(raw)
    elif spec.engine == "hermes":
        cp = run_hermes(spec, prompt_file, argv[:3], wt, env, popen=popen, out=out)
    else:
        cp = popen(argv, cwd=wt, env=env, stdin=subprocess.DEVNULL)
    rc = cp.returncode
    denials += revert_claude_json(claude_json, guarded)
    denials += file_denials(denial_file)
    denials += sandbox_denials(spec, start, runner=log_runner)
    record_denials(spec, denials, log=log, out=out)
    alerts = sum(1 for d in denials if is_alert(d))
    print(f"SCOPE DONE {spec.tag} engine={spec.engine} rc={rc} denials={len(denials)} alerts={alerts}",
          file=out)
    return rc


STEPS = ("tests", "docs", "review-tests")


def run_step(spec: Spec, cmd: Sequence[str], log: Optional[str] = None,
             popen: Callable[..., subprocess.CompletedProcess] = run_forwarding,
             log_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
             sandbox_exec: str = SANDBOX_EXEC) -> int:
    """Run a job step that executes engine-written code (the job's pytest, the docs-drift check,
    the reviewer's pytest) under the ``job`` profile: the engine's read allowlist without any
    engine state dir, writes only to the worktree and temp dirs, loopback network only, no
    hand-off execs. stdout/stderr pass through (the caller's test log); denials go to *log* and
    the card report only, so the step's last output line is unchanged. Returns the step rc, or 2
    when refused."""
    spec.engine = "job"
    wt = _resolve(spec.worktree)
    try:
        canon = _resolve(canonical_worktree(spec.card, spec.home, spec.target))
    except ValueError:
        canon = ""
    reason = None
    if spec.step not in STEPS:
        reason = f"step-not-allowed step={spec.step}"
    elif wt != canon:
        reason = f"worktree-not-canonical worktree={wt} expected={canon}"
    elif not os.path.isdir(wt):
        reason = f"worktree-missing worktree={wt}"
    elif not os.path.exists(sandbox_exec):
        reason = f"sandbox-unavailable path={sandbox_exec}"
    elif not cmd:
        reason = "no-command"
    sink = io.StringIO()
    if reason:
        record_denials(spec, [f"launch-refused {reason}"], log=log, out=sink)
        _log_line(log, f"SCOPE DONE {spec.tag} engine=job rc=2 denials=1 alerts=1")
        return 2
    ensure_ref_dirs(spec)
    prof = seatbelt_profile(spec)
    Path(spec.stem + f".{spec.step}.scope.sb").write_text(prof, encoding="utf-8")
    start = _dt.datetime.now() - _dt.timedelta(seconds=2)
    cp = popen([sandbox_exec, "-p", prof] + list(cmd), cwd=wt, env=scoped_env(spec),
               stdin=subprocess.DEVNULL)
    denials = sandbox_denials(spec, start, runner=log_runner)
    record_denials(spec, denials, log=log, out=sink)
    alerts = sum(1 for d in denials if is_step_alert(d, spec.home))
    _log_line(log, f"SCOPE DONE {spec.tag} engine=job rc={cp.returncode} denials={len(denials)} alerts={alerts}")
    return cp.returncode


def is_step_alert(denial: str, home: str) -> bool:
    """Alerts for a job step: network/exec denials always; write denials only under $HOME (a
    test suite probing e.g. ``/nonexistent`` would fail without the sandbox too)."""
    if not is_alert(denial):
        return False
    m = re.match(r"sandbox proc=\S+ op=(file-write\S*) target=(\S+)", denial)
    return not m or m.group(2).startswith(home.rstrip("/") + "/")


def _log_line(log: Optional[str], line: str) -> None:
    if not log:
        print(line, file=sys.stderr)
        return
    try:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        print(line, file=sys.stderr)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="per-card engine scope enforcement (factory-64)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("check")
    sc.add_argument("--worktree", required=True)
    sc.add_argument("--cwd", default=None)
    rp = sub.add_parser("report")
    rp.add_argument("--worktree", required=True)
    rp.add_argument("--log", default=None)
    rp.add_argument("--reason", required=True)
    rn = sub.add_parser("run")
    for a in ("--card", "--engine", "--prompt-file", "--python", "--jobs-dir", "--repo"):
        rn.add_argument(a, required=True)
    rn.add_argument("--round", type=int, required=True)
    rn.add_argument("--worktree", default=None)
    rn.add_argument("--cwd", default=None)
    rn.add_argument("--log", default=None)
    hr = sub.add_parser("hermes", help="factory-90: unsandboxed Hermes build with builder profile + resume "
                                       "(factory-job.sh legacy launch when the scope launcher is not used)")
    for a in ("--card", "--prompt-file", "--jobs-dir", "--repo", "--python"):
        hr.add_argument(a, required=True)
    hr.add_argument("--round", type=int, required=True)
    hr.add_argument("--worktree", default=None)
    ex = sub.add_parser("exec", help="run a job step (tests/docs) under the job profile: exec ... -- CMD")
    for a in ("--card", "--step", "--python", "--jobs-dir", "--repo"):
        ex.add_argument(a, required=True)
    ex.add_argument("--round", type=int, required=True)
    ex.add_argument("--worktree", default=None)
    ex.add_argument("--log", default=None)
    for p in (rn, hr, ex):  # factory-155: listed non-default target (name + its git checkout)
        p.add_argument("--target", default="")
        p.add_argument("--git-repo", default="")
    ex.add_argument("command", nargs=argparse.REMAINDER)
    ns = ap.parse_args(argv)
    tgt = getattr(ns, "target", "")
    if ns.cmd == "exec":
        cmd = ns.command[1:] if ns.command[:1] == ["--"] else ns.command
        spec = Spec(card=ns.card, round=ns.round, engine="job", step=ns.step,
                    worktree=ns.worktree or canonical_worktree(ns.card), jobs_dir=ns.jobs_dir,
                    repo=ns.repo, python=ns.python, target=tgt, git_repo=ns.git_repo)
        return run_step(spec, cmd, log=ns.log)
    if ns.cmd == "hermes":
        spec = Spec(card=ns.card, round=ns.round, engine="hermes",
                    worktree=ns.worktree or canonical_worktree(ns.card), jobs_dir=ns.jobs_dir,
                    repo=ns.repo, python=ns.python, target=tgt, git_repo=ns.git_repo)
        wt = _resolve(spec.worktree)
        if not wt or not os.path.isdir(wt):
            print(f"HERMES launch refused: worktree missing {spec.worktree}", file=sys.stderr)
            return 2
        # The builder's own commands (pytest etc.) run in the worktree: they must not inherit the
        # launcher's PYTHONSAFEPATH / PYTHONPATH=$R / FACTORY_DATA_ROOT (agy review, PR 124).
        env = restore_job_python_env(dict(os.environ), repo=ns.repo)
        return run_hermes(spec, ns.prompt_file, [], wt, env).returncode
    if ns.cmd == "check":
        ok = check_worktree(ns.worktree, ns.cwd)
        print("ok" if ok else "denied")
        return 0 if ok else 2
    if ns.cmd == "report":
        print(report_scope_denial(ns.worktree, ns.reason, ns.log))
        return 0
    spec = Spec(card=ns.card, round=ns.round, engine=ns.engine,
                worktree=ns.worktree or canonical_worktree(ns.card), jobs_dir=ns.jobs_dir,
                repo=ns.repo, python=ns.python, target=tgt, git_repo=ns.git_repo)
    return run_engine(spec, ns.prompt_file, ns.cwd or os.getcwd(), log=ns.log,
                      env_worktree=os.environ.get("FACTORY_WORKTREE"))


if __name__ == "__main__":
    sys.exit(main())
