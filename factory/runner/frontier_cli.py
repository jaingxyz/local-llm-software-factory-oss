"""Optional, pluggable frontier CLIs (factory-106).

The factory installs and runs on the local engine alone (strands / hermes on the
local model at :8000). A frontier CLI (claude, agy, or any other CLI wrapped by an
adapter) is an opt-in extra, chosen per role in a config file:

    config/frontier-cli.yaml         committed default: none for both roles
    config/frontier-cli.local.yaml   this checkout's own choice (not committed);
                                     written by ``choose``, wins over the default
    $FACTORY_FRONTIER_CLI_CONFIG     explicit path (tests, other hosts); wins over both

Roles: ``coding`` (builder) and ``review``. Reviews from any CLI are advisory,
except that the merge-authorizing reviewer stays Claude exactly as before
(factory-71: ops/hermes/factory-review-merge-gate.sh and factory-merge-pr.sh only
accept a Claude review route). Changing that is an owner decision for a separate card.

Adapter contract (``FrontierCLI``):

* ``name`` / ``binaries`` / ``default_paths``: how the binary is found;
* ``probe()``: sends no prompt (no tokens, $0); ok / not installed / not signed in / ...;
* ``needs_login()``: True only when the probe says the CLI is not signed in;
* ``argv(prompt, mode, ctx)``: the command line for ``mode`` = ``code`` or ``review``.
  Review mode is read-only: edit tools are denied (``review_denies_edits()``);
* ``run(prompt, mode, ...)``: lazy sign-in. Checks sign-in on first real use, and
  if the CLI is not signed in returns ``RunResult(signin_required=True)`` with
  ``sign in to <cli>: <login_hint>`` instead of running. Never raises;
* ``login_hint``: the existing secure sign-in flow, as text. Adapters never read,
  print or store credentials (the claude adapter only checks that the token file
  *exists*).

The claude and agy adapters reproduce the existing command lines of
``ops/hermes/factory-job.sh`` and ``factory/runner/scope.py`` unchanged
(tests/test_frontier_cli.py pins them). factory-job.sh keeps its own calls; this
module does not change how a round on the reference host runs.

CLI::

    python -m factory.runner.frontier_cli status             # what is configured / detected
    python -m factory.runner.frontier_cli list               # known adapters
    python -m factory.runner.frontier_cli choose claude --for code,review
    python -m factory.runner.frontier_cli choose none        # back to local only
    python -m factory.runner.frontier_cli test claude        # explicit sign-in check, no prompt

``test`` prints ``ok: <cli>`` (rc 0), ``sign in to <cli>: <hint>`` (rc 3) or
``unavailable: <cli>: <reason>`` (rc 1).
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from factory.runner import agy_probe

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = REPO_ROOT / "config" / "frontier-cli.yaml"
LOCAL_CONFIG = REPO_ROOT / "config" / "frontier-cli.local.yaml"
CONFIG_ENV = "FACTORY_FRONTIER_CLI_CONFIG"
ROLES = ("coding", "review")
MODES = ("code", "review")
# The only reviewer whose APPROVE can merge (factory-71). Not configurable here.
MERGE_REVIEWER = "claude"
NOT_SIGNED_IN = "not signed in"
NOT_INSTALLED = "not installed"
RC_OK, RC_UNAVAILABLE, RC_USAGE, RC_SIGNIN = 0, 1, 2, 3

Runner = Callable[..., Any]


@dataclass
class ProbeResult:
    ok: bool
    reason: str = ""


@dataclass
class RunResult:
    ok: bool
    rc: int
    output: str = ""
    message: str = ""
    signin_required: bool = False


def _run_cmd(runner: Optional[Runner], cmd: List[str], timeout: float,
             env: Optional[Dict[str, str]] = None, cwd: Optional[str] = None) -> Tuple[int, str]:
    """Run cmd headless (stdin=/dev/null); (rc, stdout+stderr). rc 124 = timeout, 127 = not found."""
    if runner is not None:
        res = runner(cmd, timeout=timeout)
        return (int(getattr(res, "returncode", 0)),
                (getattr(res, "stdout", "") or "") + (getattr(res, "stderr", "") or ""))
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=timeout, check=False, env=env, cwd=cwd)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, ""
    except OSError as e:
        return 127, f"{type(e).__name__}: {e}"


class FrontierCLI:
    """Base adapter. Subclasses set the class attributes and implement argv()."""

    name: str = ""
    binaries: Tuple[str, ...] = ()
    default_paths: Tuple[str, ...] = ()
    login_hint: str = ""
    # argv tokens a review command must never carry (edit/permission-skip modes).
    review_forbidden: Tuple[str, ...] = ("--dangerously-skip-permissions",)

    def __init__(self, binary: Optional[str] = None, home: Optional[str] = None):
        self._binary = binary
        self.home = home or os.path.expanduser("~")

    # --- binary lookup ---------------------------------------------------------------------
    def find_binary(self) -> Optional[str]:
        if self._binary:
            return self._binary if os.access(self._binary, os.X_OK) else None
        for p in self.default_paths:
            p = p.replace("~", self.home, 1) if p.startswith("~") else p
            if os.access(p, os.X_OK):
                return p
        for b in self.binaries:
            found = shutil.which(b)
            if found:
                return found
        return None

    # --- probe / login ---------------------------------------------------------------------
    def probe(self, runner: Optional[Runner] = None, timeout_s: float = 45.0) -> ProbeResult:
        """No-prompt check. Default: the binary exists."""
        path = self.find_binary()
        return ProbeResult(True) if path else ProbeResult(False, NOT_INSTALLED)

    def needs_login(self, runner: Optional[Runner] = None) -> bool:
        return self.probe(runner=runner).reason == NOT_SIGNED_IN

    def signin_message(self) -> str:
        return f"sign in to {self.name}: {self.login_hint}"

    # --- command lines ---------------------------------------------------------------------
    def argv(self, prompt: str, mode: str, ctx: Dict[str, Any]) -> List[str]:
        raise NotImplementedError

    def review_denies_edits(self, argv: Sequence[str]) -> bool:
        """True when a review argv cannot edit: no forbidden token. Subclasses add more."""
        return not any(a in self.review_forbidden for a in argv)

    def run_env(self) -> Optional[Dict[str, str]]:
        return None

    # --- real work, with lazy sign-in ------------------------------------------------------
    def run(self, prompt: str, mode: str = "code", *, ctx: Optional[Dict[str, Any]] = None,
            runner: Optional[Runner] = None, timeout_s: float = 2700.0) -> RunResult:
        """Run one real turn. Sign-in is checked here, on first use, never at setup. Never raises."""
        if mode not in MODES:
            return RunResult(False, RC_USAGE, message=f"{self.name}: unknown mode {mode!r}")
        try:
            pr = self.probe(runner=runner)
            if not pr.ok:
                if pr.reason == NOT_SIGNED_IN:
                    return RunResult(False, RC_SIGNIN, message=self.signin_message(), signin_required=True)
                return RunResult(False, RC_UNAVAILABLE, message=f"unavailable: {self.name}: {pr.reason}")
            argv = self.argv(prompt, mode, dict(ctx or {}))
            argv[0] = self.find_binary() or argv[0]
            if mode == "review" and not self.review_denies_edits(argv):
                return RunResult(False, RC_UNAVAILABLE,
                                 message=f"{self.name}: review command allows edits; refused")
            rc, out = _run_cmd(runner, argv, timeout_s, env=self.run_env(),
                               cwd=(ctx or {}).get("workdir"))
            if rc != 0 and agy_probe.classify_build_output(out) == NOT_SIGNED_IN:
                return RunResult(False, RC_SIGNIN, out, self.signin_message(), True)
            return RunResult(rc == 0, rc, out)
        except Exception as e:  # fail closed, local work continues
            return RunResult(False, RC_UNAVAILABLE, message=f"{self.name}: error: {type(e).__name__}: {e}")


class ClaudeCLI(FrontierCLI):
    """Claude Code. Command lines as in factory-job.sh (review) and scope.engine_argv (code)."""

    name = "claude"
    binaries = ("claude",)
    default_paths = ("~/.local/bin/claude", "/opt/homebrew/bin/claude")
    login_hint = ("in the Mac's GUI session run `claude` and complete /login; over ssh run "
                  "`claude setup-token` and save it to ~/.hermes/secrets/claude-token (docs/SETUP.md, "
                  "Optional: frontier CLI)")
    review_forbidden = ("--dangerously-skip-permissions", "--permission-mode")
    # factory-job.sh review tool lists, with the test command as a parameter.
    REVIEW_DENY = ("Edit,Write,NotebookEdit,Bash(git commit:*),Bash(git push:*),Bash(git checkout:*),"
                   "Bash(git reset:*),Bash(rm:*),Bash(mv:*)")

    @staticmethod
    def review_allow(testcmd: str) -> str:
        return ("Read,Grep,Glob,Bash(git show:*),Bash(git log:*),Bash(git diff:*),Bash(git status:*),"
                f"Bash(ls:*),Bash(cat:*),Bash({testcmd}:*)")

    def token_file(self) -> str:
        return os.path.join(self.home, ".hermes", "secrets", "claude-token")

    def probe(self, runner: Optional[Runner] = None, timeout_s: float = 30.0) -> ProbeResult:
        """No prompt: ``claude auth status``. A token file that exists (never read) also counts.

        Only an explicit "not logged in" answer means NOT_SIGNED_IN. Any other failure (an older
        CLI without ``auth status``) is not treated as signed out: run() still catches an auth error
        from the real call and returns the sign-in message then."""
        path = self.find_binary()
        if not path:
            return ProbeResult(False, NOT_INSTALLED)
        rc, out = _run_cmd(runner, [path, "auth", "status"], min(timeout_s, agy_probe.MAX_PROBE_S))
        signed_out = agy_probe.classify_build_output(out) == NOT_SIGNED_IN
        if rc == 0 and not signed_out:
            return ProbeResult(True)
        if os.path.isfile(self.token_file()):
            return ProbeResult(True, "token file route")
        if rc == 124:
            return ProbeResult(False, "claude auth status timed out")
        if signed_out:
            return ProbeResult(False, NOT_SIGNED_IN)
        return ProbeResult(True, f"sign-in not verifiable (claude auth status rc={rc}); checked on first call")

    def argv(self, prompt: str, mode: str, ctx: Dict[str, Any]) -> List[str]:
        if mode == "review":
            return ["claude", "-p", prompt, "--setting-sources", "user", "--strict-mcp-config",
                    "--allowedTools", self.review_allow(ctx.get("testcmd", "")),
                    "--disallowedTools", self.REVIEW_DENY, "--add-dir", ctx.get("jobs_dir", ""),
                    "--output-format", "json"]
        return ["claude", "-p", prompt, "--session-id", ctx.get("session_id", ""), "--permission-mode",
                "acceptEdits", "--settings", ctx.get("settings", ""), "--setting-sources", "",
                "--strict-mcp-config", "--output-format", "json"]

    def review_denies_edits(self, argv: Sequence[str]) -> bool:
        if not super().review_denies_edits(argv) or "--disallowedTools" not in argv:
            return False
        deny = argv[list(argv).index("--disallowedTools") + 1].split(",")
        return all(t in deny for t in ("Edit", "Write", "NotebookEdit"))


class AgyCLI(FrontierCLI):
    """Antigravity CLI. Probe = factory.runner.agy_probe; command lines as in factory-job.sh."""

    name = "agy"
    binaries = ("agy",)
    default_paths = (agy_probe.DEFAULT_AGY.replace(os.path.expanduser("~"), "~", 1),)
    login_hint = ("sign in to agy from the Mac's GUI session, then run ops/setup/agy-review.sh and "
                  "`python -m factory.runner.agy_probe` (docs/SETUP.md, Optional: frontier CLI)")
    review_forbidden = ("--dangerously-skip-permissions", "--skip-permissions", "--mode", "accept-edits")

    def probe(self, runner: Optional[Runner] = None, timeout_s: float = 45.0) -> ProbeResult:
        path = self.find_binary()
        if not path:
            return ProbeResult(False, NOT_INSTALLED)
        r = agy_probe.probe(agy_bin=path, runner=runner, timeout_s=timeout_s)
        if r.ok:
            return ProbeResult(True)
        return ProbeResult(False, NOT_SIGNED_IN if NOT_SIGNED_IN in r.reason else r.reason)

    def argv(self, prompt: str, mode: str, ctx: Dict[str, Any]) -> List[str]:
        if mode == "review":
            # Headless agy auto-denies every tool not on the read-only allow list (ops/setup/agy-review.sh).
            return ["agy", "-p", prompt, "--print-timeout", "30m"]
        return ["agy", "-p", prompt, "--mode", "accept-edits", "--sandbox", "--settings",
                ctx.get("settings", ""), "--output-format", "json", "--print-timeout", "40m"]


ADAPTERS: Dict[str, type] = {"claude": ClaudeCLI, "agy": AgyCLI}


def register(cls: type) -> type:
    """Register an adapter class under cls.name (see docs/SETUP.md, How to add another CLI)."""
    if not cls.name or not issubclass(cls, FrontierCLI):
        raise ValueError("adapter needs a name and must subclass FrontierCLI")
    ADAPTERS[cls.name] = cls
    return cls


def get(name: str, **kw: Any) -> FrontierCLI:
    if name not in ADAPTERS:
        raise KeyError(f"unknown frontier CLI {name!r} (known: {', '.join(sorted(ADAPTERS))})")
    return ADAPTERS[name](**kw)


# --- config ------------------------------------------------------------------------------------
@dataclass
class Selection:
    coding: List[str] = field(default_factory=list)
    review: List[str] = field(default_factory=list)
    source: str = ""

    @property
    def names(self) -> List[str]:
        return list(dict.fromkeys(self.coding + self.review))

    def describe(self) -> str:
        if not self.names:
            return "none configured (optional)"
        part = lambda xs: ",".join(xs) if xs else "none"  # noqa: E731
        return f"coding={part(self.coding)} review={part(self.review)}"


def config_path() -> Path:
    env = os.environ.get(CONFIG_ENV)
    if env:
        return Path(env)
    return LOCAL_CONFIG if LOCAL_CONFIG.is_file() else DEFAULT_CONFIG


def _names(v: Any) -> List[str]:
    if v is None or v == "none" or v == []:
        return []
    if isinstance(v, str):
        v = [x.strip() for x in v.split(",")]
    return [str(x) for x in v if str(x) and str(x) != "none"]


def _parse(text: str) -> Dict[str, Any]:
    """Tiny parser for this file's two keys (stdlib only; works without PyYAML)."""
    out: Dict[str, Any] = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].rstrip()
        if not line or line.startswith((" ", "\t")) or ":" not in line:
            continue
        k, v = line.split(":", 1)
        v = v.strip()
        if v.startswith("[") and v.endswith("]"):
            out[k.strip()] = [x.strip().strip("'\"") for x in v[1:-1].split(",") if x.strip()]
        else:
            out[k.strip()] = v.strip("'\"")
    return out


