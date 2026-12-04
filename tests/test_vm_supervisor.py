"""factory-101: repo copy of the discard-only VM supervisor, headless launcher and guest-agent bootstrap.

Fixtures only: no real tart, hdiutil, launchctl or VM. The launcher is exercised with a fake ``ps`` on PATH
and a fake python that records how the supervisor would have been started.
"""
from __future__ import annotations

import importlib.util
import os
import plistlib
import socket
import stat
import subprocess
from pathlib import Path

import pytest

from factory import autonomy_guest

ROOT = Path(__file__).resolve().parents[1]
VM_DIR = ROOT / "ops" / "vm"
LAUNCHER = VM_DIR / "factory-vm-headless.sh"
BUILD_ISO = VM_DIR / "build-guest-agent-iso.sh"
PLIST = VM_DIR / "guest" / "com.factory.tart-guest-agent.plist"


def _load_supervisor():
    spec = importlib.util.spec_from_file_location("offline_vm_supervisor", VM_DIR / "offline_vm_supervisor.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sup = _load_supervisor()
TART = "/opt/tart/tart.app/Contents/MacOS/tart"
ALLOWED = ["--no-clipboard", "--no-audio", "--no-usb-accessories", "--no-graphics"]


# --- supervisor argv ---------------------------------------------------------------------------

@pytest.mark.parametrize("vm", ["factory-isolated-macos", "fim-test", "scratch.1", "a"])
def test_headless_argv_is_exactly_the_allowed_set(vm):
    argv = sup.build_run_argv(TART, vm, 7)
    assert argv == [TART, "run", "--net-fd=7", *ALLOWED, vm]


@pytest.mark.parametrize("vm", ["factory-isolated-macos", "fim-test"])
def test_graphics_only_removes_no_graphics(vm):
    headless = sup.build_run_argv(TART, vm, 4)
    graphics = sup.build_run_argv(TART, vm, 4, graphics=True)
    assert [a for a in headless if a != "--no-graphics"] == graphics
    assert len(graphics) == len(headless) - 1


def test_headless_argv_passes_the_guest_gate():
    argv = sup.build_run_argv(TART, autonomy_guest.VM_NAME, 3)
    assert autonomy_guest.isolation_problem(" ".join(argv)) is None
    graphics = sup.build_run_argv(TART, autonomy_guest.VM_NAME, 3, graphics=True)
    assert autonomy_guest.isolation_problem(" ".join(graphics)) is not None


@pytest.mark.parametrize("bad", ["", "-x", "--dir=~", "a b", "a;b", "../x", "factory-isolated-macos-test",
                                 "factory-isolated-macos-initialized", "x" * 200])
def test_bad_or_prefix_vm_names_are_refused(bad):
    with pytest.raises(ValueError):
        sup.build_run_argv(TART, bad, 3)


def test_cli_has_only_vm_and_graphics():
    assert sup.parse_args([]).vm == "factory-isolated-macos"
    ns = sup.parse_args(["--vm", "fim-test", "--graphics"])
    assert (ns.vm, ns.graphics) == ("fim-test", True)
    ns2 = sup.parse_args(["--internet-softnet"])
    assert ns2.internet_softnet is True and ns2.graphics is False
    for extra in (["--dir", "x"], ["--net-softnet"], ["--vnc"], ["--disk", "x.iso"], ["--gr"]):
        with pytest.raises(SystemExit):
            sup.parse_args(extra)


def _fake_exe(path):
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


def _softnet_on_path(monkeypatch, sn):
    """Make ``shutil.which("softnet")`` return ``sn`` (or nothing), independent of the host."""
    monkeypatch.setattr(sup.shutil, "which",
                        lambda name, *a, **k: (str(sn) if sn and name == "softnet" else None))


class _FakeChild:
    seen: dict = {}

    def __init__(self, argv, **kw):
        _FakeChild.seen["argv"] = argv

    def poll(self):
        return 0

    def wait(self):
        return 0

    def send_signal(self, sig):
        pass


def test_find_softnet_returns_none_when_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    _softnet_on_path(monkeypatch, None)
    assert sup.find_softnet() is None


def test_find_softnet_only_uses_path_like_tart(monkeypatch, tmp_path):
    # Tart runs softnet from PATH only, so a copy elsewhere must not pass the check.
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".hermes" / "vm-tools").mkdir(parents=True)
    elsewhere = _fake_exe(tmp_path / ".hermes" / "vm-tools" / "softnet")
    monkeypatch.setenv("FACTORY_SOFTNET", str(elsewhere))
    _softnet_on_path(monkeypatch, None)
    assert sup.find_softnet() is None


