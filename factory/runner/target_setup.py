"""Install a target repo's dependencies in a card worktree, outside the engine sandbox.

Used by factory-job.sh twice per build round: before the engine (so the builder can
run the tests; skipped when the npm lockfile stamp matches) and, forced, before the test step. The install
runs UNSANDBOXED because the sandboxed steps have no network and cannot read the npm
cache under $HOME, so it is guarded: a worktree ``.npmrc`` or a ``package-lock.json``
whose ``resolved`` URLs are not https://registry.npmjs.org/ is refused (engine-written
files must not steer an unsandboxed npm). The command is the target's ``setup_command``
from config/targets.yaml, or ``npm ci`` detected from ``package-lock.json`` when the
target has none. pnpm/yarn lockfiles are not auto-installed (logged, not silent).
Nothing is deleted. Every outcome is written to the setup log and stdout.

Exit 0: installed, up to date, or nothing to install. Exit 1: refused or failed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from typing import Dict, Optional, Sequence, Tuple

NPM_CI = "npm ci --ignore-scripts --no-audit --no-fund"
REGISTRY = "https://registry.npmjs.org/"
STAMP = os.path.join("node_modules", ".factory-setup-stamp")
TIMEOUT_S = 600
_LOCKS = ("package-lock.json", "npm-shrinkwrap.json")
_UNSUPPORTED = (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"))


def _lockfile(wt: str) -> Optional[str]:
    for name in _LOCKS:
        if os.path.isfile(os.path.join(wt, name)):
            return name
    return None


def detect_command(wt: str) -> str:
    return NPM_CI if _lockfile(wt) else ""


def unsupported_reason(wt: str) -> str:
    if _lockfile(wt):
        return ""
    for name, tool in _UNSUPPORTED:
        if os.path.isfile(os.path.join(wt, name)):
            return f"{name} found: {tool} lockfiles are not auto-installed"
    return ""


def _v1_foreign(deps, depth: int = 0) -> list:
    out: list = []
    if not isinstance(deps, dict) or depth > 50:
        return out
    for v in deps.values():
        if not isinstance(v, dict):
            continue
        r = v.get("resolved")
        if r and not str(r).startswith(REGISTRY):
            out.append(r)
        out += _v1_foreign(v.get("dependencies"), depth + 1)
    return out


def refusal(wt: str) -> str:
    if os.path.lexists(os.path.join(wt, ".npmrc")):
        return "worktree .npmrc present"
    for name in _LOCKS:
        path = os.path.join(wt, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return f"{name} unreadable"
        pk = data.get("packages") if isinstance(data, dict) else None
        if not isinstance(data, dict) or not (pk is None or isinstance(pk, dict)):
            return f"{name} malformed"
        bad = [v["resolved"] for v in (pk or {}).values()
               if isinstance(v, dict) and v.get("resolved") and not str(v["resolved"]).startswith(REGISTRY)]
        bad += _v1_foreign(data.get("dependencies"))  # lockfileVersion 1 keeps URLs under nested "dependencies"
        if bad:
            return f"{name} has resolved URLs outside {REGISTRY}"
    return ""


def _digest(wt: str, cmd: str) -> str:
    h = hashlib.sha256(cmd.encode())
    for name in ("package.json",) + _LOCKS:
        try:
            with open(os.path.join(wt, name), "rb") as f:
                h.update(name.encode() + f.read())
        except OSError:
            pass
    return h.hexdigest()


def _exec(cmd: str, cwd: str, env: Dict[str, str], timeout: int) -> Tuple[int, str]:
    try:
        p = subprocess.run(["/bin/bash", "-c", cmd], cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    except OSError as e:
        return 127, str(e)


def run_setup(wt: str, target: str, setup_command: str, log: str, cache: Optional[str] = None,
              timeout: int = TIMEOUT_S, force: bool = False) -> int:
    stamp = time.strftime("%F %T %Z")
    lines = []

    def say(msg: str) -> None:
        line = f"TARGET SETUP {target} {msg} {stamp}"
        lines.append(line)
        print(line)

    def flush(extra: str = "") -> None:
        try:
            with open(log, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n" + extra)
        except OSError:
            pass

    cmd = (setup_command or "").strip() or detect_command(wt)
    if not cmd:
        why = unsupported_reason(wt)
        say(f"skipped: no dependency install ({why + '; dependencies NOT installed' if why else 'no setup_command and no package-lock.json'})")
        flush()
        return 0
    why = refusal(wt)
    if why:
        say(f"refused: {why}")
        flush()
        return 1
    # The stamp only skips a repeat install for the npm lockfile path, and never when force is set
    # (the pre-test call forces: npm ci wipes node_modules, so engine edits inside it cannot reach the tests).
    use_stamp = bool(_lockfile(wt)) and not force
    digest = _digest(wt, cmd)
    stamp_path = os.path.join(wt, STAMP)
    if use_stamp:
        try:
            with open(stamp_path, encoding="utf-8") as f:
                if f.read().strip() == digest and os.path.isdir(os.path.join(wt, "node_modules")):
                    say("up to date (lockfile unchanged), install skipped")
                    flush()
                    return 0
        except OSError:
            pass
    env = dict(os.environ)
    env["npm_config_cache"] = cache or os.path.join(os.path.expanduser("~"), ".hermes", "npm-cache")
    env["npm_config_registry"] = REGISTRY
    git = subprocess.run(["/usr/bin/env", "which", "git"], capture_output=True, text=True).stdout.strip()
    if git:
        env["npm_config_git"] = git
    rc, out = _exec(cmd, wt, env, timeout)
    if rc == 0:
        if _lockfile(wt) and os.path.isdir(os.path.join(wt, "node_modules")):
            try:
                with open(stamp_path, "w", encoding="utf-8") as f:
                    f.write(digest + "\n")
            except OSError:
                pass
        say(f"rc=0 installed with `{cmd}` (unsandboxed)")
    else:
        say(f"failed rc={rc} with `{cmd}` (unsandboxed); dependencies are NOT installed")
    flush(out if out.endswith("\n") or not out else out + "\n")
    return 0 if rc == 0 else 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Install target deps in a card worktree")
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--target", required=True)
    ap.add_argument("--setup-command", default="")
    ap.add_argument("--log", required=True)
    ap.add_argument("--cache", default=None)
    ap.add_argument("--force", action="store_true", help="reinstall even if the stamp matches (pre-test call)")
    a = ap.parse_args(argv)
    return run_setup(a.worktree, a.target, a.setup_command, a.log, cache=a.cache, force=a.force)


if __name__ == "__main__":
    raise SystemExit(main())
