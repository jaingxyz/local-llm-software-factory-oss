"""factory-114: scoped Hermes builder launch without ~/.hermes/installs writes or $HOME sockets.

Fixtures only: fake HOME (with a fake ~/.hermes/installs tree) and a fake Hermes checkout whose
boot path has the same shape as Hermes v0.23.3: the ``hermes`` wrapper execs the runtime command
``python -I -c "...; import hermes_bootstrap; runpy.run_module('hermes_cli.main', ...)"`` and
importing hermes_bootstrap takes installs/<key>/pm-runtime/.prepare.lock, .install.lock and a
generation lease (or exits "install state is not writable"). The launcher starts a sandboxed ``gateway run --quiet --idle-exit`` and waits for the socket
(it does not call ``gateway ensure``, which probes launchd). No live model, no :8000 / :18000, no real
gateway. Scoped homes go to a fresh short temp dir (AF_UNIX path limit), removed afterwards.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from factory.runner import hermes_builder as hb
from factory.runner import scope

# Short scoped-home root (AF_UNIX path limit): /private/tmp on macOS, plain /tmp elsewhere.
_SHORT_TMP = "/private/tmp" if Path("/private/tmp").is_dir() else "/tmp"

CARD = "factory-99-scoped-test"
REAL_RESOLVE = hb.resolve_runtime
REAL_ACTIVATE = hb.activate_outside
BOOT_CODE = ("import os, sys, runpy; sys.path.insert(0, '/opt/agent'); import hermes_bootstrap; "
             "runpy.run_module('hermes_cli.main', run_name='__main__', alter_sys=True)")
RUNTIME = ["/opt/hermes-rt/bin/python", "-I", "-c", BOOT_CODE]
OK_LOG = "☤ Hermes\nDone.\n\nSession:        local-abc\n"


def _no_real(*a, **kw):
    raise AssertionError("tests must inject the runtime resolver / activation")


def _fake_resolve(env):
    return list(RUNTIME), {"HERMES_RUNTIME_PREPARED": "1", "FAKE_API_KEY": "x"}, f"runtime={RUNTIME[0]}"


class _Released(hb.Activation):
    released = 0

    def release(self, timeout=10):
        _Released.released += 1


def _fake_activate(runtime, env, log_path):
    assert runtime == RUNTIME and env["HERMES_HOME"]
    return _Released(None, ["/opt/agent", "/opt/hermes-rt/deps"],
                     {"HERMES_ACTIVATED": "1", "PATH": "/opt/hermes-rt/bin:/usr/bin", "SOME_TOKEN": "s"})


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
    root = tempfile.mkdtemp(prefix="fht", dir=_SHORT_TMP)
    monkeypatch.setattr(hb, "SCOPED_HOME_ROOT", root)
    monkeypatch.setattr(hb, "resolve_runtime", _no_real)
    monkeypatch.setattr(hb, "activate_outside", _no_real)
    _Released.released = 0
    yield dict(home=home, wt=wt, repo=repo, jobs=jobs, prompt=prompt, root=root)
    shutil.rmtree(root, ignore_errors=True)


def _spec(e):
    return scope.Spec(card=CARD, round=1, engine="hermes", worktree=str(e["wt"]), jobs_dir=str(e["jobs"]),
                      repo=str(e["repo"]), python="/venv/bin/python", home=str(e["home"]))


class _CP:
    def __init__(self, rc=0):
        self.returncode, self.stdout = rc, None


def _scripted(outputs, calls):
    def popen(argv, **kw):
        rc, text = outputs[min(len(calls), len(outputs) - 1)]
        calls.append({"argv": argv, **kw})
        Path(kw["tee"]).write_text(text)
        return _CP(rc)
    return popen


def _run(env, outputs, prefix=("SB", "-p", "PROFILE"), resolve=_fake_resolve, activate=_fake_activate):
    hb.install(str(env["home"]), out=io.StringIO())
    calls, ensured, out = [], [], io.StringIO()
    cp = scope.run_hermes(_spec(env), str(env["prompt"]), list(prefix), str(env["wt"]), {"X": "1"},
                          popen=_scripted(outputs, calls), out=out, clock=lambda: 0.0,
                          ensure=lambda **k: ensured.append(k) or (True, "state=ready"),
                          resolve=resolve, activate=activate, route=None, degrade=False)
    return cp, calls, ensured, out.getvalue()


# --- the sandbox itself is not widened ----------------------------------------------------

def test_seatbelt_deny_list_and_socket_allow_unchanged(env):
    assert {"installs", "gateway", "profiles"} <= set(scope.HERMES_WRITE_DENY)
    assert scope.UNIX_SOCKET_ALLOW_RE == r"^/private/(var/run|tmp|var/folders)/"
    p = scope.seatbelt_profile(_spec(env))
    hh = str(env["home"]) + "/.hermes"
    deny = next(l for l in p.splitlines() if l.startswith(f'(deny file-write* (literal "{hh}")'))
    for d in ("installs", "gateway", "profiles"):
        assert f'(subpath "{hh}/{d}")' in deny
    net = p.split("(deny network-outbound")[1]
    assert "(remote unix-socket)" not in p and str(env["home"]) not in net
    # the old client socket (a real $HOME, not this fixture home under /private/var/folders)
    assert not re.match(scope.UNIX_SOCKET_ALLOW_RE, f"$HOME/.hermes/profiles/{hb.PROFILE}/gateway.sock")


# --- scoped home --------------------------------------------------------------------------

def test_scoped_home_is_private_outside_hermes_and_gets_only_the_profile_config(env):
    home = str(env["home"])
    with pytest.raises(ValueError):  # no builder profile -> nothing to copy
        hb.prepare_scoped_home(CARD, 1, home)
    hb.install(home, out=io.StringIO())
    (env["home"] / ".hermes" / "config.yaml").write_text("default profile: never copied\n")
    hh = hb.prepare_scoped_home(CARD, 1, home)
    assert hh == hb.prepare_scoped_home(CARD, 1, home)  # stable per card+round (resumes)
    assert hh != hb.prepare_scoped_home(CARD, 2, home)
    assert not hh.startswith(home) and hh.startswith(os.path.realpath(env["root"]) + "/")
    assert stat.S_IMODE(os.stat(hh).st_mode) == 0o700
    assert sorted(os.listdir(hh)) == ["cache", "config.yaml"]  # cache/ holds only the prune stamp
    assert os.listdir(Path(hh) / "cache" / "scratch") == [".last_prune"]
    cfg = Path(hh) / "config.yaml"
    assert cfg.read_text() == Path(hb.config_path(home)).read_text()
    assert "api_key: local-no-auth" in cfg.read_text() and "default profile" not in cfg.read_text()
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600


def test_scoped_home_refuses_a_planted_or_shared_dir(env, tmp_path):
    home = str(env["home"])
    hb.install(home, out=io.StringIO())
    os.symlink(str(tmp_path), hb.scoped_home(CARD, 3, home))  # planted symlink in the shared root
    with pytest.raises(ValueError):
        hb.prepare_scoped_home(CARD, 3, home)
    shared = hb.scoped_home(CARD, 4, home)
    os.mkdir(shared)
    Path(shared).chmod(0o710)
    with pytest.raises(ValueError):
        hb.prepare_scoped_home(CARD, 4, home)


def test_socket_path_is_an_allowed_unix_socket_outside_home():
    sock = hb.gateway_socket_path(hb.scoped_home("factory-114-hermes-lock-outside-sandbox-deny", 12,
                                                 home="$HOME", root="/private/tmp"))
    assert hb.SCOPED_HOME_ROOT == "/private/tmp"
    assert re.match(scope.UNIX_SOCKET_ALLOW_RE, sock) and not re.match(scope.UNIX_SOCKET_DENY_RE, sock)
    assert "/.hermes" not in sock and not sock.startswith("/Users/")
    assert len(sock.encode()) <= hb.SOCKET_PATH_MAX


def test_prune_scoped_homes_removes_only_our_old_round_homes(env, tmp_path):
    root = env["root"]
    old, fresh, keep = (os.path.join(root, f"factory-hermes-{c * 12}") for c in "abc")
    for p in (old, fresh, keep):
        os.mkdir(p, 0o700)
        Path(p, "state.db").write_text("x")
    other = os.path.join(root, "not-ours")
    os.mkdir(other)
    link = os.path.join(root, "factory-hermes-" + "d" * 12)
    os.symlink(str(tmp_path), link)
    past = time.time() - hb.SCOPED_HOME_MAX_AGE_S - 60
    for p in (old, keep, other):
        os.utime(os.path.join(p, "state.db") if p != other else p, (past, past))
        os.utime(p, (past, past))
    assert hb.prune_scoped_homes(root, keep=keep) == [old]
    assert not os.path.exists(old) and all(os.path.exists(p) for p in (fresh, keep, other, link))
    assert tmp_path.exists()


# --- runtime resolution and the split ------------------------------------------------------

@pytest.mark.parametrize("text,argv,extra", [
    ('["/rt/bin/python", "-m", "hermes_cli.main"]', ["/rt/bin/python", "-m", "hermes_cli.main"], {}),
    ('{"argv": ["/rt/bin/python", "-m", "h"], "env": {"A": "1"}}', ["/rt/bin/python", "-m", "h"], {"A": "1"}),
    ('{"command": "/rt/bin/python -m h"}', ["/rt/bin/python", "-m", "h"], {}),
    ("note: prepared\nenv A=1 B='x y' /rt/bin/python -m h\n", ["/rt/bin/python", "-m", "h"],
     {"A": "1", "B": "x y"}),
    ("/rt/bin/python -m h", ["/rt/bin/python", "-m", "h"], {}),
    ("", None, {}),
    ('{"argv": [1, 2]}', None, {}),
    ("A=1", None, {"A": "1"}),
])
def test_parse_runtime_command(text, argv, extra):
    assert hb.parse_runtime_command(text) == (argv, extra)


def test_resolve_runtime_runs_outside_and_never_returns_the_wrapper(tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    wrapper = bin_ / "hermes"
    wrapper.write_text("#!/bin/sh\n")
    wrapper.chmod(0o755)
    rt = tmp_path / "python"
    rt.write_text("#!/bin/sh\n")
    rt.chmod(0o755)
    seen = []

    def runner(text, rc=0):
        def r(cmd, **kw):
            seen.append((cmd, kw.get("env")))
            return subprocess.CompletedProcess(cmd, rc, text, "")
        return r

    env = {"PATH": str(bin_), "HERMES_HOME": "/private/tmp/x"}
    argv, extra, detail = REAL_RESOLVE(env, runner=runner(f"{rt} -m hermes_cli.main\n"))
    assert argv == [str(rt), "-m", "hermes_cli.main"] and extra == {} and detail == f"runtime={rt}"
    assert seen[0][0] == ["hermes", hb.RUNTIME_FLAG] and seen[0][1] is env
    assert REAL_RESOLVE(env, runner=runner(str(wrapper)))[2] == "runtime-is-wrapper"
    assert REAL_RESOLVE(env, runner=runner("python -m x"))[2] == "runtime-unparsed"
    assert REAL_RESOLVE(env, runner=runner(str(tmp_path / "missing")))[2] == "runtime-unparsed"
    assert REAL_RESOLVE(env, runner=runner("", rc=2))[2] == "runtime-rc=2"


@pytest.mark.parametrize("code,module", [
    (BOOT_CODE, "hermes_cli.main"),
    ("import sys; import hermes_bootstrap\nsys.exit(runpy.run_module(\"hermes_cli.main\", run_name='__main__'))",
     "hermes_cli.main"),
    ("import runpy; runpy.run_module('hermes_cli.main')", None),  # no bootstrap: unexpected shape
    ("import hermes_bootstrap; hermes_cli.main.main()", None),     # no run_module
])
def test_split_runtime_cuts_before_the_run_module_statement(code, module):
    sp = hb.split_runtime(["/py", "-I", "-c", code, "extra"])
    if module is None:
        assert sp is None and hb.holder_argv(["/py", "-c", code]) is None
        return
    i, prefix, mod = sp
    assert i == 3 and mod == module and "hermes_bootstrap" in prefix and "run_module" not in prefix
    compile(hb.holder_argv(["/py", "-I", "-c", code])[3], "<holder>", "exec")
    assert hb.split_runtime(["/py", "-m", "hermes_cli.main"]) is None


PROBE_BOOTSTRAP = r'''
import os
from hermes_cli.venv_sync import prepare_launch
from pm.environments import activate_dependencies
from hermes_cli.runtime_state import runtime_lock


def _happy_eyeballs_create_connection(*a, **k):
    return "he"


prepare_launch()
activate_dependencies()
with runtime_lock():
    pass
os.environ["PROBE_SETUP"] = str(os.getpid())  # per-process setup (happy eyeballs, scratch tmp)
'''
PROBE_MAIN = r'''
import json, os, sys
try:
    import hermes_bootstrap  # noqa: F401  (hermes_cli/main.py's guard)
except ModuleNotFoundError as e:
    if e.name != "hermes_bootstrap":
        raise
from hermes_bootstrap import _happy_eyeballs_create_connection  # agent/process_bootstrap.py
res = {}
for name, path, mode in (("w", os.path.join(@INST@, "k", "x.lock"), "a+b"),
                         ("mk", os.path.join(@INST@, "k2"), None),
                         ("r", os.path.join(@INST@, "ro.txt"), "r"),
                         ("other", os.path.join(@OTHER@, "ok.txt"), "w")):
    try:
        if mode is None:
            os.mkdir(path)
        else:
            open(path, mode).close()
        res[name] = "ok"
    except PermissionError as e:
        res[name] = str(e)
print(json.dumps({"he": _happy_eyeballs_create_connection(), "setup": os.environ.get("PROBE_SETUP") == str(os.getpid()),
                  "scoped": os.environ.get("FACTORY_HERMES_SCOPED"), "stubbed": os.environ.get("FACTORY_HERMES_STUBBED"),
                  "argv": sys.argv[1:], "res": res}))
'''


def _probe_pkg(tmp_path):
    pkg, inst, other = tmp_path / "pkg", tmp_path / "installs", tmp_path / "other"
    for d in (pkg / "hermes_cli", pkg / "pm", pkg / "probe", inst / "k", other):
        d.mkdir(parents=True)
    (inst / "ro.txt").write_text("r")
    for p in ("hermes_cli", "pm", "probe"):
        (pkg / p / "__init__.py").write_text("")
    hook = "def {}(*a, **k):\n    raise SystemExit('install hook {} ran')\n"
    (pkg / "hermes_cli" / "venv_sync.py").write_text(hook.format("prepare_launch", "prepare_launch"))
    (pkg / "pm" / "environments.py").write_text(hook.format("activate_dependencies", "activate_dependencies"))
    (pkg / "hermes_cli" / "runtime_state.py").write_text(hook.format("runtime_lock", "runtime_lock"))
    (pkg / "hermes_bootstrap.py").write_text(PROBE_BOOTSTRAP)
    (pkg / "probe" / "main.py").write_text(PROBE_MAIN.replace("@INST@", repr(str(inst))).replace("@OTHER@", repr(str(other))))
    return pkg, inst


def test_entry_imports_the_bootstrap_with_install_hooks_stubbed_and_reproduces_itself(tmp_path):
    entry = hb.entry_argv(RUNTIME, {"sys_path": ["/opt/agent"]})
    assert entry[:3] == RUNTIME[:3] and entry[3] != BOOT_CODE and len(entry) == len(RUNTIME)
    compile(entry[3], "<entry>", "exec")
    pkg, inst = _probe_pkg(tmp_path)
    c = hb.entry_code({"sys_path": [str(pkg)], "module": "probe.main", "installs": [str(inst)]})
    r = subprocess.run([sys.executable, "-I", "-c", c, "chat", "--x"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout.strip().splitlines()[-1])
    # hermes_bootstrap loaded (helpers importable, per-process setup ran) without its install hooks
    assert got["he"] == "he" and got["setup"] is True and got["scoped"] == "1" and got["argv"] == ["chat", "--x"]
    assert set(got["stubbed"].split(",")) == {"hermes_cli.venv_sync.prepare_launch",
                                              "pm.environments.activate_dependencies",
                                              "hermes_cli.runtime_state.runtime_lock"}
    # the audit hook refuses writes under installs (reads and other paths are fine)
    assert hb.INSTALL_WRITE_REFUSED_MARKER in got["res"]["w"] and hb.INSTALL_WRITE_REFUSED_MARKER in got["res"]["mk"]
    assert got["res"]["r"] == "ok" and got["res"]["other"] == "ok"
    assert hb.install_write_refused(r.stderr) and _tree(inst) == ["k", "ro.txt"]
    # without the stubs the bootstrap's own hook runs (what the stubs prevent)
    c0 = hb.entry_code({"sys_path": [str(pkg)], "module": "probe.main", "installs": [str(inst)], "stubs": []})
    r = subprocess.run([sys.executable, "-I", "-c", c0], capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "install hook prepare_launch ran" in r.stderr
    # self-reproduction: the code the entry hands to runtime_command self-spawns is byte-identical
    r = subprocess.run([sys.executable, "-I", "-c", c.replace("exec(__factory_template__)\n",
                        "exec(__factory_template__.split('\\n_FMSG = ')[0])\n"
                        "print(__factory_code__ == %r)\n" % c)], capture_output=True, text=True, timeout=60)
    assert r.stdout.strip().endswith("True"), r.stderr

HOLDER_SCAN_STUBS = (
    ("persistence.sqlite._state.holders", "foreign_state_db_holders", "holders"),
    ("persistence.sqlite._state.dbfile", "_iter_darwin_fd_targets", "empty"),
    ("persistence.sqlite._state.dbfile", "iter_deleted_sqlite_sidecar_holders", "empty"),
)


def _holder_scan_pkg(tmp_path):
    """A tiny stand-in for Hermes' state.db holder scan: the real functions walk every
    process's open file descriptors (libproc / psutil.open_files), which under Seatbelt
    becomes hundreds of denied reads of other apps' files under $HOME."""
    pkg = tmp_path / "pkg"
    for rel in ("persistence/sqlite/_state", "probe"):
        d = pkg / rel
        d.mkdir(parents=True)
        for parent in [d, *d.parents]:
            if parent == pkg.parent:
                break
            init = parent / "__init__.py"
            if not init.exists():
                init.write_text("")
    (pkg / "persistence" / "sqlite" / "_state" / "holders.py").write_text(
        "def foreign_state_db_holders(*a, **k):\n"
        "    return [(99, '$HOME/Library/Mail/secret.sqlite')]\n"
    )
    (pkg / "persistence" / "sqlite" / "_state" / "dbfile.py").write_text(
        "def _iter_darwin_fd_targets(*a, **k):\n"
        "    return [(1, 3, '$HOME/Library/Application Support/Google/Chrome/model.tflite', (0, 1))]\n"
        "def iter_deleted_sqlite_sidecar_holders(*a, **k):\n"
        "    return [(2, '$HOME/Library/Containers/net.whatsapp.WhatsApp/db')]\n"
    )
    (pkg / "probe" / "main.py").write_text(
        "import json, os\n"
        "from persistence.sqlite._state.holders import foreign_state_db_holders\n"
        "from persistence.sqlite._state.dbfile import (\n"
        "    _iter_darwin_fd_targets, iter_deleted_sqlite_sidecar_holders)\n"
        "got = {\n"
        "    'holders': list(foreign_state_db_holders('/tmp/state.db')),\n"
        "    'darwin': list(_iter_darwin_fd_targets()),\n"
        "    'sidecars': list(iter_deleted_sqlite_sidecar_holders('/tmp/state.db')),\n"
        "    'stubbed': os.environ.get('FACTORY_HERMES_STUBBED', ''),\n"
        "}\n"
        "home = os.environ.get('HERMES_HOME') or ''\n"
        "if home:\n"
        "    path = os.path.join(home, 'gateway.pid')\n"
        "    os.makedirs(home, exist_ok=True)\n"
        "    with open(path, 'w') as f:\n"
        "        f.write(json.dumps({'pid': os.getpid(), 'kind': 'hermes-gateway'}))\n"
        "    got['holders_self'] = list(foreign_state_db_holders('/tmp/state.db'))\n"
        "print(json.dumps(got))\n"
    )
    return pkg


