"""Tests: on-demand VM start / idle stop (factory-127). Fakes only, no real VM or tart."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from factory import autonomy_guest as ag
from factory import vm_ondemand as v
from factory.autonomy_guest import GuestResult

REPO = Path(__file__).resolve().parent.parent
TART = "/fake/tart"
GOOD_PS = ("/fake/tart run --net-fd=3 --no-clipboard --no-audio --no-usb-accessories "
           "--no-graphics factory-isolated-macos\n")
LAUNCHER_PS = "/bin/bash $HOME/.hermes/bin/factory-vm-headless.sh\n"


class FakeRunner:
    """ps answers come from a list (last one repeats); tart exec echo PING answers ping_rc."""

    def __init__(self, ps_outputs=None, ping_rc=0, tart_state="stopped", exec_rc=0):
        self.ps_outputs = list(ps_outputs or [""])
        self.ping_rc = ping_rc
        self.tart_state = tart_state
        self.exec_rc = exec_rc
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[:2] == ["ps", "-axww"]:
            out = self.ps_outputs.pop(0) if len(self.ps_outputs) > 1 else self.ps_outputs[0]
            return subprocess.CompletedProcess(argv, 0, out, "")
        if argv[1:2] == ["get"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"State": self.tart_state}), "")
        if argv[1:2] == ["exec"] and "/bin/echo" in argv:
            return subprocess.CompletedProcess(argv, self.ping_rc, "PING\n" if self.ping_rc == 0 else "", "")
        if argv[1:2] == ["exec"]:
            return subprocess.CompletedProcess(argv, self.exec_rc, "", "sudo: a password is required\n" if self.exec_rc else "")
        return subprocess.CompletedProcess(argv, 0, "", "")


class FakeProc:
    def __init__(self, rc=None):
        self.rc = rc

    def poll(self):
        return self.rc


class FakePopen:
    def __init__(self, rc=None):
        self.calls = []
        self.rc = rc

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        return FakeProc(self.rc)


@pytest.fixture
def env(tmp_path):
    script = tmp_path / "factory-vm-headless.sh"
    script.write_text("#!/bin/bash\nexit 0\n")
    return {"lease_path_override": str(tmp_path / "jobs" / "vm-ondemand.lease"),
            "log": str(tmp_path / "logs" / "headless.log"), "script": str(script),
            "sleep": lambda s: None}


def _ensure(runner, popen, env, wait_s=5, **kw):
    return v.ensure_up("card-x", tart=TART, runner=runner, popen=popen, wait_s=wait_s,
                       poll_s=0.01, **env, **kw)


def _holders(env):
    return v.read_lease(env["lease_path_override"])["holders"]


# --- ensure-up -------------------------------------------------------------

def test_stopped_vm_launches_once_and_holds_lease(env):
    runner = FakeRunner(["", "", GOOD_PS])
    popen = FakePopen()
    res = _ensure(runner, popen, env)
    assert res.ok, res.reason
    assert len(popen.calls) == 1
    assert "card-x" in _holders(env)


def test_launch_uses_existing_headless_script_only(env):
    """Isolation unchanged: only `/bin/bash <headless script>`; no tart flags, detached, no stdin."""
    runner = FakeRunner(["", GOOD_PS])
    popen = FakePopen()
    _ensure(runner, popen, env)
    argv, kw = popen.calls[0]
    assert argv == ["/bin/bash", env["script"]]
    assert kw["start_new_session"] is True and kw["stdin"] == subprocess.DEVNULL
    assert not any(a.startswith("--") for a in argv)
    for c in runner.calls:  # no tart run / net / share flags issued from here
        assert "run" not in c[1:2]
        assert not any(x in " ".join(c) for x in ("--net-", "--dir", "softnet", "--vnc"))


def test_running_vm_no_launch(env):
    runner = FakeRunner([GOOD_PS])
    popen = FakePopen()
    res = _ensure(runner, popen, env)
    assert res.ok and popen.calls == []
    assert "card-x" in _holders(env)


def test_launcher_already_running_is_not_started_twice(env):
    runner = FakeRunner([LAUNCHER_PS, LAUNCHER_PS, GOOD_PS])
    popen = FakePopen()
    res = _ensure(runner, popen, env)
    assert res.ok and popen.calls == []


def test_launch_timeout_blocked_with_reason_and_lease_released(env):
    runner = FakeRunner([""])  # never comes up
    popen = FakePopen()
    t = iter(range(0, 10_000))
    res = _ensure(runner, popen, env, wait_s=3, clock=lambda: next(t))
    assert res.state == "blocked"
    assert "did not become ready within 3s" in res.reason
    assert len(popen.calls) == 1
    assert _holders(env) == {}


def test_ping_never_answers_blocks(env):
    runner = FakeRunner(["", GOOD_PS], ping_rc=1)
    t = iter(range(0, 10_000))
    res = _ensure(runner, FakePopen(), env, wait_s=3, clock=lambda: next(t))
    assert res.state == "blocked" and "guest agent not ready" in res.reason


def test_launcher_exits_early_blocks(env):
    runner = FakeRunner([""])
    res = _ensure(runner, FakePopen(rc=1), env)
    assert res.state == "blocked" and "launcher exited rc=1" in res.reason
    assert _holders(env) == {}


def test_isolation_failure_blocks_without_launch(env):
    runner = FakeRunner(["/fake/tart run --net-fd=3 factory-isolated-macos\n"])
    popen = FakePopen()
    res = _ensure(runner, popen, env)
    assert res.state == "blocked" and "isolation" in res.reason
    assert popen.calls == [] and _holders(env) == {}


def test_bad_isolation_after_start_blocks(env):
    bad = "/fake/tart run --net-fd=3 --net-softnet --no-clipboard --no-audio --no-usb-accessories --no-graphics factory-isolated-macos\n"
    runner = FakeRunner(["", bad])
    res = _ensure(runner, FakePopen(), env)
    assert res.state == "blocked" and "unexpected args --net-softnet" in res.reason


def test_tart_says_running_without_process_blocks(env):
    runner = FakeRunner([""], tart_state="running")
    popen = FakePopen()
    res = _ensure(runner, popen, env)
    assert res.state == "blocked" and popen.calls == []


def test_missing_launcher_script_blocks(env):
    env = dict(env, script=env["script"] + ".missing")
    res = _ensure(FakeRunner([""]), FakePopen(), env)
    assert res.state == "blocked" and "launcher not found" in res.reason


def test_no_tart_blocks(env, monkeypatch):
    monkeypatch.setattr(ag, "find_tart", lambda env=None: None)
    res = v.ensure_up("c", runner=FakeRunner(), popen=FakePopen(), lease_path_override=env["lease_path_override"])
    assert res.state == "blocked" and "tart not found" in res.reason


def test_launch_headless_closes_parent_log_handle(tmp_path):
    seen = {}

    def popen(argv, **kw):
        seen["f"] = kw["stdout"]
        return FakeProc()

    v.launch_headless(str(tmp_path / "s.sh"), log=str(tmp_path / "l" / "x.log"), popen=popen)
    assert seen["f"].closed


# --- leases ----------------------------------------------------------------

def test_concurrent_leases_are_per_card(tmp_path):
    p = str(tmp_path / "lease")
    v.acquire_lease("a", p)
    v.acquire_lease("b", p)
    v.release_lease("a", p)
    assert set(v.read_lease(p)["holders"]) == {"b"}


def test_stale_and_dead_leases_are_ignored(tmp_path):
    p = str(tmp_path / "lease")
    now = 10_000_000.0
    v.acquire_lease("old", p, now=now - v.LEASE_STALE_S - 1, pid=1)
    v.acquire_lease("dead", p, now=now - 60, pid=999999)
    v.acquire_lease("live", p, now=now - 60, pid=1)
    live, stale = v.live_holders(v.read_lease(p), now=now, alive=lambda pid: pid == 1)
    assert list(live) == ["live"] and sorted(stale) == ["dead", "old"]


# --- idle-stop -------------------------------------------------------------

def _idle(tmp_path, runner, **kw):
    kw.setdefault("lease_path_override", str(tmp_path / "lease"))
    kw.setdefault("now", 10_000_000.0)
    return v.idle_stop(flag_on=True, tart=TART, runner=runner, **kw)


def test_idle_stop_flag_off_does_nothing():
    runner = FakeRunner([GOOD_PS])
    out = v.idle_stop(flag_on=False, tart=TART, runner=runner)
    assert out["state"] == "skip" and runner.calls == []


def test_idle_stop_flag_read_from_yaml_defaults_off(monkeypatch, tmp_path):
    import factory.flags as flags
    (tmp_path / "f.yaml").write_text("vm_idle_stop: off\n")
    monkeypatch.setattr(flags, "FLAGS_PATH", str(tmp_path / "f.yaml"))
    runner = FakeRunner([GOOD_PS])
    assert v.idle_stop(tart=TART, runner=runner)["state"] == "skip" and runner.calls == []


def test_repo_flag_is_off():
    from factory.flags import get_flag
    assert get_flag("vm_idle_stop", path=str(REPO / "config" / "factory-flags.yaml")) == "off"


def test_idle_stop_default_is_report_only_and_never_forces(tmp_path):
    runner = FakeRunner([GOOD_PS])
    out = _idle(tmp_path, runner)
    assert out["state"] == "report-only"
    assert out["reason"].startswith("idle; clean stop unavailable:")
    # Only the ps probe ran: no tart stop/delete, no kill/launchctl.
    assert runner.calls == [["ps", "-axww", "-o", "command="]]


def test_guest_sudo_shutdown_never_forces_and_reports_failure(tmp_path):
    runner = FakeRunner([GOOD_PS], exec_rc=1)
    out = _idle(tmp_path, runner, clean_stop=v.guest_sudo_shutdown)
    assert out["state"] == "report-only" and "clean stop unavailable" in out["reason"]
    exec_calls = [c for c in runner.calls if c[1:2] == ["exec"]]
    assert exec_calls == [[TART, "exec", ag.VM_NAME, "/usr/bin/sudo", "-n", "/sbin/shutdown", "-h", "now"]]
    for c in runner.calls:
        assert c[1:2] not in (["stop"], ["delete"])
        assert not any(t in c for t in ("kill", "pkill", "killall", "launchctl", "-9", "-KILL", "-INT", "-USR2"))


def test_guest_sudo_shutdown_success(tmp_path):
    out = _idle(tmp_path, FakeRunner([GOOD_PS]), clean_stop=v.guest_sudo_shutdown)
    assert out["state"] == "stop-requested"


def test_module_source_has_no_forced_stop_paths():
    src = (REPO / "factory" / "vm_ondemand.py").read_text()
    for bad in ('"stop"', "'stop'", '"delete"', "os.kill(int(pid), 9", "signal.SIG", "launchctl", "killpg", ".terminate(", "proc.kill(", "SIGKILL)", "SIGINT)"):
        assert bad not in src, bad
    import re
    kills = re.findall(r"os\.kill\(([^)\n]*\)?[^)\n]*)\)", src)
    assert kills and all(k.replace(" ", "").endswith(",0") for k in kills), kills  # existence probe only


def test_lease_prevents_idle_stop(tmp_path):
    p = str(tmp_path / "lease")
    v.acquire_lease("card-y", p, now=10_000_000.0 - 3600)
    called = []
    out = _idle(tmp_path, FakeRunner([GOOD_PS]), lease_path_override=p,
                clean_stop=lambda *a, **k: called.append(1) or (True, "x"))
    assert out["state"] == "skip" and "card-y" in out["reason"] and called == []


def test_recent_use_prevents_idle_stop(tmp_path):
    p = str(tmp_path / "lease")
    v.acquire_lease("c", p, now=10_000_000.0 - 300)
    v.release_lease("c", p, now=10_000_000.0 - 300)
    out = _idle(tmp_path, FakeRunner([GOOD_PS]), lease_path_override=p,
                clean_stop=lambda *a, **k: (True, "x"))
    assert out["state"] == "skip" and "min ago" in out["reason"]


def test_active_guest_exec_prevents_idle_stop(tmp_path):
    ps = GOOD_PS + "/fake/tart exec -i factory-isolated-macos /Users/factory/.venvs/factory/bin/python -I -c x\n"
    out = _idle(tmp_path, FakeRunner([ps]), clean_stop=lambda *a, **k: (True, "x"))
    assert out["state"] == "skip" and "guest phase active" in out["reason"]


def test_idle_stop_skips_when_vm_down(tmp_path):
    out = _idle(tmp_path, FakeRunner([""]), clean_stop=lambda *a, **k: (True, "x"))
    assert out == {"state": "skip", "reason": "VM not running"}


def test_stale_lease_does_not_block_idle_stop(tmp_path):
    p = str(tmp_path / "lease")
    v.acquire_lease("crashed", p, now=1.0)
    out = _idle(tmp_path, FakeRunner([GOOD_PS]), lease_path_override=p, alive=lambda pid: False)
    assert out["state"] == "report-only" and out["stale"] == ["crashed"]


# --- gate wiring -----------------------------------------------------------

def _git_runner(paths=""):
    return lambda *a, **k: subprocess.CompletedProcess(a[0], 0, paths, "")


def test_gate_irrelevant_never_starts_vm(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not start VM")
    monkeypatch.setattr(v, "ensure_up", boom)
    res = ag.gate(card="c", worktree="/wt", base="b", runner=_git_runner("README.md\n"))
    assert res.state == "skip"


def test_gate_host_red_never_starts_vm(monkeypatch):
    monkeypatch.setattr(v, "ensure_up", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no")))
    res = ag.gate(card="c", worktree="/wt", base="b", card_text="Guest suite: required",
                  host_rc=1, runner=_git_runner())
    assert res.state == "blocked" and "host suite red" in res.reason


def test_gate_default_wiring_ensures_then_suite_then_releases(monkeypatch):
    events = []
    monkeypatch.setattr(v, "ensure_up", lambda card, **k: events.append(("ensure", card)) or GuestResult("pass", "up"))
    monkeypatch.setattr(v, "release_lease", lambda card, *a, **k: events.append(("release", card)))

    def fake_suite(wt, card, runner):
        events.append(("suite", card))
        return GuestResult("pass", "suite ok")

    res = ag.gate(card="c", worktree="/wt", base="b", card_text="Guest suite: required",
                  runner=_git_runner(), ensure=lambda: v.ensure_up("c"), release=lambda: v.release_lease("c"),
                  suite=fake_suite)
    assert res.state == "pass"
    assert events == [("ensure", "c"), ("suite", "c"), ("release", "c")]


def test_gate_real_suite_uses_vm_ondemand(monkeypatch):
    """With the real suite, gate() calls vm_ondemand.ensure_up and release_lease by default."""
    events = []
    monkeypatch.setattr(v, "ensure_up", lambda card, **k: events.append("ensure") or GuestResult("blocked", "VM did not become ready within 480s: x"))
    monkeypatch.setattr(v, "release_lease", lambda card, *a, **k: events.append("release"))
    res = ag.gate(card="c", worktree="/wt", base="b", card_text="Guest suite: required", runner=_git_runner())
    assert res.state == "blocked"
    assert "on-demand VM not ready: VM did not become ready" in res.reason
    assert events == ["ensure"]  # ensure_up releases its own lease on failure; suite never ran


def test_gate_suite_exception_still_releases():
    events = []

    def suite(wt, card, runner):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        ag.gate(card="c", worktree="/wt", base="b", card_text="Guest suite: required", runner=_git_runner(),
                suite=suite, ensure=lambda: GuestResult("pass", "up"), release=lambda: events.append("release"))
    assert events == ["release"]


def test_gate_ensure_exception_blocks():
    def ensure():
        raise OSError("nope")

    res = ag.gate(card="c", worktree="/wt", base="b", card_text="Guest suite: required", runner=_git_runner(),
                  suite=lambda *a, **k: (_ for _ in ()).throw(AssertionError("suite must not run")),
                  ensure=ensure)
    assert res.state == "blocked" and "nope" in res.reason
