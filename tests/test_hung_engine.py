"""Hung build-engine watchdog (factory/runner/hung_engine.py). Fake engines, no network, no model."""
import json
import os
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

from factory.runner import hung_engine as he
from factory.runner.coder_fallback import classify_failure

ROOT = Path(__file__).resolve().parents[1]
CARD = "card-x"
RETRY = "Provider temporarily unavailable - retrying automatically in 60s (cycle 1/5)"
HOST_LINES = ("ok\n", "FACTORY HOST HOOK post_tool ok\n", "WARN class-P guard: sampler tick\n")
T0 = 1_000_000.0


@pytest.fixture
def jobs(tmp_path):
    d = tmp_path / "handoffs" / "jobs"
    d.mkdir(parents=True)
    return d


def _out(jobs, rnd=1, name="hermes"):
    return jobs / f"{CARD}.r{rnd}.{name}.out"


def _write(path, text, mtime):
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)
    os.utime(path, (mtime, mtime))


def _check(jobs, now, engine="hermes", rnd=1, wt="wt0", connected=True, minutes=None):
    return he.check(CARD, rnd, engine, str(jobs), now=now, minutes=minutes, wt_state=wt,
                    connected=connected, flags_path=str(jobs / "none.yaml"))


# --- detection -------------------------------------------------------------------------------

def test_retry_message_then_silence_is_hung_at_ten_minutes(jobs):
    out = _out(jobs)
    _write(out, "working on tests...\n" + RETRY + "\n", T0)
    # The endpoint looks connected (e.g. another client): the retry tail alone decides.
    assert not _check(jobs, T0 + 60, connected=True)["hung"]
    assert not _check(jobs, T0 + 9 * 60, connected=True)["hung"]
    res = _check(jobs, T0 + 10 * 60, connected=True)
    assert res["hung"] and "provider retry" in res["reason"]


def test_host_hook_lines_in_round_log_do_not_reset_timer(jobs):
    out = _out(jobs)
    log = jobs / f"{CARD}.r1.log"
    _write(out, RETRY + "\n", T0)
    _check(jobs, T0 + 60)
    for i in range(1, 11):
        _write(log, "".join(HOST_LINES), T0 + i * 60)  # the round log keeps growing
        res = _check(jobs, T0 + i * 60 + 30, connected=True)
    assert res["hung"], res


def test_slow_but_output_producing_engine_is_not_killed(jobs):
    out = _out(jobs)
    _write(out, "start\n", T0)
    for i in range(1, 13):  # an hour of 5-minute ticks, a little output each time
        _write(out, f"step {i}: still thinking\n", T0 + i * 300 - 10)
        res = _check(jobs, T0 + i * 300, connected=False)
        assert not res["hung"], (i, res)


def test_retry_line_while_engine_is_still_writing_is_not_hung(jobs):
    out = _out(jobs)
    _write(out, RETRY + "\n", T0)
    _check(jobs, T0 + 60)
    _write(out, "resumed: calling model\n", T0 + 5 * 60)
    assert not _check(jobs, T0 + 11 * 60, connected=True)["hung"]


def test_worktree_change_counts_as_progress(jobs):
    _write(_out(jobs), RETRY + "\n", T0)
    _check(jobs, T0 + 60, wt="a")
    assert not _check(jobs, T0 + 9 * 60, wt="b")["hung"]
    assert not _check(jobs, T0 + 15 * 60, wt="b")["hung"]
    assert _check(jobs, T0 + 19 * 60, wt="b")["hung"]


def test_local_engine_silent_without_endpoint_connection_is_hung(jobs):
    _write(_out(jobs), "tool: read file\n", T0)
    assert not _check(jobs, T0 + 11 * 60, connected=True)["hung"]
    assert not _check(jobs, T0 + 12 * 60, connected=None)["hung"]  # cannot observe => no kill
    res = _check(jobs, T0 + 13 * 60, connected=False)
    assert res["hung"] and "no connection" in res["reason"]


def test_cloud_engine_without_retry_line_keeps_long_threshold(jobs):
    _write(_out(jobs, name="agy"), "thinking\n", T0)
    assert not _check(jobs, T0 + 40 * 60, engine="agy", connected=False)["hung"]


def test_disabled_by_zero_minutes(jobs, tmp_path):
    _write(_out(jobs), RETRY + "\n", T0)
    flags = tmp_path / "f.yaml"
    flags.write_text("hung_engine_minutes: 0\n")
    assert he.hung_minutes(str(flags)) == 0
    assert not he.check(CARD, 1, "hermes", str(jobs), now=T0 + 3600, wt_state="x",
                        flags_path=str(flags))["hung"]


@pytest.mark.parametrize("text,want", [("", 10.0), ("hung_engine_minutes: 3\n", 3.0),
                                       ("hung_engine_minutes: soon\n", 10.0),
                                       ("hung_engine_minutes: off\n", 0.0)])
def test_hung_minutes_config(tmp_path, text, want):
    f = tmp_path / "f.yaml"
    f.write_text(text)
    assert he.hung_minutes(str(f)) == want


