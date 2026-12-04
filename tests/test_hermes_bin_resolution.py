"""factory-116: Hermes CLI resolution (ops/lib/hermes_find.sh) and its use by ops/install.sh,
ops/hermes/factory-boot-recover.sh and factory/runner/stall_escalate.py. Fake HOME + fake hermes only."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FIND_SH = REPO / "ops" / "lib" / "hermes_find.sh"
INSTALL_SH = REPO / "ops" / "install.sh"
SYS_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"

VENV = ".hermes/hermes-agent/venv/bin/hermes"          # older upstream layout (reference host)
AGENT_BIN = ".hermes/hermes-agent/.hermes/bin/hermes"  # upstream v0.23.5
LOCAL_BIN = ".local/bin/hermes"                        # upstream v0.23.5 launcher
LAYOUTS = [VENV, AGENT_BIN, LOCAL_BIN]


def _exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)
    return path


def _hermes(path: Path, version_ok: bool = True) -> Path:
    ver = "echo 'Hermes Agent v0.23.5'; exit 0" if version_ok else "exit 3"
    return _exe(path, f'#!/bin/sh\n[ "$1" = --version ] && {{ {ver}; }}\nexit 0\n')


def _resolve(home: Path, path: str = SYS_PATH, hermes_bin: str | None = None):
    env = {"HOME": str(home), "PATH": path}
    if hermes_bin is not None:
        env["HERMES_BIN"] = hermes_bin
    return subprocess.run(["/bin/bash", "-c", f'. "{FIND_SH}" && resolve_hermes_bin'],
                          env=env, capture_output=True, text=True)


def _no_host_hermes():
    # install.sh appends /opt/homebrew/bin to PATH; a host Hermes there would defeat "not found" tests.
    if os.access("/opt/homebrew/bin/hermes", os.X_OK) or any(
            os.access(os.path.join(d, "hermes"), os.X_OK) for d in SYS_PATH.split(":")):
        pytest.skip("a hermes binary is installed in a system/homebrew bin dir")


# --- resolver --------------------------------------------------------------------------------------

@pytest.mark.parametrize("layout", LAYOUTS)
def test_each_layout_resolves(tmp_path, layout):
    h = _hermes(tmp_path / layout)
    r = _resolve(tmp_path)
    assert r.returncode == 0 and r.stdout.strip() == str(h)


def test_search_order(tmp_path):
    hs = [_hermes(tmp_path / layout) for layout in LAYOUTS]
    for expected in hs:
        assert _resolve(tmp_path).stdout.strip() == str(expected)
        expected.unlink()


def test_path_lookup_last(tmp_path):
    h = _hermes(tmp_path / "pathbin" / "hermes")
    r = _resolve(tmp_path / "home", path=f"{h.parent}:{SYS_PATH}")
    assert r.returncode == 0 and r.stdout.strip() == str(h)


def test_hermes_bin_override_wins(tmp_path):
    _hermes(tmp_path / VENV)
    custom = _hermes(tmp_path / "custom" / "hermes")
    r = _resolve(tmp_path, hermes_bin=str(custom))
    assert r.stdout.strip() == str(custom)


def test_broken_override_falls_through(tmp_path):
    h = _hermes(tmp_path / LOCAL_BIN)
    r = _resolve(tmp_path, hermes_bin=str(tmp_path / "missing"))
    assert r.stdout.strip() == str(h)


def test_non_executable_and_failing_version_are_skipped(tmp_path):
    _hermes(tmp_path / VENV).chmod(0o644)
    _hermes(tmp_path / AGENT_BIN, version_ok=False)
    (tmp_path / LOCAL_BIN).mkdir(parents=True)  # a directory, not a file
    r = _resolve(tmp_path)
    assert r.returncode == 1 and r.stdout == ""


def test_none_found(tmp_path):
    _no_host_hermes()
    r = _resolve(tmp_path)
    assert r.returncode == 1 and r.stdout == ""


# --- install.sh ------------------------------------------------------------------------------------

def _install(home: Path, *args, hermes_bin: str | None = None):
    fake = home.parent / "fakebin"  # a no-op brew ahead of /opt/homebrew/bin (install.sh appends it)
    _exe(fake / "brew", "#!/bin/sh\nexit 0\n")
    env = {"HOME": str(home), "PATH": f"{fake}:{SYS_PATH}", "FACTORY_PYTHON": sys.executable}
    if hermes_bin is not None:
        env["HERMES_BIN"] = hermes_bin
    return subprocess.run(["/bin/bash", str(INSTALL_SH), *args], env=env, capture_output=True, text=True)


@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_install_fails_without_hermes(tmp_path, dry):
    _no_host_hermes()
    home = tmp_path / "home"
    home.mkdir()
    r = _install(home, *dry)
    assert r.returncode != 0
    assert "Hermes CLI not found" in r.stderr
    assert str(home / AGENT_BIN) in r.stderr and str(home / LOCAL_BIN) in r.stderr
    assert "Complete" not in r.stdout
    assert not (home / ".hermes").exists() and not (home / "factory-backups").exists()


@pytest.mark.parametrize("layout", LAYOUTS)
def test_dry_run_prints_resolved_path(tmp_path, layout):
    home = tmp_path / "home"
    h = _hermes(home / layout)
    r = _install(home, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert f"Hermes CLI: {h}" in r.stdout
    assert "hermes not found" not in r.stdout
    assert f"{h} cron create 5m --name factory-status-reaper" in r.stdout


def test_dry_run_reports_broken_override(tmp_path):
    home = tmp_path / "home"
    h = _hermes(home / LOCAL_BIN)
    r = _install(home, "--dry-run", hermes_bin=str(tmp_path / "nope"))
    assert r.returncode == 0
    assert f"Hermes CLI: {h}" in r.stdout
    assert "is not a working Hermes CLI" in r.stderr


def test_install_installs_resolver_lib(tmp_path):
    home = tmp_path / "home"
    _hermes(home / LOCAL_BIN)
    r = _install(home)
    assert r.returncode == 0, r.stderr
    assert (home / ".hermes" / "lib" / "hermes_find.sh").read_bytes() == FIND_SH.read_bytes()


# --- factory-boot-recover.sh -----------------------------------------------------------------------

def test_boot_recover_uses_resolver(tmp_path):
    """The installed copy (~/.hermes/bin) finds ~/.hermes/lib/hermes_find.sh and the v0.23.5 layout."""
    home = tmp_path / "home"
    (home / ".hermes" / "bin").mkdir(parents=True)
    (home / ".hermes" / "lib").mkdir()
    for name in ("toolchain.sh", "hermes_find.sh"):
        (home / ".hermes" / "lib" / name).write_bytes((REPO / "ops" / "lib" / name).read_bytes())
    script = home / ".hermes" / "bin" / "factory-boot-recover.sh"
    _exe(script, (REPO / "ops" / "hermes" / "factory-boot-recover.sh").read_text())
    h = _hermes(home / AGENT_BIN)
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    # Stop right after HERMES_BIN is exported: a fake "python" that prints it.
    py = _exe(tmp_path / "py", '#!/bin/sh\necho "HERMES_BIN=$HERMES_BIN"\n')
    env = {"HOME": str(home), "PATH": SYS_PATH, "FACTORY_JOBS_DIR": str(jobs), "FACTORY_PYTHON": str(py)}
    r = subprocess.run(["/bin/bash", str(script), "--dry-run"], env=env, capture_output=True, text=True)
    assert f"HERMES_BIN={h}" in r.stdout, r.stdout + r.stderr


# --- docs ------------------------------------------------------------------------------------------

def test_setup_documents_layouts_and_v0235():
    text = (REPO / "docs" / "SETUP.md").read_text(encoding="utf-8")
    sec = text[text.index("### 4.1 Install Hermes Agent"):text.index("### 4.2")]
    for p in ("$HOME/.local/bin/hermes", "$HOME/.hermes/hermes-agent/.hermes/bin/hermes",
              "$HOME/.hermes/hermes-agent/venv/bin/hermes", "ops/lib/hermes_find.sh"):
        assert p in sec
    row = next(line for line in sec.splitlines() if line.startswith("| v0.23.5"))
    assert "installed by retest 2026-11-29; not yet verified for factory rounds" in row


# --- stall_escalate.py -----------------------------------------------------------------------------

@pytest.mark.parametrize("layout", LAYOUTS)
def test_stall_escalate_hermes_bin(tmp_path, monkeypatch, layout):
    from factory.runner import stall_escalate
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_BIN", raising=False)
    monkeypatch.setenv("PATH", SYS_PATH)
    h = _hermes(tmp_path / layout)
    assert stall_escalate._hermes_bin() == str(h)