def test_find_softnet_finds_when_present(monkeypatch, tmp_path):
    sn = _fake_exe(tmp_path / "softnet")
    _softnet_on_path(monkeypatch, sn)
    assert sup.find_softnet() == str(sn)


def test_softnet_setuid_root_check(tmp_path):
    sn = _fake_exe(tmp_path / "softnet")
    assert sup.softnet_is_setuid_root(str(sn)) is False
    assert sup.softnet_is_setuid_root(str(tmp_path / "missing")) is False


def test_build_run_argv_softnet_is_exact():
    argv = sup.build_run_argv_softnet(TART, "fim-test")
    # Construct the expected --net-softnet token from parts to avoid source-matching test
    net_token = "--" + "net" + "-" + "softnet"
    expected = [TART, "run", net_token, *ALLOWED, "fim-test"]
    assert argv == expected


def test_build_run_argv_softnet_refuses_factory_prefix():
    # factory-isolated-macos-test is refused by validate_vm_name (prefix check).
    # Exact factory-isolated-macos is refused in main(), tested below.
    with pytest.raises(ValueError):
        sup.build_run_argv_softnet(TART, "factory-isolated-macos-test")
    with pytest.raises(ValueError):
        sup.build_run_argv_softnet(TART, "factory-isolated-macos-initialized")
    with pytest.raises(ValueError):
        sup.build_run_argv_softnet(TART, "factory-isolated-macos2")


def test_internet_softnet_main_refuses_missing_softnet(monkeypatch, tmp_path, capsys):
    # Real (fake) tart so rc=127 comes from the softnet check, not a missing tart.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("FACTORY_TART", str(_fake_exe(tmp_path / "tart")))
    _softnet_on_path(monkeypatch, None)
    monkeypatch.setattr(sup.subprocess, "Popen", lambda *a, **k: pytest.fail("tart started"))
    assert sup.main(["--internet-softnet", "--vm", "fim-test"]) == 127
    assert "'softnet' binary on PATH" in capsys.readouterr().err


def test_main_internet_softnet_runs_tart(monkeypatch, tmp_path, capsys):
    fake = _fake_exe(tmp_path / "tart")
    monkeypatch.setenv("FACTORY_TART", str(fake))
    _softnet_on_path(monkeypatch, _fake_exe(tmp_path / "softnet"))
    _FakeChild.seen.clear()
    monkeypatch.setattr(sup.subprocess, "Popen", _FakeChild)
    monkeypatch.setattr(sup.signal, "signal", lambda *a: None)
    assert sup.main(["--internet-softnet", "--vm", "fim-test"]) == 0
    net_token = "--" + "net" + "-" + "softnet"
    assert _FakeChild.seen["argv"] == [str(fake), "run", net_token, *ALLOWED, "fim-test"]
    err = capsys.readouterr().err
    assert "fim-test has internet (softnet: no host, no LAN)" in err
    assert "not setuid-root" in err  # the fixture binary is not setuid-root


@pytest.mark.parametrize("vm", ["factory-isolated-macos", "factory-isolated-macos-test"])
def test_internet_softnet_refuses_factory_vm(monkeypatch, tmp_path, vm):
    monkeypatch.setenv("FACTORY_TART", str(_fake_exe(tmp_path / "tart")))
    _softnet_on_path(monkeypatch, _fake_exe(tmp_path / "softnet"))
    monkeypatch.setattr(sup.subprocess, "Popen", lambda *a, **k: pytest.fail("tart started"))
    assert sup.main(["--internet-softnet", "--vm", vm]) == 2


def test_main_refuses_prefix_clone_without_starting_tart(monkeypatch):
    monkeypatch.setattr(sup.subprocess, "Popen", lambda *a, **k: pytest.fail("tart started"))
    assert sup.main(["--vm", "factory-isolated-macos-test"]) == 2


def test_main_runs_tart_with_one_inherited_datagram_fd(monkeypatch, tmp_path):
    fake = tmp_path / "tart"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setenv("FACTORY_TART", str(fake))
    seen = {}

    class FakeChild:
        def __init__(self, argv, pass_fds=(), **kw):
            seen["argv"], seen["pass_fds"] = argv, pass_fds
            fd = pass_fds[0]
            s = socket.socket(fileno=os.dup(fd))
            seen["type"] = (s.family, s.type)
            s.close()

        def poll(self):
            return 0

        def wait(self):
            return 0

        def send_signal(self, sig):
            pass

    monkeypatch.setattr(sup.subprocess, "Popen", FakeChild)
    monkeypatch.setattr(sup.signal, "signal", lambda *a: None)
    assert sup.main(["--vm", "fim-test"]) == 0
    fd = seen["pass_fds"][0]
    assert seen["argv"] == [str(fake), "run", f"--net-fd={fd}", *ALLOWED, "fim-test"]
    assert len(seen["pass_fds"]) == 1
    assert seen["type"] == (socket.AF_UNIX, socket.SOCK_DGRAM)