def test_repo_flag_default_is_ten():
    assert he.hung_minutes(str(ROOT / "config" / "factory-flags.yaml")) == 10


def test_endpoint_connected_parses_lsof():
    hdr = "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
    srv = "python 10 u 5u IPv4 0x1 0t0 TCP 127.0.0.1:8000->127.0.0.1:50000 (ESTABLISHED)\n"
    cli = "hermes 11 u 6u IPv4 0x2 0t0 TCP 127.0.0.1:50000->127.0.0.1:8000 (ESTABLISHED)\n"

    def fake(out, rc=0):
        return lambda cmd: subprocess.CompletedProcess(cmd, rc, out, "")
    assert he.endpoint_connected(8000, fake(hdr + srv + cli)) is True
    assert he.endpoint_connected(8000, fake(hdr + srv)) is False
    assert he.endpoint_connected(8000, fake("", 1)) is False

    def missing(cmd):
        raise FileNotFoundError("lsof")
    assert he.endpoint_connected(8000, missing) is None


# --- stop -------------------------------------------------------------------------------------

def test_stop_tree_terms_then_kills_after_grace():
    ps = "100 1\n200 100\n300 200\n400 100\n500 100\n"
    runner = lambda cmd: subprocess.CompletedProcess(cmd, 0, ps, "")
    sent, alive = [], {200, 300, 400}

    def kill(pid, sig):
        sent.append((pid, sig))
        if sig == signal.SIGTERM and pid != 300:
            alive.discard(pid)
        if sig == signal.SIGKILL:
            alive.discard(pid)
    res = he.stop_tree(100, exclude=[500], grace=3, runner=runner, kill=kill,
                       alive=lambda p: p in alive, sleep=lambda s: None)
    assert sorted(res["termed"]) == [200, 300, 400]
    assert res["killed"] == [300]
    assert all(p != 500 and p != 100 for p, _ in sent)


def test_stop_tree_real_processes(tmp_path):
    script = "(trap '' TERM; sleep 60) & sleep 60 & wait"
    if not he._children_map(he._run):
        pytest.skip("ps is not readable here (engine sandbox)")
    parent = subprocess.Popen(["bash", "-c", f"trap '' TERM; {script}"])
    try:
        time.sleep(0.5)
        kids = he.descendants(parent.pid)
        assert kids
        res = he.stop_tree(parent.pid, grace=2)
        time.sleep(0.2)
        assert res["killed"], res  # the TERM-ignoring child needed KILL
        for k in kids:
            assert not he._alive(k) or _zombie(k)
    finally:
        parent.kill()
        parent.wait()


def _zombie(pid):
    cp = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return cp.stdout.strip().startswith("Z") or not cp.stdout.strip()


# --- recover ----------------------------------------------------------------------------------

@pytest.fixture
def handoffs(jobs):
    h = jobs.parent
    (h / "tasks").mkdir()
    (h / "tasks" / f"{CARD}.md").write_text(f"# {CARD}\nRound cap: 3\n")
    (h / "inbox" / "state").mkdir(parents=True)
    return h