def test_bootstrap_stubs_include_holder_scan_hooks():
    """Sandboxed Hermes must not run the all-process fd walk (factory-126 r1: 833
    unique $HOME Library denials, then the 50-minute watchdog)."""
    assert HOLDER_SCAN_STUBS == tuple(
        t for t in hb.BOOTSTRAP_STUBS if t[0].startswith("persistence.sqlite._state")
    )
    assert dict((m + "." + n, k) for m, n, k in HOLDER_SCAN_STUBS) == {
        "persistence.sqlite._state.holders.foreign_state_db_holders": "holders",
        "persistence.sqlite._state.dbfile._iter_darwin_fd_targets": "empty",
        "persistence.sqlite._state.dbfile.iter_deleted_sqlite_sidecar_holders": "empty",
    }


def _run_holder_probe(pkg, env=None):
    c = hb.entry_code({"sys_path": [str(pkg)], "module": "probe.main", "installs": []})
    r = subprocess.run([sys.executable, "-I", "-c", c], capture_output=True, text=True,
                       timeout=60, env=env)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_entry_stubs_state_db_holder_scans_without_the_fd_walk(tmp_path):
    """Default entry stubs skip the all-process fd walk. foreign_state_db_holders parses
    Hermes' JSON gateway.pid (with a bare-integer fallback) and reports a live sibling
    gateway. Self, a dead pid, a missing or unreadable pid file, and an unset HERMES_HOME
    all fail closed with an unknown holder, because the stub cannot see chat-client
    holders. The other two iterators stay empty. Without those stubs the stand-in
    returns the planted out-of-scope paths."""
    pkg = _holder_scan_pkg(tmp_path)
    names = {"persistence.sqlite._state.holders.foreign_state_db_holders",
             "persistence.sqlite._state.dbfile._iter_darwin_fd_targets",
             "persistence.sqlite._state.dbfile.iter_deleted_sqlite_sidecar_holders"}
    base_env = {k: v for k, v in os.environ.items() if k not in ("HERMES_HOME",)}

    skipped = [[-1, "scoped holder scan skipped"]]

    def write_pid(home, pid):
        # Hermes writes a JSON record (gateway/status.py write_pid_file), not a bare int.
        (home / "gateway.pid").write_text(json.dumps({"pid": int(pid), "kind": "hermes-gateway"}))

    # No HERMES_HOME / no gateway.pid: fail closed with an unknown holder.
    missing = _run_holder_probe(pkg, env=base_env)
    assert names <= set(missing["stubbed"].split(","))
    assert missing["holders"] == skipped
    assert missing["darwin"] == missing["sidecars"] == []

    # Live sibling: this test process is the "gateway"; the entry is the client.
    home = tmp_path / "scoped-home"
    home.mkdir()
    write_pid(home, os.getpid())
    env = dict(base_env, HERMES_HOME=str(home))
    live = _run_holder_probe(pkg, env=env)
    assert live["holders"] == [[os.getpid(), "scoped gateway"]]
    # Probe then overwrites the pid file with its own pid; the gateway cannot
    # see chat-client holders, so self must fail closed, not return [].
    assert live["holders_self"] == skipped
    assert live["darwin"] == live["sidecars"] == []

    # Dead pid: fail closed (clients still cannot be enumerated).
    write_pid(home, 999999999)
    dead = _run_holder_probe(pkg, env=env)
    assert dead["holders"] == skipped
    assert dead["darwin"] == dead["sidecars"] == []

    # Legacy bare-integer pid files still parse.
    (home / "gateway.pid").write_text(str(os.getpid()))
    bare = _run_holder_probe(pkg, env=env)
    assert bare["holders"] == [[os.getpid(), "scoped gateway"]]

    # Same entry with only the original install-hook stubs: the scan functions still return
    # the planted paths (proves the test is not passing because the stand-in is empty).
    install_only = [list(t) for t in hb.BOOTSTRAP_STUBS if not t[0].startswith("persistence.")]
    c0 = hb.entry_code({"sys_path": [str(pkg)], "module": "probe.main", "installs": [],
                        "stubs": install_only})
    r0 = subprocess.run([sys.executable, "-I", "-c", c0], capture_output=True, text=True,
                        timeout=60, env=base_env)
    assert r0.returncode == 0, r0.stderr
    raw = json.loads(r0.stdout.strip().splitlines()[-1])
    assert names.isdisjoint(set(filter(None, raw["stubbed"].split(","))))
    assert raw["holders"] == [[99, "$HOME/Library/Mail/secret.sqlite"]]
    assert raw["darwin"][0][2].endswith("model.tflite")
    assert "whatsapp" in raw["sidecars"][0][1].lower()


