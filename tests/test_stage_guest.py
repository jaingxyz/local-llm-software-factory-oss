"""Tests: ops/vm/stage-guest.sh offline staging into the isolated VM (factory-102).

Fixtures only: a fake ``ps`` on PATH prints the tart process table and a fake
``tart`` (via FACTORY_TART) logs its argv and swallows stdin. No real VM,
network or pip is touched.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from factory import stage_guest as sg

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "ops" / "vm" / "stage-guest.sh"
FLAGS = "--net-fd=3 --no-clipboard --no-audio --no-usb-accessories --no-graphics"


def _fake_bin(tmp: Path, ps_lines: str) -> dict:
    bindir = tmp / "bin"
    bindir.mkdir()
    (tmp / "ps.out").write_text(ps_lines)
    ps = bindir / "ps"
    ps.write_text(f"#!/bin/sh\ncat '{tmp / 'ps.out'}'\n")
    log = tmp / "tart.log"
    tart = tmp / "tart.app" / "Contents" / "MacOS" / "tart"
    tart.parent.mkdir(parents=True)
    tart.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> '{log}'\n"
        "case \"$*\" in *'/bin/echo PING'*) echo PING ;; esac\n"
        f"if [ \"$2\" = -i ]; then n=$(ls '{tmp}' | grep -c '^stdin'); cat > '{tmp}/stdin.'$n; fi\n"
        "exit 0\n")
    for f in (ps, tart):
        f.chmod(0o755)
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", FACTORY_TART=str(tart),
               FACTORY_PYTHON=sys.executable, PYTHONDONTWRITEBYTECODE="1")
    return {"env": env, "log": log, "tart": str(tart)}


def _ps(tart: str, args: str, vm: str = "myvm") -> str:
    return f"/usr/bin/python3 offline_vm_headless.py\n{tart} run {args} {vm}\n"


def _run(fx: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SCRIPT), *args], env=fx["env"], capture_output=True,
                          text=True, timeout=120)


@pytest.fixture
def good(tmp_path: Path) -> dict:
    fx = _fake_bin(tmp_path, "")
    (tmp_path / "ps.out").write_text(_ps(fx["tart"], FLAGS))
    return fx


def test_script_parses() -> None:
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0


def test_dry_run_prints_bundle_and_tart_exec_plan(good: dict) -> None:
    r = _run(good, "--dry-run", "myvm")
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout
    assert "isolation ok, nothing executed" in out
    assert "bundle create -q '<staging>/repo.bundle' HEAD" in out
    assert f"{good['tart']} exec -i myvm /usr/bin/tar -xf - -C {sg.GUEST_DEST}" in out
    assert f"exec myvm {sg.GUEST_GIT} clone -q --no-checkout" in out
    assert "pip download" not in out and "pip install" not in out
    assert not good["log"].exists(), "dry-run must never call tart"


def test_dry_run_with_wheels_adds_wheelhouse_steps(good: dict) -> None:
    r = _run(good, "--dry-run", "myvm", "--wheels", "--guest-python-version", "3.13")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "pip download" in r.stdout and "--python-version 3.13" in r.stdout
    assert "--only-binary=:all:" in r.stdout
    assert f"{sg.GUEST_PY} -m pip install -q --no-index --find-links {sg.GUEST_DEST}/wheels" in r.stdout


@pytest.mark.parametrize("args, why", [
    (FLAGS + " --dir=home:/Users", "unexpected args --dir=home:/Users"),
    (FLAGS + " --vnc", "unexpected args --vnc"),
    ("--no-clipboard --no-audio --no-usb-accessories --no-graphics", "exactly one --net-fd"),
    ("--net-fd=3 --no-audio --no-usb-accessories --no-graphics", "missing --no-clipboard"),
    ("", "exactly one --net-fd"),  # plain `tart run` = NAT
])
@pytest.mark.parametrize("mode", ["--dry-run", "run"])
def test_refuses_vm_with_other_tart_args(tmp_path: Path, args: str, why: str, mode: str) -> None:
    fx = _fake_bin(tmp_path, "")
    (tmp_path / "ps.out").write_text(_ps(fx["tart"], args))
    r = _run(fx, mode, "myvm")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "REFUSED myvm" in r.stdout and why in r.stdout
    assert "[guest]" not in r.stdout and "[host]" not in r.stdout
    assert not fx["log"].exists()


def test_refuses_when_vm_not_running_or_doubled(tmp_path: Path) -> None:
    fx = _fake_bin(tmp_path, "")
    (tmp_path / "ps.out").write_text(_ps(fx["tart"], FLAGS, vm="other-vm"))
    r = _run(fx, "--dry-run", "myvm")
    assert r.returncode == 3 and "no running tart VM myvm" in r.stdout
    (tmp_path / "ps.out").write_text(_ps(fx["tart"], FLAGS) * 2)
    r = _run(fx, "--dry-run", "myvm")
    assert r.returncode == 3 and "2 tart run processes" in r.stdout


@pytest.mark.parametrize("args", [
    ["--dry-run"], ["stage", "myvm"], ["--dry-run", "bad;vm"],
    ["--dry-run", "myvm", "--dest", "/tmp/x"], ["--dry-run", "myvm", "--dest", f"{sg.GUEST_HOME}/../x"],
])
def test_usage_errors(good: dict, args: list) -> None:
    r = _run(good, *args)
    assert r.returncode == 2, r.stdout + r.stderr
    assert not good["log"].exists()


def test_run_pipes_bundle_over_tart_exec_stdin(tmp_path: Path) -> None:
    fx = _fake_bin(tmp_path, "")
    (tmp_path / "ps.out").write_text(_ps(fx["tart"], FLAGS))
    src = tmp_path / "src"
    src.mkdir()
    g = ["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    (src / "a.txt").write_text("hi\n")
    subprocess.run(g + ["add", "a.txt"], check=True)
    subprocess.run(g + ["commit", "-qm", "x"], check=True)
    sha = subprocess.run(g + ["rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()

    r = _run(fx, "run", "myvm", "--repo", str(src))
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"staged {sha[:12]} into myvm:{sg.GUEST_DEST}/repo" in r.stdout
    calls = fx["log"].read_text().splitlines()
    assert calls[0] == "exec myvm /bin/echo PING"
    assert all(c.startswith("exec ") for c in calls), "only tart exec may touch the VM"
    assert f"exec -i myvm /usr/bin/tar -xf - -C {sg.GUEST_DEST}" in calls
    assert f"exec myvm {sg.GUEST_GIT} -C {sg.GUEST_DEST}/repo checkout -q --detach {sha}" in calls
    stdins = sorted(tmp_path.glob("stdin.*"))
    assert len(stdins) == 1
    with tarfile.open(stdins[0]) as tf:
        assert tf.getnames() == ["repo.bundle"]
        data = tf.extractfile("repo.bundle").read()
    assert data.startswith(b"# v2 git bundle") or data.startswith(b"# v3 git bundle")


def test_run_refuses_when_guest_agent_not_ready(tmp_path: Path) -> None:
    fx = _fake_bin(tmp_path, "")
    (tmp_path / "ps.out").write_text(_ps(fx["tart"], FLAGS))
    Path(fx["tart"]).write_text(f"#!/bin/sh\necho \"$*\" >> '{fx['log']}'\nexit 1\n")
    r = _run(fx, "run", "myvm")
    assert r.returncode == 3 and "guest agent not ready" in r.stdout
    assert fx["log"].read_text().splitlines() == ["exec myvm /bin/echo PING"]