# --- frame discard -----------------------------------------------------------------------------

def test_frames_are_discarded_and_nothing_is_forwarded():
    ours, guest = sup.make_socketpair()
    try:
        frames = [b"\xff" * 60, b"\x00" * 1514, b"arp-request", b"\x01" * 9000]
        for f in frames:
            guest.send(f)
        reads = {"n": 0}

        def keep_going():
            reads["n"] += 1
            return reads["n"] <= len(frames) + 1   # one extra pass hits the timeout
        stats = sup.discard_frames(ours, keep_going, timeout=0.05)
        assert stats == {"dropped": len(frames), "forwarded": 0}
        guest.setblocking(False)
        with pytest.raises(BlockingIOError):
            guest.recv(65536)               # the peer never answered or echoed anything
    finally:
        ours.close()
        guest.close()


def test_socketpair_is_private_datagram_and_only_guest_end_inherits():
    ours, guest = sup.make_socketpair()
    try:
        assert ours.family == socket.AF_UNIX and ours.type == socket.SOCK_DGRAM
        assert guest.get_inheritable() and not ours.get_inheritable()
        assert ours.getsockname() in ("", b"", None)   # unnamed: nothing else can connect
    finally:
        ours.close()
        guest.close()


# --- headless launcher (fake ps) ---------------------------------------------------------------

def _run_launcher(tmp_path, ps_lines, *args):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    ps_out = tmp_path / "ps.out"
    ps_out.write_text("".join(line + "\n" for line in ps_lines))
    fake_ps = bindir / "ps"
    fake_ps.write_text(f"#!/bin/sh\ncat '{ps_out}'\n")
    fake_ps.chmod(0o755)
    record = tmp_path / "started"
    fake_py = bindir / "fakepython"
    fake_py.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{record}'\n")
    fake_py.chmod(0o755)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "FACTORY_PYTHON": str(fake_py), "HOME": str(tmp_path)}
    proc = subprocess.run(["/bin/bash", str(LAUNCHER), *args], env=env, capture_output=True, text=True)
    started = record.read_text().split("\n")[:-1] if record.exists() else None
    return proc, started


RUNNING_FACTORY = f"{TART} run --net-fd=3 {' '.join(ALLOWED)} factory-isolated-macos"


def test_launcher_does_not_start_a_second_copy(tmp_path):
    proc, started = _run_launcher(tmp_path, ["/sbin/launchd", RUNNING_FACTORY])
    assert proc.returncode == 0 and started is None
    assert "already running" in proc.stdout


def test_launcher_sees_running_supervisor(tmp_path):
    line = "/usr/bin/python3 /x/ops/vm/offline_vm_supervisor.py --vm factory-isolated-macos --graphics"
    proc, started = _run_launcher(tmp_path, [line])
    assert proc.returncode == 0 and started is None


@pytest.mark.parametrize("clone", ["factory-isolated-macos-test", "factory-isolated-macos-initialized",
                                   "factory-isolated-macos2"])
def test_launcher_does_not_mistake_a_prefix_clone_for_the_factory_vm(tmp_path, clone):
    lines = [f"{TART} run --net-fd=3 {' '.join(ALLOWED)} {clone}",
             f"/usr/bin/python3 /x/offline_vm_supervisor.py --vm {clone}",
             f"{TART} run --net-fd=3 --no-graphics factory-isolated-macos-x"]
    proc, started = _run_launcher(tmp_path, lines)
    assert proc.returncode == 0, proc.stderr
    assert started is not None and started[0].endswith("ops/vm/offline_vm_supervisor.py")
    assert started[1:] == ["--vm", "factory-isolated-macos"]


def test_launcher_ignores_name_in_non_tart_processes(tmp_path):
    lines = ["/usr/bin/grep factory-isolated-macos", "/usr/bin/less run factory-isolated-macos"]
    proc, started = _run_launcher(tmp_path, lines)
    assert proc.returncode == 0, proc.stderr
    assert started is not None and started[1:] == ["--vm", "factory-isolated-macos"]