def test_ensure_gateway_scoped_runs_the_entry_under_the_sandbox_prefix(tmp_path):
    """factory-114c: scoped start is sandboxed `gateway run`, not `gateway ensure` (launchctl)."""
    seen = {}
    home = tmp_path / "scoped"
    home.mkdir()
    sock = str(home / "gateway.sock")

    class _Proc:
        def poll(self):
            return None

    def popen(cmd, **kw):
        seen.update(cmd=cmd, kw=kw)
        return _Proc()

    def ready(path):
        seen["ready_path"] = path
        return "cmd" in seen  # listen only after the sandboxed gateway run is spawned

    # Already listening: do not spawn (and do not go through gateway ensure / launchctl).
    ok, detail = hb.ensure_gateway(env={"HERMES_HOME": str(home)},
                                   prefix=["SB", "-p", "PROF"], runtime=RUNTIME,
                                   popen=lambda *a, **k: (_ for _ in ()).throw(AssertionError("popen")),
                                   ready=lambda p: True, runner=lambda *a, **k: (_ for _ in ()).throw(
                                       AssertionError("runner")))
    assert ok and detail == "ensure-rc=0 state=ready"

    ok, detail = hb.ensure_gateway(
        env={"HERMES_HOME": str(home), "HERMES_LAUNCHD_LABEL": "ai.hermes.gateway",
             "HERMES_SUPERVISED_CHILD": "1", "XPC_SERVICE_NAME": "ai.hermes",
             "HERMES_SESSION_SOURCE": "cron", "HERMES_KANBAN_TASK": "x"},
        prefix=["SB", "-p", "PROF"], runtime=RUNTIME,
        popen=popen, ready=ready,
        runner=lambda *a, **k: (_ for _ in ()).throw(AssertionError("runner")))
    assert ok and detail == "ensure-rc=0 state=ready"
    assert seen["cmd"] == ["SB", "-p", "PROF"] + RUNTIME + ["gateway", "run", "--quiet", "--idle-exit"]
    assert "launchctl" not in seen["cmd"] and "ensure" not in seen["cmd"]
    genv = seen["kw"]["env"]
    assert genv["HERMES_HOME"] == str(home)
    assert genv["HERMES_GATEWAY_DETACHED"] == "1" and genv["PYTHONIOENCODING"] == "utf-8"
    for k in ("HERMES_LAUNCHD_LABEL", "HERMES_SUPERVISED_CHILD", "XPC_SERVICE_NAME",
              "HERMES_SESSION_SOURCE", "HERMES_KANBAN_TASK"):
        assert k not in genv
    assert seen["kw"].get("start_new_session") is True
    assert seen["kw"].get("cwd") == str(home)  # no worktree passed: fall back to scoped home
    assert seen["ready_path"] == sock

    seen.clear()
    wt = tmp_path / "wt"
    wt.mkdir()
    ok, detail = hb.ensure_gateway(env={"HERMES_HOME": str(home)}, cwd=str(wt),
                                   prefix=["SB", "-p", "PROF"], runtime=RUNTIME,
                                   popen=popen, ready=ready)
    assert ok and seen["kw"].get("cwd") == str(wt.resolve())


