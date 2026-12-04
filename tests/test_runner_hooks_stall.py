"""Tests for factory runner stall-check, escalate, and postflight phases.

Flags off => exit 0; shadow => exit 0 prints "stalled"; on + stalled => 4;
state file round-trips; escalate prints 2 (or 1 with flag on);
postflight delegates to run_postflight.

No network access. All flags in config/factory-flags.yaml stay off.
"""
import json
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

from factory.runner import hooks
from factory.runner.stall import (
    _stall_state_path,
    _stale_state_path,
    _read_state,
    _stall_check,
    _write_state,
    worktree_fingerprint,
    main,
)
from factory.s0.stall import STALL_MINUTES


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_flags(tmp_path: Path, content: str) -> str:
    p = tmp_path / "factory-flags.yaml"
    p.write_text(content)
    return str(p)


def _init_git_repo(path: Path) -> str:
    subprocess.run(["git", "init"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=str(path), check=True, capture_output=True)
    file_path = path / "initial.txt"
    file_path.write_text("hello")
    subprocess.run(["git", "add", "initial.txt"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(path), check=True, capture_output=True)
    proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(path), check=True, capture_output=True, text=True)
    return proc.stdout.strip()


# ---------------------------------------------------------------------------
# stall-check: off => noop (no state file written)
# ---------------------------------------------------------------------------

def test_stall_check_off_noop(capsys, tmp_path):
    """stall_detection=off => prints 'ok', exits 0, no state file written."""
    flags_path = _write_flags(tmp_path, "stall_detection: off\n")
    state_dir = str(tmp_path / "statedir")

    result = main([
        "stall-check", "--card", "S01",
        "--worktree", str(tmp_path),
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])
    assert result == 0
    out = capsys.readouterr().out.strip()
    assert out == "ok"
    # off => noop: no state file created
    state_file = _stall_state_path("S01", state_dir)
    assert not Path(state_file).exists()


def test_stall_check_off_does_not_call_git_head_or_fingerprint(capsys, tmp_path, monkeypatch):
    """stall_detection=off returns immediately without running git_head or fingerprinting."""
    flags_path = _write_flags(tmp_path, "stall_detection: off\n")
    state_dir = str(tmp_path / "statedir")

    git_called = []
    fp_called = []

    def failing_git_head(*args, **kwargs):
        git_called.append(True)
        raise AssertionError("git_head must not be called when stall_detection=off")

    def failing_fp(*args, **kwargs):
        fp_called.append(True)
        raise AssertionError("worktree_fingerprint must not be called when stall_detection=off")

    monkeypatch.setattr("factory.runner.stall.git_head", failing_git_head)
    monkeypatch.setattr("factory.runner.stall.worktree_fingerprint", failing_fp)

    result = main([
        "stall-check", "--card", "S01_OFF",
        "--worktree", str(tmp_path),
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])
    assert result == 0
    assert len(git_called) == 0
    assert len(fp_called) == 0
    out = capsys.readouterr().out.strip()
    assert out == "ok"


def test_stall_check_passed_failed_progress_updates_tracker(capsys, tmp_path):
    """--passed and --failed CLI flags update tracker best_passed/best_failed in state."""
    flags_path = _write_flags(tmp_path, "stall_detection: shadow\n")
    state_dir = str(tmp_path / "statedir")

    result = main([
        "stall-check", "--card", "S_PROG",
        "--worktree", str(tmp_path),
        "--flags-path", flags_path,
        "--state-dir", state_dir,
        "--passed", "42",
        "--failed", "3",
    ])
    assert result == 0
    out = capsys.readouterr().out.strip()
    assert out == "ok"

    state_file = _stall_state_path("S_PROG", state_dir)
    loaded = _read_state(state_file)
    assert loaded["best_passed"] == 42
    assert loaded["best_failed"] == 3


# ---------------------------------------------------------------------------
# stall-check: shadow => exit 0 prints "stalled", state persisted
# ---------------------------------------------------------------------------

def test_stall_check_shadow_exits_0_prints_stalled(capsys, tmp_path):
    """shadow mode with past stall => print 'stalled', exit 0."""
    flags_path = _write_flags(tmp_path, "stall_detection: shadow\n")
    state_dir = str(tmp_path / "statedir")
    import os

    Path(state_dir).mkdir(parents=True, exist_ok=True)
    state_file = os.path.join(state_dir, "S03.json")
    old_time = time.time() - (STALL_MINUTES * 60 + 60)  # 1 min past
    _write_state(state_file, {
        "started": old_time,
        "stall_minutes": STALL_MINUTES,
        "last_progress": old_time,
        "last_head": "abc123",
        "best_passed": 0,
        "best_failed": None,
        "initial_head": "abc123",
    })

    result = main([
        "stall-check", "--card", "S03",
        "--worktree", str(tmp_path),
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])
    assert result == 0
    out = capsys.readouterr().out.strip()
    assert out == "stalled"
    # shadow => state file persisted with card field
    loaded = _read_state(state_file)
    assert loaded.get("card") == "S03"


# ---------------------------------------------------------------------------
# stall-check: on + stalled => exit 4, state persisted
# ---------------------------------------------------------------------------

def test_stall_check_on_exits_4_when_stalled(capsys, tmp_path):
    """stall_detection=on + past stall => exit 4."""
    flags_path = _write_flags(tmp_path, "stall_detection: on\n")
    state_dir = str(tmp_path / "statedir")

    Path(state_dir).mkdir(parents=True, exist_ok=True)
    state_file = os.path.join(state_dir, "S04.json")
    old_time = time.time() - (STALL_MINUTES * 60 + 60)
    _write_state(state_file, {
        "started": old_time,
        "stall_minutes": STALL_MINUTES,
        "last_progress": old_time,
        "last_head": "abc123",
        "best_passed": 0,
        "best_failed": None,
        "initial_head": "abc123",
    })

    result = main([
        "stall-check", "--card", "S04",
        "--worktree", str(tmp_path),
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])
    assert result == 4
    out = capsys.readouterr().out.strip()
    assert out == "stalled"
    # on => state file persisted with card
    loaded = _read_state(state_file)
    assert loaded.get("card") == "S04"


# ---------------------------------------------------------------------------
# stall-check: recent progress => ok (not stalled)
# ---------------------------------------------------------------------------

def test_stall_check_injected_clock_recent_progress(capsys, tmp_path):
    """When recent progress (within stall threshold), print 'ok'."""
    flags_path = _write_flags(tmp_path, "stall_detection: on\n")
    state_dir = str(tmp_path / "statedir")

    Path(state_dir).mkdir(parents=True, exist_ok=True)
    state_file = os.path.join(state_dir, "S05.json")
    recent_time = time.time() - 10  # recent, not stalled
    _write_state(state_file, {
        "started": recent_time,
        "stall_minutes": STALL_MINUTES,
        "last_progress": recent_time,
        "last_head": "abc123",
        "best_passed": 0,
        "best_failed": None,
        "initial_head": "abc123",
        "card": "S05",
    })

    result = main([
        "stall-check", "--card", "S05",
        "--worktree", str(tmp_path),
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])
    assert result == 0
    out = capsys.readouterr().out.strip()
    assert out == "ok"


# ---------------------------------------------------------------------------
# Injected clock and git head tests
# ---------------------------------------------------------------------------

def test_stall_check_injected_clock_and_head(capsys, tmp_path):
    """Test that injected clock (now) and git head are used instead of real calls."""
    flags_path = _write_flags(tmp_path, "stall_detection: off\n")
    state_dir = str(tmp_path / "statedir")
    Path(state_dir).mkdir(parents=True, exist_ok=True)

    result = _stall_check(
        ["--card", "S06", "--worktree", str(tmp_path),
         "--flags-path", flags_path, "--state-dir", state_dir],
        now=1000.0,
        head="injected_head",
    )
    assert result == 0  # Off mode, injected values, not stalled
    out = capsys.readouterr().out.strip()
    assert out == "ok"


def test_stall_check_head_change_resets_timer(capsys, tmp_path):
    """When git head changes, the stall timer resets and card is ok (on mode)."""
    flags_path = _write_flags(tmp_path, "stall_detection: on\n")
    state_dir = str(tmp_path / "statedir")
    Path(state_dir).mkdir(parents=True, exist_ok=True)

    state_file = os.path.join(state_dir, "S08.json")
    old_time = time.time() - (STALL_MINUTES * 60 + 60)  # 1 min past stall
    _write_state(state_file, {
        "started": old_time,
        "stall_minutes": STALL_MINUTES,
        "last_progress": old_time,
        "last_head": "old_head",
        "best_passed": 0,
        "best_failed": None,
        "initial_head": "old_head",
        "card": "S08",
    })

    # With a new head, the timer resets (started and last_progress to current time)
    result = _stall_check(
        ["--card", "S08", "--worktree", str(tmp_path),
         "--flags-path", flags_path, "--state-dir", state_dir],
        now=time.time(),
        head="new_head",  # New commit detected
    )
    assert result == 0  # Timer reset, not stalled
    out = capsys.readouterr().out.strip()
    assert out == "ok"


# ---------------------------------------------------------------------------
# Postflight argument delegation test
# ---------------------------------------------------------------------------

def test_postflight_receives_cli_arguments(capsys, tmp_path, monkeypatch):
    """Postflight receives CLI args correctly from delegation."""
    flags_path = _write_flags(tmp_path, "circuit_breaker: off\n")

    mock_kwargs = {}

    def mock_run_postflight(*args, **kwargs):
        nonlocal mock_kwargs
        mock_kwargs = kwargs
        return 0

    with patch("factory.runner.postflight.run_postflight", side_effect=mock_run_postflight):
        result = main([
            "postflight", "--card", "PF03",
            "--engine", "hermes",
            "--round", "3",
            "--tests-rc", "1",
            "--verdict", "REJECT",
            "--wall-s", "42.5",
            "--flags-path", flags_path,
        ])

    assert result == 0
    assert mock_kwargs["card"] == "PF03"
    assert mock_kwargs["engine"] == "hermes"
    assert mock_kwargs["round"] == 3
    assert mock_kwargs["tests_rc"] == 1
    assert mock_kwargs["verdict"] == "REJECT"
    assert mock_kwargs["wall_s"] == 42.5
    assert mock_kwargs["flags_path"] == flags_path


# ---------------------------------------------------------------------------
# escalate: prints 2 with flags off
# ---------------------------------------------------------------------------

def test_escalate_prints_2_with_flags_off(capsys, tmp_path):
    """escalate with flag off => prints local_rounds=2."""
    flags_path = _write_flags(tmp_path, "escalate_after_one_round: off\n")

    result = main([
        "escalate", "--card", "E01",
        "--flags-path", flags_path,
    ])
    assert result == 0
    out = capsys.readouterr().out.strip()
    assert "local_rounds=2" in out


def test_escalate_prints_1_with_flag_on(capsys, tmp_path):
    """escalate with flag on => prints local_rounds=1."""
    flags_path = _write_flags(tmp_path, "escalate_after_one_round: on\n")

    result = main([
        "escalate", "--card", "E02",
        "--flags-path", flags_path,
    ])
    assert result == 0
    out = capsys.readouterr().out.strip()
    assert "local_rounds=1" in out


# ---------------------------------------------------------------------------
# postflight: delegates to run_postflight
# ---------------------------------------------------------------------------

def test_postflight_delegates_to_run_postflight(capsys, tmp_path):
    """Postflight delegates to run_postflight and returns its result."""
    flags_path = _write_flags(tmp_path, "circuit_breaker: off\n")

    result = main([
        "postflight", "--card", "PF01",
        "--engine", "hermes",
        "--round", "2",
        "--tests-rc", "0",
        "--verdict", "APPROVE",
        "--wall-s", "30.0",
        "--flags-path", flags_path,
    ])
    assert result == 0
    out = capsys.readouterr().out
    assert "postflight langfuse=" in out


def test_postflight_returns_0(capsys, tmp_path):
    """Postflight always returns 0 (never raises)."""
    flags_path = _write_flags(tmp_path, "circuit_breaker: off\n")

    result = main([
        "postflight", "--card", "PF02",
        "--engine", "hermes",
        "--round", "1",
        "--tests-rc", "0",
        "--verdict", "APPROVE",
        "--wall-s", "10.0",
        "--flags-path", flags_path,
    ])
    assert result == 0


# ---------------------------------------------------------------------------
# Exception handling: all phases exit 0 on exception
# ---------------------------------------------------------------------------

def test_stall_check_exception_exits_0(capsys, tmp_path, monkeypatch):
    """Exception during stall-check => exit 0."""
    flags_path = _write_flags(tmp_path, "stall_detection: off\n")
    state_dir = str(tmp_path / "statedir")

    def broken_read(*args, **kwargs):
        raise RuntimeError("Intentional crash")

    with patch("factory.runner.stall._read_state", broken_read):
        result = main([
            "stall-check", "--card", "E03",
            "--worktree", str(tmp_path),
            "--flags-path", flags_path,
            "--state-dir", state_dir,
        ])
    assert result == 0


def test_escalate_exception_exits_0(capsys, tmp_path, monkeypatch):
    """Exception during escalate => exit 0."""
    with patch("factory.s0.escalation.local_rounds_before_escalation",
               side_effect=RuntimeError("Intentional crash")):
        result = main([
            "escalate", "--card", "E04",
        ])
    assert result == 0


def test_postflight_exception_exits_0(capsys, tmp_path, monkeypatch):
    """Exception during postflight => exit 0."""
    with patch("factory.runner.stall._postflight",
               side_effect=RuntimeError("Intentional crash")):
        result = main([
            "postflight", "--card", "E05",
            "--engine", "hermes",
            "--round", "1",
            "--tests-rc", "0",
            "--verdict", "APPROVE",
            "--wall-s", "10.0",
        ])
    assert result == 0
    err = capsys.readouterr().err
    assert "Intentional crash" in err


# ---------------------------------------------------------------------------
# State persistence helpers
# ---------------------------------------------------------------------------

def test_stale_state_path_constructed_correctly(tmp_path):
    """_stall_state_path and _stale_state_path return expected path for a card."""
    state_dir = str(tmp_path / "state" / "stall")
    path = _stall_state_path("card-test", state_dir)
    expected = str(Path(state_dir) / "card-test.json")
    assert path == expected
    # Backwards-compatibility alias
    assert _stale_state_path("card-test", state_dir) == expected


def test_read_write_state(tmp_path):
    """_read_state and _write_state round-trip correctly."""
    state_file = str(tmp_path / "test.json")
    data = {"started": 100.0, "card": "S10", "best_passed": 5}
    _write_state(state_file, data)
    loaded = _read_state(state_file)
    assert loaded == data


def test_read_state_missing_file_returns_empty_dict(tmp_path):
    """Reading a non-existent state file returns empty dict."""
    result = _read_state(str(tmp_path / "nonexistent.json"))
    assert result == {}


# ---------------------------------------------------------------------------
# hooks integration: stall-check, escalate, postflight wired through hooks
# ---------------------------------------------------------------------------

def test_hooks_stall_check_off_exits_0(capsys, tmp_path):
    """hooks main stall-check phase delegates and exits 0 when flag off."""
    flags_path = _write_flags(tmp_path, "stall_detection: off\n")
    state_dir = str(tmp_path / "statedir")

    result = hooks.main([
        "stall-check", "--card", "H01",
        "--worktree", str(tmp_path),
        "--flags-path", flags_path,
        "--state-dir", state_dir,
    ])
    assert result == 0
    out = capsys.readouterr().out.strip()
    assert out == "ok"


def test_hooks_escalate_off_prints_2(capsys, tmp_path):
    """hooks main escalate phase delegates and prints local_rounds=2."""
    flags_path = _write_flags(tmp_path, "escalate_after_one_round: off\n")

    result = hooks.main([
        "escalate", "--card", "H02",
        "--flags-path", flags_path,
    ])
    assert result == 0
    out = capsys.readouterr().out.strip()
    assert "local_rounds=2" in out


def test_hooks_postflight_delegates(capsys, tmp_path):
    """hooks main postflight phase delegates to stall's _postflight."""
    flags_path = _write_flags(tmp_path, "circuit_breaker: off\n")

    result = hooks.main([
        "postflight", "--card", "H03",
        "--engine", "hermes",
        "--round", "1",
        "--tests-rc", "0",
        "--verdict", "APPROVE",
        "--wall-s", "10.0",
        "--flags-path", flags_path,
    ])
    assert result == 0
    out = capsys.readouterr().out
    assert "postflight langfuse=" in out


# ---------------------------------------------------------------------------
# Worktree fingerprint progress and stall detection tests
# ---------------------------------------------------------------------------

def test_stall_check_edit_resets_timer_and_does_not_stall(capsys, tmp_path):
    """An edit (modified file mtime/size) resets the timer and does not stall."""
    repo = tmp_path / "repo"
    repo.mkdir()
    head = _init_git_repo(repo)
    flags_path = _write_flags(tmp_path, "stall_detection: on\n")
    state_dir = str(tmp_path / "statedir")

    t0 = 1000.0
    # Initial observation
    res0 = _stall_check(
        ["--card", "ED01", "--worktree", str(repo),
         "--flags-path", flags_path, "--state-dir", state_dir],
        now=t0,
    )
    assert res0 == 0
    assert capsys.readouterr().out.strip() == "ok"

    state_file = _stale_state_path("ED01", state_dir)
    loaded0 = _read_state(state_file)
    assert loaded0.get("last_progress") == t0
    fp0 = loaded0.get("worktree_fp")
    assert fp0 is not None

    # 20 minutes later (past 15-minute STALL_MINUTES threshold)
    t1 = t0 + 20 * 60
    # Make an edit to tracked file
    (repo / "initial.txt").write_text("modified content!")

    res1 = _stall_check(
        ["--card", "ED01", "--worktree", str(repo),
         "--flags-path", flags_path, "--state-dir", state_dir],
        now=t1,
    )
    assert res1 == 0
    assert capsys.readouterr().out.strip() == "ok"

    loaded1 = _read_state(state_file)
    assert loaded1.get("last_progress") == t1
    fp1 = loaded1.get("worktree_fp")
    assert fp1 != fp0


def test_stall_check_edit_same_size_different_mtime_resets_timer(capsys, tmp_path):
    """An edit with the same byte size but updated mtime resets the timer."""
    repo = tmp_path / "repo"
    repo.mkdir()
    head = _init_git_repo(repo)
    flags_path = _write_flags(tmp_path, "stall_detection: on\n")
    state_dir = str(tmp_path / "statedir")

    t0 = 1000.0
    _stall_check(
        ["--card", "ED02", "--worktree", str(repo),
         "--flags-path", flags_path, "--state-dir", state_dir],
        now=t0,
    )
    capsys.readouterr()

    # First edit: 5 bytes
    (repo / "initial.txt").write_text("aaaaa")
    t1 = t0 + 5 * 60
    _stall_check(
        ["--card", "ED02", "--worktree", str(repo),
         "--flags-path", flags_path, "--state-dir", state_dir],
        now=t1,
    )
    capsys.readouterr()
    state_file = _stale_state_path("ED02", state_dir)
    loaded1 = _read_state(state_file)
    fp1 = loaded1.get("worktree_fp")

    # Second edit 20 minutes later: different 5 bytes "bbbbb" (same size, different mtime)
    t2 = t1 + 20 * 60
    (repo / "initial.txt").write_text("bbbbb")
    # ensure mtime is distinct
    os.utime(repo / "initial.txt", (t2, t2))

    res2 = _stall_check(
        ["--card", "ED02", "--worktree", str(repo),
         "--flags-path", flags_path, "--state-dir", state_dir],
        now=t2,
    )
    assert res2 == 0
    assert capsys.readouterr().out.strip() == "ok"
    loaded2 = _read_state(state_file)
    assert loaded2.get("last_progress") == t2
    assert loaded2.get("worktree_fp") != fp1


def test_stall_check_untracked_file_resets_timer(capsys, tmp_path):
    """A new untracked file resets the timer and does not stall."""
    repo = tmp_path / "repo"
    repo.mkdir()
    head = _init_git_repo(repo)
    flags_path = _write_flags(tmp_path, "stall_detection: on\n")
    state_dir = str(tmp_path / "statedir")

    t0 = 1000.0
    res0 = _stall_check(
        ["--card", "UN01", "--worktree", str(repo),
         "--flags-path", flags_path, "--state-dir", state_dir],
        now=t0,
    )
    assert res0 == 0
    capsys.readouterr()

    # 20 minutes later, create a new untracked file
    t1 = t0 + 20 * 60
    (repo / "new_file.py").write_text("print('hello')\n")

    res1 = _stall_check(
        ["--card", "UN01", "--worktree", str(repo),
         "--flags-path", flags_path, "--state-dir", state_dir],
        now=t1,
    )
    assert res1 == 0
    assert capsys.readouterr().out.strip() == "ok"
    loaded = _read_state(_stale_state_path("UN01", state_dir))
    assert loaded.get("last_progress") == t1


def test_stall_check_no_edits_past_threshold_stalls(capsys, tmp_path):
    """No edits and no commits past the threshold still stalls (exit 4)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    head = _init_git_repo(repo)
    flags_path = _write_flags(tmp_path, "stall_detection: on\n")
    state_dir = str(tmp_path / "statedir")

    t0 = 1000.0
    _stall_check(
        ["--card", "NO01", "--worktree", str(repo),
         "--flags-path", flags_path, "--state-dir", state_dir],
        now=t0,
    )
    capsys.readouterr()

    # 20 minutes later with NO edits and NO commits
    t1 = t0 + 20 * 60
    res1 = _stall_check(
        ["--card", "NO01", "--worktree", str(repo),
         "--flags-path", flags_path, "--state-dir", state_dir],
        now=t1,
    )
    assert res1 == 4
    assert capsys.readouterr().out.strip() == "stalled"
    loaded = _read_state(_stale_state_path("NO01", state_dir))
    assert loaded.get("last_progress") == t0


def test_stall_check_edits_under_factory_or_state_do_not_count(capsys, tmp_path):
    """Edits under .factory/ or state/ dirs do not count as progress."""
    repo = tmp_path / "repo"
    repo.mkdir()
    head = _init_git_repo(repo)
    flags_path = _write_flags(tmp_path, "stall_detection: on\n")
    state_dir = str(tmp_path / "statedir")

    t0 = 1000.0
    repo_state_dir = repo / "statedir"
    _stall_check(
        ["--card", "EX01", "--worktree", str(repo),
         "--flags-path", flags_path, "--state-dir", str(repo_state_dir)],
        now=t0,
    )
    capsys.readouterr()

    # 20 minutes later, only make edits in excluded directories
    t1 = t0 + 20 * 60
    factory_dir = repo / ".factory"
    factory_dir.mkdir(parents=True, exist_ok=True)
    (factory_dir / "meta.json").write_text('{"flag": true}\n')

    state_subdir = repo / "state" / "stall"
    state_subdir.mkdir(parents=True, exist_ok=True)
    (state_subdir / "other.json").write_text('{"card": "other"}\n')

    # Also state under worktree
    (repo_state_dir / "internal.json").write_text('{"data": 1}\n')

    res1 = _stall_check(
        ["--card", "EX01", "--worktree", str(repo),
         "--flags-path", flags_path, "--state-dir", str(repo_state_dir)],
        now=t1,
    )
    assert res1 == 4
    assert capsys.readouterr().out.strip() == "stalled"


def test_stall_check_old_state_without_key_loads(capsys, tmp_path):
    """Old state files without 'worktree_fp' must still load cleanly."""
    repo = tmp_path / "repo"
    repo.mkdir()
    head = _init_git_repo(repo)
    flags_path = _write_flags(tmp_path, "stall_detection: on\n")
    state_dir = str(tmp_path / "statedir")
    Path(state_dir).mkdir(parents=True, exist_ok=True)

    t0 = 1000.0
    state_file = _stale_state_path("OLD01", state_dir)
    # Old state without 'worktree_fp' key
    _write_state(state_file, {
        "started": t0,
        "stall_minutes": STALL_MINUTES,
        "last_progress": t0,
        "last_head": head,
        "best_passed": 0,
        "best_failed": None,
        "initial_head": head,
        "card": "OLD01",
    })

    # At t0 + 20 min (past stall cap), with no edits, old state stalls
    t1 = t0 + 20 * 60
    res = _stall_check(
        ["--card", "OLD01", "--worktree", str(repo),
         "--flags-path", flags_path, "--state-dir", state_dir],
        now=t1,
    )
    assert res == 4
    assert capsys.readouterr().out.strip() == "stalled"
    # Now state file is upgraded with worktree_fp
    loaded = _read_state(state_file)
    assert loaded.get("worktree_fp") is not None


def test_worktree_fingerprint_missing_or_nongit(tmp_path):
    """Missing or non-git worktree returns None."""
    assert worktree_fingerprint(None) is None
    assert worktree_fingerprint(tmp_path / "nonexistent") is None
    # Directory exists but is not a git repo
    empty_dir = tmp_path / "not_git"
    empty_dir.mkdir()
    assert worktree_fingerprint(empty_dir) is None


# ---------------------------------------------------------------------------
# CLI robustness tests: missing --card and postflight --tests-rc
# ---------------------------------------------------------------------------

def test_hooks_missing_card_stall_check_writes_no_state(capsys, tmp_path):
    """hooks main stall-check without --card returns 0 with stderr note and writes no state."""
    state_dir = tmp_path / "statedir"
    state_dir.mkdir(parents=True, exist_ok=True)
    flags_path = _write_flags(tmp_path, "stall_detection: on\n")

    result = hooks.main([
        "stall-check",
        "--worktree", str(tmp_path),
        "--flags-path", flags_path,
        "--state-dir", str(state_dir),
    ])
    assert result == 0
    err = capsys.readouterr().err
    assert "missing --card" in err
    assert not (state_dir / "None.json").exists()


def test_hooks_missing_card_escalate_and_postflight(capsys):
    """Missing --card in escalate and postflight returns 0 with stderr note."""
    rc_esc = hooks.main(["escalate"])
    assert rc_esc == 0
    assert "missing --card" in capsys.readouterr().err

    rc_pf = hooks.main(["postflight"])
    assert rc_pf == 0
    assert "missing --card" in capsys.readouterr().err


def test_hooks_postflight_missing_tests_rc_does_not_record_pass(capsys, tmp_path):
    """Postflight with missing --tests-rc refuses reporting, warns on stderr, and exits 0."""
    flags_path = _write_flags(tmp_path, "circuit_breaker: on\n")
    result = hooks.main([
        "postflight",
        "--card", "PF-MISS",
        "--engine", "hermes",
        "--round", "1",
        "--flags-path", flags_path,
    ])
    assert result == 0
    captured = capsys.readouterr()
    assert "missing --tests-rc" in captured.err
    assert "postflight langfuse=" not in captured.out


def test_hooks_postflight_missing_verdict_and_walls_warns(capsys, tmp_path):
    """Postflight missing --verdict or --wall-s warns on stderr instead of silent defaults."""
    flags_path = _write_flags(tmp_path, "circuit_breaker: off\n")
    result = hooks.main([
        "postflight",
        "--card", "PF-WARN",
        "--engine", "hermes",
        "--round", "1",
        "--tests-rc", "0",
        "--flags-path", flags_path,
    ])
    assert result == 0
    err = capsys.readouterr().err
    assert "missing --verdict" in err
    assert "missing --wall-s" in err

