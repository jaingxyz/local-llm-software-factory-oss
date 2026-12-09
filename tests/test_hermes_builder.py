"""factory-90: Hermes builder profile + resume instead of empty round (docs/s2-coding-engine.md).

Offline: no live model, no gateway, no network. state.db rows are a minimal fixture schema.
"""
from __future__ import annotations

import io
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

from factory.runner import hermes_builder as hb
from factory.runner import scope

# Short scoped-home root (AF_UNIX path limit): /private/tmp on macOS, plain /tmp elsewhere.
_SHORT_TMP = "/private/tmp" if Path("/private/tmp").is_dir() else "/tmp"

CARD = "factory-99-builder-test"
SID = "local-2707cc7106f0de7fc491ec4d208c0b3008624179b76c661182a2bd2ace3aa18b"

# Tail of factory-83b r1 (2026-11-22 11:49): 23 tool calls, then the gateway watchdog exited 75.
R1_LOG = f"""📖 Read MEMORY.md
💻 $ cat config/factory-flags.yaml

────────────────────────────────────────
☤ Hermes
Gateway disconnected; turn outcome is unknown. Resume the printed session ID to check whether it completed or was interrupted; do not resend the work.
────────────────────────────────────────

Resume this session with:
  hermes --resume {SID}

Session:        {SID}
Duration:       13m 24s
Messages:       1 (1 user, 0 tool calls)
"""
# factory-83b r2: the watchdog fired during the 440 s prefill, before any tool call.
R2_SID = "local-60aa8147ef7e0f029ddbf8a47fe46f268e8106c19bea0f22d3722ae3d8882f56"
R2_LOG = R1_LOG.replace(SID, R2_SID).replace("13m 24s", "8m 5s")
OK_LOG = f"☤ Hermes\nDone.\n\nSession:        {SID}\nMessages:       9 (2 user, 6 tool calls)\n"


def _state_db(path: Path, rows):
    if path.exists():
        path.unlink()
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, message_count INTEGER, tool_call_count INTEGER, "
                "end_reason TEXT)")
    con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT)")
    for sid, msgs, tools, tool_msgs in rows:
        con.execute("INSERT INTO sessions VALUES (?,?,?,?)", (sid, msgs, tools, "cli_close"))
        for _ in range(tool_msgs):
            con.execute("INSERT INTO messages (session_id, role) VALUES (?, 'tool')", (sid,))
    con.commit()
    con.close()
    return path


from factory.model import served as _served

# --- profile ------------------------------------------------------------------------------

def test_profile_config_is_slim_standalone_and_local():
    text = hb.render_config()
    assert text.splitlines()[0] == hb.MARKER
    c = yaml.safe_load(text)
    assert c["gateway"]["standalone"] is True
    assert c["gateway"]["loop_watchdog_max_strikes"] >= 10
    assert c["mcp_servers"] == {} and c["plugins"]["enabled"] == []
    assert c["agent"]["reasoning_effort"] == "low"
    assert c["agent"]["context_length"] == c["model"]["context_length"] == _served.default_context()
    assert c["model"]["default"] == _served.default_model()
    assert c["model"]["base_url"] == "http://127.0.0.1:8000/v1"
    assert c["toolsets"] == ["file", "terminal", "todo"]
    assert c["memory"]["memory_enabled"] is False


# --- factory-119: the profile follows the served model -------------------------------------

SMALL_ID = "mlx-community/Qwen3.5-4B-MLX-4bit"


def _fake_models(*entries):
    """A fake GET /v1/models: entries are (id, context_length or None)."""
    payload = {"object": "list", "data": [
        {"id": i, "object": "model", **({"context_length": c} if c else {})} for i, c in entries]}
    return lambda _url: _served.parse_models(payload)


def _profile(home):
    return yaml.safe_load(Path(hb.config_path(str(home))).read_text())


def test_install_with_small_served_model_writes_its_id_and_window(tmp_path):
    out = io.StringIO()
    assert hb.install(str(tmp_path), out=out, fetch=_fake_models((SMALL_ID, 65536))) == 0
    c = _profile(tmp_path)
    assert c["model"]["default"] == SMALL_ID
    assert c["model"]["context_length"] == c["agent"]["context_length"] == 65536
    assert "from server" in out.getvalue()