def load(path: Optional[Path] = None) -> Selection:
    """The configured selection. Missing/unreadable file => none (local only)."""
    p = Path(path) if path else config_path()
    try:
        data = _parse(p.read_text(encoding="utf-8"))
    except OSError:
        return Selection(source=str(p))
    return Selection(_names(data.get("coding")), _names(data.get("review")), str(p))


def write(sel: Selection, path: Optional[Path] = None) -> Path:
    """Write a selection atomically (default: config/frontier-cli.local.yaml)."""
    p = Path(path) if path else Path(os.environ.get(CONFIG_ENV) or LOCAL_CONFIG)
    fmt = lambda xs: "[" + ", ".join(xs) + "]"  # noqa: E731
    body = ("# factory-106: this checkout's frontier CLI choice (python -m factory.runner.frontier_cli choose).\n"
            "# Empty lists = local engine only. The merge-authorizing reviewer is always claude (factory-71).\n"
            f"coding: {fmt(sel.coding)}\nreview: {fmt(sel.review)}\n")
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.part")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, p)
    return p


def choose(name: str, roles: Sequence[str] = ROLES, path: Optional[Path] = None) -> Selection:
    """Add ``name`` for ``roles`` (``none`` clears them). Writes the config; never signs in."""
    for r in roles:
        if r not in ROLES:
            raise ValueError(f"unknown role {r!r} (use {', '.join(ROLES)})")
    if name != "none" and name not in ADAPTERS:
        raise KeyError(f"unknown frontier CLI {name!r} (known: {', '.join(sorted(ADAPTERS))})")
    cur = load(path)
    for r in roles:
        xs = [] if name == "none" else [x for x in getattr(cur, r) if x != name] + [name]
        setattr(cur, r, xs)
    write(cur, path)
    return load(path)


