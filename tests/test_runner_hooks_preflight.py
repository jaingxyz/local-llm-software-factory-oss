"""Tests for factory/runner/hooks.py — preflight phase.

Flags off => exit 0; kill switch on => route=local; class-P + agy => 3;
class-P + hermes => 0; class-P + strands => 0 (now allowed); other phases print noop/0;
raised exception => 0; preflight runs <2 s.

No network access. All flags in config/factory-flags.yaml stay off.
"""
import time
from pathlib import Path
from unittest.mock import patch

import factory.flags
from factory.runner import hooks
from factory.s0 import cardsize, killswitch


def _write_flags(tmp_path: Path, body: str) -> str:
    """Write a flags file and return its path."""
    p = tmp_path / "factory-flags.yaml"
    p.write_text(body)
    return str(p)


def _write_cost_caps(tmp_path: Path) -> str:
    """Write a minimal cost-caps.yaml and return its path."""
    p = tmp_path / "config" / "cost-caps.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("# cost-caps.yaml\nversion: 1\n")
    return str(p)


def _write_repos(tmp_path: Path, content: str) -> str:
    """Write a repos.yaml and return its path."""
    p = tmp_path / "config" / "repos.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return str(p)


def test_flags_off_exit_0(tmp_path):
    """Flags off (no kill switch) => exit 0."""
    flags_path = _write_flags(tmp_path, "kill_switch: off\n")
    _write_repos(tmp_path, "# empty\n")

    with (
        patch("factory.s0.killswitch.FLAGS_PATH", flags_path),
        patch("factory.flags.REPO_ROOT", str(tmp_path)),
    ):
        result = hooks.main(["preflight", "--card", "test-001", "--worktree", "/tmp/test"])
    assert result == 0


def test_kill_switch_on_route_local(tmp_path, capsys):
    """Kill switch on => route=local and exit 0."""
    flags_path = _write_flags(tmp_path, "kill_switch: on\n")

    with (
        patch("factory.s0.killswitch.FLAGS_PATH", flags_path),
        patch("factory.flags.REPO_ROOT", str(tmp_path)),
    ):
        result = hooks.main(["preflight", "--card", "test-002", "--worktree", "/tmp/test"])
    assert result == 0
    output = capsys.readouterr().out
    assert "route=local" in output


def test_class_p_agy_exit_3(tmp_path):
    """Class P + agy engine => refuse class-P and exit 3."""
    _write_repos(tmp_path, "class_p:\n  repos:\n    - path: $HOME/code/garvis\n")
    _write_cost_caps(tmp_path)

    with (
        patch("factory.flags.REPO_ROOT", str(tmp_path)),
        patch("factory.s0.killswitch.COST_CAPS", _write_cost_caps(tmp_path)),
    ):
        result = hooks.main(
            ["preflight", "--card", "test-003",
             "--worktree", "$HOME/code/garvis/data/subdir",
             "--engine", "agy"])
    assert result == 3


def test_class_p_hermes_exit_0(tmp_path):
    """Class P + hermes engine => exit 0 (allowed)."""
    _write_repos(tmp_path, "class_p:\n  repos:\n    - path: $HOME/code/garvis\n")
    _write_cost_caps(tmp_path)

    with (
        patch("factory.flags.REPO_ROOT", str(tmp_path)),
        patch("factory.s0.killswitch.COST_CAPS", _write_cost_caps(tmp_path)),
    ):
        result = hooks.main(
            ["preflight", "--card", "test-004",
             "--worktree", "$HOME/code/garvis/data/subdir",
             "--engine", "hermes"])
    assert result == 0


def test_class_p_strands_exit_0(tmp_path):
    """Class P + strands engine => exit 0 (now allowed alongside hermes)."""
    _write_repos(tmp_path, "class_p:\n  repos:\n    - path: $HOME/code/garvis\n")
    _write_cost_caps(tmp_path)

    with (
        patch("factory.flags.REPO_ROOT", str(tmp_path)),
        patch("factory.s0.killswitch.COST_CAPS", _write_cost_caps(tmp_path)),
    ):
        result = hooks.main(
            ["preflight", "--card", "test-004s",
             "--worktree", "$HOME/code/garvis/data/subdir",
             "--engine", "strands"])
    assert result == 0


