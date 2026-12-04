"""Tests for ops/controller/install.sh and rollback.sh (dry-run only)."""
import os
import plistlib
import subprocess

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL_SH = os.path.join(REPO_ROOT, "ops", "controller", "install.sh")
ROLLBACK_SH = os.path.join(REPO_ROOT, "ops", "controller", "rollback.sh")
REAL_FLAGS = os.path.join(REPO_ROOT, "config", "factory-flags.yaml")
PLIST_NAME = "com.example.factory-cell-controller.plist"


def _install_env(tmp_path):
    """Return (fake_home, env) for testing shell scripts in isolation."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = dict(os.environ)
    env["HOME"] = str(fake_home)
    # Provide a fake cargo so install.sh --dry-run doesn't actually build.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_cargo = fake_bin / "cargo"
    fake_cargo.write_text("#!/bin/sh\nexit 0\n")
    fake_cargo.chmod(0o755)
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    return fake_home, env


# ---- install.sh tests ----

def test_install_dry_run_creates_no_files(tmp_path):
    """install.sh --dry-run prints output but writes nothing to HOME."""
    fake_home, env = _install_env(tmp_path)

    res = subprocess.run(
        ["bash", INSTALL_SH, "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "=== [DRY RUN] Cell Controller Install ===" in res.stdout
    assert "Would build: cargo build --release" in res.stdout
    assert "Would create marker" in res.stdout
    assert "Would copy binary" in res.stdout

    # Must not have created .hermes or Library directories.
    assert not (fake_home / ".hermes").exists()
    assert not (fake_home / "Library").exists()
    assert not (fake_home / "factory-backs").exists()


def test_install_dry_run_shows_plist(tmp_path):
    """install.sh --dry-run renders the plist content."""
    fake_home, env = _install_env(tmp_path)

    res = subprocess.run(
        ["bash", INSTALL_SH, "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    assert "com.example.factory-cell-controller" in res.stdout
    # The fixed plist must NOT contain bash -c or tee.
    assert "bash -c" not in res.stdout
    assert "tee" not in res.stdout
    # Must have StartInterval and KeepAlive false.
    assert "<key>StartInterval</key>" in res.stdout
    assert "<key>KeepAlive</key><false/>" in res.stdout


def test_install_dry_run_with_existing_plist(tmp_path):
    """install.sh --dry-run shows diff when a plist already exists."""
    fake_home, env = _install_env(tmp_path)

    # Pre-create a plist at the expected location.
    la_dir = fake_home / "Library" / "LaunchAgents"
    la_dir.mkdir(parents=True)
    existing_plist = la_dir / "com.example.factory-cell-controller.plist"
    existing_plist.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<plist version="1.0">\n'
        '<dict><key>Label</key><string>com.example.factory-cell-controller</string></dict>\n'
        '</plist>\n'
    )

    res = subprocess.run(
        ["bash", INSTALL_SH, "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    assert "Diff vs existing" in res.stdout
    assert "Would backup" in res.stdout


def test_install_dry_run_flag_exists(tmp_path):
    """install.sh --dry-run reports existing flag file."""
    fake_home, env = _install_env(tmp_path)

    # Pre-create the flag file.
    (fake_home / ".hermes").mkdir()
    (fake_home / ".hermes" / ".cell-controller-installed").write_text("20260101-000000")

    res = subprocess.run(
        ["bash", INSTALL_SH, "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    assert "already exists" in res.stdout
    assert "no new backup" in res.stdout


# ---- rollback.sh tests ----

def test_rollback_dry_run_creates_no_files(tmp_path):
    """rollback.sh --dry-run prints output but writes nothing to HOME."""
    fake_home, env = _install_env(tmp_path)

    # Pre-create a plist and flag file so rollback has something to report.
    la_dir = fake_home / "Library" / "LaunchAgents"
    la_dir.mkdir(parents=True)
    (la_dir / "com.example.factory-cell-controller.plist").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<plist version="1.0"><dict></dict></plist>\n'
    )
    (fake_home / ".hermes").mkdir()
    (fake_home / ".hermes" / ".cell-controller-installed").write_text("20260101-000000")

    res = subprocess.run(
        ["bash", ROLLBACK_SH, "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "=== [DRY RUN] Cell Controller Rollback ===" in res.stdout
    assert "Would unload agent" in res.stdout
    assert "Would remove binary" in res.stdout
    assert "Would remove flag file" in res.stdout

    # Must NOT have deleted the pre-existing files (dry-run is truly read-only).
    assert (la_dir / "com.example.factory-cell-controller.plist").exists()
    assert (fake_home / ".hermes" / ".cell-controller-installed").exists()


def test_rollback_dry_run_no_plist(tmp_path):
    """rollback.sh --dry-run with no plist reports nothing to restore."""
    fake_home, env = _install_env(tmp_path)

    res = subprocess.run(
        ["bash", ROLLBACK_SH, "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    assert "No plist at" in res.stdout


def test_rollback_dry_run_uses_marker_backup(tmp_path):
    """rollback.sh --dry-run restores the backup recorded in the marker, not any other."""
    fake_home, env = _install_env(tmp_path)

    backups_dir = fake_home / "factory-backs"
    for ts in ("20260101-000000", "20260201-000000"):
        (backups_dir / f"{ts}-controller").mkdir(parents=True)
        (backups_dir / f"{ts}-controller" / PLIST_NAME).write_text(f"{ts}\n")
    recorded = backups_dir / "20260201-000000-controller" / PLIST_NAME
    (fake_home / ".hermes").mkdir()
    (fake_home / ".hermes" / ".cell-controller-installed").write_text(
        f"installed_at=20260201-000000\npre_install={recorded}\n"
    )

    res = subprocess.run(
        ["bash", ROLLBACK_SH, "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    assert f"Would restore pre-install plist from backup: {recorded}" in res.stdout
    assert "20260101-000000" not in res.stdout


def test_rollback_dry_run_set_flag(tmp_path):
    """rollback.sh --dry-run reports the flag update without modifying any flags file."""
    fake_home, env = _install_env(tmp_path)

    flags_file = tmp_path / "factory-flags.yaml"
    flags_file.write_text("controller: rust-shadow   # S7 launchd|rust-shadow|rust\n")
    with open(REAL_FLAGS) as f:
        real_before = f.read()

    res = subprocess.run(
        ["bash", ROLLBACK_SH, "--dry-run"],
        env={**env, "FACTORY_FLAGS_FILE": str(flags_file)},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    assert f"Would update controller flag to 'launchd' in {flags_file}" in res.stdout

    # Neither the override target nor the repo's real flags file is touched.
    assert flags_file.read_text() == "controller: rust-shadow   # S7 launchd|rust-shadow|rust\n"
    with open(REAL_FLAGS) as f:
        assert f.read() == real_before


def test_install_dry_run_plist_parses(tmp_path):
    """The plist printed by install.sh --dry-run is valid and has the expected keys."""
    fake_home, env = _install_env(tmp_path)

    res = subprocess.run(
        ["bash", INSTALL_SH, "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    start = res.stdout.index("<?xml")
    end = res.stdout.index("</plist>") + len("</plist>")
    plist = plistlib.loads(res.stdout[start:end].encode())
    assert plist["Label"] == "com.example.factory-cell-controller"
    assert plist["ProcessType"] == "Background"
    assert plist["KeepAlive"] is False
    assert plist["StartInterval"] == 60
    args = plist["ProgramArguments"]
    # factory-95: the wrapper runs first and execs the binary with live flags.
    assert args[1:3] == ["-m", "factory.kanban.controller_tick"]
    assert args[args.index("--binary") + 1] == str(fake_home / ".hermes" / "bin" / "factory-cell-controller")
    assert args[args.index("--binary") + 2] == "--"
    assert args[args.index("--jobs-dir") + 1].endswith("/.hermes/handoffs/jobs")
    assert "--queue" in args and args[args.index("--queue") + 1].endswith(
        "/.hermes/handoffs/inbox/state/queue.json")
    assert "--waiting" in args and args[args.index("--waiting") + 1].endswith(
        "/.hermes/handoffs/inbox/state/waiting.json")
    assert "--tasks-dir" in args and args[args.index("--tasks-dir") + 1].endswith(
        "/.hermes/handoffs/tasks")
    assert "Would copy binary:" in res.stdout


# ---- real install/rollback round trips (temp HOME, fake binary/launchctl) ----

def _real_env(tmp_path):
    """Env for a real (non-dry) run fully confined to tmp_path."""
    fake_home, env = _install_env(tmp_path)
    fake_bin = tmp_path / "bin"
    binary = tmp_path / "factory-cell-controller"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    # launchctl stub: `print` reports "not loaded"; anything else fails loudly.
    launchctl = fake_bin / "launchctl"
    launchctl.write_text('#!/bin/sh\n[ "$1" = print ] && exit 1\necho "unexpected launchctl $*" >&2\nexit 99\n')
    launchctl.chmod(0o755)
    flags_file = tmp_path / "factory-flags.yaml"
    flags_file.write_text("dispatcher: on\ncontroller: rust-shadow   # S7 launchd|rust-shadow|rust\n")
    # Idle probe stub: nothing running (the real host may be running a job).
    pgrep = fake_bin / "pgrep-idle"
    pgrep.write_text("#!/bin/sh\nexit 1\n")
    pgrep.chmod(0o755)
    env.update(
        CELL_CONTROLLER_BIN=str(binary),
        LAUNCHCTL=str(launchctl),
        FACTORY_FLAGS_FILE=str(flags_file),
        PGREP=str(pgrep),
        # The suite may run from a card worktree; the guard has its own tests below.
        CELL_CONTROLLER_ALLOW_WORKTREE="1",
    )
    return fake_home, env, flags_file


def _run(script, env, *args):
    res = subprocess.run(["bash", script, *args], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    return res


def test_install_twice_then_rollback_removes_plist(tmp_path):
    """No plist before install -> two installs -> rollback leaves no plist and no backups."""
    fake_home, env, flags_file = _real_env(tmp_path)
    with open(REAL_FLAGS) as f:
        real_before = f.read()
    plist = fake_home / "Library" / "LaunchAgents" / PLIST_NAME
    marker = fake_home / ".hermes" / ".cell-controller-installed"

    _run(INSTALL_SH, env)
    assert plist.exists()
    plistlib.loads(plist.read_bytes())
    first_marker = marker.read_text()
    assert "pre_install=none" in first_marker

    # Second install is idempotent: no backup, marker unchanged, plist unchanged.
    res = _run(INSTALL_SH, env)
    assert "unchanged" in res.stdout
    assert marker.read_text() == first_marker
    assert not (fake_home / "factory-backs").exists()

    _run(ROLLBACK_SH, env)
    assert not plist.exists()
    assert not marker.exists()
    assert not (fake_home / ".hermes" / "bin" / "factory-cell-controller").exists()
    # Flag reset to launchd with the trailing comment and other lines kept.
    assert flags_file.read_text() == "dispatcher: on\ncontroller: launchd   # S7 launchd|rust-shadow|rust\n"
    with open(REAL_FLAGS) as f:
        assert f.read() == real_before


def test_install_with_existing_plist_then_rollback_restores_it(tmp_path):
    """A pre-existing plist is backed up once and restored by rollback."""
    fake_home, env, flags_file = _real_env(tmp_path)
    la_dir = fake_home / "Library" / "LaunchAgents"
    la_dir.mkdir(parents=True)
    plist = la_dir / PLIST_NAME
    original = "original pre-install plist\n"
    plist.write_text(original)

    _run(INSTALL_SH, env)
    assert plist.read_text() != original
    _run(INSTALL_SH, env)
    backups = list((fake_home / "factory-backs").glob("*-controller"))
    assert len(backups) == 1

    _run(ROLLBACK_SH, env, "--no-set-flag")
    assert plist.read_text() == original
    assert "rust-shadow" in flags_file.read_text()


# ---- factory-95: idle guard, per-change backups, --reload ----

def test_install_refuses_while_a_job_is_running(tmp_path):
    fake_home, env, _ = _real_env(tmp_path)
    busy = tmp_path / "bin" / "pgrep-busy"
    busy.write_text("#!/bin/sh\necho 4242\nexit 0\n")
    busy.chmod(0o755)
    env["PGREP"] = str(busy)
    res = subprocess.run(["bash", INSTALL_SH], env=env, capture_output=True, text=True)
    assert res.returncode == 3
    assert "only when idle" in res.stderr
    assert not (fake_home / ".hermes").exists()
    assert not (fake_home / "Library").exists()


def test_reinstall_backs_up_changed_binary_and_plist(tmp_path):
    fake_home, env, _ = _real_env(tmp_path)
    _run(INSTALL_SH, env)
    installed = fake_home / ".hermes" / "bin" / "factory-cell-controller"
    plist = fake_home / "Library" / "LaunchAgents" / PLIST_NAME
    old_plist = "<plist>old args, no wrapper</plist>\n"
    plist.write_text(old_plist)
    old_bin = installed.read_text()
    new_bin = tmp_path / "factory-cell-controller"
    new_bin.write_text("#!/bin/sh\necho v2\n")

    res = _run(INSTALL_SH, env)
    backups = list((fake_home / ".hermes" / "backups").glob("*-cell-controller"))
    assert len(backups) == 1, res.stdout
    assert (backups[0] / PLIST_NAME).read_text() == old_plist
    assert (backups[0] / "factory-cell-controller").read_text() == old_bin
    assert "controller_tick" in plist.read_text()
    assert installed.read_text() == new_bin.read_text()


def _launchctl_log_stub(tmp_path, loaded):
    log = tmp_path / "launchctl.log"
    stub = tmp_path / "bin" / "launchctl-log"
    stub.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{log}"\n'
        f'[ "$1" = print ] && exit {0 if loaded else 1}\n'
        "exit 0\n"
    )
    stub.chmod(0o755)
    return stub, log


def test_reload_restarts_a_loaded_agent_only(tmp_path):
    fake_home, env, _ = _real_env(tmp_path)
    stub, log = _launchctl_log_stub(tmp_path, loaded=True)
    env["LAUNCHCTL"] = str(stub)
    _run(INSTALL_SH, env, "--reload")
    calls = log.read_text().splitlines()
    assert [c.split()[0] for c in calls] == ["print", "bootout", "bootstrap"]
    assert calls[2].endswith(PLIST_NAME)

    # Without --reload launchd is never touched.
    log.unlink()
    _run(INSTALL_SH, env)
    assert not log.exists()


def _git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, env=env)


def _repo_copy(tmp_path):
    """A tiny git repo carrying a copy of install.sh, plus a worktree of it."""
    main = tmp_path / "main"
    (main / "ops" / "controller").mkdir(parents=True)
    (main / "ops" / "controller" / "install.sh").write_text(open(INSTALL_SH).read())
    src = main / "controller" / "src"
    src.mkdir(parents=True)
    (src / "main.rs").write_text("fn main() {}\n")
    (main / "controller" / "Cargo.toml").write_text("[package]\n")
    _git(tmp_path, "init", "-q", "-b", "main", str(main))
    _git(main, "add", "-A")
    _git(main, "commit", "-q", "-m", "init")
    _git(main, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "card/x")
    return main, tmp_path / "wt"


def _guard_env(tmp_path):
    fake_home, env, _ = _real_env(tmp_path)
    env.pop("CELL_CONTROLLER_ALLOW_WORKTREE")
    return fake_home, env


def test_install_refuses_from_a_git_worktree(tmp_path):
    main, wt = _repo_copy(tmp_path)
    fake_home, env = _guard_env(tmp_path)
    res = subprocess.run(["bash", str(wt / "ops" / "controller" / "install.sh")], env=env,
                         capture_output=True, text=True)
    assert res.returncode == 4, res.stdout + res.stderr
    assert "git worktree" in res.stderr
    assert not (fake_home / "Library").exists()
    # The dry run says so but still exits 0.
    res = subprocess.run(["bash", str(wt / "ops" / "controller" / "install.sh"), "--dry-run"], env=env,
                         capture_output=True, text=True)
    assert res.returncode == 0 and "would be refused" in res.stdout
    # The main checkout passes the guard; the plist points at it, not at $PWD.
    res = subprocess.run(["bash", str(main / "ops" / "controller" / "install.sh")], env=env,
                         capture_output=True, text=True, cwd=str(wt))
    assert res.returncode == 0, res.stdout + res.stderr
    plist = plistlib.loads((fake_home / "Library" / "LaunchAgents" / PLIST_NAME).read_bytes())
    real_main = os.path.realpath(main)
    assert plist["WorkingDirectory"] == real_main
    assert plist["EnvironmentVariables"]["PYTHONPATH"] == real_main
    argv = plist["ProgramArguments"]
    assert argv[argv.index("--repo-root") + 1] == real_main
    assert argv[argv.index("--scripts-dir") + 1] == str(fake_home / ".hermes" / "scripts")


def test_install_rebuilds_a_binary_older_than_its_sources(tmp_path):
    main, _ = _repo_copy(tmp_path)
    fake_home, env = _guard_env(tmp_path)
    env.pop("CELL_CONTROLLER_BIN")
    release = main / "controller" / "target" / "release" / "factory-cell-controller"
    release.parent.mkdir(parents=True)
    release.write_text("#!/bin/sh\necho stale\n")
    release.chmod(0o755)
    calls = tmp_path / "cargo.log"
    (tmp_path / "bin" / "cargo").write_text(
        f'#!/bin/sh\necho "$*" >> "{calls}"\nprintf "#!/bin/sh\\necho fresh\\n" > "{release}"\n')
    old = 1_000_000_000
    os.utime(release, (old, old))
    script = str(main / "ops" / "controller" / "install.sh")
    res = subprocess.run(["bash", script], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert calls.read_text().split() == ["build", "--release"]
    assert "Rebuilding" in res.stdout
    assert "fresh" in (fake_home / ".hermes" / "bin" / "factory-cell-controller").read_text()

    # Binary newer than every source: reused, no cargo run.
    calls.unlink()
    future = 4_000_000_000
    os.utime(release, (future, future))
    res = subprocess.run(["bash", script], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert not calls.exists()


def test_reload_never_loads_an_unloaded_agent(tmp_path):
    fake_home, env, _ = _real_env(tmp_path)
    stub, log = _launchctl_log_stub(tmp_path, loaded=False)
    env["LAUNCHCTL"] = str(stub)
    res = _run(INSTALL_SH, env, "--reload")
    assert log.read_text().split() == ["print", f"gui/{os.getuid()}/com.example.factory-cell-controller"]
    assert "not loaded" in res.stdout
