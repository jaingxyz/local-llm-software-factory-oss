"""factory-137-oss-fresh-install-test: ops/install.sh creates the factory-fresh-install-check (weekly,
disabled) cron only if absent. Fixtures only: fake HOME and a fake hermes CLI under tmp_path.
Never touches the live host and never runs a real `hermes cron create`.
"""
from __future__ import annotations

import subprocess

from tests.test_install_requests_retro_crons import _calls, _creates, _env, _run

NAME = "factory-fresh-install-check"


def test_dry_run_reports_and_creates_nothing(tmp_path):
    home, env = _env(tmp_path)
    out = _run(env, "--dry-run")
    assert ("Fresh-install cron: would write" in out
            and f"cron create '0 5 * * 0' --name {NAME} --no-agent --script {NAME}.sh --deliver local --paused" in out)
    assert not any(c[:2] == ["cron", "create"] for c in _calls(tmp_path))
    assert not (home / ".hermes" / "scripts" / f"{NAME}.sh").exists()


def test_install_creates_disabled_cron(tmp_path):
    home, env = _env(tmp_path)
    out = _run(env)
    assert f"Fresh-install cron: created {NAME} at 0 5 * * 0 (DISABLED; pending the maintainer approval)" in out
    assert _creates(tmp_path, NAME) == [["cron", "create", "0 5 * * 0", "--name", NAME, "--no-agent",
                                         "--script", f"{NAME}.sh", "--deliver", "local",
                                         "--paused", "--paused-reason", "disabled pending the maintainer approval (factory-137)"]]
    wrapper = home / ".hermes" / "scripts" / f"{NAME}.sh"
    assert "scripts/factory-fresh-install-check.sh" in wrapper.read_text()
    assert "--apply" not in wrapper.read_text()


def test_wrapper_is_a_no_op_until_approved(tmp_path):
    """Second lock beside --paused: even if the cron fired, the wrapper does not run the check (or touch :8000)
    until the approval marker exists."""
    home, env = _env(tmp_path)
    _run(env)
    wrapper = home / ".hermes" / "scripts" / f"{NAME}.sh"
    r = subprocess.run(["bash", str(wrapper)], env={**env, "HOME": str(home)}, capture_output=True, text=True,
                       timeout=30)
    assert r.returncode == 0 and "disabled pending approval" in r.stdout
    text = wrapper.read_text()
    assert text.index("fresh-install-weekly.enabled") < text.index("exec ")


def test_install_skips_when_cron_exists(tmp_path):
    _, env = _env(tmp_path, f"abc [paused]\n  Name:      {NAME}\n")
    out = _run(env)
    assert f"{NAME} already exists" in out
    assert _creates(tmp_path, NAME) == []
    assert not (tmp_path / "home" / ".hermes" / "scripts" / f"{NAME}.sh").exists()