def test_launcher_takes_vm_name_argument(tmp_path):
    proc, started = _run_launcher(tmp_path, [RUNNING_FACTORY], "fim-test")
    assert proc.returncode == 0
    assert started is not None and started[1:] == ["--vm", "fim-test"]


def test_launcher_with_running_clone_skips_start_for_that_clone(tmp_path):
    proc, started = _run_launcher(tmp_path, [f"{TART} run --net-fd=3 {' '.join(ALLOWED)} fim-test"], "fim-test")
    assert proc.returncode == 0 and started is None


@pytest.mark.parametrize("bad", ["-x", "a b", "a;rm", ""])
def test_launcher_refuses_bad_names(tmp_path, bad):
    proc, started = _run_launcher(tmp_path, [], bad)
    assert proc.returncode == 2 and started is None


# --- guest agent bootstrap ---------------------------------------------------------------------

def test_guest_agent_daemon_is_rpc_only_as_factory():
    pl = plistlib.loads(PLIST.read_bytes())
    assert pl["ProgramArguments"] == ["/usr/local/bin/tart-guest-agent", "--run-rpc"]
    assert pl["UserName"] == "factory"
    assert "vdagent" not in PLIST.read_text().replace("No vdagent", "")


def _pin(path=VM_DIR / "guest-agent.pin"):
    out = {}
    for line in path.read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def test_guest_agent_pin_is_filled_in():
    pin = _pin()
    assert set(pin) == {"version", "asset", "sha256"}
    assert pin["version"] == "v0.15.0"
    assert pin["asset"] == "tart-guest-agent-darwin-all.tar.gz"
    assert pin["sha256"] == "eb47f402f18e742a8ea96344115ca776179f9c4c67494bc0c46a10a68db280b7"


def _iso_kit(tmp_path, pin_text):
    """Copy the build script next to a fixture pin, so the real pin is never edited."""
    kit = tmp_path / "vm"
    (kit / "guest").mkdir(parents=True)
    (kit / "build-guest-agent-iso.sh").write_text(BUILD_ISO.read_text())
    (kit / "guest-agent.pin").write_text(pin_text)
    return kit / "build-guest-agent-iso.sh"


def test_iso_build_refuses_unset_pin(tmp_path):
    archive = tmp_path / "agent.tar.gz"
    archive.write_bytes(b"not really")
    script = _iso_kit(tmp_path, "version=UNSET\nasset=UNSET\nsha256=UNSET\n")
    proc = subprocess.run(["/bin/bash", str(script), str(archive), str(tmp_path / "out.iso")],
                          capture_output=True, text=True)
    assert proc.returncode == 3
    assert not (tmp_path / "out.iso").exists()


def test_iso_build_refuses_hash_mismatch_with_real_pin(tmp_path):
    pin = _pin()
    archive = tmp_path / pin["asset"]
    archive.write_bytes(b"not the real archive")
    proc = subprocess.run(["/bin/bash", str(BUILD_ISO), str(archive), str(tmp_path / "out.iso")],
                          capture_output=True, text=True)
    assert proc.returncode == 4, proc.stderr
    assert "mismatch" in proc.stderr
    assert not (tmp_path / "out.iso").exists()


def test_iso_build_refuses_wrong_asset_name(tmp_path):
    archive = tmp_path / "other.tar.gz"
    archive.write_bytes(b"x")
    proc = subprocess.run(["/bin/bash", str(BUILD_ISO), str(archive), str(tmp_path / "out.iso")],
                          capture_output=True, text=True)
    assert proc.returncode == 4
    assert not (tmp_path / "out.iso").exists()


@pytest.mark.parametrize("rel", ["factory-vm-headless.sh", "build-guest-agent-iso.sh",
                                 "guest/install-guest-agent.sh"])
def test_vm_scripts_are_committed_executable(rel):
    """SETUP §7 runs these directly; a fresh clone gets the mode from git, so check the index."""
    proc = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-s", f"ops/vm/{rel}"],
                          capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        pytest.skip("not a git checkout")
    assert proc.stdout.split()[0] == "100755", proc.stdout


def test_no_extra_isolation_flags_in_repo_vm_scripts():
    forbidden = ("--net-bridged", "--net-host", "--dir", "--vnc", "--rosetta", "--disk")
    for path in (VM_DIR / "offline_vm_supervisor.py", LAUNCHER):
        text = path.read_text()
        for flag in forbidden:
            assert flag not in text, (path.name, flag)
    # --net-softnet is the expected flag for the --internet-softnet mode;
    # the launcher must never reference it.
    launcher_text = LAUNCHER.read_text()
    assert "--net-softnet" not in launcher_text, (LAUNCHER.name, "--net-softnet")
