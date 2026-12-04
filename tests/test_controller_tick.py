"""factory-95: the LaunchAgent wrapper passes live --active-crons / --agent-running.

No live factory: hermes, pgrep and the Rust binary are stubs under tmp_path;
HOME is a temp dir; no flag is read from or written to the real config.
"""
import json
import os
import plistlib
import subprocess
import sys

import pytest

from factory.kanban import controller_tick

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL_SH = os.path.join(REPO_ROOT, "ops", "controller", "install.sh")

CRON_LIST = """\
abc123 [active]
  Name: fj-factory-53a-claude-r1
def456 [completed]
  Name: fj-factory-old-r1
ghi789 [scheduled]
  Name: factory-inbox
"""


# ---- unit: live_args / build_argv / main ----

def test_live_args_reports_crons_and_agent():
    args = controller_tick.live_args(lambda: {"fj-b-r1", "fj-a-r2"}, lambda: True)
    assert args == ["--active-crons", '["fj-a-r2", "fj-b-r1"]', "--agent-running", "true"]
    args = controller_tick.live_args(lambda: set(), lambda: False)
    assert args == ["--active-crons", "[]", "--agent-running", "false"]


def test_live_args_fails_closed_when_cron_list_fails():
    called = []
    args = controller_tick.live_args(lambda: None, lambda: called.append(1) or False)
    assert args == ["--active-crons", "[]", "--agent-running", "true"]


def test_build_argv_refuses_owned_flags():
    with pytest.raises(ValueError):
        controller_tick.build_argv("/bin/x", ["--agent-running", "false"], [])
    with pytest.raises(ValueError):
        controller_tick.build_argv("/bin/x", ["--active-crons=[]"], [])
    assert controller_tick.build_argv("/bin/x", ["--queue", "q"], ["--agent-running", "true"]) == [
        "/bin/x", "--queue", "q", "--agent-running", "true"]


def test_main_runs_binary_with_live_flags(monkeypatch, capsys):
    monkeypatch.setattr(controller_tick, "get_active_cron_names", lambda: {"fj-factory-53a-claude-r1"})
    monkeypatch.setattr(controller_tick, "is_local_agent_running", lambda: True)
    seen = []
    rc = controller_tick.main(["--binary", "/x/fcc", "--", "--queue", "/q.json"],
                              run=lambda path, argv: seen.append((path, argv)) or (3, 4096))
    assert rc == 3  # the binary's exit code
    assert seen == [("/x/fcc", ["/x/fcc", "--queue", "/q.json", "--select-only",
                                "--active-crons", '["fj-factory-53a-claude-r1"]',
                                "--agent-running", "true"])]
    assert "controller_tick: rust rc=3 maxrss_bytes=4096" in capsys.readouterr().err


def test_main_does_not_duplicate_caller_select_only(monkeypatch, capsys):
    monkeypatch.setattr(controller_tick, "get_active_cron_names", lambda: set())
    monkeypatch.setattr(controller_tick, "is_local_agent_running", lambda: False)
    seen = []
    rc = controller_tick.main(["--binary", "/x/fcc", "--", "--queue", "/q.json", "--select-only"],
                              run=lambda path, argv: seen.append((path, argv)) or (0, 0))
    assert rc == 0
    assert seen == [("/x/fcc", ["/x/fcc", "--queue", "/q.json", "--select-only",
                                "--active-crons", "[]", "--agent-running", "false"])]
    assert "controller_tick: rust rc=0 maxrss_bytes=0" in capsys.readouterr().err


def test_main_usage_errors():
    assert controller_tick.main([], run=lambda *a: (0, 0)) == 2
    assert controller_tick.main(["--binary", "/x", "--agent-running", "true"], run=lambda *a: (0, 0)) == 2


def test_wrapper_does_not_import_the_orchestrator():
    # factory-96 (#139 MINOR): the per-tick wrapper only needs the stdlib probes.
    code = ("import sys, factory.kanban.controller_tick; "
            "print('factory.kanban.orchestrator' in sys.modules)")
    res = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True,
                         env=dict(os.environ, PYTHONPATH=REPO_ROOT), timeout=60)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "False"