def test_install_small_model_without_reported_window_uses_hermes_floor(tmp_path):
    hb.install(str(tmp_path), out=io.StringIO(), fetch=_fake_models((SMALL_ID, None)))
    assert _profile(tmp_path)["model"]["context_length"] == 65536


def test_install_default_follows_the_configured_served_model(tmp_path):
    mid, ctx = _served.configured_served_default()
    for fetch in (_fake_models((mid, None)),
                  _fake_models((mid, 262144)),
                  lambda _url: []):  # unreachable server
        hb.install(str(tmp_path), out=io.StringIO(), fetch=fetch)
        c = _profile(tmp_path)
        assert c["model"]["default"] == mid
        assert c["model"]["context_length"] == c["agent"]["context_length"] == ctx
        assert Path(hb.config_path(str(tmp_path))).read_text() == hb.render_config()


def test_install_env_setting_wins_without_fetching(tmp_path):
    def _no_fetch(_url):
        raise AssertionError("FACTORY_MODEL_ID set: no GET /v1/models")
    env = {"FACTORY_MODEL_ID": "qwen3.5-4b-4bit", "FACTORY_MODEL_CONTEXT": "65536"}
    hb.install(str(tmp_path), out=io.StringIO(), env=env, fetch=_no_fetch)
    c = _profile(tmp_path)
    assert c["model"]["default"] == "qwen3.5-4b-4bit"
    assert c["model"]["context_length"] == 65536


def test_install_refuses_window_below_hermes_floor(tmp_path):
    out = io.StringIO()
    env = {"FACTORY_MODEL_ID": "qwen3.5-4b-4bit", "FACTORY_MODEL_CONTEXT": "32768"}
    assert hb.install(str(tmp_path), out=out, env=env) == 2
    assert "refused" in out.getvalue()
    assert not Path(hb.config_path(str(tmp_path))).exists()


def test_reinstall_after_model_change_updates_profile(tmp_path):
    mid, ctx = _served.configured_served_default()
    hb.install(str(tmp_path), out=io.StringIO(), now="T1")
    assert _profile(tmp_path)["model"]["default"] == mid
    hb.install(str(tmp_path), out=io.StringIO(), now="T2", fetch=_fake_models((SMALL_ID, 65536)))
    assert _profile(tmp_path)["model"]["default"] == SMALL_ID
    assert (tmp_path / ".hermes" / "backups" / "factory-builder-config.yaml.T2").exists()
    hb.install(str(tmp_path), out=io.StringIO(), now="T3")
    assert _profile(tmp_path)["model"]["default"] == mid
    assert _profile(tmp_path)["model"]["context_length"] == ctx


def test_install_never_fetches_live_server_in_tests(tmp_path, monkeypatch):
    """conftest stubs the builder's fetch: a plain install is the configured default."""
    hb.install(str(tmp_path), out=io.StringIO())
    assert _profile(tmp_path)["model"]["default"] == _served.default_model()


def test_install_writes_private_profile_and_never_touches_default_config(tmp_path):
    home = tmp_path
    default = home / ".hermes" / "config.yaml"
    default.parent.mkdir(parents=True)
    default.write_text("agent:\n  reasoning_effort: medium\n")
    before = default.read_bytes()
    assert not hb.installed(str(home))
    assert hb.install(str(home), out=io.StringIO()) == 0
    cp = Path(hb.config_path(str(home)))
    assert hb.installed(str(home))
    assert stat.S_IMODE(cp.stat().st_mode) == 0o600
    assert stat.S_IMODE(cp.parent.stat().st_mode) == 0o700
    assert default.read_bytes() == before
    # idempotent: no backup when unchanged
    out = io.StringIO()
    hb.install(str(home), out=out, now="T1")
    assert "up to date" in out.getvalue()
    assert not (home / ".hermes" / "backups").exists()
    # changed by hand -> backed up first, then rewritten
    cp.write_text("hand edit\n")
    hb.install(str(home), out=io.StringIO(), now="T2")
    assert (home / ".hermes" / "backups" / "factory-builder-config.yaml.T2").read_text() == "hand edit\n"
    assert hb.installed(str(home))


def test_dry_run_writes_nothing(tmp_path):
    hb.install(str(tmp_path), dry_run=True, out=io.StringIO())
    assert not Path(hb.profile_home(str(tmp_path))).exists()


