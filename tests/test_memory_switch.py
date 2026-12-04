"""Tests for ops/memory/enable-memory.sh and ops/memory/disable-memory.sh.

Rules:
- Use ONLY a temp HERMES_HOME + temp KB root (HOME override): NEVER touch
  the real ~/.hermes/config.yaml or ~/code/garvis-memory.
- Backup created, idempotent second run, unrelated config keys and
  mcp_servers preserved, garvis KB has no remote, disable restores builtin.
- No real ~/.hermes touched in tests.
- Cost: $0 (local filesystem operations only).
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tests.toolchain_env import broken_shim_dir

# Ensure factory package is importable
_FACTORY_DIR = str(Path(__file__).resolve().parent.parent)
if _FACTORY_DIR not in sys.path:
    sys.path.insert(0, _FACTORY_DIR)

# The real scripts live in the repo (not in a fake repo).
# Tests reference the real scripts but use a fake HERMES_HOME and KB root.
_SCRIPTS_DIR = Path(_FACTORY_DIR) / "ops" / "memory"
ENABLE_SCRIPT = str(_SCRIPTS_DIR / "enable-memory.sh")
DISABLE_SCRIPT = str(_SCRIPTS_DIR / "disable-memory.sh")


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────


def _make_hermes_home(tmp_path: Path) -> Path:
    """Create a minimal fake HERMES_HOME with config.yaml."""
    hh = tmp_path / "hermes-home"
    (hh / "plugins").mkdir(parents=True)
    (hh / "skills").mkdir(parents=True)
    (hh / "scripts").mkdir(parents=True)
    (hh / "handoffs").mkdir(parents=True)
    (hh / "handoffs" / "jobs").mkdir(parents=True)
    # Write a config.yaml with some existing keys
    config = hh / "config.yaml"
    config.write_text(
        "memory:\n"
        "  provider: builtin\n"
        "  cache_ttl: 300\n"
        "mcp_servers:\n"
        "  other_server:\n"
        "    command: python\n"
        "    args: [\"-m\", \"other.server\"]\n"
    )
    return hh


def _make_kb_root(tmp_path: Path) -> Path:
    """Create a fake garvis-memory KB root with git init."""
    kb = tmp_path / "garvis-memory"
    kb.mkdir()
    for t in ("policy", "preference", "fact", "episodic", "trace"):
        (kb / t).mkdir()
    (kb / "README.md").write_text("# KB\n")
    subprocess.run(["git", "init"], cwd=str(kb), capture_output=True, check=True)
    subprocess.run(
        ["git", "config", "user.name", "factory"],
        cwd=str(kb), capture_output=True, check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "factory@local"],
        cwd=str(kb), capture_output=True, check=True,
    )
    subprocess.run(
        ["git", "add", "."],
        cwd=str(kb), capture_output=True, check=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(kb), capture_output=True, check=True,
    )
    return kb


def _make_stub_hermes(tmp_path: Path) -> Path:
    """Create a stub 'hermes' script that does nothing for cron commands.

    This ensures the scripts don't call the real hermes CLI during tests.
    """
    stub_dir = tmp_path / "stub-hermes-bin"
    stub_dir.mkdir()
    stub_script = stub_dir / "hermes"
    stub_script.write_text(
        "#!/usr/bin/env bash\n"
        "# Stub hermes CLI — does nothing, returns 0.\n"
        "exit 0\n"
    )
    stub_script.chmod(0o755)
    return stub_dir


def _make_env(tmp_path: Path, hh: Path, kb: Path, stub_bin: Path | None = None) -> dict:
    """Build a clean test environment.

    A non-working python3/git sits at the front of PATH (the Apple CLT shim).
    The caller's PATH is kept after the hermes stub so a standalone git and
    the usual shell tools remain available. The stub directory, when given,
    hides any real hermes.
    """
    env = os.environ.copy()
    env["HOME"] = str(tmp_path / "fake-home")
    env["HERMES_HOME"] = str(hh)
    env["GARVIS_MEMORY_ROOT"] = str(kb)
    env["GARVIS_VENV_PYTHON"] = sys.executable
    env.pop("FACTORY_GIT", None)
    parts: list[str] = [str(broken_shim_dir(tmp_path))]
    if stub_bin:
        parts.append(str(stub_bin))
    inherited = os.environ.get("PATH", "")
    if inherited:
        parts.append(inherited)
    env["PATH"] = ":".join(parts)
    return env


# ──────────────────────────────────────────────────────────────────────────────
# Tests: enable-memory.sh
# ──────────────────────────────────────────────────────────────────────────────


def test_enable_creates_backup(tmp_path):
    """enable-memory.sh creates a backup of config.yaml before editing."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    result = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"stdout: {result.stdout}\nstderr: {result.stderr}"

    # Backup should exist
    backups = list(hh.glob("config.yaml.bak-before-memory-on-*"))
    assert len(backups) >= 1, "No backup created"


