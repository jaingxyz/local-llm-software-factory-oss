"""Card 28: ops/setup/launchagents.sh plist generation, KeepAlive upgrades with backups, idempotency, dry-run;
ops/install.sh orchestrator cron hook. All offline: fake launchctl / hermes, isolated HOME."""
import json
import os
import plistlib
import subprocess
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LA_SH = os.path.join(REPO_ROOT, "ops", "setup", "launchagents.sh")
INSTALL_SH = os.path.join(REPO_ROOT, "ops", "install.sh")

# Fake launchctl: `print` succeeds for labels bootstrapped earlier (state file), logs every call.
FAKE_LAUNCHCTL = r'''#!{py}
import json, os, sys
a = sys.argv[1:]; log, st = os.environ["LC_LOG"], os.environ["LC_STATE"]
open(log, "a").write(json.dumps(a) + "\n")
loaded = set(json.load(open(st))) if os.path.exists(st) else set()
if a[0] == "print": sys.exit(0 if a[1].split("/")[-1] in loaded else 113)
if a[0] == "bootstrap": loaded.add(os.path.basename(a[2])[:-len(".plist")])
if a[0] == "bootout": loaded.discard(a[1].split("/")[-1])
json.dump(sorted(loaded), open(st, "w"))
'''

ENDPOINTS = """MODEL_ENDPOINT: rapid-mlx-local
endpoints:
  rapid-mlx-local:
    base_url: http://127.0.0.1:8000/v1
    model: big-model
  chotu-local:
    base_url: http://127.0.0.1:8001/v1
    model: qwen3-small-4bit
    serve_args: ["--context-length", "32768"]
"""


def _setup(tmp_path, endpoints=ENDPOINTS, serve_py=True):
    home = tmp_path / "home"
    la = home / "Library" / "LaunchAgents"
    la.mkdir(parents=True)
    if serve_py:
        page = home / ".hermes" / "page"
        page.mkdir(parents=True)
        (page / "serve.py").write_text("print('hi')\n")
    cfg = tmp_path / "model-endpoints.yaml"
    cfg.write_text(endpoints)
    lc = tmp_path / "launchctl"
    lc.write_text(FAKE_LAUNCHCTL.format(py=sys.executable))
    lc.chmod(0o755)
    env = dict(os.environ, HOME=str(home), LAUNCHCTL=str(lc), MODEL_ENDPOINTS=str(cfg), PY=sys.executable,
               LC_LOG=str(tmp_path / "lc.log"), LC_STATE=str(tmp_path / "lc.json"))
    env.pop("SERVE_PY", None)
    env.pop("LAUNCH_AGENTS_DIR", None)
    env.pop("FACTORY_MODEL_ID", None)
    env.pop("FACTORY_MODEL_CONTEXT", None)
    return home, la, env, tmp_path / "lc.log"


