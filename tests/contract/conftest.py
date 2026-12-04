"""Cell-runtime tests must not touch the live launchd domain.

``test_cell_runtime.py`` is the only module this guard wraps. Other contract
tests keep their own subprocess calls. The guard fails the test before any
real ``launchctl``, the real ``ops/setup/launchagents.sh``, or a write under
the login ``~/Library/LaunchAgents`` can run.
"""
from __future__ import annotations

import builtins
import io
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_REAL_HOME = Path(os.environ.get("HOME", str(Path.home())))
_REAL_LAUNCH_AGENTS = _REAL_HOME / "Library" / "LaunchAgents"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_REAL_SCRIPT = _REPO_ROOT / "ops" / "setup" / "launchagents.sh"

# A bare ``launchctl`` (or one in a system bin dir) is the real binary.
# Stubs such as ``tmp_path / "launchctl"`` stay allowed.
_REAL_LAUNCHCTL_RE = re.compile(
    r"(?:^|[\s\"'=])(?:/usr/bin/|/bin/|/usr/sbin/|/sbin/)?launchctl(?:\s|$)"
)
_SYSTEM_BIN_DIRS = ("/bin", "/usr/bin", "/usr/sbin", "/sbin")


def _command_parts(cmd) -> list[str]:
    if isinstance(cmd, (list, tuple)):
        return [os.fspath(part) for part in cmd]
    return [os.fspath(cmd)]


def _is_real_launchctl_token(part: str) -> bool:
    name = Path(part).name
    if name != "launchctl":
        return False
    if part == "launchctl":
        return True
    parent = str(Path(part).parent)
    return parent in _SYSTEM_BIN_DIRS


def _is_real_launchagents_script(part: str) -> bool:
    normalized = part.replace("\\", "/").strip("'\"")
    real = str(_REAL_SCRIPT)
    return (
        normalized == real
        or normalized.endswith("/ops/setup/launchagents.sh")
        or normalized.endswith("ops/setup/launchagents.sh")
    )


def _under_real_launchagents(path) -> bool:
    if path is None or isinstance(path, int):
        return False
    try:
        text = os.fspath(path)
    except TypeError:
        return False
    if not text:
        return False
    if "~/Library/LaunchAgents" in text:
        return True
    expanded = os.path.expanduser(text)
    candidate = Path(expanded)
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    try:
        candidate.resolve().relative_to(_REAL_LAUNCH_AGENTS.resolve())
        return True
    except (ValueError, OSError):
        try:
            candidate.relative_to(_REAL_LAUNCH_AGENTS)
            return True
        except ValueError:
            return False


def _refuse_live_launchd_command(cmd) -> None:
    parts = _command_parts(cmd)
    blob = " ".join(parts)
    if any(_is_real_launchctl_token(part) for part in parts) or _REAL_LAUNCHCTL_RE.search(blob):
        pytest.fail(f"cell runtime test invoked real launchctl: {blob}")
    if any(_is_real_launchagents_script(part) for part in parts):
        pytest.fail(
            "cell runtime test invoked real ops/setup/launchagents.sh: " + blob
        )
    if any(_under_real_launchagents(part) for part in parts) or _under_real_launchagents(blob):
        pytest.fail(f"cell runtime test touched ~/Library/LaunchAgents: {blob}")


def _writing_mode(mode) -> bool:
    if not isinstance(mode, str):
        return False
    return any(flag in mode for flag in ("w", "a", "x", "+"))


def _refuse_launchagents_write(path, mode) -> None:
    if _writing_mode(mode) and _under_real_launchagents(path):
        pytest.fail(
            "cell runtime test wrote ~/Library/LaunchAgents: "
            f"{os.fspath(path) if not isinstance(path, int) else path}"
        )