def test_enable_idempotent_second_run(tmp_path):
    """Running enable-memory.sh twice succeeds (idempotent)."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    r1 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, f"First run failed: {r1.stderr}"

    r2 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, f"Second run failed: {r2.stderr}"


def test_enable_unrelated_config_keys_preserved(tmp_path):
    """Unrelated config keys (cache_ttl, other mcp_servers) are preserved."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    result = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Failed: {result.stderr}"

    config = hh / "config.yaml"
    text = config.read_text()
    assert "cache_ttl: 300" in text, "Unrelated key cache_ttl was removed"
    assert "other_server" in text, "Other mcp_servers entry was removed"


def test_enable_garvis_mcp_registered(tmp_path):
    """mcp_servers.garvis is registered with factory.kb.server."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    result = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Failed: {result.stderr}"

    config = hh / "config.yaml"
    text = config.read_text()
    assert "garvis" in text, "garvis not in config"
    assert "factory.kb.server" in text, "KB server not registered"


def test_enable_garvis_kb_has_no_remote(tmp_path):
    """The garvis KB repo has no git remote after enable."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    result = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Failed: {result.stderr}"

    # Verify no remote
    remote_result = subprocess.run(
        ["git", "-C", str(kb), "remote"],
        capture_output=True, text=True,
    )
    assert remote_result.returncode != 0 or remote_result.stdout.strip() == "", \
        f"KB repo unexpectedly has a remote: {remote_result.stdout}"


def test_enable_plugin_installed(tmp_path):
    """The garvis plugin is installed in ~/.hermes/plugins/garvis."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    result = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Failed: {result.stderr}"

    plugin_dir = hh / "plugins" / "garvis"
    assert plugin_dir.is_dir(), "Plugin not installed"
    assert (plugin_dir / "__init__.py").exists(), "Plugin __init__.py missing"


def test_enable_skill_registered(tmp_path):
    """The garvis skill is registered in ~/.hermes/skills/."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    result = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Failed: {result.stderr}"

    skill_dir = hh / "skills" / "garvis"
    assert skill_dir.exists(), "Skill not registered"


def test_enable_cron_script_copied(tmp_path):
    """The garvis-sweep-cron-dryrun.sh is copied to ~/.hermes/scripts/."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    result = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Failed: {result.stderr}"

    script = hh / "scripts" / "garvis-sweep-cron-dryrun.sh"
    assert script.exists(), "Cron script not copied"


def test_enable_prints_restart_command(tmp_path):
    """enable-memory.sh prints the exact restart command."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    result = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Failed: {result.stderr}"
    assert "hermes gateway restart" in result.stdout, \
        f"Restart command not printed. stdout: {result.stdout}"


def test_enable_prints_summary(tmp_path):
    """enable-memory.sh prints a summary with backup path."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    result = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Failed: {result.stderr}"
    assert "Summary" in result.stdout or "summary" in result.stdout, \
        "No summary printed"
    assert "Backup" in result.stdout or "backup" in result.stdout or "BACKUP" in result.stdout, \
        "No backup path in summary"


def test_enable_idempotent_config_unchanged(tmp_path):
    """A second run leaves config contents unchanged (idempotent)."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    r1 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, f"First run failed: {r1.stderr}"

    config_text_1 = (hh / "config.yaml").read_text()

    r2 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, f"Second run failed: {r2.stderr}"

    config_text_2 = (hh / "config.yaml").read_text()
    assert config_text_1 == config_text_2, \
        "Config changed on second run (not idempotent)"