def _run(env, *args):
    res = subprocess.run(["bash", LA_SH, *args], env=env, capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    return res.stdout


def _calls(log):
    return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []


def _load(p):
    return plistlib.load(open(p, "rb"))


def test_generates_valid_plists(tmp_path):
    home, la, env, log = _setup(tmp_path)
    out = _run(env, "--with-chotu")
    br = _load(la / "com.example.factory-boot-recover.plist")
    assert br["RunAtLoad"] is True
    assert br["ProgramArguments"] == ["/bin/bash", f"{home}/.hermes/bin/factory-boot-recover.sh"]
    ch = _load(la / "com.example.rapidmlx-chotu.plist")
    assert ch["RunAtLoad"] is True and ch["KeepAlive"] is True
    cmd = ch["ProgramArguments"][2]
    assert f"{home}/.local/bin/rapid-mlx serve qwen3-small-4bit --port 8001 --context-length 32768 >>" in cmd
    pg = _load(la / "com.example.factory-page.plist")
    assert pg["KeepAlive"] is True and pg["EnvironmentVariables"]["PORT"] == "8090"
    assert pg["WorkingDirectory"] == f"{home}/.hermes/page"
    assert f"/usr/bin/python3 {home}/.hermes/page/serve.py" in pg["ProgramArguments"][2]
    boots = [c for c in _calls(log) if c[0] == "bootstrap"]
    uid = os.getuid()
    assert sorted(c[2] for c in boots) == sorted(str(la / f"{l}.plist") for l in (
        "com.example.factory-boot-recover", "com.example.rapidmlx-chotu", "com.example.factory-page"))
    assert all(c[1] == f"gui/{uid}" for c in boots)
    # factory-103: only the opt-in :8000 agent (not requested here) may report SKIPPED
    assert [l for l in out.splitlines() if "SKIPPED" in l] == [
        "com.example.rapidmlx: SKIPPED — opt-in (pass --with-rapidmlx on a fresh install); see docs/SETUP.md section 3"]


def test_idempotent_second_run(tmp_path):
    home, la, env, log = _setup(tmp_path)
    _run(env, "--with-chotu")
    n = len(_calls(log))
    out = _run(env, "--with-chotu")
    assert "unchanged" in out
    assert not [c for c in _calls(log)[n:] if c[0] in ("bootstrap", "bootout")]
    assert not list(la.glob("*.bak-*"))


def test_chotu_skipped_by_default(tmp_path):
    """factory-63: the :8001 lora-candidate agent is opt-in; default runs neither write nor load it."""
    home, la, env, log = _setup(tmp_path)
    out = _run(env)
    assert "com.example.rapidmlx-chotu: SKIPPED — opt-in" in out
    assert not (la / "com.example.rapidmlx-chotu.plist").exists()
    assert not [c for c in _calls(log) if "rapidmlx-chotu" in " ".join(c)]
    assert (la / "com.example.factory-boot-recover.plist").exists()


def test_dry_run_writes_and_loads_nothing(tmp_path):
    home, la, env, log = _setup(tmp_path)
    out = _run(env, "--dry-run")
    assert "would create" in out
    assert list(la.iterdir()) == []
    assert _calls(log) == []


def test_unknown_chotu_model_is_skipped_not_guessed(tmp_path):
    eps = "endpoints:\n  rapid-mlx-local:\n    base_url: http://127.0.0.1:8000/v1\n    model: big-model\n"
    home, la, env, log = _setup(tmp_path, endpoints=eps)
    out = _run(env, "--with-chotu")
    assert "com.example.rapidmlx-chotu: SKIPPED" in out and "model id unknown" in out
    assert not (la / "com.example.rapidmlx-chotu.plist").exists()


def test_unsafe_serve_args_rejected(tmp_path):
    eps = ENDPOINTS.replace('["--context-length", "32768"]', '["; rm -rf ~"]')
    home, la, env, log = _setup(tmp_path, endpoints=eps)
    assert "unsupported characters" in _run(env, "--with-chotu")
    assert not (la / "com.example.rapidmlx-chotu.plist").exists()


def test_missing_or_ambiguous_serve_py_skipped(tmp_path):
    home, la, env, log = _setup(tmp_path, serve_py=False)
    assert "factory-page: SKIPPED — no serve.py" in _run(env)
    for d in ("a", "b"):
        (home / ".hermes" / d).mkdir(parents=True)
        (home / ".hermes" / d / "serve.py").write_text("")
    assert "several serve.py found" in _run(env)
    assert not (la / "com.example.factory-page.plist").exists()
    env["SERVE_PY"] = str(home / ".hermes" / "b" / "serve.py")
    _run(env)
    assert (la / "com.example.factory-page.plist").exists()


def test_keepalive_added_with_backup_never_deleted(tmp_path):
    home, la, env, log = _setup(tmp_path)
    orig = {"Label": "com.example.rapidmlx", "ProgramArguments": ["/bin/sh", "-c", "x"], "RunAtLoad": True}
    plist = la / "com.example.rapidmlx.plist"
    plist.write_bytes(plistlib.dumps(orig))
    ok = {"Label": "com.example-messages-mcp.daemon", "ProgramArguments": ["node"], "KeepAlive": True}
    wa = la / "com.example-messages-mcp.daemon.plist"
    wa.write_bytes(plistlib.dumps(ok))
    wa_before = wa.read_bytes()
    out = _run(env)
    new = _load(plist)
    assert new["KeepAlive"] is True and new["ProgramArguments"] == orig["ProgramArguments"]
    baks = list(la.glob("com.example.rapidmlx.plist.bak-*"))
    assert len(baks) == 1 and _load(baks[0]) == orig
    assert wa.read_bytes() == wa_before and not list(la.glob("com.example-messages-mcp.daemon.plist.bak-*"))
    assert "com.example-messages-mcp.daemon: KeepAlive already set" in out
    assert "com.example.hermes-dashboard: not installed; skipped" in out
    # second run: already KeepAlive -> no second backup
    _run(env)
    assert len(list(la.glob("com.example.rapidmlx.plist.bak-*"))) == 1


def test_changed_loaded_agent_is_reloaded(tmp_path):
    home, la, env, log = _setup(tmp_path)
    plist = la / "com.example.hermes-dashboard.plist"
    plist.write_bytes(plistlib.dumps({"Label": "com.example.hermes-dashboard", "ProgramArguments": ["x"]}))
    (tmp_path / "lc.json").write_text(json.dumps(["com.example.hermes-dashboard"]))
    _run(env)
    calls = [c for c in _calls(log) if c[0] in ("bootout", "bootstrap") and "hermes-dashboard" in c[-1]]
    assert [c[0] for c in calls] == ["bootout", "bootstrap"]


def test_fake_home_without_launchctl_override_never_loads(tmp_path):
    home, la, env, log = _setup(tmp_path)
    env.pop("LAUNCHCTL")
    out = _run(env)
    assert "not loaded" in out
    assert (la / "com.example.factory-boot-recover.plist").exists()


# --- ops/install.sh orchestrator cron hook ---------------------------------------------------------------

FAKE_HERMES = """#!/bin/sh
[ "$1" = "--version" ] && { echo "hermes CLI v0.23.5"; exit 0; }
echo "$*" >> "$HERMES_LOG"
[ "$1 $2" = "cron list" ] && { cat "$CRON_LIST" 2>/dev/null; exit 0; }
exit 0
"""


def _install_env(tmp_path, cron_list=""):
    home = tmp_path / "home"
    hb = home / ".hermes" / "hermes-agent" / "venv" / "bin"
    hb.mkdir(parents=True)
    (hb / "hermes").write_text(FAKE_HERMES)
    (hb / "hermes").chmod(0o755)
    fbin = tmp_path / "bin"
    fbin.mkdir()
    (fbin / "brew").write_text("#!/bin/sh\nexit 0\n")
    (fbin / "brew").chmod(0o755)
    cl = tmp_path / "cron.txt"
    cl.write_text(cron_list)
    lc = tmp_path / "launchctl"
    lc.write_text(FAKE_LAUNCHCTL.format(py=sys.executable))
    lc.chmod(0o755)
    env = dict(os.environ, HOME=str(home), PATH=f"{fbin}:{os.environ['PATH']}", HERMES_LOG=str(tmp_path / "h.log"),
               CRON_LIST=str(cl), LAUNCHCTL=str(lc), LC_LOG=str(tmp_path / "lc.log"), LC_STATE=str(tmp_path / "lc.json"),
               FACTORY_PYTHON=sys.executable)  # factory-130 model-choice lookup imports factory.model
    env.pop("FACTORY_MODEL_CHOICE", None)
    return home, env, tmp_path / "h.log"


def _creates(hlog):
    return [l for l in hlog.read_text().splitlines() if l.startswith("cron create")] if hlog.exists() else []


def test_install_creates_orchestrator_cron_once(tmp_path):
    home, env, hlog = _install_env(tmp_path)
    res = subprocess.run(["bash", INSTALL_SH], env=env, capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    creates = _creates(hlog)
    # factory-104: factory-retro (agent job) is created last; its multi-line prompt spans several log lines,
    # so only its first line ("cron create 120m <prompt line 1>") shows up here - match it by prefix.
    assert len(creates) == 10 and creates[-1].startswith("cron create 120m ")
    assert "--name factory-retro --deliver local" in hlog.read_text()
    assert creates[:-1] == ["cron create 5m --name factory-kanban-orchestrator --no-agent "
                       "--script factory-kanban-orchestrator.sh --deliver local",
                       "cron create 5m --name factory-status-reaper --no-agent "
                       "--script factory-status-reaper.sh --deliver local",
                       "cron create 5m --name factory-idle-watchdog --no-agent "
                       "--script factory-idle-watchdog.sh --deliver local",
                       "cron create 5m --name factory-stall-escalate --no-agent "
                       "--script factory-stall-escalate.sh --deliver local",
                       "cron create 10m --name factory-publish-retry --no-agent "
                       "--script factory-publish-retry.sh --deliver local",
                       "cron create 0 4 * * 0 --name factory-weekly-maintenance --no-agent "
                       "--script factory-weekly-maintenance.sh --deliver local",
                       "cron create 0 5 * * 0 --name factory-fresh-install-check --no-agent "
                       "--script factory-fresh-install-check.sh --deliver local --paused --paused-reason "
                       "disabled pending the maintainer approval (factory-137)",
                       "cron create 0 1 * * * --name factory-oss-sync --no-agent "
                       "--script factory-oss-sync.sh --deliver local --timezone America/Los_Angeles "
                       "--catch-up off --grace-minutes 0",
                       "cron create 5m --name factory-requests --no-agent "
                       "--script factory-requests.sh --deliver local"]
    wrapper = home / ".hermes" / "scripts" / "factory-kanban-orchestrator.sh"
    assert "scripts/factory-kanban-orchestrator.sh" in wrapper.read_text()
    assert (home / ".hermes" / "bin" / "factory-boot-recover.sh").exists()
    assert (home / "Library" / "LaunchAgents" / "com.example.factory-boot-recover.plist").exists()
    # already present -> not created again
    (tmp_path / "cron.txt").write_text("abc [active]\n  Name:      factory-kanban-orchestrator\n"
                                       "def [active]\n  Name:      factory-status-reaper\n"
                                       "ghi [active]\n  Name:      factory-idle-watchdog\n"
                                       "jkl [active]\n  Name:      factory-stall-escalate\n"
                                       "mno [active]\n  Name:      factory-publish-retry\n"
                                       "pqr [active]\n  Name:      factory-requests\n"
                                       "stu [active]\n  Name:      factory-retro\n"
                                       "vwx [active]\n  Name:      factory-weekly-maintenance\n"
                                       "uvw [paused]\n  Name:      factory-fresh-install-check\n"
                                       "xyz [active]\n  Name:      factory-oss-sync\n")
    res = subprocess.run(["bash", INSTALL_SH], env=env, capture_output=True, text=True, timeout=120)
    assert "Orchestrator cron: factory-kanban-orchestrator already exists" in res.stdout
    assert "Reaper cron: factory-status-reaper already exists" in res.stdout
    assert "Watchdog cron: factory-idle-watchdog already exists" in res.stdout
    assert "Stall cron: factory-stall-escalate already exists" in res.stdout
    assert "Publish cron: factory-publish-retry already exists" in res.stdout
    assert "Weekly maintenance cron: factory-weekly-maintenance already exists" in res.stdout
    assert "Fresh-install cron: factory-fresh-install-check already exists" in res.stdout
    assert "OSS sync cron: factory-oss-sync already exists" in res.stdout
    assert len(_creates(hlog)) == 10


def test_install_dry_run_creates_no_cron(tmp_path):
    home, env, hlog = _install_env(tmp_path)
    res = subprocess.run(["bash", INSTALL_SH, "--dry-run"], env=env, capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    assert "Orchestrator cron: would write" in res.stdout
    assert _creates(hlog) == []
    assert not (home / ".hermes" / "scripts").exists()
    assert not (home / "Library").exists()
