"""Tests for ops/hermes/new-round.sh card round orchestrator and duplicate guards."""
import os
import stat
import subprocess
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NEW_ROUND_SH = os.path.join(REPO_ROOT, "ops", "hermes", "new-round.sh")


# factory-63: new-round.sh runs the runtime round-cap gate first; these cards have no "Round cap" (default 4).
CARDS = ("factory-99-test-card", "factory-24", "factory-24-ops-in-repo", "factory-99")


def _setup_env(tmp_path, fake_cron_stdout=""):
    fake_home = tmp_path / "home"
    fake_home.mkdir(exist_ok=True)
    tasks = fake_home / ".hermes" / "handoffs" / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    for c in CARDS:
        (tasks / f"{c}.md").write_text(f"# {c}\nData class: O. Engine allowlist: claude.\n\n## Scope\nx\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)

    # Fake hermes CLI script
    fake_hermes = fake_bin / "hermes"
    hermes_script = f"""#!/bin/bash
if [ "$1" = "cron" ] && [ "$2" = "list" ]; then
  cat <<'EOF'
{fake_cron_stdout}
EOF
  exit 0
elif [ "$1" = "cron" ] && [ "$2" = "create" ]; then
  echo "Created cron: $@"
  exit 0
fi
exit 0
"""
    fake_hermes.write_text(hermes_script)
    fake_hermes.chmod(0o755)

    env = dict(os.environ)
    env["HOME"] = str(fake_home)
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    return fake_home, env


def test_new_round_success(tmp_path):
    """new-round.sh writes wrapper and schedules Hermes cron one-shot."""
    fake_home, env = _setup_env(tmp_path)

    res = subprocess.run(
        ["bash", NEW_ROUND_SH, "factory-99-test-card", "claude", "1", "--reviewer", "agy"],
        env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "Created wrapper" in res.stdout
    assert "Scheduled Hermes cron: fj-factory-99-test-card-r1" in res.stdout

    wrapper = fake_home / ".hermes" / "scripts" / "fj-factory-99-test-card-claude-r1.sh"
    assert wrapper.exists()
    assert wrapper.stat().st_mode & stat.S_IXUSR

    wrapper_content = wrapper.read_text()
    assert "export FACTORY_REVIEWER=agy" in wrapper_content
    # factory-63: detached wrapper; the round itself runs via factory-run-round.sh
    assert ('exec "$HOME/.hermes/bin/factory-detach.sh" fj-factory-99-test-card-claude-r1 /bin/bash '
            '"$HOME/.hermes/bin/factory-run-round.sh" factory-99-test-card claude 1 build') in wrapper_content
    assert "factory-job.sh" not in wrapper_content


def test_new_round_review_only_flag(tmp_path):
    """new-round.sh --review-only passes review-only mode to factory-job.sh."""
    fake_home, env = _setup_env(tmp_path)

    res = subprocess.run(
        ["bash", NEW_ROUND_SH, "factory-99-test-card", "agy", "2", "--review-only", "--reviewer", "claude"],
        env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    wrapper = fake_home / ".hermes" / "scripts" / "fj-factory-99-test-card-agy-r2.sh"
    assert wrapper.exists()
    content = wrapper.read_text()
    assert "export FACTORY_REVIEWER=claude" in content
    assert "factory-run-round.sh\" factory-99-test-card agy 2 review-only" in content


def test_new_round_refuses_when_job_running(tmp_path):
    """new-round.sh refuses if a job status for that card is already running."""
    fake_home, env = _setup_env(tmp_path)
    jobs_dir = fake_home / ".hermes" / "handoffs" / "jobs"
    jobs_dir.mkdir(parents=True)
    status_file = jobs_dir / "factory-99-test-card.r1.status"
    status_file.write_text("running\n")

    res = subprocess.run(
        ["bash", NEW_ROUND_SH, "factory-99-test-card", "claude", "2"],
        env=env, capture_output=True, text=True
    )
    assert res.returncode == 1
    assert "already has a running job" in res.stderr


def test_new_round_refuses_when_cron_active(tmp_path):
    """new-round.sh refuses if a Hermes cron one-shot already exists for the card."""
    fake_cron_output = """
  fb5ecd542765 [active]
    Name:      fj-factory-99-test-card-r1
    Schedule:  every 1m
    Execution: running
"""
    fake_home, env = _setup_env(tmp_path, fake_cron_stdout=fake_cron_output)

    res = subprocess.run(
        ["bash", NEW_ROUND_SH, "factory-99-test-card", "claude", "2"],
        env=env, capture_output=True, text=True
    )
    assert res.returncode == 1
    assert "already has an active Hermes cron job" in res.stderr


def test_new_round_does_not_refuse_on_prefix_match(tmp_path):
    """new-round.sh does not falsely match card name prefixes in cron list."""
    # Active job for factory-24-ops-in-repo must NOT block new-round for factory-24
    fake_cron_output = """
  fb5ecd542765 [active]
    Name:      fj-factory-24-ops-in-repo-r2
    Schedule:  every 1m
    Execution: running
"""
    fake_home, env = _setup_env(tmp_path, fake_cron_stdout=fake_cron_output)

    res = subprocess.run(
        ["bash", NEW_ROUND_SH, "factory-24", "claude", "1"],
        env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "Created wrapper" in res.stdout


def test_new_round_allows_completed_cron(tmp_path):
    """new-round.sh does not refuse if previous cron job is completed (not active)."""
    fake_cron_output = """
  fb5ecd542765 [completed]
    Name:      fj-factory-99-test-card-r1
    Schedule:  every 1m
    Execution: finished
"""
    fake_home, env = _setup_env(tmp_path, fake_cron_stdout=fake_cron_output)

    res = subprocess.run(
        ["bash", NEW_ROUND_SH, "factory-99-test-card", "claude", "2"],
        env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "Created wrapper" in res.stdout


def test_new_round_fails_when_hermes_not_on_path(tmp_path):
    """new-round.sh fails fast when hermes is not available."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = {"HOME": str(fake_home), "PATH": "/usr/bin:/bin"}

    res = subprocess.run(
        ["bash", NEW_ROUND_SH, "factory-99-test-card", "claude", "1"],
        env=env, capture_output=True, text=True
    )
    assert res.returncode == 1
    assert "command not found on PATH" in res.stderr


def test_new_round_invalid_arguments(tmp_path):
    """new-round.sh rejects invalid engines, reviewers, or rounds."""
    fake_home, env = _setup_env(tmp_path)

    # Missing arguments
    res1 = subprocess.run(["bash", NEW_ROUND_SH, "factory-99"], env=env, capture_output=True, text=True)
    assert res1.returncode == 2

    # Invalid engine
    res2 = subprocess.run(["bash", NEW_ROUND_SH, "factory-99", "invalid_eng", "1"], env=env, capture_output=True, text=True)
    assert res2.returncode == 2
    assert "invalid engine" in res2.stderr

    # Invalid reviewer
    res3 = subprocess.run(["bash", NEW_ROUND_SH, "factory-99", "claude", "1", "--reviewer", "strands"], env=env, capture_output=True, text=True)
    assert res3.returncode == 2
    assert "invalid reviewer" in res3.stderr

    # Invalid card name
    res4 = subprocess.run(["bash", NEW_ROUND_SH, "card; rm -rf /", "claude", "1"], env=env, capture_output=True, text=True)
    assert res4.returncode == 2
    assert "invalid card name" in res4.stderr


def test_new_round_fails_on_hermes_cron_list_error(tmp_path):
    """new-round.sh fails fast and does not schedule when hermes cron list exits with error."""
    fake_home = tmp_path / "home"
    fake_home.mkdir(exist_ok=True)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)

    # Create a valid tasks directory so the runtime cap gate passes (default cap=4, round 1 <= 4)
    tasks_dir = fake_home / ".hermes" / "handoffs" / "tasks"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "factory-99-test-card.md").write_text(
        "# factory-99-test-card\n\nRound cap: 4.\n\nSome task content.\n"
    )

    fake_hermes = fake_bin / "hermes"
    fake_hermes.write_text("""#!/bin/bash
if [ "$1" = "cron" ] && [ "$2" = "list" ]; then
  echo "Error: hermes database locked" >&2
  exit 1
fi
exit 0
""")
    fake_hermes.chmod(0o755)

    env = dict(os.environ, HOME=str(fake_home), PATH=f"{fake_bin}:{os.environ.get('PATH', '')}")
    res = subprocess.run(
        ["bash", NEW_ROUND_SH, "factory-99-test-card", "claude", "1"],
        env=env, capture_output=True, text=True
    )
    assert res.returncode == 1
    assert "failed to query hermes cron list" in res.stderr
    # No wrapper should have been written
    assert not (fake_home / ".hermes" / "scripts").exists()


def test_new_round_matches_real_hermes_output_box_format(tmp_path):
    """new-round.sh correctly identifies active jobs formatted with unicode box drawing from real hermes."""
    real_output = """
┌─────────────────────────────────────────────────────────────────────────┐
│                         Scheduled Jobs (profile: default)               │
└─────────────────────────────────────────────────────────────────────────┘

  8fab333cf253 [active]
    Name:      fj-factory-24-ops-in-repo-r3
    Schedule:  every 1m
    Repeat:    0/1
    Next run:  2026-10-27T10:50:32.065028-07:00
    Deliver:   local
    Script:    fj-factory-24-ops-in-repo-agy-r3.sh
    Mode:      no-agent (script stdout delivered directly)
    Dispatch:  on time (scheduled 2026-10-27T10:48:32.114846-07:00)
    Execution: running  2768310cee6e46fe88dc11d9f4e0829b
"""
    fake_home, env = _setup_env(tmp_path, fake_cron_stdout=real_output)

    # Refuses duplicate for matching card
    res_match = subprocess.run(
        ["bash", NEW_ROUND_SH, "factory-24-ops-in-repo", "claude", "4"],
        env=env, capture_output=True, text=True
    )
    assert res_match.returncode == 1
    assert "already has an active Hermes cron job" in res_match.stderr

    # Allows different card (even with shared prefix)
    res_diff = subprocess.run(
        ["bash", NEW_ROUND_SH, "factory-24", "claude", "1"],
        env=env, capture_output=True, text=True
    )
    assert res_diff.returncode == 0
    assert "Created wrapper" in res_diff.stdout
