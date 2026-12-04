"""factory-109: worktree-scoped file-management commands for the engine scope gate.

factory-64 (docs/engine-scope.md) left ``git rm``, ``git mv``, ``chmod +x``/``-x`` and
``git update-index --chmod`` outside every engine's allowlist, so review findings that asked for
those mechanical fixes came back as empty rounds. :func:`check` decides one shell command line:
it returns ``None`` when the command is allowed (it contains none of these commands, or every
target of every one of them stays inside the card's own worktree) and a refusal reason otherwise.

Still refused:

* any target outside the worktree (after resolving symlinks; for ``chmod`` the link target),
  inside the worktree's ``.git``, or under a sensitive home path (``~/.hermes``, ``~/.ssh``, …);
* any ``chmod`` that grants setuid/setgid/sticky or world-writable permission, uses ``=`` or
  an option (``-R``, ``-h``, …), or a reference file;
* targets the gate cannot see statically: ``$``-expansion, backticks, ``~``, redirections,
  git pathspec magic (``:/``…), ``--pathspec-from-file``, and git global options that move the
  repo (``-C``, ``--git-dir``, ``--work-tree``, ``-c``).

Stdlib only and self-contained: the claude settings embed this file's source as an inline
``python -I -c`` PreToolUse hook (:func:`hook_main`), because the installed checkout is not
readable inside the engine sandbox. The Seatbelt profile still limits writes to the worktree.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shlex
import sys
import time

# Paths under $HOME that no engine command may touch, even if a worktree were placed inside one.
SENSITIVE_HOME = (".hermes", ".ssh", ".aws", ".gnupg", ".config", ".claude", ".claude.json",
                  ".netrc", ".git-credentials", ".npmrc", ".pypirc", ".kube", ".docker",
                  ".password-store", ".gemini", "Library")
_OPS = {"&&", "||", ";", "|", "&", "\n", ";;", "|&"}
_SYMBOLIC = re.compile(r"^([ugoa]*)([+-])([rwxX]+)$")
_GIT_SUBS = ("rm", "mv", "update-index")
# git global options that take the next token as their value.
_GIT_VALUE_OPTS = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
                   "--exec-path", "--super-prefix")


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


def _target_ok(arg: str, cwd: str, wt: str, home: str, follow: bool) -> str | None:
    """None if *arg* (a path, maybe a glob) is a safe target inside *wt*; else a reason."""
    if not arg or arg.startswith("~") or "$" in arg or "`" in arg:
        return f"unresolvable-target {arg!r}"
    pattern = os.path.join(cwd, arg)
    paths = glob.glob(pattern) if glob.has_magic(arg) else []
    for p in paths or [pattern]:
        if follow:
            r = os.path.realpath(p)
        else:  # git rm/mv act on a symlink itself, not its target
            r = os.path.join(os.path.realpath(os.path.dirname(os.path.normpath(p))),
                             os.path.basename(os.path.normpath(p)))
        if home:
            for s in SENSITIVE_HOME:
                if _inside(r, os.path.join(home, s)):
                    return f"sensitive-path {r}"
        if not _inside(r, wt):
            return f"outside-worktree {r}"
        if _inside(r, os.path.join(wt, ".git")):
            return f"git-dir {r}"
    return None


def chmod_mode_reason(mode: str) -> str | None:
    """None if *mode* is an allowed chmod mode; else why not. Octal modes may not set
    setuid/setgid/sticky or other-write; symbolic modes are ``[ugoa]*[+-][rwxX]+`` (comma list),
    and ``+w`` may not reach others (``o``, ``a`` or no who)."""
    if re.fullmatch(r"[0-7]{1,4}", mode):
        m = int(mode, 8)
        if m & 0o7000:
            return f"chmod-setuid-or-sticky {mode}"
        if m & 0o002:
            return f"chmod-world-writable {mode}"
        return None
    for part in mode.split(","):
        g = _SYMBOLIC.match(part)
        if not g:
            return f"chmod-mode-not-allowed {mode}"
        who, op, perms = g.groups()
        if op == "+" and "w" in perms and (not who or "o" in who or "a" in who):
            return f"chmod-world-writable {mode}"
    return None


def _check_chmod(args: list, cwd: str, wt: str, home: str) -> str | None:
    if args and args[0] == "--":
        args = args[1:]
    if len(args) < 2:
        return "chmod-no-target"
    mode, targets = args[0], args[1:]
    if mode.startswith("-") and not _SYMBOLIC.match(mode.split(",")[0]):
        return f"chmod-option-not-allowed {mode}"
    why = chmod_mode_reason(mode)
    if why:
        return why
    for t in targets:
        if t.startswith("-") and t != "--":
            return f"chmod-option-not-allowed {t}"
        if t == "--":
            continue
        why = _target_ok(t, cwd, wt, home, follow=True)
        if why:
            return why
    return None


def _check_git(sub: str, args: list, cwd: str, wt: str, home: str) -> str | None:
    paths, opts_done = [], False
    for a in args:
        if not opts_done and a == "--":
            opts_done = True
            continue
        if not opts_done and a.startswith("-"):
            if a.startswith("--pathspec-from-file"):
                return f"git-{sub}-pathspec-file"
            if sub == "update-index" and a not in ("--chmod=+x", "--chmod=-x", "--add", "-q"):
                return f"git-update-index-option-not-allowed {a}"
            continue
        paths.append(a)
    if sub == "update-index" and not any(a in ("--chmod=+x", "--chmod=-x") for a in args):
        return "git-update-index-without-chmod"
    for p in paths:
        if p.startswith(":"):
            return f"git-pathspec-magic {p}"
        why = _target_ok(p, cwd, wt, home, follow=sub == "update-index")
        if why:
            return why
    return None


def _segments(command: str):
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    seg: list = []
    for tok in lex:
        if tok in _OPS:
            if seg:
                yield seg
            seg = []
        else:
            seg.append(tok)
    if seg:
        yield seg


def check(command: str, worktree: str, home: str = "", cwd: str | None = None) -> str | None:
    """None if *command* is allowed by the factory-109 rules, else a refusal reason."""
    wt = os.path.realpath(worktree)
    home = os.path.realpath(home) if home else ""
    cwd = os.path.realpath(cwd or wt)
    if not re.search(r"\bchmod\b|\bgit\b", command):
        return None
    try:
        segs = list(_segments(command))
    except ValueError as e:
        return f"unparsable-command {e}"
    # A cd/pushd or subshell earlier in the line would make relative targets resolve elsewhere.
    moves_cwd = any(t in ("(", ")", "cd", "pushd", "popd") for s in segs for t in s[:1] + s[-1:])
    for seg in segs:
        while seg and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", seg[0]):
            seg = seg[1:]
        if seg and seg[0] in ("command", "exec", "env", "nice", "nohup", "time"):
            seg = seg[1:]
        if not seg:
            continue
        cmd = os.path.basename(seg[0])
        if cmd == "chmod":
            body = seg[1:]
        elif cmd == "git":
            i = 1
            while i < len(seg) and seg[i].startswith("-"):
                i += 2 if seg[i] in _GIT_VALUE_OPTS else 1
            if i >= len(seg) or seg[i] not in _GIT_SUBS:
                continue
            if i > 1:
                return f"git-global-option-not-allowed {' '.join(seg[1:i])}"
            body = seg[i + 1:]
        else:
            continue
        if moves_cwd:
            return "cwd-change-not-allowed"
        if any(t and t[0] in "<>()" for t in body):
            return "redirection-or-subshell-not-allowed"
        why = (_check_chmod(body, cwd, wt, home) if cmd == "chmod"
               else _check_git(seg[i], body, cwd, wt, home))
        if why:
            return why
    return None


def hook_main(argv=None, stdin=None) -> int:
    """Claude Code PreToolUse hook: ``<python> -I -c <src> WORKTREE HOME``. Reads the hook JSON
    on stdin; exits 2 (block, reason on stderr, recorded to $FACTORY_SCOPE_DENIALS) when
    :func:`check` refuses the Bash command, 0 otherwise."""
    argv = sys.argv[1:] if argv is None else argv
    wt, home = argv[0], (argv[1] if len(argv) > 1 else "")
    try:
        data = json.load(stdin or sys.stdin)
    except ValueError:
        return 0
    command = str((data.get("tool_input") or {}).get("command") or "")
    why = check(command, wt, home, cwd=data.get("cwd") or wt)
    if not why:
        return 0
    dest = os.environ.get("FACTORY_SCOPE_DENIALS")
    if dest:
        try:
            with open(dest, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"tool": "Bash", "reason": f"factory-109 {why}",
                                     "target": command[:500], "ts": time.time()}) + "\n")
        except OSError:
            pass
    print(f"REFUSED by factory scope gate: {why}. git rm/git mv/chmod +x|-x/"
          "git update-index --chmod are allowed only on paths inside this worktree "
          "(no setuid or world-writable modes).", file=sys.stderr)
    return 2


def hook_command(python: str, worktree: str, home: str) -> str:
    """Shell command line for the claude PreToolUse hook (this file's source inline)."""
    with open(os.path.abspath(__file__), encoding="utf-8") as fh:
        src = fh.read()
    src += "\nsys.exit(hook_main())\n"
    return shlex.join([python, "-I", "-c", src, worktree, home])