def test_disable_is_the_rollback(tmp_path):
    hb.install(str(tmp_path), out=io.StringIO())
    hb.disable(str(tmp_path), now="T3", out=io.StringIO())
    assert not hb.installed(str(tmp_path))
    assert (tmp_path / ".hermes" / "backups" / "factory-builder-config.yaml.disabled-T3").exists()


def test_foreign_config_is_not_treated_as_installed(tmp_path):
    cp = Path(hb.config_path(str(tmp_path)))
    cp.parent.mkdir(parents=True)
    cp.write_text("model:\n  default: x\n")
    assert not hb.installed(str(tmp_path))


def test_run_budget_s_reads_env():
    assert hb.run_budget_s({}) == hb.RUN_BUDGET_S
    assert hb.run_budget_s({"FACTORY_RUN_BUDGET": "4800"}) == 4800
    assert hb.run_budget_s({"FACTORY_RUN_BUDGET": "abc"}) == hb.RUN_BUDGET_S
    assert hb.run_budget_s({"FACTORY_RUN_BUDGET": "299"}) == hb.RUN_BUDGET_S
    assert hb.run_budget_s({"FACTORY_RUN_BUDGET": "300"}) == 300


def test_builder_argv_slim_profile_reasoning_and_optional_proxy():
    a = hb.builder_argv("/j/p.prompt", "/wt")
    assert a[:4] == ["hermes", "-p", "factory-builder", "chat"]
    assert a[a.index("-t") + 1] == "file,terminal,todo"
    assert a[a.index("--reasoning") + 1] == "low"
    assert a[a.index("--run-budget") + 1] == "2700" and a[a.index("--in") + 1] == "/wt"
    assert "--resume" not in a and "--base-url" not in a
    assert not any("mcp" in x for x in a)
    r = hb.builder_argv("/j/p.prompt", "/wt", run_budget=1234, resume=SID, proxy=True)
    assert r[r.index("--resume") + 1] == SID and r[r.index("--run-budget") + 1] == "1234"
    assert r[r.index("--base-url") + 1] == "http://127.0.0.1:18000/v1"


def test_proxy_flag_defaults_off(tmp_path):
    f = tmp_path / "flags.yaml"
    f.write_text("engine: hermes\n")
    assert hb.proxy_enabled(str(f)) is False
    f.write_text("hermes_builder_proxy: on\n")
    assert hb.proxy_enabled(str(f)) is True
    # factory-91 card (the maintainer, 2026-11-22): the builder routes through the memory-admission proxy by default.
    repo_flags = Path(__file__).resolve().parent.parent / "config" / "factory-flags.yaml"
    assert yaml.safe_load(repo_flags.read_text())["hermes_builder_proxy"] in (True, "on")


def test_ensure_gateway_reads_state():
    seen = {}

    def runner(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, '{"reason_code":null,"state":"ready"}', "")

    ok, detail = hb.ensure_gateway(env={}, runner=runner)
    assert ok and "state=ready" in detail
    assert seen["cmd"][:5] == ["hermes", "-p", "factory-builder", "gateway", "ensure"]
    ok, detail = hb.ensure_gateway(env={}, runner=lambda c, **k: subprocess.CompletedProcess(c, 5, "", ""))
    assert not ok and "ensure-rc=5" in detail


# --- resume classification ----------------------------------------------------------------

def test_parse_session_id_and_disconnect():
    assert hb.parse_session_id(R1_LOG) == SID
    assert hb.parse_session_id(f"Resume this session with:\n  hermes --resume {SID} -p factory-builder\n") == SID
    assert hb.parse_session_id("nothing") is None
    assert hb.disconnected(R1_LOG) and not hb.disconnected(OK_LOG)


def test_session_progress_reads_state_db_read_only(tmp_path):
    db = _state_db(tmp_path / "state.db", [(SID, 30, 23, 23), (R2_SID, 1, 0, 0)])
    mtime = db.stat().st_mtime_ns
    assert hb.session_progress(str(db), SID) == {"messages": 30, "tool_calls": 23, "end_reason": "cli_close"}
    assert hb.session_progress(str(db), R2_SID)["tool_calls"] == 0
    assert hb.session_progress(str(db), "local-missing") is None
    assert hb.session_progress(str(tmp_path / "none.db"), SID) is None
    assert hb.session_progress(str(db), None) is None
    assert db.stat().st_mtime_ns == mtime