def test_enable_plugin_not_nested_on_rerun(tmp_path):
    """A second run replaces the plugin rather than nesting it."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    r1 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, f"First run failed: {r1.stderr}"

    r2 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, f"Second run failed: {r2.stderr}"

    plugin_dir = hh / "plugins" / "garvis"
    assert plugin_dir.is_dir(), "Plugin not installed on second run"
    # Check that there's no nested garvis inside a backup dir
    for bak in hh.glob("plugins/garvis.bak-before-memory-on-*/garvis"):
        assert False, f"Plugin nested inside backup: {bak}"


def test_enable_refuses_when_round_running(tmp_path):
    """enable-memory.sh refuses to run when a factory round is running."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    # Create a fake running round status file
    jobs_dir = hh / "handoffs" / "jobs"
    (jobs_dir / "test-card.r1.status").write_text("running round")

    env = _make_env(tmp_path, hh, kb, stub_bin)
    result = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, \
        "enable-memory.sh should refuse when a round is running"
    assert "round" in result.stderr.lower() or "running" in result.stderr.lower(), \
        f"Expected round-running error, got: {result.stderr}"


def test_enable_force_overrides_round_check(tmp_path):
    """enable-memory.sh --force overrides the round-running check."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    # Create a fake running round status file
    jobs_dir = hh / "handoffs" / "jobs"
    (jobs_dir / "test-card.r1.status").write_text("running round")

    env = _make_env(tmp_path, hh, kb, stub_bin)
    result = subprocess.run(
        ["bash", ENABLE_SCRIPT, "--force"],
        env=env,
        capture_output=True,
        text=True,
    )
    # With --force, it should not refuse for round check
    if result.returncode != 0:
        assert "round" not in result.stderr.lower() or "force" in result.stderr.lower(), \
            f"Should not refuse for round check with --force: {result.stderr}"


def test_enable_creates_kb_when_missing(tmp_path):
    """enable-memory.sh creates the KB repo when ~/code/garvis-memory doesn't exist."""
    hh = _make_hermes_home(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)
    # KB root does NOT exist — the script should create it via kb-init.sh
    kb = tmp_path / "garvis-memory"
    assert not kb.exists(), "KB should not pre-exist"

    env = _make_env(tmp_path, hh, kb, stub_bin)
    result = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Enable failed: {result.stderr}"
    # KB repo should now exist with git
    assert kb.exists(), "KB repo should have been created"
    assert (kb / ".git").exists(), "KB repo should have .git dir"
    # No remotes
    remotes = subprocess.run(
        ["git", "-C", str(kb), "remote"],
        capture_output=True, text=True,
    )
    assert remotes.stdout.strip() == "", f"KB repo has unexpected remotes: {remotes.stdout}"


def test_enable_kb_with_only_docs_left_untouched(tmp_path):
    """enable-memory.sh leaves existing docs/ directory when KB exists with only docs/."""
    hh = _make_hermes_home(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)
    # KB root exists but has only docs/ (no .git)
    kb = tmp_path / "garvis-memory"
    kb.mkdir()
    (kb / "docs").mkdir()
    (kb / "docs" / "README.md").write_text("# Existing docs\n")

    env = _make_env(tmp_path, hh, kb, stub_bin)
    result = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Enable failed: {result.stderr}"
    # docs/ should still exist with its content
    assert (kb / "docs" / "README.md").exists()
    assert (kb / "docs" / "README.md").read_text() == "# Existing docs\n"
    # KB should now have .git (kb-init.sh creates it)
    assert (kb / ".git").exists(), "KB repo should have .git dir after kb-init"