def test_spawn_reports_the_childs_rss_and_rc(tmp_path):
    rc, rss = controller_tick.spawn(sys.executable, [sys.executable, "-c", "import sys; sys.exit(5)"])
    assert rc == 5
    assert rss and rss > 0
    assert controller_tick.maxrss_bytes(10, "linux") == 10240
    assert controller_tick.maxrss_bytes(10, "darwin") == 10


# ---- end to end: the installed plist's ProgramArguments ----

def _stub(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def _plist_args(tmp_path, home):
    env = dict(os.environ, HOME=str(home), FACTORY_PYTHON=sys.executable)
    res = subprocess.run(["bash", INSTALL_SH, "--dry-run"], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    start = res.stdout.index("<?xml")
    end = res.stdout.index("</plist>") + len("</plist>")
    return plistlib.loads(res.stdout[start:end].encode())


@pytest.mark.parametrize("agent", [True, False])
def test_plist_program_arguments_pass_live_flags(tmp_path, agent):
    home = tmp_path / "home"
    (home / ".hermes" / "bin").mkdir(parents=True)
    plist = _plist_args(tmp_path, home)
    argv = plist["ProgramArguments"]
    assert argv[:3] == [sys.executable, "-m", "factory.kanban.controller_tick"]
    assert plist["WorkingDirectory"] == REPO_ROOT
    assert plist["EnvironmentVariables"]["PYTHONPATH"] == REPO_ROOT
    # The static plist itself must not pin the live values.
    assert "--active-crons" not in argv and "--agent-running" not in argv
    assert argv[argv.index("--jobs-dir") + 1] == str(home / ".hermes" / "handoffs" / "jobs")

    # Stub binary records its argv; stub hermes/pgrep give the live state.
    out = tmp_path / "argv.json"
    _stub(home / ".hermes" / "bin" / "factory-cell-controller",
          f'"{sys.executable}" -c "import json,sys; json.dump(sys.argv[1:], open(\'{out}\',\'w\'))" "$@"\n')
    fake = tmp_path / "fakebin"
    fake.mkdir()
    _stub(fake / "hermes", f"cat <<'EOF'\n{CRON_LIST}EOF\n")
    _stub(fake / "pgrep", "echo 999999\nexit 0\n" if agent else "exit 1\n")
    env = dict(os.environ, HOME=str(home), PYTHONPATH=REPO_ROOT, PYTHONDONTWRITEBYTECODE="1",
               PATH=f"{fake}:/usr/bin:/bin")
    res = subprocess.run(argv, env=env, cwd=plist["WorkingDirectory"], capture_output=True, text=True,
                         timeout=60)
    assert res.returncode == 0, res.stderr
    got = json.loads(out.read_text())
    assert got[got.index("--active-crons") + 1] == '["factory-inbox", "fj-factory-53a-claude-r1"]'
    assert got[got.index("--agent-running") + 1] == ("true" if agent else "false")
    assert got[got.index("--tasks-dir") + 1] == str(home / ".hermes" / "handoffs" / "tasks")
    assert got[got.index("--queue") + 1] == str(home / ".hermes" / "handoffs" / "inbox" / "state" / "queue.json")


def test_plist_wrapper_fails_closed_without_hermes(tmp_path):
    home = tmp_path / "home"
    (home / ".hermes" / "bin").mkdir(parents=True)
    argv = _plist_args(tmp_path, home)["ProgramArguments"]
    out = tmp_path / "argv.json"
    _stub(home / ".hermes" / "bin" / "factory-cell-controller",
          f'"{sys.executable}" -c "import json,sys; json.dump(sys.argv[1:], open(\'{out}\',\'w\'))" "$@"\n')
    fake = tmp_path / "fakebin"
    fake.mkdir()
    _stub(fake / "hermes", "exit 1\n")
    _stub(fake / "pgrep", "exit 1\n")
    env = dict(os.environ, HOME=str(home), PYTHONPATH=REPO_ROOT, PATH=f"{fake}:/usr/bin:/bin")
    res = subprocess.run(argv, env=env, cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    got = json.loads(out.read_text())
    assert got[got.index("--agent-running") + 1] == "true"
    assert got[got.index("--active-crons") + 1] == "[]"