def test_ensure_gateway_scoped_process_exit_and_timeout(tmp_path):
    home = tmp_path / "scoped"
    home.mkdir()

    class _Dead:
        def __init__(self, rc):
            self._rc = rc

        def poll(self):
            return self._rc

        def terminate(self):
            self.terminated = True

    ok, detail = hb.ensure_gateway(env={"HERMES_HOME": str(home)},
                                   prefix=["SB"], runtime=RUNTIME,
                                   popen=lambda *a, **k: _Dead(7), ready=lambda p: False)
    assert not ok and detail == "ensure-rc=7 state=exited"

    dead = _Dead(None)
    ok, detail = hb.ensure_gateway(env={"HERMES_HOME": str(home)}, timeout=0,
                                   prefix=["SB"], runtime=RUNTIME,
                                   popen=lambda *a, **k: dead, ready=lambda p: False,
                                   clock=lambda: 1.0, sleep=lambda s: None)
    assert not ok and detail == "ensure-rc=timeout state=starting"
    assert dead.terminated is True


# --- run_hermes ---------------------------------------------------------------------------

def test_scoped_launch_uses_the_bootstrap_free_entry_and_scoped_home(env):
    cp, calls, ensured, log = _run(env, [(0, OK_LOG)])
    hh = hb.scoped_home(CARD, 1, str(env["home"]))
    entry = hb.entry_argv(RUNTIME, {"sys_path": ["/opt/agent", "/opt/hermes-rt/deps"],
                                    "installs": hb.installs_roots(str(env["home"]))})
    assert str(env["home"] / ".hermes" / "installs") in entry[3]
    argv, cenv = calls[0]["argv"], calls[0]["env"]
    assert cp.returncode == 0 and _Released.released == 1  # the holder ends with the round
    assert argv[:3] == ["SB", "-p", "PROFILE"] and argv[3:7] == entry and argv[7] == "chat"
    assert BOOT_CODE not in argv and hb.PROFILE not in argv and "hermes" not in argv
    assert cenv["HERMES_HOME"] == hh and cenv["HERMES_DISABLE_LAZY_INSTALLS"] == "1"
    assert cenv["HERMES_RUNTIME_PREPARED"] == "1" and cenv["HERMES_ACTIVATED"] == "1"
    assert "FAKE_API_KEY" not in cenv and "SOME_TOKEN" not in cenv  # secret-looking env dropped
    assert cenv["PATH"] == f"{hh}/bin:/opt/hermes-rt/bin:/usr/bin"
    shim = Path(hh, "bin", "hermes").read_text()
    assert shim.startswith("#!/bin/sh\n") and "exec /opt/hermes-rt/bin/python -I -c" in shim
    assert ensured[0]["env"] is cenv and ensured[0]["prefix"] == ["SB", "-p", "PROFILE"]
    assert ensured[0]["runtime"] == entry
    assert ensured[0]["cwd"] == str(env["wt"])
    assert f"HERMES SCOPED home={hh} socket={hh}/gateway.sock runtime={RUNTIME[0]}" in log
    assert "HERMES SCOPED activated outside the sandbox" in log
    assert not (env["home"] / ".hermes" / "installs").exists()