def test_disable_restores_builtin(tmp_path):
    """disable-memory.sh restores memory.provider: builtin."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    # First enable
    r1 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, f"Enable failed: {r1.stderr}"

    # Then disable
    r2 = subprocess.run(
        ["bash", DISABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, f"Disable failed: {r2.stderr}"

    config = hh / "config.yaml"
    text = config.read_text()
    assert "provider: builtin" in text, "memory.provider not restored to builtin"


def test_disable_removes_garvis_mcp_server(tmp_path):
    """disable-memory.sh removes mcp_servers.garvis."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    # First enable
    r1 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, f"Enable failed: {r1.stderr}"

    # Then disable
    r2 = subprocess.run(
        ["bash", DISABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, f"Disable failed: {r2.stderr}"

    config = hh / "config.yaml"
    text = config.read_text()
    # garvis mcp_server entry should be gone
    assert "factory.kb.server" not in text, "garvis mcp_server not removed"


def test_disable_moves_plugin_to_backup(tmp_path):
    """disable-memory.sh moves plugin to a backup dir (never deletes)."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    # First enable
    r1 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, f"Enable failed: {r1.stderr}"

    # Then disable
    r2 = subprocess.run(
        ["bash", DISABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, f"Disable failed: {r2.stderr}"

    # Plugin should be moved to a backup, not left in place
    plugin_dir = hh / "plugins" / "garvis"
    backups = list(hh.glob("plugins/garvis.bak-disabled-*"))
    assert len(backups) >= 1 or not plugin_dir.exists(), \
        "Plugin should be moved to backup, not left in place"


def test_disable_never_deletes_kb_root(tmp_path):
    """disable-memory.sh never deletes ~/code/garvis-memory."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    # First enable
    r1 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, f"Enable failed: {r1.stderr}"

    # Then disable
    r2 = subprocess.run(
        ["bash", DISABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, f"Disable failed: {r2.stderr}"

    # KB root must still exist
    assert kb.exists(), "KB root was deleted by disable-memory.sh"
    assert (kb / "policy").is_dir(), "KB policy dir was deleted"


def test_disable_prints_flag_instructions(tmp_path):
    """disable-memory.sh prints instructions to set flags back."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    # First enable
    r1 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, f"Enable failed: {r1.stderr}"

    # Then disable
    r2 = subprocess.run(
        ["bash", DISABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, f"Disable failed: {r2.stderr}"

    # Should print flag rollback instructions
    assert "personal_memory" in r2.stdout, "personal_memory flag not in output"
    assert "kb_sweep" in r2.stdout, "kb_sweep flag not in output"
    assert "kb_mcp" in r2.stdout, "kb_mcp flag not in output"
    assert "memory_provider" in r2.stdout, "memory_provider flag not in output"
    assert "worker_kb" in r2.stdout, "worker_kb flag not in output"


def test_disable_restores_from_backup(tmp_path):
    """disable-memory.sh --restore-backup restores from a specific backup."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    # First enable
    r1 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, f"Enable failed: {r1.stderr}"

    # Find the backup
    backups = list(hh.glob("config.yaml.bak-before-memory-on-*"))
    assert len(backups) >= 1, "No backup found for --restore-backup test"

    # Disable with --restore-backup
    r2 = subprocess.run(
        ["bash", DISABLE_SCRIPT, "--restore-backup", str(backups[0])],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, f"Disable with --restore-backup failed: {r2.stderr}"

    # The config should be restored from the backup (original content)
    config = hh / "config.yaml"
    text = config.read_text()
    assert "cache_ttl: 300" in text, "Backup restore did not restore original keys"


def test_disable_prints_restart_command(tmp_path):
    """disable-memory.sh prints the exact restart command."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    # First enable
    r1 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, f"Enable failed: {r1.stderr}"

    # Then disable
    r2 = subprocess.run(
        ["bash", DISABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, f"Disable failed: {r2.stderr}"
    assert "hermes gateway restart" in r2.stdout, \
        f"Restart command not printed. stdout: {r2.stdout}"


def test_disable_no_backup_path_auto_detects(tmp_path):
    """disable-memory.sh --restore-backup with no arg auto-detects newest backup."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    # First enable
    r1 = subprocess.run(
        ["bash", ENABLE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0, f"Enable failed: {r1.stderr}"

    # Disable with --restore-backup but no path (auto-detect)
    r2 = subprocess.run(
        ["bash", DISABLE_SCRIPT, "--restore-backup"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, f"Disable with --restore-backup (auto) failed: {r2.stderr}"


def test_disable_no_backup_path_fails_when_no_backup_exists(tmp_path):
    """disable-memory.sh --restore-backup with no path fails when no backup exists."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    # Don't enable — just try --restore-backup with no path
    r1 = subprocess.run(
        ["bash", DISABLE_SCRIPT, "--restore-backup"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode != 0, \
        "Should fail when no backup exists and no path given"
    assert "No backup found" in r1.stderr, \
        f"Expected 'No backup found' error, got: {r1.stderr}"


def test_disable_specified_nonexistent_backup_fails(tmp_path):
    """disable-memory.sh --restore-backup with nonexistent path fails."""
    hh = _make_hermes_home(tmp_path)
    kb = _make_kb_root(tmp_path)
    stub_bin = _make_stub_hermes(tmp_path)

    env = _make_env(tmp_path, hh, kb, stub_bin)
    r1 = subprocess.run(
        ["bash", DISABLE_SCRIPT, "--restore-backup", "/nonexistent/path"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode != 0, \
        "Should fail when specified backup path doesn't exist"
    assert "does not exist" in r1.stderr, \
        f"Expected 'does not exist' error, got: {r1.stderr}"
