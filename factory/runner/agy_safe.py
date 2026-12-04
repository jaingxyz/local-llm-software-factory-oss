"""Safe headless agy coder mode (factory-62, docs/engine-fallback.md "Safe agy mode").

The agy build path in ops/hermes/factory-job.sh runs

    agy -p <prompt> --mode accept-edits --sandbox --settings <session JSON>
        --output-format json --print-timeout <cap>   (stdin=/dev/null)

and NEVER a permission-skip flag. Headless agy can't show approval prompts,
so any tool call not on the session allowlist is auto-denied. This module
writes the per-session settings file with that allowlist:

* read/write files inside the card worktree only;
* terminal commands: the exact test command and git status/diff/log/show/add/commit;
* explicit denies: git push/checkout/switch/reset/rebase/clean, rm, and network tools.

``--settings`` is "for this session only, never saved", so
~/.gemini/antigravity-cli/settings.json is never touched.

CLI::

    python -m factory.runner.agy_safe settings --worktree WT --python PY --out FILE
    python -m factory.runner.agy_safe argv --settings FILE [--timeout 40m]   # prints argv (no prompt)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence

# Any of these in an agy argv is a policy violation (card factory-62: never for agy).
SKIP_FLAGS = ("--dangerously-skip-permissions", "--yolo", "--skip-permissions",
              "--no-permissions", "--bypass-permissions")

SAFE_FLAGS = ("--mode", "accept-edits", "--sandbox")
DEFAULT_TIMEOUT = "40m"

ALLOWED_GIT = ("status", "diff", "log", "show", "add", "commit")
DENIED_GIT = ("push", "checkout", "switch", "reset", "rebase", "clean", "remote", "fetch", "pull",
              "worktree", "branch -D", "config")
DENIED_COMMANDS = ("rm", "sudo", "curl", "wget", "ssh", "scp", "sftp", "rsync", "nc", "ncat",
                   "telnet", "ftp", "gh", "hermes", "claude", "agy", "pip install", "npm", "brew",
                   "launchctl", "osascript")


def pytest_command(python: str) -> str:
    """The one test command the coder may run (same string factory-job.sh puts in the prompt)."""
    return f"PYTHONDONTWRITEBYTECODE=1 {python} -m pytest -q -p no:cacheprovider tests"


def has_skip_flag(argv: Sequence[str]) -> bool:
    """True if any token is (or starts with) a permission-skip flag."""
    return any(t == f or t.startswith(f + "=") for t in argv for f in SKIP_FLAGS)


def build_settings(worktree: str, python: str, home: Optional[str] = None) -> Dict[str, Any]:
    """Return the session settings dict (only the ``permissions`` and workspace keys)."""
    wt = os.path.realpath(os.path.expanduser(worktree))
    home = home or os.path.expanduser("~")
    allow: List[str] = [f"read_file({wt})", f"write_file({wt})", f"command({pytest_command(python)})"]
    for sub in ALLOWED_GIT:
        allow += [f"command(git {sub})", f"command(git {sub}:*)"]
    deny: List[str] = []
    for sub in DENIED_GIT:
        deny += [f"command(git {sub})", f"command(git {sub}:*)"]
    for cmd in DENIED_COMMANDS:
        deny += [f"command({cmd})", f"command({cmd}:*)"]
    # Never the Hermes config, secrets or the agy/claude settings, even if a path rule widens later.
    for p in (".hermes", ".gemini", ".claude", ".ssh"):
        deny.append(f"write_file({os.path.join(home, p)})")
    for p in (".hermes/secrets", ".ssh"):
        deny.append(f"read_file({os.path.join(home, p)})")
    deny += ["mcp(*)"]
    return {"permissions": {"allow": allow, "deny": deny}, "trustedWorkspaces": [wt]}


def build_argv(prompt: str, settings_path: str, timeout: str = DEFAULT_TIMEOUT,
               agy: str = "agy") -> List[str]:
    """argv for one headless safe build turn. Raises ValueError on a skip flag (defensive)."""
    argv = [agy, "-p", prompt, *SAFE_FLAGS, "--settings", settings_path,
            "--output-format", "json", "--print-timeout", timeout]
    if has_skip_flag(argv[3:]):  # argv[2] is the prompt text, not a flag
        raise ValueError("agy safe mode: permission-skip flag is forbidden")
    return argv


def write_settings(out: str, worktree: str, python: str) -> str:
    data = build_settings(worktree, python)
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, out)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="safe headless agy coder mode")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("settings", help="write the per-session settings JSON")
    s.add_argument("--worktree", required=True)
    s.add_argument("--python", required=True)
    s.add_argument("--out", required=True)
    a = sub.add_parser("argv", help="print the safe argv (prompt shown as <prompt>)")
    a.add_argument("--settings", required=True)
    a.add_argument("--timeout", default=DEFAULT_TIMEOUT)
    ns = ap.parse_args(argv)
    try:
        if ns.cmd == "settings":
            print(write_settings(ns.out, ns.worktree, ns.python))
        else:
            print(json.dumps(build_argv("<prompt>", ns.settings, ns.timeout)))
        return 0
    except Exception as e:  # fail closed: the job must not run agy without settings
        print(f"agy_safe: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