def test_session_progress_counts_tool_messages_when_counter_lags(tmp_path):
    db = _state_db(tmp_path / "state.db", [(SID, 30, 0, 5)])
    assert hb.session_progress(str(db), SID)["tool_calls"] == 5


@pytest.mark.parametrize("rc,text,progress,action", [
    (1, R1_LOG, {"tool_calls": 23}, "resume"),            # 83b r1: progress, then watchdog exit
    (1, R2_LOG, {"tool_calls": 0}, "restart"),             # 83b r2: watchdog during prefill
    (75, "", None, "restart"),                             # gateway restart code, no output
    (0, OK_LOG, {"tool_calls": 6}, "done"),
    (0, R1_LOG, {"tool_calls": 23}, "resume"),             # rc 0 but the turn was cut off
    (1, "Error: model not found\n", None, "stop"),         # not a gateway failure: no retry
    (1, f"No session found matching '{SID}'.\nSession:        {SID}\n", {"tool_calls": 23}, "restart"),
    # Hermes refused the resume (changed launch flags): a retry cannot help (agy review, PR 124)
    (2, f"Resume retains gateway session policy; creation overrides are unsupported on resume\n"
        f"Session:        {SID}\n", {"tool_calls": 23}, "stop"),
])
def test_classify(rc, text, progress, action):
    assert hb.classify(rc, text, progress)[0] == action


def test_classify_cli(tmp_path, capsys):
    log = tmp_path / "r1.log"
    log.write_text(R1_LOG)
    db = _state_db(tmp_path / "state.db", [(SID, 30, 23, 23)])
    assert hb.main(["classify", "--log", str(log), "--rc", "1", "--state-db", str(db)]) == 0
    assert capsys.readouterr().out.startswith(f"resume session={SID} rc=1 disconnected=1 tool_calls=23")


# --- scope launcher integration -----------------------------------------------------------

class _CP:
    def __init__(self, rc=0):
        self.returncode, self.stdout = rc, None


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    wt = home / "code" / "factory-wt" / CARD
    wt.mkdir(parents=True)
    repo = home / "code" / "local-llm-software-factory"
    (repo / ".git").mkdir(parents=True)
    jobs = home / ".hermes" / "handoffs" / "jobs"
    jobs.mkdir(parents=True)
    monkeypatch.setenv("FACTORY_REPORTS_DIR", str(home / ".hermes" / "handoffs" / "reports"))
    prompt = jobs / f"{CARD}.r1.prompt"
    prompt.write_text("do the card")
    # factory-114: scoped homes go to a fresh short temp dir (AF_UNIX path limit), never the
    # real /private/tmp/factory-hermes-*; the real runtime resolver must never run in tests.
    root = tempfile.mkdtemp(prefix="fht", dir=_SHORT_TMP)
    monkeypatch.setattr(hb, "SCOPED_HOME_ROOT", root)
    monkeypatch.setattr(hb, "resolve_runtime", _no_real_resolve)
    yield dict(home=home, wt=wt, repo=repo, jobs=jobs, prompt=prompt, root=root)
    shutil.rmtree(root, ignore_errors=True)


def _no_real_resolve(env, **kw):
    raise AssertionError("tests must inject a runtime resolver")


RUNTIME = ["/opt/hermes-rt/bin/python", "-I", "-c",
           "import os, sys, runpy; import hermes_bootstrap; runpy.run_module('hermes_cli.main', run_name='__main__', alter_sys=True)"]


def _fake_resolve(env):
    return list(RUNTIME), {"HERMES_RUNTIME_PREPARED": "1", "FAKE_API_KEY": "x"}, "runtime=/opt/hermes-rt/bin/python"


def _fake_activate(runtime, env, log_path):
    return hb.Activation(None, ["/opt/hermes-rt/lib"], {})


def _spec(e):
    return scope.Spec(card=CARD, round=1, engine="hermes", worktree=str(e["wt"]), jobs_dir=str(e["jobs"]),
                      repo=str(e["repo"]), python="/venv/bin/python", home=str(e["home"]))


