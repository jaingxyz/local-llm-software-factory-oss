"""factory-139-weekly-maintenance-a: ops/install.sh creates factory-weekly-maintenance (0 4 * * 0, no agent) only if
absent. Fixtures only: fake HOME and a fake hermes CLI under tmp_path (same harness as the factory-104 cron tests).
Never touches the live host and never runs a real `hermes cron create`.
"""
from __future__ import annotations

from tests.test_install_requests_retro_crons import _calls, _creates, _env, _run

NAME = "factory-weekly-maintenance"


def test_dry_run_reports_and_creates_nothing(tmp_path):
    home, env = _env(tmp_path)
    out = _run(env, "--dry-run")
    assert ("Weekly maintenance cron: would write" in out
            and f"cron create '0 4 * * 0' --name {NAME} --no-agent --script {NAME}.sh --deliver local" in out)
    assert not any(c[:2] == ["cron", "create"] for c in _calls(tmp_path))
    assert not (home / ".hermes" / "scripts" / f"{NAME}.sh").exists()


def test_dry_run_existing_cron_is_left_alone(tmp_path):
    _, env = _env(tmp_path, f"abc [active]\n  Name:      {NAME}\n")
    out = _run(env, "--dry-run")
    assert f"Weekly maintenance cron: {NAME} already exists" in out
    assert _creates(tmp_path, NAME) == []


def test_install_creates_once_with_weekly_schedule(tmp_path):
    home, env = _env(tmp_path)
    out = _run(env)
    assert f"Weekly maintenance cron: created {NAME} at 0 4 * * 0 (report only; prune needs --apply)" in out
    assert _creates(tmp_path, NAME) == [["cron", "create", "0 4 * * 0", "--name", NAME, "--no-agent",
                                         "--script", f"{NAME}.sh", "--deliver", "local"]]
    wrapper = home / ".hermes" / "scripts" / f"{NAME}.sh"
    assert "scripts/factory-weekly-maintenance.sh" in wrapper.read_text()
    assert "--apply" not in wrapper.read_text()


def test_install_skips_when_cron_exists(tmp_path):
    home, env = _env(tmp_path, f"abc [active]\n  Name:      {NAME}\n")
    out = _run(env)
    assert f"{NAME} already exists" in out
    assert _creates(tmp_path, NAME) == []
    assert not (home / ".hermes" / "scripts" / f"{NAME}.sh").exists()