def test_activation_uses_real_home_client_uses_scoped_home(env):
    """factory-114b: unsandboxed resolve/activate see ~/.hermes; only the client gets /tmp."""
    seen = {}

    def resolve(e):
        seen["resolve"] = dict(e)
        return _fake_resolve(e)

    def activate(runtime, e, log_path):
        seen["activate"] = dict(e)
        return _fake_activate(runtime, e, log_path)

    cp, calls, ensured, _log = _run(env, [(0, OK_LOG)], resolve=resolve, activate=activate)
    real = str(env["home"] / ".hermes")
    hh = hb.scoped_home(CARD, 1, str(env["home"]))
    assert cp.returncode == 0
    assert seen["resolve"]["HERMES_HOME"] == real
    assert seen["activate"]["HERMES_HOME"] == real
    assert seen["resolve"]["HERMES_HOME"] != hh
    assert calls[0]["env"]["HERMES_HOME"] == hh
    assert ensured[0]["env"]["HERMES_HOME"] == hh
    assert calls[0]["env"]["HERMES_DISABLE_LAZY_INSTALLS"] == "1"
    # Seatbelt already allows unix sockets here; the client socket is not under ~/.hermes.
    assert not hh.startswith(str(env["home"]))
    assert hh.startswith(_SHORT_TMP) or "/private/var/folders" in hh


def test_unscoped_launch_keeps_the_profile_command(env):
    _, calls, ensured, log = _run(env, [(0, OK_LOG)], prefix=())
    assert calls[0]["argv"][:3] == ["hermes", "-p", hb.PROFILE] and "HERMES_HOME" not in calls[0]["env"]
    assert ensured[0] == {"env": {"X": "1"}} and "HERMES SCOPED" not in log


@pytest.mark.parametrize("resolve,activate,why", [
    (lambda e: (None, {}, "runtime-rc=2"), _fake_activate, "runtime unresolved (runtime-rc=2)"),
    (_fake_resolve, lambda *a: (_ for _ in ()).throw(ValueError("activation exited rc=1")),
     "activation outside the sandbox failed: activation exited rc=1"),
])
def test_scoped_launch_refused_instead_of_running_the_wrapper_inside(env, resolve, activate, why):
    cp, calls, ensured, log = _run(env, [(0, OK_LOG)], resolve=resolve, activate=activate)
    assert cp.returncode == 2 and not calls and not ensured
    assert f"HERMES SCOPED launch refused: {why}" in log


