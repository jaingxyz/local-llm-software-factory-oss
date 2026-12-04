"""Resolution contract for factory Python and Git.

Apple's /usr/bin/python3 and /usr/bin/git are executable shims that exit
non-zero when the Command Line Tools are not installed. Scripts must prefer
an explicit interpreter/git and otherwise skip PATH entries that do not run.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from tests.toolchain_env import broken_shim_dir

REPO = Path(__file__).resolve().parent.parent
TOOLCHAIN = REPO / "ops" / "lib" / "toolchain.sh"
KB_INIT = REPO / "ops" / "setup" / "kb-init.sh"
BOOT = REPO / "ops" / "hermes" / "factory-boot-recover.sh"


def _which_git() -> str:
    git = shutil.which("git")
    assert git, "tests need a real git on PATH"
    return git


def _real_bin(parent: Path) -> Path:
    """python3 and git that delegate to the tools running pytest and log their args."""
    directory = parent / "realbin"
    directory.mkdir()
    (directory / "python3").write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> '{directory / 'python3.log'}'\n"
        "exec \"$FACTORY_REAL_PYTHON\" \"$@\"\n"
    )
    (directory / "git").write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> '{directory / 'git.log'}'\n"
        "exec \"$FACTORY_REAL_GIT\" \"$@\"\n"
    )
    for name in ("python3", "git"):
        path = directory / name
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return directory


def _env(path: str, **extra: str) -> dict:
    env = os.environ.copy()
    for key in ("FACTORY_PYTHON", "GARVIS_VENV_PYTHON", "FACTORY_GIT"):
        env.pop(key, None)
    env["PATH"] = path
    env.update(extra)
    return env


def _resolve(tmp_path: Path, env: dict, fn: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    script = tmp_path / "resolve.sh"
    script.write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        f". '{TOOLCHAIN}'\n"
        f"{fn}\n"
    )
    script.chmod(0o755)
    return subprocess.run(
        ["bash", str(script)], env=env, cwd=cwd, capture_output=True, text=True, timeout=30,
    )


def test_factory_python_prefers_explicit_over_path_shim(tmp_path: Path):
    shim = broken_shim_dir(tmp_path)
    real = _real_bin(tmp_path)
    chosen = tmp_path / "chosen-python"
    chosen.write_text("#!/bin/sh\nexit 1\n")
    chosen.chmod(0o755)
    env = _env(f"{shim}:{real}:/usr/bin:/bin", FACTORY_PYTHON=str(chosen), FACTORY_REAL_PYTHON=sys.executable)
    res = _resolve(tmp_path, env, "factory_python")
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(chosen)


def test_garvis_venv_python_is_used_when_factory_python_unset(tmp_path: Path):
    shim = broken_shim_dir(tmp_path)
    real = _real_bin(tmp_path)
    fake = tmp_path / "garvis-python"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    env = _env(
        f"{shim}:{real}:/usr/bin:/bin",
        GARVIS_VENV_PYTHON=str(fake),
        FACTORY_REAL_PYTHON=sys.executable,
    )
    res = _resolve(tmp_path, env, "factory_python")
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(fake)


def test_factory_python_skips_broken_shim_for_later_python3(tmp_path: Path):
    shim = broken_shim_dir(tmp_path)
    real = _real_bin(tmp_path)
    env = _env(
        f"{shim}:{real}:/usr/bin:/bin",
        HOME=str(tmp_path / "home"),
        FACTORY_REAL_PYTHON=sys.executable,
    )
    res = _resolve(tmp_path, env, "factory_python")
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(real / "python3")


def test_factory_git_prefers_explicit_over_decoy(tmp_path: Path):
    decoy_dir = tmp_path / "decoy"
    decoy_dir.mkdir()
    log = tmp_path / "decoy.log"
    (decoy_dir / "git").write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> '{log}'\n"
        "if [ \"$1\" = \"--version\" ]; then echo decoy-git; exit 0; fi\n"
        "exit 1\n"
    )
    (decoy_dir / "git").chmod(0o755)
    real = _real_bin(tmp_path)
    env = _env(
        f"{decoy_dir}:{real}:/usr/bin:/bin",
        FACTORY_GIT=str(real / "git"),
        FACTORY_REAL_GIT=_which_git(),
        FACTORY_REAL_PYTHON=sys.executable,
    )
    res = _resolve(tmp_path, env, "factory_git")
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(real / "git")
    assert not log.exists()


def test_factory_git_skips_broken_shim(tmp_path: Path):
    shim = broken_shim_dir(tmp_path)
    real = _real_bin(tmp_path)
    git = _which_git()
    env = _env(f"{shim}:{real}:/usr/bin:/bin", FACTORY_REAL_GIT=git, FACTORY_REAL_PYTHON=sys.executable)
    res = _resolve(tmp_path, env, "factory_git")
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(real / "git")


def test_kb_init_uses_later_git_when_path_front_shim_fails(tmp_path: Path):
    shim = broken_shim_dir(tmp_path)
    real = _real_bin(tmp_path)
    git = _which_git()
    home = tmp_path / "home"
    home.mkdir()
    kb = tmp_path / "kb"
    env = _env(
        f"{shim}:{real}:/usr/bin:/bin",
        HOME=str(home),
        FACTORY_REAL_GIT=git,
        FACTORY_REAL_PYTHON=sys.executable,
    )
    res = subprocess.run(
        ["bash", str(KB_INIT), str(kb)],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert res.returncode == 0, res.stderr
    assert (kb / ".git").is_dir()
    assert (kb / "fact").is_dir()



def test_kb_init_prefers_factory_git_over_decoy(tmp_path: Path):
    decoy_dir = tmp_path / "decoy"
    decoy_dir.mkdir()
    log = tmp_path / "decoy.log"
    (decoy_dir / "git").write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> '{log}'\n"
        "if [ \"$1\" = \"--version\" ]; then exit 0; fi\n"
        "echo decoy >&2\nexit 1\n"
    )
    (decoy_dir / "git").chmod(0o755)
    real = _real_bin(tmp_path)
    git = _which_git()
    home = tmp_path / "home"
    home.mkdir()
    kb = tmp_path / "kb"
    env = _env(
        f"{decoy_dir}:{real}:/usr/bin:/bin",
        HOME=str(home),
        FACTORY_GIT=str(real / "git"),
        FACTORY_REAL_GIT=git,
        FACTORY_REAL_PYTHON=sys.executable,
    )
    res = subprocess.run(
        ["bash", str(KB_INIT), str(kb)],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert res.returncode == 0, res.stderr
    assert (kb / ".git").is_dir()
    assert not log.exists()


def _exec_path_without_git(parent: Path) -> Path:
    """Copy of the real git exec-path minus ``git`` itself.

    Portable git builds (as in the isolated guest) ship a git-core without a
    ``git`` binary, so git re-executes ``git`` (e.g. ``maintenance run
    --auto`` after commit) through PATH.
    """
    real = Path(subprocess.check_output([_which_git(), "--exec-path"], text=True).strip())
    directory = parent / "git-core"
    directory.mkdir()
    for entry in real.iterdir():
        if entry.name != "git":
            (directory / entry.name).symlink_to(entry)
    return directory


def test_kb_init_child_git_does_not_reach_path_decoy(tmp_path: Path):
    """git's own child `git` processes must use FACTORY_GIT, not a PATH decoy."""
    decoy = _decoy_git(tmp_path, f"printf '%s\\n' \"$*\" >> '{tmp_path / 'decoy.log'}'\nexit 1\n")
    real = _real_bin(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    kb = tmp_path / "kb"
    env = _env(
        f"{decoy}:{real}:/usr/bin:/bin",
        HOME=str(home),
        FACTORY_GIT=str(real / "git"),
        FACTORY_REAL_GIT=_which_git(),
        FACTORY_REAL_PYTHON=sys.executable,
        GIT_EXEC_PATH=str(_exec_path_without_git(tmp_path)),
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
    )
    res = subprocess.run(
        ["bash", str(KB_INIT), str(kb)],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode == 0, res.stderr
    assert (kb / ".git").is_dir()
    assert not (tmp_path / "decoy.log").exists(), (tmp_path / "decoy.log").read_text()


def test_factory_git_skips_version_only_decoy_on_path(tmp_path: Path):
    """A decoy that only answers --version must not be chosen over real git.

    This test runs from outside any git repo (a temp directory) so that
    `git rev-parse --git-dir` would fail for a real git unless we
    `init` first.  The decoy sits ahead of real git on PATH and
    FACTORY_GIT is deliberately unset.
    """
    decoy_dir = tmp_path / "decoy"
    decoy_dir.mkdir()
    log = tmp_path / "decoy.log"
    (decoy_dir / "git").write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> '{log}'\n"
        "if [ \"$1\" = \"--version\" ]; then echo decoy-git; exit 0; fi\n"
        "exit 1\n"
    )
    (decoy_dir / "git").chmod(0o755)
    real = _real_bin(tmp_path)
    git = _which_git()
    home = tmp_path / "home"
    home.mkdir()
    # Run the resolution script from outside any repo.
    cwd = tmp_path / "outside"
    cwd.mkdir()
    env = _env(
        f"{decoy_dir}:{real}:/usr/bin:/bin",
        HOME=str(home),
        FACTORY_REAL_GIT=git,
        FACTORY_REAL_PYTHON=sys.executable,
    )
    # Explicitly unset FACTORY_GIT so the PATH scan runs.
    env.pop("FACTORY_GIT", None)
    res = _resolve(tmp_path, env, "factory_git", cwd=cwd)
    assert res.returncode == 0, res.stderr
    # Must resolve to the real git, not the decoy.
    assert res.stdout.strip() == str(real / "git")


def _decoy_git(tmp_path: Path, body: str) -> Path:
    decoy_dir = tmp_path / "decoy"
    decoy_dir.mkdir()
    (decoy_dir / "git").write_text("#!/bin/sh\n" + body)
    (decoy_dir / "git").chmod(0o755)
    return decoy_dir


def _assert_path_scan_skips(tmp_path: Path, decoy_dir: Path, **extra: str) -> None:
    real = _real_bin(tmp_path)
    cwd = tmp_path / "outside"
    cwd.mkdir()
    env = _env(
        f"{decoy_dir}:{real}:/usr/bin:/bin",
        HOME=str(tmp_path / "home"),
        FACTORY_REAL_GIT=_which_git(),
        FACTORY_REAL_PYTHON=sys.executable,
        **extra,
    )
    res = _resolve(tmp_path, env, "factory_git", cwd=cwd)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(real / "git")


def test_factory_git_skips_decoy_that_always_succeeds(tmp_path: Path):
    """Exit 0 for every argument with a real-looking banner is still a decoy."""
    decoy = _decoy_git(tmp_path, "echo 'git version 2.99.0'\nexit 0\n")
    _assert_path_scan_skips(tmp_path, decoy)


def test_factory_git_skips_decoy_without_version_banner(tmp_path: Path):
    decoy = _decoy_git(tmp_path, "echo .git\nexit 0\n")
    _assert_path_scan_skips(tmp_path, decoy)


def test_factory_git_probe_ignores_inherited_git_dir(tmp_path: Path):
    """An inherited GIT_DIR must not let a decoy pass rev-parse."""
    decoy = _decoy_git(
        tmp_path,
        'case "$*" in --version) echo "git version 2.99.0";;'
        ' *rev-parse*) echo "${GIT_DIR:-}";; esac\nexit 0\n',
    )
    _assert_path_scan_skips(tmp_path, decoy, GIT_DIR=".git")


def test_factory_git_resolves_real_git_outside_repo(tmp_path: Path):
    """No decoy, no FACTORY_GIT, cwd outside any repo: real git still resolves."""
    cwd = tmp_path / "outside"
    cwd.mkdir()
    env = _env(f"{Path(_which_git()).parent}:/usr/bin:/bin", HOME=str(tmp_path / "home"))
    res = _resolve(tmp_path, env, "factory_git", cwd=cwd)
    assert res.returncode == 0, res.stderr
    assert Path(res.stdout.strip()).name == "git"


def test_boot_recover_skips_broken_python_shim(tmp_path: Path):
    shim = broken_shim_dir(tmp_path)
    real = _real_bin(tmp_path)
    home = tmp_path / "home"
    jobs = home / ".hermes" / "handoffs" / "jobs"
    jobs.mkdir(parents=True)
    env = _env(
        f"{shim}:{real}:/usr/bin:/bin",
        HOME=str(home),
        FACTORY_REAL_PYTHON=sys.executable,
        FACTORY_REAL_GIT=_which_git(),
    )
    res = subprocess.run(
        ["bash", str(BOOT)],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert res.returncode == 0, res.stderr
    log = (real / "python3.log").read_text()
    assert "\n-\n" in f"\n{log}"
