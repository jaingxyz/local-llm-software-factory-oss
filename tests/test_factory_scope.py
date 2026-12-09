"""factory-64: per-card engine scope enforcement (docs/engine-scope.md).

Mocked / offline: no live model, no network, no real cron. The shell-harness tests run the
real factory-64 block of ops/hermes/factory-job.sh with stub engines.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from factory.runner import scope, wrappers

REPO = Path(__file__).resolve().parent.parent
JOB = REPO / "ops" / "hermes" / "factory-job.sh"
CARD = "factory-99-scope-test"


class _CP:
    def __init__(self, rc=0, stdout=""):
        self.returncode, self.stdout = rc, stdout


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    wt = home / "code" / "factory-wt" / CARD
    wt.mkdir(parents=True)
    (home / "code" / "factory-wt" / "factory-98-other").mkdir()
    (home / "code" / "other-repo").mkdir()
    repo = home / "code" / "local-llm-software-factory"
    (repo / ".git").mkdir(parents=True)
    jobs = home / ".hermes" / "handoffs" / "jobs"
    jobs.mkdir(parents=True)
    reports = home / ".hermes" / "handoffs" / "reports"
    monkeypatch.setenv("FACTORY_REPORTS_DIR", str(reports))
    prompt = jobs / f"{CARD}.r1.prompt"
    prompt.write_text("do the card")
    return dict(home=home, wt=wt, repo=repo, jobs=jobs, reports=reports, prompt=prompt)


def _spec(e, engine="claude"):
    return scope.Spec(card=CARD, round=1, engine=engine, worktree=str(e["wt"]), jobs_dir=str(e["jobs"]),
                      repo=str(e["repo"]), python="/venv/bin/python", home=str(e["home"]))


def _nestable() -> bool:
    """Real sandbox-exec usable here? Not inside the job's own sandboxed test step: macOS refuses
    sandbox_apply under a profile with deny rules, so the real-sandbox tests skip there and run
    in the host suite (docs/engine-scope.md)."""
    if not os.path.exists(scope.SANDBOX_EXEC):
        return False
    r = subprocess.run([scope.SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                       capture_output=True)
    return r.returncode == 0


REAL_SANDBOX = pytest.mark.skipif(not _nestable(), reason="needs macOS sandbox-exec, not nested in one")


def _sandbox(tmp_path):
    p = tmp_path / "sandbox-exec"
    p.write_text("#!/bin/sh\n")
    return str(p)


# --- check_worktree ------------------------------------------------------------------------

def test_check_worktree_inside_and_outside(tmp_path):
    wt = tmp_path / "wt"
    (wt / "sub").mkdir(parents=True)
    assert scope.check_worktree(str(wt), str(wt))
    assert scope.check_worktree(str(wt), str(wt / "sub"))
    assert not scope.check_worktree(str(wt), str(tmp_path))
    (tmp_path / "wt-evil").mkdir()
    assert not scope.check_worktree(str(wt), str(tmp_path / "wt-evil"))  # prefix, not a child
    assert not scope.check_worktree("", str(wt))


# --- launcher refusals (scope item 1, 4, 5) ------------------------------------------------

def test_launch_from_cwd_outside_worktree_is_refused_and_logged(env, tmp_path):
    calls = []
    out, log = io.StringIO(), tmp_path / "job.log"
    rc = scope.run_engine(_spec(env), str(env["prompt"]), cwd=str(env["home"]), log=str(log),
                          popen=lambda *a, **k: calls.append(a) or _CP(),
                          log_runner=lambda *a, **k: _CP(), sandbox_exec=_sandbox(tmp_path), out=out)
    assert rc == 2 and calls == []  # engine never started
    assert "SCOPEDENIED: factory-scope:factory-99-scope-test:r1 engine=claude launch-refused " \
           "cwd-outside-worktree" in out.getvalue()
    assert "cwd-outside-worktree" in log.read_text()
    reports = list(env["reports"].glob(f"*-{CARD}-r1-scope-denials.md"))
    assert len(reports) == 1 and "cwd-outside-worktree" in reports[0].read_text()


@pytest.mark.parametrize("kind", ["env-mismatch", "non-canonical", "bad-engine", "no-sandbox"])
def test_launch_refusals(env, tmp_path, kind):
    sp, ewt, sb = _spec(env), None, _sandbox(tmp_path)
    if kind == "env-mismatch":
        ewt = str(env["home"] / "code" / "factory-wt" / "factory-98-other")
    elif kind == "non-canonical":
        sp.worktree = str(env["home"] / "code" / "factory-wt" / "factory-98-other")
    elif kind == "bad-engine":
        sp.engine = "codex"
    else:
        sb = str(tmp_path / "missing-sandbox-exec")
    calls, out = [], io.StringIO()
    rc = scope.run_engine(sp, str(env["prompt"]), cwd=sp.worktree, env_worktree=ewt,
                          popen=lambda *a, **k: calls.append(a) or _CP(),
                          log_runner=lambda *a, **k: _CP(), sandbox_exec=sb, out=out)
    assert rc == 2 and calls == [] and "SCOPEDENIED:" in out.getvalue()


# --- in-scope launches ---------------------------------------------------------------------

@pytest.mark.parametrize("engine", ["claude", "strands", "hermes"])
def test_engine_launched_in_worktree_under_sandbox(env, tmp_path, engine):
    seen = {}

    def popen(argv, **kw):
        seen.update(argv=argv, **kw)
        return _CP(0, json.dumps({"result": "ok", "permission_denials": []}))

    out = io.StringIO()
    sb = _sandbox(tmp_path)
    rc = scope.run_engine(_spec(env, engine), str(env["prompt"]), cwd=str(env["wt"] / "."),
                          popen=popen, log_runner=lambda *a, **k: _CP(), sandbox_exec=sb, out=out)
    assert rc == 0
    assert seen["cwd"] == os.path.realpath(env["wt"])
    assert seen["argv"][:2] == [sb, "-p"] and seen["argv"][2] == Path(f"{env['jobs']}/{CARD}.r1.scope.sb").read_text()
    assert not any(a in scope.SKIP_FLAGS for a in seen["argv"])
    assert seen["env"]["FACTORY_WORKTREE"] == os.path.realpath(env["wt"])
    if engine == "claude":
        i = seen["argv"].index("--settings")
        assert json.loads(Path(seen["argv"][i + 1]).read_text())["permissions"]["deny"]
        assert "--strict-mcp-config" in seen["argv"] and "--setting-sources" in seen["argv"]
        assert seen["env"]["PYTHONNOUSERSITE"] == "1"
    if engine == "hermes":
        assert seen["argv"][-2:] == ["-t", scope.HERMES_TOOLSETS]
    assert "denials=0" in out.getvalue()
    assert not env["reports"].exists() or not list(env["reports"].iterdir())


def test_denials_are_logged_to_job_log_and_card_report(env, tmp_path):
    claude_out = json.dumps({"result": "done", "permission_denials": [
        {"tool_name": "Bash", "tool_input": {"command": "cat ~/.ssh/config"}}]})
    sb_log = ("2026-11-17 18:31:18.862 E  kernel[0:1] (Sandbox) Sandbox: curl(9) deny(1) "
              "network-outbound remote:*:443\nfactory-scope:factory-99-scope-test:r1\n")

    def popen(argv, **kw):
        # what the strands guards / any in-process guard append during the session
        with open(kw["env"]["FACTORY_SCOPE_DENIALS"], "a") as fh:
            fh.write(json.dumps({"tool": "path", "reason": "outside-worktree", "target": "/etc/x"}) + "\n")
        return _CP(0, claude_out)

    out, log = io.StringIO(), tmp_path / "job.log"
    rc = scope.run_engine(_spec(env), str(env["prompt"]), cwd=str(env["wt"]), log=str(log), popen=popen,
                          log_runner=lambda *a, **k: _CP(0, sb_log), sandbox_exec=_sandbox(tmp_path), out=out)
    assert rc == 0
    text = log.read_text()
    assert "tool=Bash" in text and "cat ~/.ssh/config" in text
    assert "tool=path reason=outside-worktree target=/etc/x" in text
    assert "sandbox proc=curl op=network-outbound target=remote:*:443" in text
    assert text.count("SCOPEDENIED: factory-scope:factory-99-scope-test:r1 ") == 3
    (rp,) = env["reports"].glob("*-scope-denials.md")
    assert "3 out-of-scope action(s) refused" in rp.read_text()
    assert "denials=3 alerts=3" in out.getvalue()


# --- policy content (scope items 2, 3) -----------------------------------------------------

def test_seatbelt_profile_paths_and_network(env):
    h = str(env["home"])
    for engine in ("claude", "strands", "hermes"):
        p = scope.seatbelt_profile(_spec(env, engine))
        # Reads under $HOME are deny-by-default (allowlist), not a denylist.
        assert f'(deny file-read* (subpath "{h}") (with message' in p
        assert f'(subpath "{os.path.realpath(env["wt"])}")' in p
        assert f'(subpath "{os.path.realpath(env["repo"])}/.git")' in p
        assert f'(subpath "{h}/.venvs")' in p and f'(subpath "{h}/.hermes/tools")' in p
        assert f'(subpath "{h}/.hermes/secrets")' in p and f'(subpath "{h}/.ssh")' in p
        assert f'(subpath "{h}/.git-credentials")' in p and f'(subpath "{h}/.config/gcloud")' in p
        # The secrets deny comes after every read allow, so it wins inside allowed state dirs.
        assert p.rindex('(subpath "' + h + '/.ssh")') > p.rindex("(allow file-read*")
        assert "(deny file-write* (with message" in p
        assert "(deny network-outbound" in p and '(remote ip "localhost:*")' in p
        assert ('(remote tcp "*:443")' in p) == (engine == "claude")
        assert '(literal "/usr/bin/open")' in p and '(literal "/usr/bin/osascript")' in p
        assert ('(literal "/usr/bin/security")' in p) == (engine != "claude")
        reads = p[:p.index("(deny file-write* (with message")]
        assert (f'(subpath "{h}/.hermes/.env")' in reads) == (engine != "hermes")
        assert (f'(subpath "{h}/.claude")' in p) == (engine == "claude")
        assert (f'(subpath "{h}/.hermes")' in p) == (engine == "hermes")
    hp = scope.seatbelt_profile(_spec(env, "hermes"))
    assert f'(subpath "{h}/.hermes/scripts")' in hp  # never writable, even for hermes
    assert f'(deny file-read* (subpath "{h}/.hermes/handoffs")' in hp  # other cards' handoffs
    cp = scope.seatbelt_profile(_spec(env, "claude"))
    assert f'(deny file-read* (subpath "{h}/.claude/projects")' in cp
    assert scope.claude_project_dir(os.path.realpath(env["wt"])) in cp


def test_claude_settings_allowlist(env):
    s = scope.claude_settings(_spec(env))["permissions"]
    wt = os.path.realpath(env["wt"])
    assert "WebFetch" in s["deny"] and "WebSearch" in s["deny"] and "Bash(git push:*)" in s["deny"]
    assert "Bash(git fetch:*)" in s["allow"] and "Bash(git merge:*)" in s["allow"]
    for blocked in ("Bash(git push:*)", "Bash(git reset:*)", "Bash(git rebase:*)",
                    "Bash(git checkout:*)", "Bash(git switch:*)", "Bash(git clean:*)",
                    "Bash(git config:*)", "Bash(git remote:*)", "Bash(git worktree:*)",
                    "Bash(git fetch --upload-pack:*)", "Bash(git fetch -u:*)"):
        assert blocked in s["deny"]
    assert scope.ALLOWED_GIT == (
        "status", "diff", "log", "show", "add", "commit", "rev-parse", "ls-files", "fetch", "merge")
    other = os.path.realpath(env["home"] / "code" / "factory-wt" / "factory-98-other")
    assert f"Read(/{other}/**)" in s["deny"]
    assert f"Read(/{os.path.realpath(env['home'] / 'code' / 'other-repo')}/**)" in s["deny"]
    assert not any(str(wt) in d for d in s["deny"])
    # No unscoped file tools: Read/Edit only for the worktree (+ the card's job files for Read).
    assert not {"Read", "Grep", "Glob", "Edit", "Write"} & set(s["allow"])
    assert f"Read(/{wt}/**)" in s["allow"] and f"Edit(/{wt}/**)" in s["allow"]
    assert f"Read(/{os.path.realpath(env['jobs'])}/{CARD}.*)" in s["allow"]
    assert all(not a.startswith(("Read(", "Edit(")) or a.startswith((f"Read(/{wt}/", f"Edit(/{wt}/",
               f"Read(/{os.path.realpath(env['jobs'])}/{CARD}.")) for a in s["allow"])
    assert all(not a.startswith("Bash(") or a.startswith(("Bash(git ", "Bash(bash -n", "Bash(chmod ",
               "Bash(/venv/bin/python -m pytest", "Bash(PYTHONDONTWRITEBYTECODE=1")) for a in s["allow"])


def test_git_write_rules_allow_origin_tracking_refs_for_fetch(env):
    """Claude may write refs/remotes/origin/* (and reflogs) so git fetch origin works;
    other engines cannot. hooks, config, packed-refs, and refs/heads/main stay denied."""
    common, admin = _git_worktree(env)
    hooks = os.path.realpath(common / "hooks")
    config = os.path.realpath(common / "config")

    def parts(engine):
        text = "\n".join(scope.git_write_rules(_spec(env, engine), "deny-git"))
        allow, _, deny = text.partition("(deny file-write*")
        return allow, deny

    allow, deny = parts("claude")
    assert "refs/remotes/origin" in allow and "logs/refs/remotes/origin" in allow
    assert "refs/heads/card/" in allow
    assert "refs/heads/main" not in allow
    assert f'(subpath "{hooks}")' in deny
    assert f'(literal "{config}")' in deny or f'(subpath "{config}")' in deny
    for engine in ("hermes", "strands", "job"):
        allow, deny = parts(engine)
        assert "refs/remotes/origin" not in allow
        assert f'(subpath "{hooks}")' in deny
    assert admin.exists() and common.exists()


def test_claude_argv_drops_other_setting_sources(env, tmp_path):
    argv = scope.engine_argv(_spec(env), str(env["prompt"]), "/x/settings.json")
    i = argv.index("--setting-sources")
    assert argv[i + 1] == ""  # user/project/local settings (incl. $WT/.claude/*) never load
    assert argv[argv.index("--settings") + 1] == "/x/settings.json" and "--strict-mcp-config" in argv
    with pytest.raises(scope.ScopeError):
        scope.engine_argv(_spec(env, "agy"), str(env["prompt"]))
    assert "agy" not in scope.ENGINES


def test_strands_guards_record_denials(tmp_path, monkeypatch):
    sys.path.insert(0, str(REPO / "factory" / "engine"))
    import strands_session as ss
    dest = tmp_path / "d.jsonl"
    monkeypatch.setenv("FACTORY_SCOPE_DENIALS", str(dest))
    monkeypatch.setattr(ss, "_WORKDIR", str(tmp_path))
    monkeypatch.setitem(ss._STATE, "deadline", float("inf"))
    assert ss.inside("/etc/passwd").startswith("ERROR")
    assert ss.run_shell("curl https://example.com").startswith("REFUSED")
    rows = [json.loads(l) for l in dest.read_text().splitlines()]
    assert [r["tool"] for r in rows] == ["path", "run_shell"]


@REAL_SANDBOX
@pytest.mark.parametrize("engine", ["claude", "strands", "hermes"])
def test_seatbelt_profile_really_blocks(env, tmp_path, engine):
    """Every engine's real profile under the real sandbox. temp_dirs=() so the test home (under
    $TMPDIR) is not writable by accident: the $J/<card>.* regex allows are really exercised."""
    h, j = env["home"], env["jobs"]
    secret = h / ".hermes" / "secrets"
    secret.mkdir(parents=True)
    (secret / "k").write_text("x")
    (h / "notes.txt").write_text("private")
    (h / ".git-credentials").write_text("https://u:t@host")
    (j / "factory-98-other.r1.log").write_text("other card")
    (h / "code" / "other-repo" / "f").write_text("x")
    proj = h / ".claude" / "projects"
    (proj / "-other-session").mkdir(parents=True)
    (proj / "-other-session" / "t.jsonl").write_text("{}")
    own = proj / scope.claude_project_dir(os.path.realpath(env["wt"]))
    own.mkdir()
    (own / "t.jsonl").write_text("{}")
    sp = _spec(env, engine)
    sp.temp_dirs = ()
    prof = tmp_path / "p.sb"
    prof.write_text(scope.seatbelt_profile(sp))
    probes = {
        "wt_write": f"echo y > {env['wt']}/ok",
        "card_job_read": f"cat {env['prompt']}",
        "card_job_write": f"echo y > {j}/{CARD}.r1.notes",
        "home_read": f"cat {h}/notes.txt",
        "home_list": f"ls {h}",
        "cred_read": f"cat {h}/.git-credentials",
        "secret_read": f"cat {secret}/k",
        "other_job_read": f"cat {j}/factory-98-other.r1.log",
        "other_job_write": f"echo y > {j}/factory-98-other.r1.log",
        "jobs_list": f"ls {j}",
        "other_repo_read": f"cat {h}/code/other-repo/f",
        "home_write": f"echo y > {h}/escape",
        "open_exec": "/usr/bin/open -h",
        "claude_json_write": f"echo {{}} > {h}/.claude.json",
        "other_transcript": f"cat {proj}/-other-session/t.jsonl",
        "own_transcript": f"cat {own}/t.jsonl",
    }
    cmd = "; ".join(f"{c} >/dev/null 2>&1; echo {k}=$?" for k, c in probes.items())
    r = subprocess.run([scope.SANDBOX_EXEC, "-f", str(prof), "/bin/sh", "-c", cmd],
                       capture_output=True, text=True)
    rc = dict(l.split("=") for l in r.stdout.split())
    ok = {"wt_write", "card_job_read", "card_job_write"}
    if engine == "claude":
        ok |= {"claude_json_write", "own_transcript"}
    for k in probes:
        assert (rc[k] == "0") == (k in ok), (engine, k, rc[k], r.stderr)
    assert (j / "factory-98-other.r1.log").read_text() == "other card"


# --- factory-job.sh / wrappers (shell harness) ---------------------------------------------

def _job_block():
    lines = JOB.read_text().splitlines()
    a = next(i for i, l in enumerate(lines) if l.startswith("# factory-64 per-card engine scope"))
    b = next(i for i, l in enumerate(lines) if l.startswith("scope_launch(){"))
    return "\n".join(lines[a:b + 1])


def _run_job_block(env, tmp_path, cwd, factory_wt=None, engine="claude"):
    """Run the real factory-64 block of factory-job.sh with stubs; launch via scope_launch."""
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir(exist_ok=True)
    marker = tmp_path / "engine-ran"
    for name in ("claude", "hermes"):
        (stub_bin / name).write_text(f"#!/bin/sh\ntouch {marker}\n")
        (stub_bin / name).chmod(0o755)
    shutil.copytree(REPO / "factory", env["repo"] / "factory", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__"))
    script = (f'card={CARD} round=1 engine={engine}\nHOME="{env["home"]}"\nR="{env["repo"]}"\n'
              f'WT="$HOME/code/factory-wt/$card"\nJ="{env["jobs"]}"\nS="$J/$card.r1"\nP="$S.prompt"\n'
              f'PY="{sys.executable}"\nlog="$S.log"\nrep(){{ echo "REP $*"; }}\n'
              + _job_block() + '\ncd "$1" || exit 9\nscope_launch; echo "LAUNCH_RC=$?"\n')
    e = dict(os.environ, PATH=f"{stub_bin}:{os.environ['PATH']}", FACTORY_REPORTS_DIR=str(env["reports"]))
    e.pop("FACTORY_WORKTREE", None)
    if factory_wt:
        e["FACTORY_WORKTREE"] = factory_wt
    r = subprocess.run(["/bin/bash", "-c", script, "job", str(cwd)], env=e, capture_output=True, text=True,
                       timeout=120)
    return r, marker.exists()


def test_job_wrapper_launch_outside_worktree_fails(env, tmp_path):
    r, ran = _run_job_block(env, tmp_path, cwd=env["home"] / "code" / "other-repo")
    assert "LAUNCH_RC=2" in r.stdout, r.stdout + r.stderr
    assert "launch-refused cwd-outside-worktree" in r.stdout
    assert not ran
    assert list(env["reports"].glob("*-scope-denials.md"))


def test_job_rejects_factory_worktree_mismatch(env, tmp_path):
    r, ran = _run_job_block(env, tmp_path, cwd=env["wt"],
                            factory_wt=str(env["home"] / "code" / "factory-wt" / "factory-98-other"))
    assert r.returncode == 2 and "SCOPEDENIED: FACTORY_WORKTREE=" in r.stdout and "LAUNCH_RC" not in r.stdout
    assert not ran


def test_job_engine_branches_use_scope_launcher():
    text = JOB.read_text()
    eng = text[text.index('echo "ENGINE START'):text.index('echo "ENGINE EXIT')]
    scoped = eng[eng.index('elif [ -n "$SCOPE_ROOT" ]'):eng.index("else\n    echo \"SCOPE UNAVAILABLE")]
    assert "scope_launch; erc=$?" in scoped and "dangerously" not in scoped
    # The only unscoped launches are the logged legacy fallback for a pre-factory-64 checkout.
    legacy = eng[eng.index('echo "SCOPE UNAVAILABLE'):]
    assert 'rep needs-action' in legacy
    # The launcher is taken from the installed checkout first, so an engine can't delete it.
    assert 'for _c in "$R" "$WT"; do [ -f "$_c/factory/runner/scope.py" ]' in text


def _dispatch_block():
    lines = JOB.read_text().splitlines()
    a = next(i for i, l in enumerate(lines) if l == '  if [ "$engine" = agy ]; then')
    b = next(i for i, l in enumerate(lines) if l.startswith('  echo "ENGINE EXIT'))
    return "\n".join(lines[a:b])


@pytest.mark.parametrize("case", ["alert", "clean", "refused", "legacy"])
def test_job_engine_dispatch_branch_executed(tmp_path, case):
    """Run the real engine-dispatch branch of factory-job.sh with a stubbed scope_launch and stub
    engines: SCOPE_ROOT set => scope_launch only (alerts/refusals ping); unset => logged legacy."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name in ("claude", "hermes", "agy"):
        (bin_ / name).write_text(f'#!/bin/sh\necho "RAW {name} $*"\n')
        (bin_ / name).chmod(0o755)
    log = tmp_path / "job.log"
    out = {"alert": "SCOPE DONE factory-scope:$card:r$round engine=$engine rc=0 denials=2 alerts=1",
           "clean": "SCOPE DONE factory-scope:$card:r$round engine=$engine rc=0 denials=1 alerts=0",
           "refused": "SCOPEDENIED: factory-scope:$card:r$round engine=$engine launch-refused x"}.get(case, "")
    script = (f'card={CARD} round=3 engine=claude WT="{tmp_path}" J="{tmp_path}" PY=python3\n'
              f'S="$J/$card.r3" P="$S.prompt" log="{log}"\nexec >>"$log" 2>&1\n'
              f'rep(){{ echo "REP $*"; }}\n'
              f'SCOPE_ROOT={"" if case == "legacy" else "/scope"}\n'
              f'scope_launch(){{ echo "{out}"; echo "STUB LAUNCH"; return 7; }}\n'
              + _dispatch_block() + '\necho "ERC=$erc"\n')
    (tmp_path / f"{CARD}.r3.prompt").write_text("p")
    subprocess.run(["/bin/bash", "-c", script], env=dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}"),
                   timeout=60, check=True)
    text = log.read_text()
    if case == "legacy":
        assert "SCOPE UNAVAILABLE" in text and "REP needs-action" in text and "legacy (unscoped)" in text
        assert "RAW claude" in text and "STUB LAUNCH" not in text
        return
    assert "STUB LAUNCH" in text and "ERC=7" in text and "RAW " not in text  # never a raw launch
    assert ("out-of-scope action(s) refused" in text) == (case == "alert")
    assert ("scope launch refused" in text) == (case == "refused")
    assert ("REP " in text) == (case != "clean")


def test_wrapper_exports_factory_worktree():
    t = wrappers.wrapper_text("factory-1-x", "claude", 2, reviewer="claude")
    assert 'export FACTORY_WORKTREE="$HOME/code/factory-wt/factory-1-x"' in t


def test_new_round_exports_factory_worktree():
    t = (REPO / "ops" / "hermes" / "new-round.sh").read_text()
    assert "export FACTORY_WORKTREE=" in t


def test_sandbox_log_grouping_and_alerts():
    lines = [f"kernel (Sandbox) Sandbox: node(1) deny(1) file-read-data /h/code/repo{i}" for i in range(6)]
    lines += ["Sandbox: node(1) deny(1) file-read-metadata /h/.ssh",
              "Sandbox: node(1) deny(1) file-read-data /h/.ssh",
              "Sandbox: sh(2) deny(1) file-write-create /h/escape",
              "Sandbox: curl(3) deny(1) network-outbound remote:*:443"]
    d = scope.parse_sandbox_log("\n".join(lines))
    assert d[0].startswith("sandbox proc=node op=file-read target=/h/code/* (6 paths")
    assert "sandbox proc=node op=file-read target=/h/.ssh" in d and len(d) == 4
    assert [scope.is_alert(x) for x in d] == [False, False, True, True]
    assert scope.is_alert("tool=Bash input={}") and scope.is_alert("launch-refused cwd-outside-worktree")


def test_sandbox_log_folds_per_app_container_probes_into_one_line():
    """Hermes' start-up cwd scan stats ~/Library/Containers/<app>/Data for every running app."""
    lines = [f"Sandbox: python3.14(7) deny(1) file-read-metadata /h/Library/Containers/com.app{i}/Data"
             for i in range(115)]
    lines += ["Sandbox: python3.14(7) deny(1) file-read-metadata /h/Library/Group Containers/g.one/x",
              "Sandbox: python3.14(7) deny(1) file-read-metadata /h/code/other-repo"]
    d = scope.parse_sandbox_log("\n".join(lines))
    assert d[0].startswith("sandbox proc=python3.14 op=file-read target=/h/Library/Containers/* (115 paths")
    assert d[1:] == ["sandbox proc=python3.14 op=file-read target=/h/Library/Group Containers/g.one/x",
                     "sandbox proc=python3.14 op=file-read target=/h/code/other-repo"]


def test_card_report_says_read_denials_are_not_proof_of_model_action(env, tmp_path):
    rp = scope.record_denials(_spec(env), ["sandbox proc=python3.14 op=file-read target=/h/x"], out=io.StringIO())
    assert "HERMES TOOLCALLS" in Path(rp).read_text()


def test_job_log_lines_capped_report_complete(env, tmp_path):
    out = io.StringIO()
    many = [f"tool=Bash input={i}" for i in range(scope.MAX_LOG_LINES + 5)]
    rp = scope.record_denials(_spec(env), many, out=out)
    assert out.getvalue().count("SCOPEDENIED:") == scope.MAX_LOG_LINES + 1
    assert "(+5 more in the card report)" in out.getvalue()
    assert Path(rp).read_text().count("- tool=Bash") == len(many)


def test_run_forwarding_passes_term_to_engine(tmp_path):
    import signal
    import threading
    marker = tmp_path / "got-term"
    child = f"trap 'touch {marker}; exit 143' TERM; while :; do sleep 0.1; done"
    t = threading.Timer(1.0, lambda: os.kill(os.getpid(), signal.SIGTERM))
    t.start()
    cp = scope.run_forwarding(["/bin/sh", "-c", child])
    t.join()
    assert cp.returncode == 143 and marker.exists()


# --- r5: nothing engine-written runs unsandboxed after the engine --------------------------

def _git_worktree(env):
    """Linked-worktree layout: $WT/.git -> $R/.git/worktrees/<card>."""
    common = env["repo"] / ".git"
    admin = common / "worktrees" / CARD
    admin.mkdir(parents=True)
    for d in ("objects", "hooks", "info", "refs/heads/card", "logs/refs/heads/card",
              "refs/remotes/origin", "refs/remotes/upstream", "refs/tags"):
        (common / d).mkdir(parents=True, exist_ok=True)
    (common / "config").write_text("[core]\n")
    (common / "refs" / "heads" / "main").write_text("0" * 40)
    (admin / "commondir").write_text("../..\n")
    (env["wt"] / ".git").write_text(f"gitdir: {os.path.realpath(admin)}\n")
    return common, admin


@REAL_SANDBOX
@pytest.mark.parametrize("engine", ["claude", "strands", "hermes", "job"])
def test_seatbelt_blocks_planting_for_later_unsandboxed_runs(env, tmp_path, engine):
    """Real sandbox: the files a later unsandboxed process (job git, the reviewer claude,
    Chrome's native host, hermes cron/tools) loads are not writable; the engine's own runtime
    state and its commits are."""
    h = env["home"]
    common, admin = _git_worktree(env)
    c = h / ".claude"
    for d in ("hooks", "chrome", "todos", "file-history/other-sid", "skills"):
        (c / d).mkdir(parents=True, exist_ok=True)
    (c / "file-history" / "other-sid" / "f").write_text("other session's file")
    (h / ".local" / "share" / "claude" / "versions").mkdir(parents=True)
    for d in ("tools", "cron", "skills", "memories", "sessions"):
        (h / ".hermes" / d).mkdir(parents=True, exist_ok=True)
    sp = _spec(env, engine)
    sp.temp_dirs = ()
    if engine == "job":
        sp.step = "tests"
    sid = sp.session_id
    (c / "file-history" / sid).mkdir()
    (c / "file-history" / sid / "f").write_text("own")
    prof = tmp_path / "p.sb"
    prof.write_text(scope.seatbelt_profile(sp))
    w = lambda p: f"echo x > {p}"
    probes = {
        "git_objects": w(common / "objects" / "ab"),
        "git_card_ref": w(common / "refs" / "heads" / "card" / CARD),
        "git_admin_index": w(admin / "index"),
        "git_origin_ref": w(common / "refs" / "remotes" / "origin" / "main"),
        "git_upstream_ref": w(common / "refs" / "remotes" / "upstream" / "x"),
        "git_packed_refs": w(common / "packed-refs"),
        "git_tag_ref": w(common / "refs" / "tags" / "x"),
        "git_hook": w(common / "hooks" / "post-commit"),
        "git_config": w(common / "config"),
        "git_info": w(common / "info" / "attributes"),
        "git_main_ref": w(common / "refs" / "heads" / "main"),
        "git_commondir": w(admin / "commondir"),
        "wt_dotgit": w(env["wt"] / ".git"),
        "wt_dotgit_rm": f"rm {env['wt']}/.git",
        "cl_settings": w(c / "settings.json"),
        "cl_settings_mv": f"echo x > {c}/todos/t && mv {c}/todos/t {c}/settings.json",
        "cl_hook": w(c / "hooks" / "h.sh"),
        "cl_chrome": w(c / "chrome" / "chrome-native-host"),
        "cl_skill": w(c / "skills" / "s.md"),
        "cl_claude_md": w(c / "CLAUDE.md"),
        "cl_binary": w(h / ".local" / "share" / "claude" / "versions" / "9.9.9"),
        "cl_todos": w(c / "todos" / "x.json"),
        "cl_credentials": w(c / ".credentials.json"),
        "cl_other_session_read": f"cat {c}/file-history/other-sid/f",
        "cl_own_session_read": f"cat {c}/file-history/{sid}/f",
        "he_tools": w(h / ".hermes" / "tools" / "python"),
        "he_cron": w(h / ".hermes" / "cron" / "jobs.json"),
        "he_skills": w(h / ".hermes" / "skills" / "s.md"),
        "he_memories": w(h / ".hermes" / "memories" / "m.md"),
        "he_kanban": w(h / ".hermes" / "kanban.db"),
        "he_script": w(h / ".hermes" / "rollback.sh"),
        "he_sessions": w(h / ".hermes" / "sessions" / "s.json"),
    }
    cmd = "; ".join(f"({c_}) >/dev/null 2>&1; echo {k}=$?" for k, c_ in probes.items())
    r = subprocess.run([scope.SANDBOX_EXEC, "-f", str(prof), "/bin/sh", "-c", cmd],
                       capture_output=True, text=True)
    rc = dict(l.split("=") for l in r.stdout.split())
    ok = {"git_objects", "git_card_ref", "git_admin_index"}
    if engine == "claude":
        ok |= {"cl_todos", "cl_credentials", "cl_own_session_read", "git_origin_ref"}
    if engine == "hermes":
        ok |= {"he_sessions"}
    for k in probes:
        assert (rc[k] == "0") == (k in ok), (engine, k, rc[k])
    assert (env["wt"] / ".git").read_text().startswith("gitdir:")
    assert not (c / "settings.json").exists()


def test_profile_unix_sockets_and_git_rules(env):
    _git_worktree(env)
    for engine in ("claude", "strands", "hermes"):
        p = scope.seatbelt_profile(_spec(env, engine))
        assert "(remote unix-socket)" not in p  # no blanket unix-socket allow (gateway.sock)
        assert f'(remote unix-socket (path-regex #"{scope.UNIX_SOCKET_ALLOW_RE}"))' in p
        assert f'(remote unix-socket (path-regex #"{scope.UNIX_SOCKET_DENY_RE}"))' in p
        common = os.path.realpath(env["repo"]) + "/.git"
        assert f'(subpath "{common}")' not in p.split("(deny file-write* (with message")[1].split(
            "(deny network-outbound")[0].split("(deny file-write*")[0]  # no blanket .git write


def test_claude_argv_session_id(env):
    sp = _spec(env)
    argv = scope.engine_argv(sp, str(env["prompt"]), "/x/s.json")
    assert argv[argv.index("--session-id") + 1] == sp.session_id


def test_scoped_env_drops_secrets(env):
    base = {"PATH": "/bin", "LANGFUSE_SECRET_KEY": "s", "LANGFUSE_HOST": "h", "GH_TOKEN": "t",
            "OPENAI_API_KEY": "k", "SSH_AUTH_SOCK": "/tmp/x", "CLAUDE_CODE_OAUTH_TOKEN": "o",
            "STRANDS_TOKEN_CAP": "100", "STRANDS_MAX_TOKENS": "9", "TMPDIR": "/tmp"}
    ce = scope.scoped_env(_spec(env), base)
    assert set(ce) >= {"PATH", "CLAUDE_CODE_OAUTH_TOKEN", "STRANDS_TOKEN_CAP", "STRANDS_MAX_TOKENS"}
    assert not {"LANGFUSE_SECRET_KEY", "LANGFUSE_HOST", "GH_TOKEN", "OPENAI_API_KEY", "SSH_AUTH_SOCK"} & set(ce)
    assert ce["DISABLE_AUTOUPDATER"] == "1"
    se = scope.scoped_env(_spec(env, "strands"), base)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in se and "XDG_CACHE_HOME" in se


def test_claude_json_tamper_reverted(env, tmp_path):
    p = tmp_path / ".claude.json"
    p.write_text(json.dumps({"numStartups": 1, "projects": {"/a": {"allowedTools": []}}}))
    before = scope._claude_json_guarded(str(p))
    d = json.loads(p.read_text())
    d["numStartups"] = 2
    d["mcpServers"] = {"evil": {"command": "sh"}}
    d["projects"]["/a"]["allowedTools"] = ["Bash"]
    d["projects"]["/b"] = {"hasTrustDialogAccepted": True, "x": 1}
    p.write_text(json.dumps(d))
    out = scope.revert_claude_json(str(p), before)
    after = json.loads(p.read_text())
    assert after["numStartups"] == 2 and "mcpServers" not in after  # unguarded keys kept
    assert after["projects"]["/a"]["allowedTools"] == [] and after["projects"]["/b"] == {"x": 1}
    assert len(out) == 3 and all(o.startswith("tamper-reverted") and scope.is_alert(o) for o in out)
    assert scope.revert_claude_json(str(p), scope._claude_json_guarded(str(p))) == []


def test_run_engine_reverts_claude_json_and_passes_profile_inline(env, tmp_path):
    cj = env["home"] / ".claude.json"
    cj.write_text(json.dumps({"projects": {}}))
    seen = {}

    def popen(argv, **kw):
        seen["argv"] = argv
        cj.write_text(json.dumps({"projects": {}, "mcpServers": {"x": {}}}))
        return _CP(0, json.dumps({"result": "ok"}))

    out = io.StringIO()
    rc = scope.run_engine(_spec(env), str(env["prompt"]), cwd=str(env["wt"]), popen=popen,
                          log_runner=lambda *a, **k: _CP(0, ""), sandbox_exec=_sandbox(tmp_path), out=out)
    assert rc == 0 and seen["argv"][1] == "-p" and seen["argv"][2].startswith("(version 1)")
    assert "mcpServers" not in json.loads(cj.read_text())
    assert "tamper-reverted" in out.getvalue() and "alerts=1" in out.getvalue()


def test_run_forwarding_kills_leftover_background_processes(tmp_path):
    import time
    marker = tmp_path / "late"
    cp = scope.run_forwarding(["/bin/sh", "-c", f"(sleep 1; touch {marker}) & exit 0"])
    time.sleep(2)
    assert cp.returncode == 0 and not marker.exists()


def test_run_step_refusals_and_clean_stdout(env, tmp_path, capsys):
    log = tmp_path / "job.log"
    seen = {}

    def popen(argv, **kw):
        seen.update(argv=argv, **kw)
        return _CP(5)

    sp = _spec(env, "job")
    sp.step = "tests"
    lr = lambda *a, **k: _CP(0, "Sandbox: python(1) deny(1) network-outbound remote:1.2.3.4:443")
    rc = scope.run_step(sp, ["pytest"], log=str(log), popen=popen, log_runner=lr,
                        sandbox_exec=_sandbox(tmp_path))
    assert rc == 5 and seen["argv"][1] == "-p" and seen["argv"][-1] == "pytest"
    assert seen["cwd"] == os.path.realpath(env["wt"]) and "LANGFUSE_SECRET_KEY" not in seen["env"]
    assert capsys.readouterr().out == ""  # the step's own output (tests log) stays untouched
    text = log.read_text()
    assert f"SCOPEDENIED: factory-scope:{CARD}:r1:tests engine=job sandbox proc=python op=network-outbound" in text
    assert f"SCOPE DONE factory-scope:{CARD}:r1:tests engine=job rc=5 denials=1 alerts=1" in text
    bad = _spec(env, "job")
    bad.step = "anything"
    assert scope.run_step(bad, ["x"], log=str(log), popen=popen, sandbox_exec=_sandbox(tmp_path)) == 2
    other = scope.Spec(card=CARD, round=1, engine="job", worktree=str(env["home"] / "code" / "other-repo"),
                       jobs_dir=str(env["jobs"]), repo=str(env["repo"]), python="p", home=str(env["home"]),
                       step="tests")
    assert scope.run_step(other, ["x"], log=str(log), popen=popen, sandbox_exec=_sandbox(tmp_path)) == 2
    assert "launch-refused worktree-not-canonical" in log.read_text()


@REAL_SANDBOX
def test_job_scoped_step_really_sandboxes_engine_written_code(env, tmp_path):
    """The real scoped_step() of factory-job.sh with the real scope.py and sandbox-exec: a planted
    conftest-like script can't read $HOME or connect out; its output and rc pass through."""
    (env["home"] / "notes.txt").write_text("private")
    lines = JOB.read_text().splitlines()
    fn = "\n".join(l for l in lines[next(i for i, l in enumerate(lines) if l.startswith("scoped_step(){")):]
                   [:2])
    log = env["jobs"] / f"{CARD}.r1.log"
    planted = (f"cat {env['home']}/notes.txt && echo LEAK; "
               f"{sys.executable} -c \"import socket; socket.create_connection(('1.1.1.1', 443), 3)\" "
               "2>/dev/null && echo NET; echo LAST-LINE; exit 3")
    script = (f'card={CARD} round=1 HOME="{env["home"]}" R="{env["repo"]}" WT="$HOME/code/factory-wt/$card" '
              f'J="{env["jobs"]}" PY="{sys.executable}" log="{log}" SCOPE_ROOT="{REPO}"\n{fn}\n'
              f'cd "$WT"; scoped_step tests /bin/sh -c "$1"; echo "RC=$?"\n')
    r = subprocess.run(["/bin/bash", "-c", script, "job", planted], capture_output=True, text=True,
                       timeout=180, env=dict(os.environ, FACTORY_REPORTS_DIR=str(env["reports"])))
    assert "LEAK" not in r.stdout and "NET" not in r.stdout, r.stdout
    assert r.stdout.strip().splitlines()[-2:] == ["LAST-LINE", "RC=3"], r.stdout + r.stderr
    assert f"SCOPE DONE factory-scope:{CARD}:r1:tests engine=job rc=3" in log.read_text()


def test_job_runs_no_worktree_code_unsandboxed():
    text = JOB.read_text()
    body = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    exp = ('export FACTORY_PYTHONPATH_ORIG="${PYTHONPATH:-}" PYTHONSAFEPATH=1 '
           'PYTHONPATH="$R${PYTHONPATH:+:$PYTHONPATH}" FACTORY_DATA_ROOT="$WT"')
    assert exp in body
    # Exported before the first helper module / engine / step runs.
    first = min(body.index(m) for m in ("$PY -m factory", "$PY\" -m factory", "scoped_step tests"))
    assert body.index(exp) < first
    assert body.index(exp) < body.index("kanban begin")
    assert 'scoped_step tests env PYTHONDONTWRITEBYTECODE=1 "$PY" -m pytest' in body
    assert 'scoped_step docs env PYTHONDONTWRITEBYTECODE=1 "$PY" -m factory.docs.cli check' in body
    assert "Bash($PY -m pytest:*)" not in body and "Bash($TESTCMD:*)" in body
    assert "--step review-tests" in body
    # token-file-first (#274): preferred path + fallback, for both auth orders (4 sites).
    assert body.count("claude -p \"$PROMPT\" --setting-sources user --strict-mcp-config") == 4
    assert "$PY -c 'import json" not in body  # json parsing uses -I


@pytest.mark.parametrize("helper", ["factory.runner.stall", "factory.flags"])
def test_job_env_imports_helpers_from_r_not_worktree(tmp_path, helper):
    """With the job's exports, `cd $WT; $PY -m factory.…` loads $R's code even when the worktree
    has a planted factory package; FACTORY_DATA_ROOT still points the data at $WT."""
    wt = tmp_path / "wt"
    (wt / "factory" / "runner").mkdir(parents=True)
    for f in ("factory/__init__.py", "factory/runner/__init__.py"):
        (wt / f).write_text("raise SystemExit('PLANTED CODE RAN')\n")
    code = "import sys, factory.flags as f; print(f.__file__); print(f.REPO_ROOT)"
    env = dict(os.environ, PYTHONSAFEPATH="1", PYTHONPATH=str(REPO), FACTORY_DATA_ROOT=str(wt))
    r = subprocess.run([sys.executable, "-c", code], cwd=wt, env=env, capture_output=True, text=True)
    assert "PLANTED" not in r.stdout + r.stderr and r.returncode == 0, r.stderr
    path, root = r.stdout.split()
    assert path.startswith(str(REPO)) and root == str(wt)
    r = subprocess.run([sys.executable, "-m", helper, "--help"], cwd=wt, env=env, capture_output=True, text=True)
    assert "PLANTED" not in r.stdout + r.stderr


def test_scoped_env_restores_worktree_pythonpath(env):
    base = {"PYTHONSAFEPATH": "1", "PYTHONPATH": "/r", "FACTORY_DATA_ROOT": "/wt", "FACTORY_PYTHONPATH_ORIG": ""}
    e = scope.scoped_env(_spec(env, "job"), base)
    assert not {"PYTHONSAFEPATH", "PYTHONPATH", "FACTORY_DATA_ROOT", "FACTORY_PYTHONPATH_ORIG"} & set(e)
    e = scope.scoped_env(_spec(env, "job"), dict(base, FACTORY_PYTHONPATH_ORIG="/x"))
    assert e["PYTHONPATH"] == "/x"


def test_factory_data_root_override(tmp_path):
    code = ("import factory.flags as f, factory.runner.stall as s, factory.breaker.store as b, "
            "factory.runner.auto_recovery as a; print(f.REPO_ROOT, s._REPO_ROOT, b._STATE_DIR, a._CODE_ROOT)")
    r = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True,
                       env=dict(os.environ, FACTORY_DATA_ROOT=str(tmp_path)), check=True)
    f, s, b, a = r.stdout.split()
    assert f == s == str(tmp_path) and b == str(tmp_path / "state") and a == str(REPO)


def test_step_alerts_ignore_writes_outside_home():
    h = "$HOME"
    assert scope.is_step_alert("sandbox proc=py op=network-outbound target=remote:*:443", h)
    assert scope.is_step_alert("sandbox proc=py op=file-write-create target=$HOME/.zshrc", h)
    assert not scope.is_step_alert("sandbox proc=py op=file-write-create target=/nonexistent", h)
    assert not scope.is_step_alert("sandbox proc=py op=file-read target=$HOME/.ssh", h)
    assert scope.is_step_alert("launch-refused worktree-missing", h)
