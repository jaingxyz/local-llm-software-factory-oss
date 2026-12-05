"""factory-106: optional, pluggable frontier CLIs with lazy sign-in.

Fixtures only: fake runners and a fake HOME / config under tmp_path. Never runs the real claude or agy, never
touches the network, never reads a credential.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from factory.runner import agy_probe
from factory.runner import frontier_cli as fc
from factory.runner import scope

# conftest stubs agy_probe.probe for every test; the agy adapter tests drive the real probe with a fake runner.
REAL_AGY_PROBE = agy_probe.probe


@pytest.fixture
def real_agy_probe(monkeypatch):
    monkeypatch.setattr(agy_probe, "probe", REAL_AGY_PROBE)

REPO = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO / "ops" / "install.sh"
JOB_SH = REPO / "ops" / "hermes" / "factory-job.sh"
GATE_SH = REPO / "ops" / "hermes" / "factory-review-merge-gate.sh"
SETUP = REPO / "docs" / "SETUP.md"


# --- a minimal example adapter, used only in tests (the "How to add another CLI" example) --------------
class ExampleCLI(fc.FrontierCLI):
    name = "example"
    binaries = ("example-cli",)
    login_hint = "run `example-cli login` in the GUI session"
    review_forbidden = ("--write",)

    def probe(self, runner=None, timeout_s=30.0):
        path = self.find_binary()
        if not path:
            return fc.ProbeResult(False, fc.NOT_INSTALLED)
        rc, out = fc._run_cmd(runner, [path, "whoami"], timeout_s)
        return fc.ProbeResult(True) if rc == 0 else fc.ProbeResult(False, fc.NOT_SIGNED_IN)

    def argv(self, prompt, mode, ctx):
        return ["example-cli", "run", "--read-only" if mode == "review" else "--write", prompt]


@pytest.fixture
def example():
    fc.register(ExampleCLI)
    yield ExampleCLI
    fc.ADAPTERS.pop("example", None)


class FakeRunner:
    """Records argv; answers by the first matching (predicate, rc, output) rule."""

    def __init__(self, rules):
        self.rules, self.calls = rules, []

    def __call__(self, cmd, timeout=None):
        self.calls.append(list(cmd))
        for pred, rc, out in self.rules:
            if pred(cmd):
                return SimpleNamespace(returncode=rc, stdout=out, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def _bin(tmp_path: Path, name: str) -> str:
    p = tmp_path / "bin" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("#!/bin/sh\nexit 0\n")
    p.chmod(0o755)
    return str(p)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    p = tmp_path / "frontier-cli.yaml"
    monkeypatch.setenv(fc.CONFIG_ENV, str(p))
    return p


# --- config: default none, choose writes ---------------------------------------------------------------
def test_committed_default_is_none():
    sel = fc.load(fc.DEFAULT_CONFIG)
    assert sel.coding == [] and sel.review == []
    assert sel.describe() == "none configured (optional)"


def test_local_override_is_not_committed():
    assert "config/frontier-cli.local.yaml" in (REPO / ".gitignore").read_text()
    r = subprocess.run(["git", "-C", str(REPO), "ls-files", "config/frontier-cli.local.yaml"],
                       capture_output=True, text=True)
    assert r.stdout.strip() == ""


def test_missing_config_means_local_only(cfg):
    assert not cfg.exists()
    assert fc.load().names == []
    assert fc.status_lines()[0] == "frontier CLI: none configured (optional)"


@pytest.mark.parametrize("name", ["claude", "agy", "example"])
def test_choose_writes_config(cfg, example, name):
    sel = fc.choose(name, ["coding", "review"])
    assert sel.coding == [name] and sel.review == [name]
    assert cfg.is_file() and fc.load(cfg).names == [name]
    assert "none configured" not in fc.status_lines()[0]


def test_choose_per_role_and_none(cfg):
    fc.choose("claude", ["coding"])
    fc.choose("agy", ["review"])
    sel = fc.load()
    assert sel.coding == ["claude"] and sel.review == ["agy"]
    fc.choose("none", ["coding", "review"])
    assert fc.load().names == []


def test_choose_rejects_unknown(cfg):
    with pytest.raises(KeyError):
        fc.choose("nope")
    assert not cfg.exists()


def test_cli_choose_and_status(cfg):
    env = dict(os.environ, **{fc.CONFIG_ENV: str(cfg)})
    run = lambda *a: subprocess.run([sys.executable, "-m", "factory.runner.frontier_cli", *a], cwd=REPO,  # noqa: E731
                                    env=env, capture_output=True, text=True, timeout=60)
    r = run("choose", "agy", "--for", "review")
    assert r.returncode == 0, r.stderr
    assert fc.load(cfg).review == ["agy"] and fc.load(cfg).coding == []
    r = run("status")
    assert r.returncode == 0 and "review=agy" in r.stdout and "merge-authorizing reviewer: claude" in r.stdout
    assert run("choose", "bogus").returncode == fc.RC_USAGE


# --- probe / needs_login (fake paths) ------------------------------------------------------------------
def test_probe_missing_binary(tmp_path):
    for cls in (fc.ClaudeCLI, fc.AgyCLI):
        cli = cls(binary=str(tmp_path / "absent"), home=str(tmp_path))
        r = cli.probe(runner=FakeRunner([]))
        assert not r.ok and r.reason == fc.NOT_INSTALLED


def test_claude_probe_sends_no_prompt(tmp_path):
    runner = FakeRunner([])
    cli = fc.ClaudeCLI(binary=_bin(tmp_path, "claude"), home=str(tmp_path))
    assert cli.probe(runner=runner).ok and not cli.needs_login(runner=runner)
    assert all("-p" not in c for c in runner.calls)
    assert runner.calls[0][1:] == ["auth", "status"]


def test_claude_needs_login(tmp_path):
    runner = FakeRunner([(lambda c: True, 1, "Not logged in. Please run /login")])
    cli = fc.ClaudeCLI(binary=_bin(tmp_path, "claude"), home=str(tmp_path))
    assert cli.needs_login(runner=runner)


def test_claude_token_file_route_counts_without_reading_it(tmp_path):
    tok = tmp_path / ".hermes" / "secrets" / "claude-token"
    tok.parent.mkdir(parents=True)
    tok.write_text("")
    tok.chmod(0o000)  # unreadable: proves existence alone is checked
    try:
        runner = FakeRunner([(lambda c: True, 1, "not logged in")])
        cli = fc.ClaudeCLI(binary=_bin(tmp_path, "claude"), home=str(tmp_path))
        assert cli.probe(runner=runner).ok and not cli.needs_login(runner=runner)
    finally:
        tok.chmod(0o600)


def test_agy_probe_uses_agy_probe_flow(tmp_path, real_agy_probe):
    help_out = "--print --mode --sandbox --settings"
    runner = FakeRunner([(lambda c: c[-1] == "--help", 0, help_out),
                         (lambda c: c[-1] == "models", 1, "Error: not signed in")])
    cli = fc.AgyCLI(binary=_bin(tmp_path, "agy"), home=str(tmp_path))
    assert cli.needs_login(runner=runner)
    assert [c[1:] for c in runner.calls] == [["--help"], ["models"]]  # no prompt sent
    ok = FakeRunner([(lambda c: c[-1] == "--help", 0, help_out), (lambda c: c[-1] == "models", 0, "gemini-x")])
    assert cli.probe(runner=ok).ok


def test_example_adapter_probe(tmp_path, example):
    cli = fc.get("example", binary=_bin(tmp_path, "example-cli"), home=str(tmp_path))
    assert cli.needs_login(runner=FakeRunner([(lambda c: True, 1, "")]))
    assert cli.probe(runner=FakeRunner([])).ok


# --- lazy sign-in: first real use / explicit test ------------------------------------------------------
@pytest.mark.parametrize("mode", ["code", "review"])
def test_first_real_use_without_login_gives_signin_message(tmp_path, mode):
    runner = FakeRunner([(lambda c: c[1:] == ["auth", "status"], 1, "Not logged in")])
    cli = fc.ClaudeCLI(binary=_bin(tmp_path, "claude"), home=str(tmp_path))
    r = cli.run("do it", mode, ctx={"testcmd": "pytest", "jobs_dir": str(tmp_path)}, runner=runner)
    assert r.signin_required and r.rc == fc.RC_SIGNIN and not r.ok
    assert r.message.startswith("sign in to claude: ")
    assert all("-p" not in c for c in runner.calls)  # never ran the prompt


def test_auth_error_from_real_call_gives_signin_message(tmp_path):
    # auth status not supported by this CLI version (unrecognised error) -> real call -> auth failure.
    runner = FakeRunner([(lambda c: c[1:] == ["auth", "status"], 2, "error: unknown command 'auth'"),
                         (lambda c: "-p" in c, 1, "Invalid API key · Please run /login")])
    cli = fc.ClaudeCLI(binary=_bin(tmp_path, "claude"), home=str(tmp_path))
    r = cli.run("x", "review", ctx={"testcmd": "pytest", "jobs_dir": "/j"}, runner=runner)
    assert r.signin_required and r.message.startswith("sign in to claude:")


def test_agy_and_example_signin_messages(tmp_path, example, real_agy_probe):
    agy = fc.AgyCLI(binary=_bin(tmp_path, "agy"), home=str(tmp_path))
    r = agy.run("x", "code", runner=FakeRunner([(lambda c: c[-1] == "--help", 0,
                                                 "--print --mode --sandbox --settings"),
                                                (lambda c: c[-1] == "models", 1, "please sign in")]))
    assert r.signin_required and r.message.startswith("sign in to agy: ")
    ex = fc.get("example", binary=_bin(tmp_path, "example-cli"), home=str(tmp_path))
    r = ex.run("x", "review", runner=FakeRunner([(lambda c: True, 1, "")]))
    assert r.signin_required and r.message == "sign in to example: run `example-cli login` in the GUI session"


def test_run_never_raises(tmp_path):
    def boom(cmd, timeout=None):
        raise RuntimeError("kaboom")
    cli = fc.ClaudeCLI(binary=_bin(tmp_path, "claude"), home=str(tmp_path))
    r = cli.run("x", "code", runner=boom)
    assert not r.ok and "kaboom" in r.message


def test_signed_in_run_executes(tmp_path, example):
    runner = FakeRunner([])
    ex = fc.get("example", binary=_bin(tmp_path, "example-cli"), home=str(tmp_path))
    r = ex.run("hello", "review", runner=runner)
    assert r.ok and runner.calls[-1][1:] == ["run", "--read-only", "hello"]


def test_explicit_test_command(tmp_path, monkeypatch, example):
    monkeypatch.setattr(ExampleCLI, "find_binary", lambda self: _bin(tmp_path, "example-cli"))
    rc, msg = fc.check_cli("example", runner=FakeRunner([(lambda c: True, 1, "")]))
    assert rc == fc.RC_SIGNIN and msg.startswith("sign in to example:")
    rc, msg = fc.check_cli("example", runner=FakeRunner([]))
    assert (rc, msg) == (fc.RC_OK, "ok: example")
    assert fc.check_cli("nope")[0] == fc.RC_USAGE


def test_explicit_test_cli_no_binary(tmp_path):
    env = dict(os.environ, HOME=str(tmp_path), PATH="/usr/bin:/bin")
    r = subprocess.run([sys.executable, "-m", "factory.runner.frontier_cli", "test", "agy"], cwd=REPO, env=env,
                       capture_output=True, text=True, timeout=60)
    if shutil.which("agy", path="/usr/bin:/bin"):
        pytest.skip("an agy binary is on the system PATH")
    assert r.returncode == fc.RC_UNAVAILABLE and r.stdout.strip() == "unavailable: agy: not installed"


# --- command lines unchanged; review mode is read-only ------------------------------------------------
def test_claude_review_argv_matches_factory_job():
    job = JOB_SH.read_text()
    cli = fc.ClaudeCLI()
    allow = re.search(r'^ALLOW="(.*)"$', job, re.M).group(1)
    deny = re.search(r'^DENY="(.*)"$', job, re.M).group(1)
    assert cli.review_allow("$TESTCMD") == allow and cli.REVIEW_DENY == deny
    assert ('claude -p "$PROMPT" --setting-sources user --strict-mcp-config --allowedTools "$ALLOW" '
            '--disallowedTools "$DENY" --add-dir "$J" --output-format json') in job
    assert cli.argv("$PROMPT", "review", {"testcmd": "$TESTCMD", "jobs_dir": "$J"}) == [
        "claude", "-p", "$PROMPT", "--setting-sources", "user", "--strict-mcp-config", "--allowedTools", allow,
        "--disallowedTools", deny, "--add-dir", "$J", "--output-format", "json"]


def test_claude_code_argv_matches_scope(tmp_path):
    pf = tmp_path / "prompt.txt"
    pf.write_text("build it")
    spec = scope.Spec(card="c", round=1, engine="claude", worktree=str(tmp_path), jobs_dir=str(tmp_path),
                      repo=str(tmp_path), python=sys.executable, session_id="sid-1")
    want = scope.engine_argv(spec, str(pf), "/s.json")
    got = fc.ClaudeCLI().argv("build it", "code", {"session_id": "sid-1", "settings": "/s.json"})
    assert got == want


def test_agy_argv_matches_factory_job():
    job = JOB_SH.read_text()
    cli = fc.AgyCLI()
    code = cli.argv("P", "code", {"settings": "S"})
    assert code == ["agy", "-p", "P", "--mode", "accept-edits", "--sandbox", "--settings", "S", "--output-format",
                    "json", "--print-timeout", "40m"]
    assert ('agy -p "$(cat "$P")" --mode accept-edits --sandbox --settings "$AGS" --output-format json '
            '--print-timeout 40m </dev/null') in job
    assert cli.argv("P", "review", {}) == ["agy", "-p", "P", "--print-timeout", "30m"]
    assert 'agy -p "$PROMPT" --print-timeout 30m </dev/null >' in job


def test_review_mode_denies_edit_tools(example):
    claude = fc.ClaudeCLI()
    rv = claude.argv("p", "review", {"testcmd": "t", "jobs_dir": "j"})
    deny = rv[rv.index("--disallowedTools") + 1].split(",")
    assert {"Edit", "Write", "NotebookEdit"} <= set(deny)
    assert claude.review_denies_edits(rv)
    assert not claude.review_denies_edits(claude.argv("p", "code", {}))
    agy = fc.AgyCLI()
    assert agy.review_denies_edits(agy.argv("p", "review", {}))
    assert not agy.review_denies_edits(agy.argv("p", "code", {}))
    ex = ExampleCLI()
    assert ex.review_denies_edits(ex.argv("p", "review", {}))
    assert not ex.review_denies_edits(ex.argv("p", "code", {}))
    for cli in (claude, agy, ex):
        for mode in ("code", "review"):
            assert "--dangerously-skip-permissions" not in cli.argv("p", mode, {})


def test_review_run_refuses_an_editing_command(tmp_path, example):
    class Leaky(ExampleCLI):
        def argv(self, prompt, mode, ctx):
            return ["example-cli", "--write", prompt]
    runner = FakeRunner([])
    r = Leaky(binary=_bin(tmp_path, "example-cli")).run("x", "review", runner=runner)
    assert not r.ok and "allows edits" in r.message
    assert all("--write" not in c for c in runner.calls)  # only the no-prompt probe ran


# --- merge gate unchanged ------------------------------------------------------------------------------
def test_merge_gate_still_requires_claude_route():
    gate = GATE_SH.read_text()
    assert "hermes-cron-claude-native|hermes-cron-claude-tokenfile-fallback) ;;" in gate
    assert "is not a Claude session; holding" in gate
    assert fc.MERGE_REVIEWER == "claude"
    assert "frontier" not in gate and "frontier" not in (REPO / "ops/hermes/factory-merge-pr.sh").read_text()


def test_merge_gate_scripts_untouched_by_this_card():
    # factory-110: this is factory-106's own scope check ("this card"). On any other card
    # branch the diff vs origin/main is that card's, which may legitimately touch these
    # files (e.g. adding a documented flag), so only enforce it on the factory-106 branch.
    b = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--abbrev-ref", "HEAD"],
                       capture_output=True, text=True)
    if "factory-106" not in b.stdout:
        pytest.skip("scope check for the factory-106 card branch only")
    r = subprocess.run(["git", "-C", str(REPO), "diff", "--name-only", "origin/main...HEAD", "--",
                        "ops/hermes/factory-review-merge-gate.sh", "ops/hermes/factory-merge-pr.sh",
                        "config/factory-flags.yaml"], capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("origin/main not available")
    assert r.stdout.strip() == ""


# --- install.sh: fresh fixture HOME with no frontier CLIs ----------------------------------------------
def _install_env(tmp_path: Path, cfg_path: Path) -> Dict[str, str]:
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    b = tmp_path / "bin"
    b.mkdir()
    (b / "brew").write_text("#!/bin/sh\nexit 0\n")
    (b / "brew").chmod(0o755)
    # factory-116: install.sh fails without a Hermes CLI; a fake one at the upstream v0.23.5 path.
    hb = home / ".local" / "bin" / "hermes"
    hb.parent.mkdir(parents=True)
    hb.write_text("#!/bin/sh\n[ \"$1\" = --version ] && echo 'Hermes Agent v0.23.5'\nexit 0\n")
    hb.chmod(0o755)
    lc = tmp_path / "launchctl"
    lc.write_text("#!/bin/bash\n[ \"$1\" = print ] && exit 113\nexit 0\n")
    lc.chmod(0o755)
    eps = tmp_path / "model-endpoints.yaml"
    eps.write_text("endpoints:\n  chotu-local:\n    base_url: http://127.0.0.1:8001/v1\n    model: q\n")
    env = dict(os.environ, HOME=str(home), PATH=f"{b}:/usr/bin:/bin", LAUNCHCTL=str(lc), MODEL_ENDPOINTS=str(eps),
               PY=sys.executable, FACTORY_PYTHON=sys.executable, **{fc.CONFIG_ENV: str(cfg_path)})
    env.pop("HERMES_BIN", None)
    return env


def test_install_dry_run_fresh_home_no_frontier_cli(tmp_path):
    env = _install_env(tmp_path, tmp_path / "absent.yaml")
    r = subprocess.run(["bash", str(INSTALL_SH), "--dry-run"], env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stderr
    assert "frontier CLI: none configured (optional)" in r.stdout
    assert "Complete (no changes made)" in r.stdout
    if not any(shutil.which("agy", path=p) for p in ("/opt/homebrew/bin",)):
        assert "agy review permissions: skipped" in r.stdout
        assert "agy review permissions check" not in r.stdout
    assert not (tmp_path / "home" / ".gemini").exists()


def test_install_dry_run_reports_chosen_cli(tmp_path):
    cfg_path = tmp_path / "fc.yaml"
    fc.write(fc.Selection(["claude"], ["claude", "agy"]), cfg_path)
    env = _install_env(tmp_path, cfg_path)
    r = subprocess.run(["bash", str(INSTALL_SH), "--dry-run"], env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stderr
    assert "frontier CLI: coding=claude review=claude,agy" in r.stdout
    assert "sign-in is checked on first use" in r.stdout
    assert "agy review permissions check (dry-run)" in r.stdout  # agy chosen => rules shown, not written
    assert not (tmp_path / "home" / ".gemini").exists()


# --- SETUP docs ----------------------------------------------------------------------------------------
def test_setup_has_optional_frontier_section():
    text = SETUP.read_text(encoding="utf-8")
    assert "## 6. Engines and the optional frontier CLI" in text
    sec = text[text.index("### 6.2 Optional: frontier CLI"):text.index("### 6.3")]
    for must in ("config/frontier-cli.yaml", "python -m factory.runner.frontier_cli choose",
                 "python -m factory.runner.frontier_cli test", "How to add another CLI", "advisory",
                 "owner decision"):
        assert must in sec, must
    pre = text[text.index("## 1. Prerequisites"):text.index("### 1.1")]
    assert "optional" in pre.lower() and "frontier" in pre.lower()