def test_scoped_launch_logs_a_refused_install_write(env):
    text = f"hermes: {hb.INSTALL_WRITE_REFUSED_MARKER}: $HOME/.hermes/installs/k/.install.lock\n"
    cp, calls, _, log = _run(env, [(1, text)])
    assert "HERMES SCOPED install-write-refused" in log and _Released.released == 1


def test_scoped_launch_refused_when_home_unsafe(env):
    hb.install(str(env["home"]), out=io.StringIO())
    os.symlink(str(env["wt"]), hb.scoped_home(CARD, 1, str(env["home"])))
    calls, out = [], io.StringIO()
    cp = scope.run_hermes(_spec(env), str(env["prompt"]), ["SB", "-p", "P"], str(env["wt"]), {},
                          popen=_scripted([(0, OK_LOG)], calls), out=out, resolve=_fake_resolve,
                          activate=_fake_activate, route=None, degrade=False)
    assert cp.returncode == 2 and not calls and "HERMES SCOPED launch refused" in out.getvalue()


# --- end to end with a fake Hermes (real Seatbelt where it can nest) ----------------------

def _nestable() -> bool:
    if not os.path.exists(scope.SANDBOX_EXEC):
        return False
    r = subprocess.run([scope.SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                       capture_output=True)
    return r.returncode == 0


INSTALL_KEY = "488f1692d7657436"

# hermes_bootstrap as Hermes v0.23.3 has it, reduced: at import it calls
# hermes_cli.venv_sync.prepare_launch and pm.environments.activate_dependencies (pm.runtime
# prepare_runtime -> pm-runtime/.prepare.lock, hermes_cli.runtime_state.runtime_lock ->
# .install.lock, a generation lease), then per-process setup; it exports helpers that other
# modules import by name. A PermissionError becomes Hermes' message and exit 1. Imports and
# activations are audited (pid, FACTORY_HERMES_SCOPED).
FAKE_BOOTSTRAP = r'''
import os, sys
with open(@AUDIT@, "a") as fh:
    fh.write("import pid=%d scoped=%s\n" % (os.getpid(), os.environ.get("FACTORY_HERMES_SCOPED", "-")))
from hermes_cli.venv_sync import prepare_launch
from pm.environments import activate_dependencies


def _happy_eyeballs_create_connection(*a, **k):
    return "he"


def install_happy_eyeballs_socket_connect():
    os.environ["FAKE_HE_PID"] = str(os.getpid())


def export_scratch_tmp_env():
    os.environ["FAKE_SCRATCH_TMP"] = os.environ.get("TMPDIR", "/tmp")


try:
    prepare_launch()
    activate_dependencies()
except PermissionError:
    sys.stdout.write("hermes: install state is not writable by this user (%s/pm-runtime/.prepare.lock); "
                     "run as the install owner or grant write access\n" % os.path.join(@INSTALLS@, @KEY@))
    sys.stdout.flush()
    os._exit(1)
install_happy_eyeballs_socket_connect()
export_scratch_tmp_env()
'''

FAKE_VENV_SYNC = r'''
import os
def prepare_launch():  # stricter than Hermes: writes even with HERMES_DISABLE_LAZY_INSTALLS
    os.makedirs(os.path.join(@INSTALLS@, @KEY@), exist_ok=True)
    open(os.path.join(@INSTALLS@, @KEY@, "venv-sync.stamp"), "a").close()
'''

FAKE_RUNTIME_STATE = r'''
import contextlib, os
@contextlib.contextmanager
def runtime_lock():
    with open(os.path.join(@INSTALLS@, @KEY@, ".install.lock"), "a+b"):
        yield
'''

FAKE_PM_RUNTIME = r'''
import os
def prepare_runtime():
    root = os.path.join(@INSTALLS@, @KEY@, "pm-runtime")
    os.makedirs(root, exist_ok=True)
    open(os.path.join(root, ".prepare.lock"), "a+b").close()
'''

FAKE_ENVIRONMENTS = r'''
import atexit, os, sys
from pm.runtime import prepare_runtime
from hermes_cli.runtime_state import runtime_lock
def activate_dependencies():
    with open(@AUDIT@, "a") as fh:
        fh.write("activate pid=%d scoped=%s\n" % (os.getpid(), os.environ.get("FACTORY_HERMES_SCOPED", "-")))
    prepare_runtime()
    with runtime_lock():
        leases = os.path.join(@INSTALLS@, @KEY@, "generations", "g1", ".leases")
        os.makedirs(leases, exist_ok=True)
        lease = os.path.join(leases, str(os.getpid()))
        open(lease, "w").close()
        atexit.register(os.unlink, lease)
    sys.path.append(@DEPS@)
    os.environ["HERMES_RUNTIME_PREPARED"] = "1"
'''

# agent/process_bootstrap.py imports a bootstrap helper by name, unguarded (as Hermes does).
FAKE_PROCESS_BOOTSTRAP = "from hermes_bootstrap import _happy_eyeballs_create_connection\n"

# gateway/run.py: the same guarded import as Hermes, then serve on $HERMES_HOME/gateway.sock.
FAKE_GATEWAY_RUN = r'''
try:
    import hermes_bootstrap  # noqa: F401
except ModuleNotFoundError as e:
    if e.name != "hermes_bootstrap":
        raise
import json, os, socket, sqlite3, subprocess
from agent.process_bootstrap import _happy_eyeballs_create_connection


def serve(hh, sock):
    probe = subprocess.run(["hermes", "gateway", "probe"]).returncode
    if os.path.exists(sock):
        os.unlink(sock)
    s = socket.socket(socket.AF_UNIX)
    s.bind(sock)
    s.listen(4)
    s.settimeout(30)
    with open(os.path.join(hh, "gateway.lock"), "w") as fh:
        fh.write(str(os.getpid()))
    while True:
        try:
            c, _ = s.accept()
        except socket.timeout:
            break
        line = c.makefile().readline()
        if not line:
            c.close()
            continue
        req = json.loads(line)
        with open(os.path.join(req["in"], "hermes-wrote-here"), "w") as fh:
            fh.write("ok")
        try:
            open(os.path.join(@PROFILES@, "escape"), "w").close()
            profiles = "written"
        except OSError:
            profiles = "denied"
        try:
            open(os.path.join(@INSTALLS@, @KEY@, "agent-escape"), "w").close()
            installs = "written"
        except OSError:
            installs = "denied"
        con = sqlite3.connect(os.path.join(hh, "state.db"))
        con.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT, message_count INTEGER, tool_call_count INTEGER, end_reason TEXT)")
        con.commit()
        leases = os.path.join(@INSTALLS@, @KEY@, "generations", "g1", ".leases")
        try:
            n = len(os.listdir(leases))
        except OSError:
            n = -1
        he = _happy_eyeballs_create_connection() == "he" and os.environ.get("FAKE_HE_PID") == str(os.getpid())
        c.sendall((json.dumps({"profiles": profiles, "installs": installs, "leases": n, "probe": probe,
                               "he": he}) + "\n").encode())
        c.close()
        break
'''

FAKE_LAUNCHERS = r'''
import sys
def runtime_command():
    """Like hermes_cli._launchers.runtime_command: bootstrap selects and leases at child start."""
    return [@PY@, "-I", "-c", "import os, sys, runpy; sys.path.insert(0, %r); import hermes_bootstrap; "
            "runpy.run_module('hermes_cli.main', run_name='__main__', alter_sys=True)" % @AGENT@]
'''

# The launcher starts a sandboxed `gateway run --quiet --idle-exit` (not `gateway ensure`).
# The fixture's `gateway run` serves the socket and runs the "tools": a worktree write, and an
# attempt at ~/.hermes/profiles (denied when sandboxed); it also spawns `hermes gateway probe`
# through PATH. chat connects to $HERMES_HOME/gateway.sock. The `gateway ensure` branch is kept
# only for unscoped / older callers and is unused by the scoped launcher path.
FAKE_MAIN = r'''
try:
    import hermes_bootstrap  # noqa: F401  (hermes_cli/main.py's guard, as in Hermes)
except ModuleNotFoundError as e:
    if e.name != "hermes_bootstrap":
        raise
import json, os, socket, subprocess, sys, time
import fakedep  # only importable with the activated sys.path
from hermes_cli import _launchers
hh = os.environ["HERMES_HOME"]
sock = os.path.join(hh, "gateway.sock")
args = sys.argv[1:]


def alive():
    try:
        c = socket.socket(socket.AF_UNIX)
        c.connect(sock)
        c.close()
        return True
    except OSError:
        return False


if args[:2] == ["gateway", "ensure"]:
    if not alive():
        subprocess.Popen(_launchers.runtime_command() + ["gateway", "run"], start_new_session=True,
                         stdin=subprocess.DEVNULL)
        for _ in range(400):
            if alive():
                break
            time.sleep(0.05)
    print(json.dumps({"state": "ready" if alive() else "failed"}))
    sys.exit(0 if alive() else 1)
if args[:2] == ["gateway", "probe"]:
    sys.exit(0)
if args[:2] == ["gateway", "run"]:
    from gateway import run as gateway_run
    gateway_run.serve(hh, sock)
    sys.exit(0)
if args[:1] == ["chat"]:
    from agent.process_bootstrap import _happy_eyeballs_create_connection
    he = _happy_eyeballs_create_connection() == "he" and os.environ.get("FAKE_HE_PID") == str(os.getpid())
    c = socket.socket(socket.AF_UNIX)
    c.connect(sock)
    c.sendall((json.dumps({"in": args[args.index("--in") + 1]}) + "\n").encode())
    resp = json.loads(c.makefile().readline())
    print("connected", sock)
    print("gateway profiles=%(profiles)s installs=%(installs)s leases=%(leases)d probe=%(probe)d he=%(he)s" % resp)
    print("client he=%s stubbed=%s" % (he, os.environ.get("FACTORY_HERMES_STUBBED")))
    print("Session:        local-fake")
    sys.exit(0)
sys.exit(3)
'''

FAKE_WRAPPER = r'''#!/bin/sh
if [ "$1" = "--print-runtime-command" ]; then
  exec @PY@ -I -c 'import json, sys; sys.path.insert(0, @AGENT@); from hermes_cli._launchers import runtime_command; print(json.dumps(runtime_command()))'
fi
exec @PY@ -I -c 'import os, sys; sys.path.insert(0, @AGENT@); from hermes_cli._launchers import runtime_command; c = runtime_command(); os.execv(c[0], c + sys.argv[1:])' "$@"
'''


def _fill(text: str, **kw) -> str:
    for k, v in kw.items():
        text = text.replace(f"@{k}@", repr(v) if not k.startswith("SH_") else v)
    return text


def _fake_hermes(tmp_path: Path, home: Path):
    agent, deps, bin_ = tmp_path / "agent", tmp_path / "deps", tmp_path / "bin"
    pkgs = ("hermes_cli", "pm", "gateway", "agent")
    for d in [agent / p for p in pkgs] + [deps, bin_]:
        d.mkdir(parents=True)
    audit = tmp_path / "bootstrap.audit"
    installs = home / ".hermes" / "installs"
    kw = dict(AUDIT=str(audit), INSTALLS=str(installs), KEY=INSTALL_KEY, DEPS=str(deps), PY=sys.executable,
              AGENT=str(agent), PROFILES=str(home / ".hermes" / "profiles"))
    for p in pkgs:
        (agent / p / "__init__.py").write_text("")
    for rel, src in (("hermes_bootstrap.py", FAKE_BOOTSTRAP), ("hermes_cli/_launchers.py", FAKE_LAUNCHERS),
                     ("hermes_cli/main.py", FAKE_MAIN), ("hermes_cli/venv_sync.py", FAKE_VENV_SYNC),
                     ("hermes_cli/runtime_state.py", FAKE_RUNTIME_STATE), ("pm/runtime.py", FAKE_PM_RUNTIME),
                     ("pm/environments.py", FAKE_ENVIRONMENTS), ("gateway/run.py", FAKE_GATEWAY_RUN),
                     ("agent/process_bootstrap.py", FAKE_PROCESS_BOOTSTRAP)):
        (agent / rel).write_text(_fill(src, **kw))
    (deps / "fakedep.py").write_text("")
    wrapper = FAKE_WRAPPER.replace("@PY@", sys.executable).replace("@AGENT@", json.dumps(str(agent)))
    (bin_ / "hermes").write_text(wrapper)
    (bin_ / "hermes").chmod(0o755)
    (installs / INSTALL_KEY / "generations" / "g1").mkdir(parents=True)
    return bin_, audit, installs


def _tree(p: Path):
    return sorted(str(x.relative_to(p)) for x in p.rglob("*")) if p.exists() else []


@pytest.mark.parametrize("real_sandbox", [
    pytest.param(True, marks=pytest.mark.skipif(not _nestable(), reason="needs macOS sandbox-exec, not nested in one")),
    False,
])
def test_scoped_boot_never_writes_installs_inside_and_connects_to_the_allowed_socket(env, tmp_path, real_sandbox):
    """The whole scoped launch against a fake Hermes with the real boot shape and import sites.
    Every process imports hermes_bootstrap, but only the activation holder (outside the sandbox)
    activates it; the sandboxed `gateway run`, the daemon's own `hermes` spawn (PATH shim)
    and the chat client run the entry with the install hooks stubbed.
    Under the real factory-64 profile the wrapper's own boot is denied (negative control), the
    gateway cannot write ~/.hermes/profiles, and installs/gateway/profiles see no sandboxed write."""
    h = env["home"]
    hb.install(str(h), out=io.StringIO())
    (h / ".hermes" / "gateway").mkdir()
    bin_, audit, installs = _fake_hermes(tmp_path, h)
    sp = _spec(env)
    environ = scope.scoped_env(sp)
    environ["PATH"] = f"{bin_}:{environ.get('PATH', '/usr/bin:/bin')}"
    prefix = [scope.SANDBOX_EXEC, "-p", scope.seatbelt_profile(sp)] if real_sandbox else ["/usr/bin/env"]
    if real_sandbox:  # negative control: the plain runtime command dies on the installs lock
        r = subprocess.run(prefix + ["hermes", "chat"], env=environ, capture_output=True, text=True, timeout=60)
        assert r.returncode == 1 and "install state is not writable" in r.stdout
        assert not list(installs.rglob(".prepare.lock"))
        audit.unlink()
    before = {d: _tree(h / ".hermes" / d) for d in ("gateway", "profiles")}
    out = io.StringIO()
    t = time.monotonic()
    cp = scope.run_hermes(sp, str(env["prompt"]), prefix, os.path.realpath(env["wt"]), environ,
                          out=out, resolve=REAL_RESOLVE, activate=REAL_ACTIVATE, route=None, degrade=False)
    log = out.getvalue()
    assert cp.returncode == 0, log
    assert time.monotonic() - t < 60  # ensure did not wait on the daemon's inherited stdout
    hh = Path(hb.scoped_home(CARD, 1, str(h)))
    sock = hb.gateway_socket_path(str(hh))
    assert f"socket={sock}" in log and "gateway=ready" in log and "activated outside the sandbox" in log
    tee = Path(sp.stem + ".hermes.out").read_text()
    assert f"connected {sock}" in tee and "install state" not in tee
    assert "installs=denied leases=1 probe=0 he=True" in tee  # the holder's lease is held meanwhile
    assert ("gateway profiles=denied" if real_sandbox else "gateway profiles=") in tee
    stubbed = tee.split("client he=True stubbed=")[1].splitlines()[0].split(",")
    assert {"hermes_cli.venv_sync.prepare_launch", "pm.environments.activate_dependencies",
            "hermes_cli.runtime_state.runtime_lock"} <= set(stubbed)
    # The Seatbelt socket allow-list only describes macOS paths; elsewhere only the "outside the home" half applies.
    assert (re.match(scope.UNIX_SOCKET_ALLOW_RE, sock) or _SHORT_TMP != "/private/tmp") and not sock.startswith(str(h))
    assert (hh / "state.db").exists() and (hh / "gateway.lock").exists()
    assert (env["wt"] / "hermes-wrote-here").read_text() == "ok"
    # hermes_bootstrap is imported by every process (holder outside; sandboxed gateway run,
    # the daemon's PATH-shim probe, and chat inside), but activates (install prepare/locks/lease)
    # only in the holder outside the sandbox (wrapper --print-runtime-command does not boot).
    # factory-114c: there is no separate `gateway ensure` process (3 sandboxed imports, not 4).
    lines = audit.read_text().splitlines()
    acts = [l for l in lines if l.startswith("activate ")]
    imports = [l for l in lines if l.startswith("import ")]
    assert len(acts) == 1 and acts[0].endswith("scoped=-"), lines
    assert [l for l in imports if l.endswith("scoped=-")] == [acts[0].replace("activate", "import")]
    assert len([l for l in imports if l.endswith("scoped=1")]) == 3, lines
    holder_pid = int(acts[0].split("pid=")[1].split()[0])
    assert f"pid {holder_pid}" in log
    # installs: only the holder's writes (outside), and its lease is released after the round
    assert {p.name for p in installs.rglob("*.lock")} == {".prepare.lock", ".install.lock"}
    assert not list(installs.rglob("agent-escape"))
    assert _tree(installs / INSTALL_KEY / "generations" / "g1" / ".leases") == []
    if real_sandbox:
        assert {d: _tree(h / ".hermes" / d) for d in ("gateway", "profiles")} == before


def test_scoped_home_scratch_prune_stamp_is_future_dated_so_hermes_skips_its_process_scan(env):
    """Hermes prunes scratch when the stamp is older than an hour; that pass scans every process's cwd and
    logs ~115 sandbox read denials (~/Library/Containers/*/Data) in the first second of a round."""
    home = str(env["home"])
    hb.install(home, out=io.StringIO())
    hh = hb.prepare_scoped_home(CARD, 1, home)
    stamp = Path(hh) / hb.SCRATCH_STAMP_REL
    assert stamp.is_file() and stat.S_IMODE(stamp.parent.stat().st_mode) == 0o700
    import time
    assert time.time() - stamp.stat().st_mtime < 3600  # Hermes' own test for "pruned recently"
    assert stamp.stat().st_mtime > time.time() + 86400  # and it stays true for a long round and its resumes
    mtime = stamp.stat().st_mtime
    assert hb.prepare_scoped_home(CARD, 1, home) == hh and stamp.stat().st_mtime >= mtime  # resume keeps it


def test_tool_call_audit_counts_only_what_the_model_named(tmp_path):
    import json
    import sqlite3
    wt = "$HOME/code/factory-wt/card-b"
    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, tool_calls TEXT)")

    def call(cmd, name="terminal"):
        return json.dumps([{"function": {"name": name, "arguments": json.dumps({"command": cmd})}}])
    rows = [call(f"cd {wt} && git status"), call(f"cd {wt}-other && ls"), call("ls ~/code/other-repo"),
            call("find ~/Library/Containers -name x"), call("$HOME/.venvs/factory/bin/python -m pytest -q"),
            call("git grep -n x -- factory"), None, "not json"]
    con.executemany("INSERT INTO messages (tool_calls) VALUES (?)", [(r,) for r in rows])
    con.commit()
    con.close()
    a = hb.tool_call_audit(str(db), wt, home="$HOME")
    assert a == {"total": 6, "outside_worktree": 3, "library": 1}
    assert "total=6 outside_worktree=3 library=1" in hb.audit_line(a)
    assert hb.tool_call_audit(str(tmp_path / "missing.db"), wt) is None and hb.audit_line(None) == ""