def test_hermes_argv_legacy_until_profile_installed(env):
    sp = _spec(env)
    legacy = scope.hermes_argv(sp, "/p")
    assert legacy[:2] == ["hermes", "chat"] and legacy[-2:] == ["-t", scope.HERMES_TOOLSETS]
    assert "--resume" in scope.hermes_argv(sp, "/p", resume=SID)
    hb.install(str(env["home"]), out=io.StringIO())
    built = scope.hermes_argv(sp, "/p", run_budget=900)
    assert built[:3] == ["hermes", "-p", "factory-builder"] and "--reasoning" in built
    assert built[built.index("--run-budget") + 1] == "900"
    assert built[built.index("--in") + 1] == os.path.realpath(env["wt"])


def _scripted(outputs, calls):
    """Fake run_forwarding: writes each scripted (rc, text) to the tee file, records argv."""
    def popen(argv, **kw):
        rc, text = outputs[min(len(calls), len(outputs) - 1)]
        calls.append({"argv": argv, **kw})
        Path(kw["tee"]).write_text(text)
        return _CP(rc)
    return popen


def _run(env, outputs, clock=None, installed=True, rows=((SID, 30, 23, 23),), prefix=("SB", "-p", "PROFILE")):
    if installed:
        hb.install(str(env["home"]), out=io.StringIO())
        if prefix:  # factory-114: a scoped launch keeps its session state in the scoped home
            hh = hb.prepare_scoped_home(CARD, 1, str(env["home"]))
            _state_db(Path(hh) / "state.db", list(rows))
        else:
            _state_db(Path(hb.profile_home(str(env["home"]))) / "state.db", list(rows))
    calls, ensured, out = [], [], io.StringIO()
    cp = scope.run_hermes(_spec(env), str(env["prompt"]), list(prefix), str(env["wt"]), {"X": "1"},
                          popen=_scripted(outputs, calls), out=out, clock=clock or (lambda: 0.0),
                          ensure=lambda **k: ensured.append(k) or (True, "state=ready"),
                          resolve=_fake_resolve, activate=_fake_activate, route=None, degrade=False)
    return cp, calls, ensured, out.getvalue()


def test_disconnect_with_progress_resumes_instead_of_empty_round(env):
    cp, calls, ensured, log = _run(env, [(1, R1_LOG), (0, OK_LOG)])
    assert cp.returncode == 0 and len(calls) == 2
    first, second = calls[0]["argv"], calls[1]["argv"]
    assert first[:3] == ["SB", "-p", "PROFILE"] and "--resume" not in first
    assert second[second.index("--resume") + 1] == SID
    rp = second[second.index("--query-file") + 1]
    assert rp.endswith(f"{CARD}.r1.resume1.prompt") and "Do not start over" in Path(rp).read_text()
    assert calls[1]["tee"].endswith(".hermes.resume1.out")
    assert len(ensured) == 2 and ensured[0]["env"]["X"] == "1"
    assert ensured[0]["prefix"] == ["SB", "-p", "PROFILE"]
    assert ensured[0]["runtime"] == hb.entry_argv(RUNTIME, {"sys_path": ["/opt/hermes-rt/lib"],
                                                            "installs": hb.installs_roots(str(env["home"]))})
    assert f"RESUME attempt=1/2 action=resume session={SID}" in log
    assert "RESUME END attempts=1 rc=0 done" in log
    assert (env["jobs"] / f"{CARD}.r1.hermes.out").read_text() == R1_LOG


def test_disconnect_before_any_tool_call_relaunches_round_prompt(env):
    cp, calls, _, log = _run(env, [(1, R2_LOG), (0, OK_LOG)], rows=((R2_SID, 1, 0, 0),))
    assert cp.returncode == 0
    second = calls[1]["argv"]
    assert "--resume" not in second and second[second.index("--query-file") + 1] == str(env["prompt"])
    assert "action=restart" in log


def test_resumes_are_capped(env):
    cp, calls, _, log = _run(env, [(1, R1_LOG)])
    assert cp.returncode == 1 and len(calls) == 1 + hb.MAX_RESUMES
    assert f"RESUME GIVE-UP attempts={hb.MAX_RESUMES}" in log