def check_cli(name: str, runner: Optional[Runner] = None) -> Tuple[int, str]:
    """Explicit sign-in check (no prompt). (rc, message)."""
    try:
        cli = get(name)
    except KeyError as e:
        return RC_USAGE, str(e.args[0])
    pr = cli.probe(runner=runner)
    if pr.ok:
        return RC_OK, f"ok: {name}"
    if pr.reason == NOT_SIGNED_IN:
        return RC_SIGNIN, cli.signin_message()
    return RC_UNAVAILABLE, f"unavailable: {name}: {pr.reason}"


def status_lines(sel: Optional[Selection] = None) -> List[str]:
    """Setup summary. Never probes sign-in (that is lazy); only looks for binaries."""
    sel = sel or load()
    lines = [f"frontier CLI: {sel.describe()}"]
    for n in sel.names:
        try:
            found = get(n).find_binary()
        except KeyError:
            lines.append(f"frontier CLI {n}: unknown adapter")
            continue
        lines.append(f"frontier CLI {n}: " + ("binary found" if found else "binary not found")
                     + "; sign-in is checked on first use (python -m factory.runner.frontier_cli test "
                     + n + ")")
    lines.append(f"merge-authorizing reviewer: {MERGE_REVIEWER} (factory-71; other reviews are advisory)")
    return lines


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m factory.runner.frontier_cli",
                                 description="optional frontier CLIs (factory-106)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("list")
    c = sub.add_parser("choose")
    c.add_argument("name")
    c.add_argument("--for", dest="roles", default="code,review",
                   help="comma list of code (=coding) and/or review")
    c.add_argument("--config", default=None)
    t = sub.add_parser("test")
    t.add_argument("name")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        print("\n".join(status_lines()))
        return RC_OK
    if a.cmd == "list":
        for n in sorted(ADAPTERS):
            print(n)
        return RC_OK
    if a.cmd == "choose":
        roles = ["coding" if r.strip() == "code" else r.strip() for r in a.roles.split(",") if r.strip()]
        try:
            sel = choose(a.name, roles, Path(a.config) if a.config else None)
        except (KeyError, ValueError) as e:
            print(f"error: {e.args[0]}", file=sys.stderr)
            return RC_USAGE
        print(f"frontier CLI: {sel.describe()} (written to {sel.source}; nothing signed in)")
        return RC_OK
    rc, msg = check_cli(a.name)
    print(msg)
    return rc


if __name__ == "__main__":
    sys.exit(main())