def test_class_p_antigravity_still_refused(tmp_path):
    """Class P + cloud engine (e.g. antigravity) => still refused with exit 3."""
    _write_repos(tmp_path, "class_p:\n  repos:\n    - path: $HOME/code/garvis\n")
    _write_cost_caps(tmp_path)

    with (
        patch("factory.flags.REPO_ROOT", str(tmp_path)),
        patch("factory.s0.killswitch.COST_CAPS", _write_cost_caps(tmp_path)),
    ):
        result = hooks.main(
            ["preflight", "--card", "test-004a",
             "--worktree", "$HOME/code/garvis/data/subdir",
             "--engine", "antigravity"])
    assert result == 3


def test_other_phases_now_wired(capsys, tmp_path):
    """Stall-check, escalate, postflight are wired (not noop) and produce expected outputs."""
    flags_path = _write_flags(tmp_path, "langfuse_scores: off\nstall_detection: off\n")

    # stall-check
    rc = hooks.main(["stall-check", "--card", "test-005", "--worktree", "/tmp/test", "--flags-path", flags_path])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "ok"

    # escalate
    rc = hooks.main(["escalate", "--card", "test-005", "--worktree", "/tmp/test", "--flags-path", flags_path])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "local_rounds=2"

    # postflight
    rc = hooks.main([
        "postflight", "--card", "test-005", "--worktree", "/tmp/test",
        "--flags-path", flags_path, "--tests-rc", "0", "--verdict", "APPROVE", "--wall-s", "10.0",
    ])
    assert rc == 0
    assert "postflight langfuse=off breaker=noop" in capsys.readouterr().out.strip()


def test_exception_crash_path(tmp_path):
    """Raised exception during cardsize => exit 0 (swapped), cardsize output skipped."""
    task_file = tmp_path / "test-006.md"
    task_file.write_text("Fix typo in README.md heading.\n")
    flags_path = _write_flags(tmp_path, "kill_switch: off\n")

    def crashing_estimate(*args, **kwargs):
        raise ValueError("Intentional crash for testing")

    with (
        patch("factory.s0.killswitch.FLAGS_PATH", flags_path),
        patch("factory.s0.cardsize.estimate", crashing_estimate),
    ):
        result = hooks.main(
            ["preflight", "--card", "test-006", "--worktree", "/tmp/test",
             "--task-file", str(task_file)])
    assert result == 0


def test_preflight_under_2s(tmp_path):
    """Preflight runs in under 2 seconds."""
    flags_path = _write_flags(tmp_path, "kill_switch: off\n")

    with (
        patch("factory.s0.killswitch.FLAGS_PATH", flags_path),
        patch("factory.flags.REPO_ROOT", str(tmp_path)),
    ):
        start = time.time()
        result = hooks.main(["preflight", "--card", "test-007", "--worktree", "/tmp/test"])
        elapsed = time.time() - start
    assert result == 0
    assert elapsed < 2.0, f"preflight took {elapsed:.2f}s"


def test_cardsize_from_task_file(tmp_path, capsys):
    """Cardsize output when task file is provided."""
    task_file = tmp_path / "test-008.md"
    task_file.write_text("Fix typo in README.md heading.")

    flags_path = _write_flags(tmp_path, "kill_switch: off\n")

    with (
        patch("factory.s0.killswitch.FLAGS_PATH", flags_path),
        patch("factory.flags.REPO_ROOT", str(tmp_path)),
    ):
        result = hooks.main(
            ["preflight", "--card", "test-008", "--worktree", "/tmp/test",
             "--task-file", str(task_file)])
    assert result == 0
    output = capsys.readouterr().out
    assert "cardsize=" in output


def test_top_level_paths_check(tmp_path, capsys):
    """Class-P guard checks top-level class_p.paths list in repos.yaml."""
    _write_repos(tmp_path, "class_p:\n  paths:\n    - /tmp/class-p-data\n")
    _write_cost_caps(tmp_path)

    with (
        patch("factory.flags.REPO_ROOT", str(tmp_path)),
        patch("factory.s0.killswitch.COST_CAPS", _write_cost_caps(tmp_path)),
    ):
        result = hooks.main(
            ["preflight", "--card", "test-009",
             "--worktree", "/tmp/class-p-data/subdir",
             "--engine", "agy"])
    assert result == 3