@pytest.fixture(autouse=True)
def forbid_live_launchd(request, monkeypatch):
    """Fail loudly if a cell-runtime test hits live launchd or LaunchAgents.

    Clears ``LAUNCH_AGENTS_SCRIPT`` so a developer shell cannot point the
    adapter at a real installer before the test sets its own stub. A test
    that still constructs ``LocalLaunchdRuntime`` and calls ``start()``
    without a stub trips this guard instead of running the installer.
    """
    node_path = getattr(request.node, "path", None)
    name = node_path.name if node_path is not None else ""
    if name != "test_cell_runtime.py":
        yield
        return

    monkeypatch.delenv("LAUNCH_AGENTS_SCRIPT", raising=False)
    monkeypatch.delenv("LAUNCHCTL", raising=False)
    monkeypatch.delenv("HERMES", raising=False)

    real_run = subprocess.run
    real_popen = subprocess.Popen
    real_call = subprocess.call
    real_check_call = subprocess.check_call
    real_check_output = subprocess.check_output
    real_system = os.system
    real_io_open = io.open
    real_os_open = os.open
    real_makedirs = os.makedirs
    real_replace = os.replace
    real_rename = os.rename
    real_copy = shutil.copy
    real_copy2 = shutil.copy2
    real_copyfile = shutil.copyfile

    def guarded_run(cmd, *args, **kwargs):
        _refuse_live_launchd_command(cmd)
        return real_run(cmd, *args, **kwargs)

    def guarded_popen(cmd, *args, **kwargs):
        _refuse_live_launchd_command(cmd)
        return real_popen(cmd, *args, **kwargs)

    def guarded_call(cmd, *args, **kwargs):
        _refuse_live_launchd_command(cmd)
        return real_call(cmd, *args, **kwargs)

    def guarded_check_call(cmd, *args, **kwargs):
        _refuse_live_launchd_command(cmd)
        return real_check_call(cmd, *args, **kwargs)

    def guarded_check_output(cmd, *args, **kwargs):
        _refuse_live_launchd_command(cmd)
        return real_check_output(cmd, *args, **kwargs)

    def guarded_system(cmd):
        _refuse_live_launchd_command(cmd)
        return real_system(cmd)

    def guarded_io_open(file, mode="r", *args, **kwargs):
        _refuse_launchagents_write(file, mode if isinstance(mode, str) else "r")
        return real_io_open(file, mode, *args, **kwargs)

    def guarded_os_open(path, flags, *args, **kwargs):
        writing = flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT)
        if writing:
            _refuse_launchagents_write(path, "w")
        return real_os_open(path, flags, *args, **kwargs)

    def _refuse_dest(path):
        if _under_real_launchagents(path):
            pytest.fail(
                "cell runtime test wrote ~/Library/LaunchAgents: "
                + os.fspath(path)
            )

    def guarded_makedirs(path, *args, **kwargs):
        _refuse_dest(path)
        return real_makedirs(path, *args, **kwargs)

    def guarded_replace(src, dst, *args, **kwargs):
        _refuse_dest(dst)
        return real_replace(src, dst, *args, **kwargs)

    def guarded_rename(src, dst, *args, **kwargs):
        _refuse_dest(dst)
        return real_rename(src, dst, *args, **kwargs)

    def guarded_copy(src, dst, *args, **kwargs):
        _refuse_dest(dst)
        return real_copy(src, dst, *args, **kwargs)

    def guarded_copy2(src, dst, *args, **kwargs):
        _refuse_dest(dst)
        return real_copy2(src, dst, *args, **kwargs)

    def guarded_copyfile(src, dst, *args, **kwargs):
        _refuse_dest(dst)
        return real_copyfile(src, dst, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded_run)
    monkeypatch.setattr(subprocess, "Popen", guarded_popen)
    monkeypatch.setattr(subprocess, "call", guarded_call)
    monkeypatch.setattr(subprocess, "check_call", guarded_check_call)
    monkeypatch.setattr(subprocess, "check_output", guarded_check_output)
    monkeypatch.setattr(os, "system", guarded_system)
    monkeypatch.setattr(io, "open", guarded_io_open)
    monkeypatch.setattr(builtins, "open", guarded_io_open)
    monkeypatch.setattr(os, "open", guarded_os_open)
    monkeypatch.setattr(os, "makedirs", guarded_makedirs)
    monkeypatch.setattr(os, "replace", guarded_replace)
    monkeypatch.setattr(os, "rename", guarded_rename)
    monkeypatch.setattr(shutil, "copy", guarded_copy)
    monkeypatch.setattr(shutil, "copy2", guarded_copy2)
    monkeypatch.setattr(shutil, "copyfile", guarded_copyfile)
    yield