def test_run_hermes_honors_factory_run_budget_env(env):
    def _run_env(extra):
        hb.install(str(env["home"]), out=io.StringIO())
        hh = hb.prepare_scoped_home(CARD, 1, str(env["home"]))
        _state_db(Path(hh) / "state.db", [(SID, 30, 23, 23)])
        calls, out = [], io.StringIO()
        scope.run_hermes(_spec(env), str(env["prompt"]), ["SB", "-p", "PROFILE"], str(env["wt"]),
                         dict(extra), popen=_scripted([(0, OK_LOG)], calls), out=out,
                         clock=lambda: 0.0, ensure=lambda **k: (True, "state=ready"),
                         resolve=_fake_resolve, activate=_fake_activate, route=None, degrade=False)
        return calls
    calls = _run_env({"FACTORY_RUN_BUDGET": "4800"})
    assert calls[0]["argv"][calls[0]["argv"].index("--run-budget") + 1] == "4800"
    calls = _run_env({})
    assert calls[0]["argv"][calls[0]["argv"].index("--run-budget") + 1] == str(hb.RUN_BUDGET_S)


def test_resume_respects_run_budget(env):
    t = iter([0.0, hb.RUN_BUDGET_S - 100.0])
    cp, calls, _, log = _run(env, [(1, R1_LOG)], clock=lambda: next(t))
    assert len(calls) == 1 and "RESUME SKIP remaining_s=100" in log
    t2 = iter([0.0, 1000.0, 1000.0])
    cp, calls, _, log = _run(env, [(1, R1_LOG), (0, OK_LOG)], clock=lambda: next(t2))
    # a resume repeats the launch flags (Hermes refuses a changed --run-budget); the deadline is ours
    assert calls[1]["argv"][calls[1]["argv"].index("--run-budget") + 1] == str(hb.RUN_BUDGET_S)
    assert calls[1]["deadline_s"] == hb.RUN_BUDGET_S - 1000
    assert "deadline_s" not in calls[0]


def test_resume_repeats_the_launch_flags(env):
    _, calls, _, _ = _run(env, [(1, R1_LOG), (0, OK_LOG)])
    first, second = calls[0]["argv"], calls[1]["argv"]
    i = second.index("--resume")
    rest = second[:i] + second[i + 2:]
    q = first.index("--query-file") + 1
    assert rest[:q] + rest[q + 1:] == first[:q] + first[q + 1:]


def test_run_forwarding_deadline_terminates_and_tees(tmp_path):
    tee = tmp_path / "o.txt"
    cp = scope.run_forwarding(["/bin/sh", "-c", "echo hi; sleep 30"], tee=str(tee), deadline_s=1)
    assert cp.returncode != 0 and tee.read_text() == "hi\n"


def test_clean_exit_and_plain_failures_launch_once(env):
    for outputs in ([(0, OK_LOG)], [(1, "Error: model not found\n")]):
        cp, calls, _, log = _run(env, outputs)
        assert len(calls) == 1 and "RESUME" not in log


def test_legacy_launch_still_resumes_without_ensuring_a_builder_gateway(env):
    main_db = env["home"] / ".hermes" / "state.db"
    _state_db(main_db, [(SID, 30, 23, 23)])
    cp, calls, ensured, log = _run(env, [(1, R1_LOG), (0, OK_LOG)], installed=False)
    assert not ensured and "not installed" in log
    assert calls[1]["argv"][3:5] == ["hermes", "chat"] and "--resume" in calls[1]["argv"]


def test_seatbelt_policy_unchanged_for_hermes(env):
    """factory-90 does not widen the factory-64 profile (the builder runs unsandboxed via the
    installed job; see docs/s2-coding-engine.md)."""
    p = scope.seatbelt_profile(_spec(env))
    assert hb.PROFILE not in p and '(subpath "' + str(env['home']) + '/.hermes/profiles")' in p


def test_unsandboxed_cli_runs_builder_without_sandbox_prefix(env, monkeypatch):
    seen = {}

    def fake(spec, prompt_file, prefix, wt, environ, **kw):
        seen.update(prefix=prefix, wt=wt, card=spec.card, prompt=prompt_file)
        return _CP(0)

    monkeypatch.setattr(scope, "run_hermes", fake)
    rc = scope.main(["hermes", "--card", CARD, "--round", "2", "--prompt-file", str(env["prompt"]),
                     "--jobs-dir", str(env["jobs"]), "--repo", str(env["repo"]), "--python", "/py",
                     "--worktree", str(env["wt"])])
    assert rc == 0 and seen["prefix"] == [] and seen["wt"] == os.path.realpath(env["wt"])
    assert scope.main(["hermes", "--card", CARD, "--round", "2", "--prompt-file", "p", "--jobs-dir", "j",
                       "--repo", "r", "--python", "/py", "--worktree", str(env["wt"]) + "-missing"]) == 2