def _fake_checkin(tmp_path, monkeypatch):
    """A check-in script that calls `curl`, with a fake curl on PATH that records each call."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "curl.calls"
    curl = bindir / "curl"
    curl.write_text(f"#!/bin/sh\necho \"$@\" >> '{calls}'\n")
    script = bindir / "grokbot-checkin.sh"
    script.write_text("#!/bin/sh\ncurl -s --data-urlencode \"status=$1\" --data-urlencode \"summary=$2\" "
                      "https://example.invalid/checkin\n")
    for p in (curl, script):
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setenv("FACTORY_CHECKIN_SCRIPT", str(script))
    return calls


def _requests(h):
    d = h / "requests"
    return sorted(d.glob("*.yaml")) if d.is_dir() else []


def test_first_hang_requests_one_same_engine_retry(handoffs, jobs, tmp_path, monkeypatch):
    calls = _fake_checkin(tmp_path, monkeypatch)
    act = he.recover(CARD, 1, "hermes", str(jobs), str(handoffs / "tasks"), reason="x", now=T0)
    assert act == "retry"
    reqs = _requests(handoffs)
    assert len(reqs) == 1
    body = reqs[0].read_text()
    assert "action: fix_round" in body and "round: 2" in body and "engine: hermes" in body
    assert not (handoffs / "tasks" / f"{CARD}.hold").exists()
    assert not calls.exists()
    # Idempotent: the same hung round is not retried twice.
    assert he.recover(CARD, 1, "hermes", str(jobs), str(handoffs / "tasks"), now=T0 + 5) == "skip"
    assert len(_requests(handoffs)) == 1


def test_second_hang_holds_card_and_pings_once(handoffs, jobs, tmp_path, monkeypatch):
    calls = _fake_checkin(tmp_path, monkeypatch)
    tasks = str(handoffs / "tasks")
    assert he.recover(CARD, 1, "hermes", str(jobs), tasks, now=T0) == "retry"
    # The retry (r2) also hangs, even after more than an hour.
    assert he.recover(CARD, 2, "hermes", str(jobs), tasks, now=T0 + 2 * 3600) == "hold"
    assert (handoffs / "tasks" / f"{CARD}.hold").exists()
    assert len(_requests(handoffs)) == 1  # no second retry
    lines = calls.read_text().splitlines()
    assert len(lines) == 1 and "status=stalled" in lines[0]
    assert he.recover(CARD, 2, "hermes", str(jobs), tasks, now=T0 + 2 * 3600 + 60) == "skip"
    assert len(calls.read_text().splitlines()) == 1


def test_at_most_one_retry_per_card_per_hour(handoffs, jobs, tmp_path, monkeypatch):
    _fake_checkin(tmp_path, monkeypatch)
    tasks = str(handoffs / "tasks")
    assert he.recover(CARD, 1, "hermes", str(jobs), tasks, now=T0) == "retry"
    assert he.recover(CARD, 5, "hermes", str(jobs), tasks, now=T0 + 600) == "hold"


def test_retry_allowed_again_after_an_hour_for_an_unrelated_round(handoffs, jobs, tmp_path, monkeypatch):
    _fake_checkin(tmp_path, monkeypatch)
    tasks = str(handoffs / "tasks")
    assert he.recover(CARD, 1, "hermes", str(jobs), tasks, now=T0) == "retry"
    assert he.recover(CARD, 4, "hermes", str(jobs), tasks, now=T0 + 3601) == "retry"


def test_hung_status_does_not_trigger_coder_fallback():
    assert classify_failure("aborted hung-engine engine=hermes: engine silent 10m") is None
    assert classify_failure("aborted stalled") == "stalled"


# --- CLI and job wiring -----------------------------------------------------------------------

def test_cli_check_exit_code(jobs, tmp_path):
    flags = tmp_path / "f.yaml"
    flags.write_text("hung_engine_minutes: 10\n")
    out = _out(jobs)
    old = time.time() - 20 * 60
    _write(out, RETRY + "\n", old)
    args = ["check", "--card", CARD, "--round", "1", "--engine", "hermes", "--jobs-dir", str(jobs),
            "--flags-path", str(flags)]
    assert he.main(args) == he.HUNG_EXIT
    assert he.main(["check", "--card", "../x", "--round", "1", "--jobs-dir", str(jobs)]) == 0


def test_job_script_wires_hung_check():
    sh = (ROOT / "ops" / "hermes" / "factory-job.sh").read_text()
    assert "factory.runner.hung_engine check" in sh
    assert "factory.runner.hung_engine stop" in sh
    assert "factory.runner.hung_engine recover" in sh
    assert 'echo "aborted hung-engine engine=$engine' in sh
    subprocess.run(["bash", "-n", str(ROOT / "ops" / "hermes" / "factory-job.sh")], check=True)


def _job_lines(prefix, n=1):
    lines = (ROOT / "ops" / "hermes" / "factory-job.sh").read_text().splitlines()
    i = next(i for i, l in enumerate(lines) if l.startswith(prefix))
    return "\n".join(lines[i:i + n])


@pytest.mark.parametrize("erc", [143, 0])
def test_job_keeps_hung_status_and_skips_fallback_after_watchdog_stop(tmp_path, erc):
    """Real mark_engine_exit + fin + traps: the watchdog marks the round hung, stops the engine, TERMs the
    job a moment later. The job must not overwrite the status nor run the empty-round/fallback path."""
    st = tmp_path / "c.r1.status"
    hung = "aborted hung-engine engine=hermes: last engine line is a provider retry message (10m)"
    st.write_text(hung + "\n")
    marks = tmp_path / "marks"
    script = "\n".join([
        f'engine=hermes round=1 card=c log=/dev/null S="{tmp_path / "c.r1"}" M="{marks}"',
        'rep(){ echo "rep $*" >> "$M"; }; oom_check(){ :; }; kanban(){ :; }; telemetry_write(){ :; }',
        'selftune_health(){ :; }; coder_fallback(){ echo "fallback status=$(cat "$S.status")" >> "$M"; }',
        _job_lines('ERX=""; mark_engine_exit'),
        _job_lines("fin(){", 2),
        "trap 'rc=$?; trap - EXIT; fin $rc exit' EXIT",
        "trap 'trap - EXIT; fin 143 \"killed by signal\"; pkill -TERM -P $$; exit 143' TERM INT HUP",
        'ME=$$; ( sleep 1; kill -TERM $ME; exit 5 ) & WD=$!',
        f'erc={erc}; echo "ENGINE EXIT $erc"; mark_engine_exit "$erc"',
        'echo "failed empty round engine=$engine rc=$erc" > "$S.status"; echo "EMPTY ROUND reached" >> "$M"',
    ])
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 143, r.stderr
    assert st.read_text().strip() == hung
    text = marks.read_text() if marks.exists() else ""
    assert "EMPTY ROUND reached" not in text
    assert "rep failed" not in text
    # fin hands the hung status to coder_fallback, whose classifier skips it (no fallback round)
    fb = [l for l in text.splitlines() if l.startswith("fallback status=")]
    assert all(classify_failure(l.split("=", 1)[1]) is None for l in fb)
