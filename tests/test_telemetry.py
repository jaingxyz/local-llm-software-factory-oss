"""Tests for factory/selftune/telemetry.py (factory-43h1).

Verifies:
  - build_row produces a valid schema-v1 dict (no text fields)
  - append_row writes exactly one line; write failure still returns 0
  - read_rows skips blank/malformed lines
  - fake-HOME bash test: exactly one line per round
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.selftune import telemetry


# ── build_row tests ───────────────────────────────────────────────────

def test_build_row_has_no_text_fields(tmp_path):
    """build_row produces a schema-v1 dict with numbers/labels only."""
    row = telemetry.build_row(
        card="test-001",
        round=3,
        engine="claude",
        status="done",
        verdict="APPROVE",
        engine_rc=0,
        tests_rc=0,
        duration_s=42.5,
        card_bytes=1234,
        card_lines=50,
        prompt_tokens_peak=8192,
        wired_peak_gib=4.0,
        crash_class="oom",
    )
    # Required schema fields
    assert row["v"] == 1
    assert row["card"] == "test-001"
    assert row["round"] == 3
    assert row["engine"] == "claude"
    assert row["status"] == "done"
    assert row["verdict"] == "APPROVE"
    assert row["engine_rc"] == 0
    assert row["tests_rc"] == 0
    assert row["duration_s"] == 42.5
    assert row["card_bytes"] == 1234
    assert row["card_lines"] == 50
    assert row["prompt_tokens_peak"] == 8192
    assert row["wired_peak_gib"] == 4.0
    assert row["crash_class"] == "oom"
    assert "ts" in row
    # No text fields (prompt/response text)
    for key in ("prompt", "response", "prompt_text", "response_text", "code"):
        assert key not in row


def test_build_row_peaks_are_nullable():
    """Peak values may be None."""
    row = telemetry.build_row(
        card="test-002",
        round=1,
        engine="hermes",
    )
    assert row["prompt_tokens_peak"] is None
    assert row["wired_peak_gib"] is None


# ── append_row / read_rows tests ──────────────────────────────────────

def test_append_row_writes_one_line(tmp_path):
    """append_row writes exactly one JSON line."""
    # Patch telemetry_path to point at tmp_path
    path = str(tmp_path / "round-telemetry.jsonl")

    with patch.object(telemetry, "telemetry_path", return_value=Path(path)):
        row = telemetry.build_row(card="c1", round=1, engine="hermes")
        telemetry.append_row(row)

    lines = tmp_path.joinpath("round-telemetry.jsonl").read_text().splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["card"] == "c1"
    assert parsed["round"] == 1


def test_append_row_write_failure_is_swallowed(tmp_path):
    """An unwritable path never raises."""
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with patch.object(telemetry, "telemetry_path", return_value=blocker / "sub" / "t.jsonl"):
        telemetry.append_row(telemetry.build_row(card="c1", round=1, engine="hermes"))


def test_read_rows_skips_blank_and_malformed(tmp_path):
    """read_rows skips blank lines and malformed JSON."""
    path = str(tmp_path / "round-telemetry.jsonl")
    tmp_path.joinpath("round-telemetry.jsonl").write_text(
        '{"v": 1, "card": "good", "round": 1, "engine": "hermes"}\n'
        '\n'  # blank line
        'NOT JSON\n'  # malformed
        '{"v": 1, "card": "also_good", "round": 2, "engine": "claude"}\n'
    )

    with patch.object(telemetry, "telemetry_path", return_value=Path(path)):
        rows = telemetry.read_rows()

    assert len(rows) == 2
    assert rows[0]["card"] == "good"
    assert rows[1]["card"] == "also_good"


def test_read_rows_empty_file_returns_empty_list(tmp_path):
    """Empty file => empty list."""
    path = str(tmp_path / "round-telemetry.jsonl")
    tmp_path.joinpath("round-telemetry.jsonl").write_text("")

    with patch.object(telemetry, "telemetry_path", return_value=Path(path)):
        rows = telemetry.read_rows()

    assert rows == []


def test_read_rows_nonexistent_file_returns_empty_list():
    """Missing file => empty list (no FileNotFoundError)."""
    with patch.object(telemetry, "telemetry_path", return_value=Path("/nonexistent/path.jsonl")):
        rows = telemetry.read_rows()
    assert rows == []


# ── hook phase ────────────────────────────────────────────────────────

TEXT_KEYS = {"prompt", "response", "prompt_text", "response_text", "code", "log"}


def _hook(tmp_path, *extra):
    from factory.runner import hooks
    tasks = tmp_path / "tasks"
    tasks.mkdir(exist_ok=True)
    (tasks / "c1.md").write_text("# c1\nline two\n")
    return hooks.main(["round-telemetry", "--card", "c1", "--engine", "strands", "--round", "2",
                       "--tasks-dir", str(tasks), "--log", str(tmp_path / "none.log"), *extra])


def test_hook_writes_one_row_under_hermes_home(tmp_path):
    rc = _hook(tmp_path, "--engine-rc", "0", "--tests-rc", "1", "--verdict", "APPROVE",
               "--wall-s", "12", "--status", "done engine=strands tests=1")
    assert rc == 0
    rows = telemetry.read_rows()
    assert len(rows) == 1
    r = rows[0]
    assert str(telemetry.telemetry_path()).startswith(os.environ["HERMES_HOME"])
    assert (r["card"], r["round"], r["engine"], r["engine_rc"], r["tests_rc"]) == ("c1", 2, "strands", 0, 1)
    assert (r["card_bytes"], r["card_lines"], r["crash_class"]) == (len("# c1\nline two\n"), 2, None)
    assert not TEXT_KEYS & set(r)


def test_hook_without_rcs_still_writes_row_with_nulls(tmp_path):
    """Early abort (no engine/tests ran): rc args are omitted, the row still lands."""
    assert _hook(tmp_path, "--status", "aborted preflight-refused") == 0
    (r,) = telemetry.read_rows()
    assert r["engine_rc"] is None and r["tests_rc"] is None


def test_hook_labels_non_oom_failure(tmp_path):
    assert _hook(tmp_path, "--status", "aborted watchdog-timeout") == 0
    (r,) = telemetry.read_rows()
    assert r["crash_class"] == "timeout"


def test_hook_labels_oom_from_log(tmp_path):
    log = tmp_path / "r.log"
    log.write_text("ENGINE START engine=strands\nSession error: APIError('The model ran out of memory during generation.')\n")
    from factory.runner import hooks
    rc = hooks.main(["round-telemetry", "--card", "c1", "--engine", "strands", "--round", "1",
                     "--log", str(log), "--status", "aborted rc=1 (exit)"])
    assert rc == 0
    (r,) = telemetry.read_rows()
    assert r["crash_class"] == "oom"


@pytest.mark.parametrize("target", ["build_row", "append_row"])
def test_hook_returns_zero_when_telemetry_raises(tmp_path, target):
    with patch.object(telemetry, target, side_effect=RuntimeError("boom")):
        assert _hook(tmp_path, "--status", "done") == 0
    assert telemetry.read_rows() == []


# ── fake-HOME bash test: the shipped fin()/telemetry_write ───────────

REPO_ROOT = Path(__file__).resolve().parents[1]
JOB_SH = REPO_ROOT / "ops" / "hermes" / "factory-job.sh"


def _job_funcs() -> str:
    lines = JOB_SH.read_text().splitlines()
    i = next(i for i, l in enumerate(lines) if l.startswith("fin(){"))
    t = next(i for i, l in enumerate(lines) if l.startswith("telemetry_write(){"))
    return "\n".join(lines[i:i + 2] + [lines[t]])


def _run_round(tmp_path, body: str, rnd: int) -> subprocess.CompletedProcess:
    home = tmp_path / "home"
    jobs = home / ".hermes" / "handoffs" / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    (home / ".hermes" / "handoffs" / "tasks").mkdir(parents=True, exist_ok=True)
    (home / ".hermes" / "handoffs" / "tasks" / "c.md").write_text("spec\n")
    S = jobs / f"c.r{rnd}"
    pre = (f'card=c engine=claude round={rnd} mode=review-only WD="" PY="{sys.executable}"\n'
           f'T="{home}/.hermes/handoffs/tasks" J="{jobs}" S="{S}" log="{S}.log"\n'
           f'WT="{tmp_path}/nowt" R="{REPO_ROOT}"\n'
           'rep(){ :; }; oom_check(){ :; }; coder_fallback(){ :; }\n')
    env = {**os.environ, "HOME": str(home), "HERMES_HOME": str(home / ".hermes"),
           "PYTHONPATH": str(REPO_ROOT)}
    script = pre + _job_funcs() + "\ntrap 'rc=$?; trap - EXIT; fin $rc exit' EXIT\n" + body
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                          env=env, cwd=str(tmp_path))


def _rows(tmp_path):
    p = tmp_path / "home" / ".hermes" / "state" / "round-telemetry.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def test_bash_one_line_per_round_normal_and_early_abort(tmp_path):
    # Round 1: full round (engine + tests ran, review done).
    r1 = _run_round(tmp_path, 'erc=0; trc=0; v=APPROVE; echo "done engine=claude tests=0" > "$S.status"\nexit 0\n', 1)
    assert r1.returncode == 0, r1.stderr
    # Round 2: aborted before engine/tests ran (e.g. preflight refusal, exit 3).
    r2 = _run_round(tmp_path, 'echo "aborted preflight-refused" > "$S.status"\nexit 3\n', 2)
    assert r2.returncode == 3, r2.stderr
    # Round 3: crash mid-run (status still running) -> fin marks aborted.
    r3 = _run_round(tmp_path, 'erc=1\nfalse\n', 3)
    rows = _rows(tmp_path)
    assert [r["round"] for r in rows] == [1, 2, 3], (r1.stderr, r2.stderr, r3.stderr)
    assert (rows[0]["engine_rc"], rows[0]["tests_rc"], rows[0]["verdict"]) == (0, 0, "APPROVE")
    assert (rows[1]["engine_rc"], rows[1]["tests_rc"]) == (None, None)
    assert rows[1]["status"] == "aborted preflight-refused"
    assert rows[2]["engine_rc"] == 1 and rows[2]["status"].startswith("aborted rc=1")
    assert all(r["card_bytes"] == 5 for r in rows)


def test_bash_telemetry_failure_never_fails_job(tmp_path):
    """A broken interpreter must not change the job's exit code."""
    body = 'PY=/nonexistent/python; echo "done" > "$S.status"\nexit 0\n'
    r = _run_round(tmp_path, body, 1)
    assert r.returncode == 0, r.stderr
    assert _rows(tmp_path) == []