def test_session_progress_handles_uri_special_characters(tmp_path):
    d = tmp_path / "a?b#c"
    d.mkdir()
    db = _state_db(d / "state.db", [(SID, 30, 23, 23)])
    assert hb.session_progress(str(db), SID)["tool_calls"] == 23


def test_resume_after_restart_keeps_the_restarted_launch_budget_and_forgets_old_session(env):
    """agy review (PR 124): restart (no progress) -> new session launched with the remaining budget;
    a later resume of that session must repeat that budget, and the old session id is dropped."""
    new_sid = "local-" + "b" * 64
    r3_log = R1_LOG.replace(SID, new_sid)
    t = iter([0.0, 500.0, 900.0])
    _, calls, _, log = _run(env, [(1, R2_LOG), (1, r3_log), (0, OK_LOG)], clock=lambda: next(t),
                            rows=((R2_SID, 1, 0, 0), (new_sid, 30, 5, 5)))
    assert len(calls) == 3
    b = [c["argv"][c["argv"].index("--run-budget") + 1] for c in calls]
    assert b == [str(hb.RUN_BUDGET_S), str(hb.RUN_BUDGET_S - 500), str(hb.RUN_BUDGET_S - 500)]
    third = calls[2]["argv"]
    assert third[third.index("--resume") + 1] == new_sid
    assert calls[2]["deadline_s"] == hb.RUN_BUDGET_S - 900


def test_restart_forgets_the_previous_session_id(env):
    # the restarted launch dies before printing a Session line: the old session is not resumed
    _, calls, _, log = _run(env, [(1, R2_LOG), (75, "")], rows=((R2_SID, 1, 0, 0),))
    assert all("--resume" not in c["argv"] for c in calls)
    assert f"RESUME GIVE-UP attempts={hb.MAX_RESUMES} session=- " in log


def test_restore_job_python_env_strips_launcher_variables():
    base = {"FACTORY_PYTHONPATH_ORIG": "/orig", "PYTHONSAFEPATH": "1", "PYTHONPATH": "/R:/orig",
            "FACTORY_DATA_ROOT": "/wt", "HOME": "/h"}
    assert scope.restore_job_python_env(base) == {"PYTHONPATH": "/orig", "HOME": "/h"}
    assert scope.restore_job_python_env({"FACTORY_PYTHONPATH_ORIG": "", "PYTHONPATH": "/R"}) == {}
    # older installed job: no saved original, the launcher line set PYTHONPATH=$R
    assert scope.restore_job_python_env({"PYTHONSAFEPATH": "1", "PYTHONPATH": "/R"}, repo="/R") == {}
    assert scope.restore_job_python_env({"PYTHONPATH": "/R:/x"}, repo="/R") == {"PYTHONPATH": "/x"}


def test_unsandboxed_cli_does_not_leak_launcher_python_env(env, monkeypatch):
    seen = {}

    def fake(spec, prompt_file, prefix, wt, environ, **kw):
        seen.update(environ)
        return _CP(0)

    monkeypatch.setattr(scope, "run_hermes", fake)
    monkeypatch.setenv("FACTORY_PYTHONPATH_ORIG", "")
    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    monkeypatch.setenv("PYTHONPATH", str(env["repo"]))
    monkeypatch.setenv("FACTORY_DATA_ROOT", str(env["wt"]))
    assert scope.main(["hermes", "--card", CARD, "--round", "2", "--prompt-file", str(env["prompt"]),
                       "--jobs-dir", str(env["jobs"]), "--repo", str(env["repo"]), "--python", "/py",
                       "--worktree", str(env["wt"])]) == 0
    assert not {"PYTHONSAFEPATH", "PYTHONPATH", "FACTORY_DATA_ROOT", "FACTORY_PYTHONPATH_ORIG"} & set(seen)
