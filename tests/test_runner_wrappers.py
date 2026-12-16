"""factory-63: detached fj-*.sh wrappers, status reaper, memgate defer, runtime round-cap gate, install.sh guards.

Offline only: tmp HOME, fake ps / hermes / launchctl / vm_stat / memory_pressure / factory-job.sh.
The detach tests start real (short-lived) processes to prove the round leaves the cron's process group.
"""
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from factory.runner import wrappers

REPO = Path(__file__).resolve().parent.parent
OPS = REPO / "ops" / "hermes"
JOB_SH = OPS / "factory-job.sh"
NEW_ROUND_SH = OPS / "new-round.sh"
INSTALL_SH = REPO / "ops" / "install.sh"
CAP = OPS / "factory-runtime-cap.py"


def _exe(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


def _wait_for(pred, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


# --- one wrapper format everywhere ------------------------------------------------------

def test_python_wrapper_text():
    w = wrappers.wrapper_text("factory-9-x", "claude", 3, reviewer="claude")
    lines = w.splitlines()
    assert lines[0] == "#!/bin/bash" and lines[1].startswith("# factory-63 detached round")
    assert lines[2] == "export FACTORY_REVIEWER=claude"  # factory-boot-recover.sh reads this back
    # factory-64: FACTORY_WORKTREE exported for per-card scope enforcement.
    assert lines[3] == 'export FACTORY_WORKTREE="$HOME/code/factory-wt/factory-9-x"'
    assert lines[4] == ('exec "$HOME/.hermes/bin/factory-detach.sh" fj-factory-9-x-claude-r3 /bin/bash '
                        '"$HOME/.hermes/bin/factory-run-round.sh" factory-9-x claude 3')
    # never inline "factory-job.sh " on the cron command line (factory-wait-for-idle-then / reaper match it)
    assert "factory-job.sh" not in w
    assert "export FACTORY_REVIEWER" not in wrappers.wrapper_text("c", "strands", 2)


def test_factory_job_fix_round_wrapper_matches_python(tmp_path):
    lines = JOB_SH.read_text().splitlines()
    i = next(i for i, l in enumerate(lines) if "factory-63 detached wrapper" in l)
    w = tmp_path / "w.sh"
    script = f'rv=claude card=factory-9-x ne=strands nr=3 w="{w}"\n' + lines[i + 1] + "\n"
    subprocess.run(["bash", "-c", script], check=True)
    assert w.read_text() == wrappers.wrapper_text("factory-9-x", "strands", 3, reviewer="claude")
    assert os.access(w, os.X_OK)


def test_new_round_wrapper_matches_python(tmp_path):
    home = tmp_path / "home"
    (home / ".hermes" / "handoffs" / "tasks").mkdir(parents=True)
    (home / ".hermes" / "handoffs" / "tasks" / "factory-9-x.md").write_text("# x\nRound cap: 3.\n")
    _exe(tmp_path / "bin" / "hermes", "#!/bin/bash\nexit 0\n")
    env = dict(os.environ, HOME=str(home), PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    r = subprocess.run(["bash", str(NEW_ROUND_SH), "factory-9-x", "agy", "2", "--reviewer", "claude"],
                       env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    w = home / ".hermes" / "scripts" / "fj-factory-9-x-agy-r2.sh"
    assert w.read_text() == wrappers.wrapper_text("factory-9-x", "agy", 2, reviewer="claude", mode="build")


def test_new_round_refuses_round_over_cap(tmp_path):
    home = tmp_path / "home"
    (home / ".hermes" / "handoffs" / "tasks").mkdir(parents=True)
    (home / ".hermes" / "handoffs" / "tasks" / "factory-9-x.md").write_text("# x\nRound cap: 2.\n")
    _exe(tmp_path / "bin" / "hermes", f'#!/bin/bash\necho "$*" >> "{tmp_path}/h.log"\n')
    env = dict(os.environ, HOME=str(home), PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    r = subprocess.run(["bash", str(NEW_ROUND_SH), "factory-9-x", "claude", "3"], env=env, capture_output=True, text=True)
    assert r.returncode == 2 and "round cap gate" in r.stderr
    assert not (home / ".hermes" / "scripts").exists()
    assert not (tmp_path / "h.log").exists()


# --- detach: the round leaves the cron's session -----------------------------------------

@pytest.fixture
def detached_home(tmp_path):
    """tmp HOME with the repo's factory-detach.sh / factory-run-round.sh installed and a fake factory-job.sh."""
    home = tmp_path / "home"
    b = home / ".hermes" / "bin"
    b.mkdir(parents=True)
    for n in ("factory-detach.sh", "factory-run-round.sh"):
        _exe(b / n, (OPS / n).read_text())
    _exe(home / ".hermes" / "config" / "factory-stall.env", "JOB_LIMIT=3480\nFACTORY_STALL_MINUTES=50\n")
    # factory-detach.sh puts $HOME/.local/bin ahead of /usr/bin; pin python3 to this interpreter so a
    # non-working /usr/bin/python3 (the no-CLT xcode-select stub in the guest VM) is never picked.
    _exe(home / ".local" / "bin" / "python3", f'#!/bin/bash\nexec "{sys.executable}" "$@"\n')
    fake_job = _exe(tmp_path / "fake-factory-job.sh",
                    "#!/bin/bash\n"
                    f'out="{tmp_path}/job.out"\n'
                    'sleep "${FAKE_JOB_SLEEP:-0}"\n'
                    'python3 -c "import os; print(os.getsid(0))" > "$out.sid"\n'
                    'echo "args=$* reviewer=$FACTORY_REVIEWER job_limit=$JOB_LIMIT stall=$FACTORY_STALL_MINUTES" > "$out"\n')
    env = dict(os.environ, HOME=str(home), FACTORY_JOB_SH=str(fake_job))
    for k in ("FACTORY_REVIEWER", "JOB_LIMIT", "FACTORY_STALL_MINUTES"):  # the outer factory round may set these
        env.pop(k, None)
    return home, env, tmp_path / "job.out"


def test_wrapper_returns_fast_and_round_survives_cron_kill(detached_home):
    home, env, out = detached_home
    w = wrappers.write_wrapper(str(home / ".hermes" / "scripts"), "factory-9-x", "claude", 2, reviewer="claude")
    env["FAKE_JOB_SLEEP"] = "1.5"
    t0 = time.time()
    # Like the Hermes cron runner: own process group, killed as a whole once the script returns/times out.
    p = subprocess.Popen(["bash", w], env=env, start_new_session=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    so, _ = p.communicate(timeout=10)
    assert p.returncode == 0, so
    assert time.time() - t0 < 1.5, "cron script must not wait for the round"
    assert "factory-detach: fj-factory-9-x-claude-r2 pid=" in so
    try:
        os.killpg(p.pid, signal.SIGKILL)  # Hermes kills the cron script's whole tree
    except ProcessLookupError:
        pass
    assert _wait_for(out.exists), "detached round was killed with the cron tree"
    assert out.read_text().strip() == "args=factory-9-x claude 2 reviewer=claude job_limit=3480 stall=50"
    sid = int(Path(str(out) + ".sid").read_text())
    assert sid not in (p.pid, os.getsid(0))  # neither the cron script's session nor ours
    jobs = home / ".hermes" / "handoffs" / "jobs"
    assert (jobs / "fj-factory-9-x-claude-r2.pid").exists()
    assert "factory-detach: starting fj-factory-9-x-claude-r2" in (jobs / "fj-factory-9-x-claude-r2.detached.log").read_text()


def test_detach_refuses_second_live_copy(detached_home, tmp_path):
    home, env, out = detached_home
    det = str(home / ".hermes" / "bin" / "factory-detach.sh")
    # A live pid counts only if its command line is a factory job, so run an fj-dup.sh wrapper.
    # A fake ps first on PATH ($HOME/.local/bin) reports that command line, since ps may not see
    # other processes inside a sandbox.
    wrapper = home / "fj-dup.sh"
    wrapper.write_text("#!/bin/bash\nsleep 3\ntrue\n")
    wrapper.chmod(0o755)
    fb = home / ".local" / "bin"
    fb.mkdir(parents=True, exist_ok=True)
    (fb / "ps").write_text(f'#!/bin/bash\necho "/bin/bash {wrapper}"\n')
    (fb / "ps").chmod(0o755)
    r1 = subprocess.run([det, "fj-dup", str(wrapper)], env=env, capture_output=True, text=True, timeout=10)
    assert r1.returncode == 0
    pidf = home / ".hermes" / "handoffs" / "jobs" / "fj-dup.pid"
    assert _wait_for(lambda: pidf.exists() and pidf.read_text().strip())
    r2 = subprocess.run([det, "fj-dup", str(wrapper)], env=env, capture_output=True, text=True, timeout=10)
    assert "already running" in r2.stdout
    os.kill(int(pidf.read_text()), signal.SIGTERM)


def test_detach_rejects_bad_name(detached_home):
    home, env, _ = detached_home
    r = subprocess.run([str(home / ".hermes" / "bin" / "factory-detach.sh"), "../x", "true"], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 2


def test_run_round_without_stall_env(detached_home):
    home, env, out = detached_home
    (home / ".hermes" / "config" / "factory-stall.env").unlink()
    subprocess.run(["bash", str(home / ".hermes" / "bin" / "factory-run-round.sh"), "c", "strands", "4"],
                   env=env, check=True, timeout=10)
    assert out.read_text().strip() == "args=c strands 4 reviewer= job_limit= stall="


# --- status reaper -----------------------------------------------------------------------

def _reaper_env(tmp_path, ps_lines):
    home = tmp_path / "home"
    jobs = home / ".hermes" / "handoffs" / "jobs"
    jobs.mkdir(parents=True)
    _exe(home / ".hermes" / "bin" / "factory-report.sh", f'#!/bin/bash\necho "$*" >> "{tmp_path}/rep.log"\n')
    ps = _exe(tmp_path / "fakeps", "#!/bin/bash\ncat <<'EOF'\n" + "\n".join(ps_lines) + "\nEOF\n")
    return home, jobs, dict(os.environ, HOME=str(home), REAPER_PS=str(ps))


def _status(jobs, name, text, age):
    f = jobs / f"{name}.status"
    f.write_text(text + "\n")
    t = time.time() - age
    os.utime(f, (t, t))
    return f


def test_reaper_marks_only_orphans(tmp_path):
    home, jobs, env = _reaper_env(tmp_path, [
        "/bin/bash $HOME/.hermes/scripts/factory-job.sh factory-live claude 2",
        "/bin/bash $HOME/.hermes/bin/factory-wait-for-idle-then.sh p -- /x/factory-job.sh factory-waiting claude 1",
    ])
    orphan = _status(jobs, "factory-orphan.r1", "running", 600)
    eng = _status(jobs, "factory-eng.r3", "failed engine=strands rc=1", 600)
    live = _status(jobs, "factory-live.r2", "running", 600)
    waiting = _status(jobs, "factory-waiting.r1", "running", 600)  # only a wait wrapper: still an orphan
    young = _status(jobs, "factory-young.r1", "running", 30)
    ancient = _status(jobs, "factory-ancient.r1", "running", 4 * 86400)
    done = _status(jobs, "factory-done.r1", "done engine=claude tests=0 verdict=APPROVE", 600)
    r = subprocess.run(["bash", str(OPS / "factory-status-reaper.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    for f in (orphan, eng, waiting):
        assert f.read_text().startswith("aborted orphaned (no factory-job process; last_status=")
        assert len(list(jobs.glob(f.name + ".bak-before-reap-*"))) == 1
    for f, want in ((live, "running"), (young, "running"), (ancient, "running"),
                    (done, "done engine=claude tests=0 verdict=APPROVE")):
        assert f.read_text().strip() == want
    reps = (tmp_path / "rep.log").read_text().splitlines()
    assert sorted(l.split()[0] for l in reps) == ["factory-eng", "factory-orphan", "factory-waiting"]
    assert all(" needs-action " in l for l in reps)
    # idempotent: nothing left to reap
    r = subprocess.run(["bash", str(OPS / "factory-status-reaper.sh")], env=env, capture_output=True, text=True)
    assert r.stdout == "" and len((tmp_path / "rep.log").read_text().splitlines()) == 3


def test_reaper_fails_closed_without_process_list(tmp_path):
    home, jobs, env = _reaper_env(tmp_path, [])
    env["REAPER_PS"] = "false"
    f = _status(jobs, "factory-orphan.r1", "running", 600)
    r = subprocess.run(["bash", str(OPS / "factory-status-reaper.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and f.read_text() == "running\n"


# --- memgate -----------------------------------------------------------------------------

def _mem_env(tmp_path, free_pages, pct):
    b = tmp_path / "bin"
    _exe(b / "vm_stat", "#!/bin/bash\ncat <<'EOF'\n"
         "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
         f"Pages free:                               {free_pages}.\n"
         "Pages inactive:                                0.\nPages speculative:                             0.\nEOF\n")
    _exe(b / "memory_pressure", f"#!/bin/bash\necho 'System-wide memory free percentage: {pct}%'\n")
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return dict(os.environ, HOME=str(home), PATH=f"{b}:{os.environ['PATH']}"), home


GB = 65536  # 16 KiB pages per GiB


@pytest.mark.parametrize("engine,gb,pct,ok", [
    ("strands", 8, 20, False),   # local: needs 12 GB or 25 %
    ("hermes", 13, 5, True),
    ("strands", 2, 30, True),
    ("claude", 8, 5, True),      # cloud: needs 6 GB or 12 %
    ("agy", 4, 10, False),
    ("claude", 4, 12, True),
])
def test_memgate_thresholds(tmp_path, engine, gb, pct, ok):
    env, _ = _mem_env(tmp_path, gb * GB, pct)
    r = subprocess.run(["bash", str(OPS / "factory-memgate.sh"), engine], env=env, capture_output=True, text=True)
    assert (r.returncode == 0) is ok, r.stdout


def test_memgate_disabled_file(tmp_path):
    env, home = _mem_env(tmp_path, 0, 0)
    (home / ".hermes").mkdir()
    (home / ".hermes" / "memgate.disabled").write_text("")
    r = subprocess.run(["bash", str(OPS / "factory-memgate.sh"), "strands"], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "disabled" in r.stdout


def _memgate_block(tmp_path, gate_rc):
    """Run factory-job.sh's memgate block with a fake gate; returns (rc, status text, rep log)."""
    lines = JOB_SH.read_text().splitlines()
    a = next(i for i, l in enumerate(lines) if l.startswith('MEMGATE="$HOME/.hermes/bin/factory-memgate.sh"'))
    b = next(i for i, l in enumerate(lines) if l.rstrip().endswith("# memgate-end"))
    home = tmp_path / "home"
    _exe(home / ".hermes" / "bin" / "factory-memgate.sh", f'#!/bin/bash\necho "gate $1" >> "{tmp_path}/gate.log"\nexit {gate_rc}\n')
    script = (f'card=c engine=strands round=2 S="{tmp_path}/c.r2"\n'
              f'rep(){{ echo "$*" >> "{tmp_path}/rep.log"; }}\n'
              + "\n".join(lines[a:b + 1]) + '\necho running > "$S.status"\n')
    env = dict(os.environ, HOME=str(home), MEMGATE_TRIES="3", MEMGATE_SLEEP="0")
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    rep = (tmp_path / "rep.log").read_text() if (tmp_path / "rep.log").exists() else ""
    return r.returncode, (tmp_path / "c.r2.status").read_text(), rep, (tmp_path / "gate.log").read_text()


def test_job_memgate_defers_round_when_low(tmp_path):
    rc, st, rep, gate = _memgate_block(tmp_path, 1)
    assert rc == 0 and st == "deferred: low memory\n"
    assert rep.strip() == "needs-action r2 engine=strands deferred: low memory (not started; requeue when memory frees)"
    assert gate.splitlines() == ["gate strands"] * 3


def test_job_memgate_passes_when_memory_ok(tmp_path):
    rc, st, rep, gate = _memgate_block(tmp_path, 0)
    assert rc == 0 and st == "running\n" and rep == "" and gate == "gate strands\n"


def test_job_memgate_order():
    """The defer happens before the round is marked running (status readers never see a waiting round as running)."""
    t = JOB_SH.read_text()
    assert t.index('MEMGATE="$HOME/.hermes/bin/factory-memgate.sh"') < t.index('echo running > "$S.status"')
    assert t.index("# memgate-end") < t.index("trap 'rc=$?; trap - EXIT; fin $rc exit' EXIT")


# --- runtime round-cap gate --------------------------------------------------------------

def _cap(tmp_path, text, rnd):
    t = tmp_path / "card.md"
    if text is not None:
        t.write_text(text)
    return subprocess.run([sys.executable, str(CAP), str(t), str(rnd)], capture_output=True, text=True).returncode


@pytest.mark.parametrize("text,rnd,ok", [
    ("# c\nData class: O. Round cap: 3. Auto-merge.\n", 3, True),
    ("# c\nData class: O. Round cap: 3. Auto-merge.\n", 4, False),
    ("# c\nData class: O.\n## Scope\nx\n", 4, True),                 # no cap => repo default 4
    ("# c\nData class: O.\n## Scope\nx\n", 5, False),
    ("# c\nRound cap: 2.\n## Notes\nRound cap: 9.\n", 2, True),       # only the header is policy
    ("# c\nRound cap: 2.\n## Notes\nRound cap: 9.\n", 3, False),
    ("# c\nRound cap: 2. Round cap: 5.\n", 2, False),                # ambiguous
    ("# c\nRound cap: three.\n", 1, False),                          # malformed
    ("# c\nRound cap: 3\n", 1, False),                               # malformed (no terminating dot)
    (None, 1, False),                                                # missing task file
    ("# c\nRound cap: 3.\n", 0, False),
    ("# c\nRound cap: 3.\n", "x", False),
    ("# c\nRound cap: 7. Plan round cap: 7.\n", 7, True),   # Plan round cap ignored
    ("# c\nPlan round cap: 7.\n", 4, True),                 # only Plan line => DEFAULT_CAP
    ("# c\nRound cap: 7. Plan round cap: 7.\n", 8, False),
    ("# c\nRound cap: 7.\nPlan round cap: 7.\n", 7, True),
    ("# c\nPlan round cap: 7.\nRound cap: 7.\n", 7, True),
    ("# c\nRound cap: 7.\nRound cap: 8.\n", 7, False),     # two real lines still refused
    ("# c\nRound cap: 7.\nPlan round cap: 7.\nRound cap: 8.\n", 7, False),
])
def test_runtime_cap(tmp_path, text, rnd, ok):
    assert (_cap(tmp_path, text, rnd) == 0) is ok


def _job_cap_gate_fragment():
    """The entry-gate lines of factory-job.sh, from the card-name check to the refusal line."""
    lines = JOB_SH.read_text().splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith('if ! [[ "$card" =~'))
    end = next(i for i, l in enumerate(lines) if "round cap gate refused" in l)
    assert start < end <= start + 3
    return "\n".join(lines[start:end + 1])


@pytest.mark.parametrize("header,rnd,ok", [
    ("Round cap: 3. Plan round cap: 2.\n", 3, True),    # Plan cap 2 is not the round cap
    ("Round cap: 2. Plan round cap: 9.\n", 3, False),   # real cap 2 wins over Plan cap 9
    ("Plan round cap: 9.\nRound cap: 5.\n", 5, True),
    ("Plan round cap: 9.\n", 5, False),                 # only Plan line => default 4
])
def test_job_cap_gate_reads_only_real_round_cap(tmp_path, header, rnd, ok):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "factory-9-x.md").write_text("# x\n" + header)
    script = (f'card=factory-9-x round={rnd} PY="{sys.executable}" T="{tasks}"\n'
              f'_job_dir="{OPS}"\nset -- \n'
              + _job_cap_gate_fragment().replace('$(dirname "${BASH_SOURCE[0]}")', '$_job_dir')
              + "\necho GATE-OK\n")
    r = subprocess.run(["bash", "-c", script], env=dict(os.environ, HOME=str(tmp_path / "home")),
                       capture_output=True, text=True, timeout=30)
    assert "gate=missing" not in r.stderr
    assert ("GATE-OK" in r.stdout) is ok, (r.stdout, r.stderr)
    if not ok:
        assert r.returncode == 2 and "round cap gate refused factory-9-x" in r.stderr


def test_job_has_no_raw_round_cap_reader():
    """factory-job.sh reads the card's round cap only through factory-runtime-cap.py (which skips
    "Plan round cap:"); any grep/sed/awk of "Round cap" in the script must exclude the Plan line."""
    for l in JOB_SH.read_text().splitlines():
        code = l.split("#", 1)[0] if l.lstrip().startswith("#") else l
        if re.search(r"\b(grep|sed|awk)\b", code) and re.search(r"[Rr]ound cap", code):
            assert re.search(r"\^Round cap|plan round cap|Plan round cap", code, re.I), l


def test_self_install_map_includes_runtime_cap():
    data = json.loads((OPS / "installed-components.json").read_text())
    entries = [c for c in data["components"] if c.get("src") == "ops/hermes/factory-runtime-cap.py"]
    assert len(entries) == 1 and entries[0]["dest"] == "bin/factory-runtime-cap.py"
    assert not entries[0].get("manual")
    # factory-job.sh falls back to the installed copy of the gate
    assert '"$HOME/.hermes/bin/factory-runtime-cap.py"' in JOB_SH.read_text()


def test_job_entry_gate_refuses_before_side_effects(tmp_path):
    home = tmp_path / "home"
    (home / ".hermes" / "handoffs" / "tasks").mkdir(parents=True)
    (home / ".hermes" / "handoffs" / "tasks" / "factory-9-x.md").write_text("# x\nRound cap: 2.\n")
    env = dict(os.environ, HOME=str(home), FACTORY_PYTHON=sys.executable)
    r = subprocess.run(["bash", str(JOB_SH), "factory-9-x", "claude", "3"], env=env, capture_output=True, text=True,
                       timeout=30)
    assert r.returncode == 2 and "round cap gate refused factory-9-x r3" in r.stderr
    assert not (home / ".hermes" / "handoffs" / "jobs").exists()
    assert not (home / "code").exists()
    r = subprocess.run(["bash", str(JOB_SH), "bad/card", "claude", "1"], env=env, capture_output=True, text=True)
    assert r.returncode == 2 and not (home / ".hermes" / "handoffs" / "jobs").exists()


# --- install.sh --------------------------------------------------------------------------

def _install_env(tmp_path, cron_list=""):
    home = tmp_path / "home"
    _exe(home / ".hermes" / "hermes-agent" / "venv" / "bin" / "hermes",
         "#!/bin/bash\n"
         '[ "$1" = "--version" ] && { echo "hermes CLI v0.23.5"; exit 0; }\n'
         f'echo "$*" >> "{tmp_path}/h.log"\n'
         f'[ "$1 $2" = "cron list" ] && cat "{tmp_path}/cron.txt"\nexit 0\n')
    (tmp_path / "cron.txt").write_text(cron_list)
    _exe(tmp_path / "bin" / "brew", "#!/bin/sh\nexit 0\n")
    lc = _exe(tmp_path / "launchctl", "#!/bin/bash\n[ \"$1\" = print ] && exit 113\nexit 0\n")
    eps = tmp_path / "model-endpoints.yaml"
    eps.write_text("endpoints:\n  chotu-local:\n    base_url: http://127.0.0.1:8001/v1\n    model: qwen3-small-4bit\n")
    env = dict(os.environ, HOME=str(home), PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}", LAUNCHCTL=str(lc),
               MODEL_ENDPOINTS=str(eps), PY=sys.executable, FACTORY_PYTHON=sys.executable)
    env.pop("HERMES_BIN", None)
    return home, env


def _install(env, *args):
    r = subprocess.run(["bash", str(INSTALL_SH), *args], env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_install_places_new_scripts_and_reaper_cron(tmp_path):
    home, env = _install_env(tmp_path)
    out = _install(env)
    h = home / ".hermes"
    for p in ("bin/factory-detach.sh", "bin/factory-run-round.sh", "bin/factory-review-merge-gate.sh",
              "bin/factory-memgate.sh", "bin/factory-runtime-cap.py", "scripts/factory-status-reaper.sh"):
        assert (h / p).read_bytes() == (OPS / Path(p).name).read_bytes(), p
        assert os.access(h / p, os.X_OK)
    assert "Reaper cron: created factory-status-reaper every 5m" in out
    creates = [l for l in (tmp_path / "h.log").read_text().splitlines() if l.startswith("cron create")]
    assert "cron create 5m --name factory-status-reaper --no-agent --script factory-status-reaper.sh --deliver local" in creates
    # opt-ins default to skip
    assert "com.example.rapidmlx-chotu: SKIPPED — opt-in" in out
    assert not (home / "Library" / "LaunchAgents" / "com.example.rapidmlx-chotu.plist").exists()
    assert "Hermes context cap: skipped (opt-in: --with-hermes-context-cap)" in out
    assert not (h / "config.yaml").exists()
    # idempotent: second run creates no second reaper cron and reports nothing held
    (tmp_path / "cron.txt").write_text("abc [active]\n  Name:      factory-status-reaper\n")
    out2 = _install(env)
    assert "Reaper cron: factory-status-reaper already exists" in out2 and "HELD" not in out2
    assert len([l for l in (tmp_path / "h.log").read_text().splitlines() if "factory-status-reaper" in l
                and l.startswith("cron create")]) == 1


def test_install_with_chotu_opt_in(tmp_path):
    home, env = _install_env(tmp_path)
    out = _install(env, "--dry-run", "--with-chotu-launchagent")
    assert "com.example.rapidmlx-chotu: would create" in out
    out = _install(env, "--dry-run")
    assert "com.example.rapidmlx-chotu: SKIPPED — opt-in" in out


def test_install_holds_newer_host_file_unless_forced(tmp_path):
    home, env = _install_env(tmp_path)
    _install(env)
    detach = home / ".hermes" / "bin" / "factory-detach.sh"
    detach.write_text("#!/bin/bash\n# host hotfix\n")
    dry = _install(env, "--dry-run")
    assert f"HELD: {detach} is newer than the repo copy" in dry and "-# host hotfix" in dry
    out = _install(env)
    assert f"HELD: {detach} is newer than the repo copy" in out
    assert "+# host hotfix" not in out and "-# host hotfix" in out  # diff host -> repo
    assert "WARNING: 1 host file(s) newer than the repo copy were left in place" in out
    assert detach.read_text() == "#!/bin/bash\n# host hotfix\n"
    backups = list((home / "factory-backups").glob("*-install"))
    assert any((b / "bin" / "factory-detach.sh").exists() for b in backups)
    out = _install(env, "--force-host-overwrite")
    assert "overwrote newer host copy" in out
    assert detach.read_bytes() == (OPS / "factory-detach.sh").read_bytes()


def test_install_host_file_without_manifest_uses_age(tmp_path):
    """A host copy that predates install.sh's manifest: older than the repo copy => replaced, newer => held."""
    home, env = _install_env(tmp_path)
    b = home / ".hermes" / "bin"
    old, new = b / "factory-memgate.sh", b / "factory-review-merge-gate.sh"
    for f in (old, new):
        _exe(f, "#!/bin/bash\n# pre-repo host copy\n")
    os.utime(old, (1_000_000_000, 1_000_000_000))  # 2001: older than any repo commit
    future = time.time() + 86400
    os.utime(new, (future, future))
    out = _install(env)
    assert old.read_bytes() == (OPS / "factory-memgate.sh").read_bytes()
    assert f"HELD: {new}" in out and new.read_text() == "#!/bin/bash\n# pre-repo host copy\n"


def test_install_rejects_unknown_option(tmp_path):
    home, env = _install_env(tmp_path)
    r = subprocess.run(["bash", str(INSTALL_SH), "--bogus"], env=env, capture_output=True, text=True)
    assert r.returncode == 2 and "Unknown option" in r.stderr