def test_exception_crash_class_p(tmp_path):
    """When cardsize.estimate crashes, the class-P guard still runs."""
    _write_repos(tmp_path, "class_p:\n  repos:\n    - path: $HOME/code/garvis\n")
    _write_cost_caps(tmp_path)
    task_file = tmp_path / "test-012.md"
    task_file.write_text("Fix typo in README.md heading.\n")

    def crashing_estimate(*args, **kwargs):
        raise ValueError("Crash!")

    with (
        patch("factory.flags.REPO_ROOT", str(tmp_path)),
        patch("factory.s0.killswitch.COST_CAPS", _write_cost_caps(tmp_path)),
        patch("factory.s0.cardsize.estimate", crashing_estimate),
    ):
        result = hooks.main(
            ["preflight", "--card", "test-012",
             "--worktree", "$HOME/code/garvis/data/subdir",
             "--engine", "agy",
             "--task-file", str(task_file)])
    assert result == 3


def test_exception_crash_stderr(tmp_path, capsys):
    """Exception during cardsize logs a warning to stderr."""
    task_file = tmp_path / "test-010.md"
    task_file.write_text("Some work.\n")
    flags_path = _write_flags(tmp_path, "kill_switch: off\n")

    def crashing_estimate(*args, **kwargs):
        raise ValueError("Crash!")

    with (
        patch("factory.s0.killswitch.FLAGS_PATH", flags_path),
        patch("factory.s0.cardsize.estimate", crashing_estimate),
    ):
        result = hooks.main(
            ["preflight", "--card", "test-010", "--worktree", "/tmp/test",
             "--task-file", str(task_file)])
    assert result == 0
    err = capsys.readouterr().err
    assert "cardsize estimation failed" in err


def test_missing_card_exits_0_with_stderr(capsys, tmp_path):
    """Missing --card returns 0 with a stderr note and writes no state."""
    state_dir = tmp_path / "statedir"
    state_dir.mkdir(parents=True, exist_ok=True)
    result = hooks.main(["preflight", "--worktree", str(tmp_path), "--state-dir", str(state_dir)])
    assert result == 0
    err = capsys.readouterr().err
    assert "missing --card" in err
    assert list(state_dir.iterdir()) == []


def test_round_check_without_card_runs_gate(tmp_path, capsys):
    """round-check hook runs without --card and acts as a gate (exits 6 on empty, 0 on changes)."""
    import subprocess
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@test.local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-m", "init"], cwd=repo, check=True, capture_output=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    # Empty round -> exits 6
    rc = hooks.main(["round-check", "--worktree", str(repo), "--start-head", head])
    assert rc == 6
    err = capsys.readouterr().err
    assert "empty round" in err

    # Round with change -> exits 0
    (repo / "change.txt").write_text("hello")
    rc = hooks.main(["round-check", "--worktree", str(repo), "--start-head", head])
    assert rc == 0
    out = capsys.readouterr().out
    assert "round ok" in out


def test_argparse_error_exits_0_with_stderr(capsys):
    """Argparse type/value error in hooks main exits 0 with a stderr line."""
    result = hooks.main(["preflight", "--card", "test-013", "--round", "not-a-number"])
    assert result == 0
    err = capsys.readouterr().err
    assert "invalid arguments" in err


def test_invalid_phase_exits_0_with_stderr(capsys):
    """Invalid phase argument exits 0 with a stderr line."""
    result = hooks.main(["invalid-phase"])
    assert result == 0
    err = capsys.readouterr().err
    assert "invalid arguments" in err


def test_preflight_accepts_namespace_directly(tmp_path):
    """_preflight accepts an argparse.Namespace directly without re-parsing."""
    import argparse
    flags_path = _write_flags(tmp_path, "kill_switch: off\n")
    _write_repos(tmp_path, "# empty\n")
    ns = argparse.Namespace(
        card="test-ns",
        worktree=str(tmp_path),
        engine="hermes",
        round=1,
        tests_rc=None,
        verdict=None,
        wall_s=None,
        task_file=None,
    )
    with (
        patch("factory.s0.killswitch.FLAGS_PATH", flags_path),
        patch("factory.flags.REPO_ROOT", str(tmp_path)),
    ):
        rc = hooks._preflight(ns)
    assert rc == 0


def test_class_p_guard_read_error_to_stderr(tmp_path, capsys):
    """Guard reading class-p config, error reading config to stderr."""
    original_repo_root = factory.flags.REPO_ROOT
    flags_path = _write_flags(tmp_path, "kill_switch: off\n")

    try:
        factory.flags.REPO_ROOT = str(tmp_path)
        result = hooks.main(
            ["preflight", "--card", "test-011", "--worktree", "/tmp/test"])
    finally:
        factory.flags.REPO_ROOT = original_repo_root

    assert result == 0
    output = capsys.readouterr()
    assert "could not read repos.yaml" in output.err
