"""factory-122: merge-helper pytest runs skip live-model tests via FACTORY_SKIP_LIVE=1.

Fixture-only: a fake $PY records its environment; no live model on :8000 is contacted.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MERGE_PR = REPO / "ops" / "hermes" / "factory-merge-pr.sh"
LIVE = "tests/test_strands_session_live.py"


def _fake_py(tmp_path: Path) -> tuple[Path, Path]:
    """A fake interpreter that dumps argv + selected env to a JSON file and exits 0."""
    out = tmp_path / "env.json"
    fake = tmp_path / "fakepy"
    fake.write_text(
        "#!/bin/sh\n"
        f"printf '{{\"skip\": \"%s\", \"argv\": \"%s\"}}' \"$FACTORY_SKIP_LIVE\" \"$*\" > '{out}'\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return fake, out


def _pytest_lines(text: str) -> list[str]:
    return [l for l in text.splitlines() if l.startswith('( cd "$TW" &&') and "-m pytest" in l]


def test_both_merge_pytest_invocations_set_skip_live():
    lines = _pytest_lines(MERGE_PR.read_text(encoding="utf-8"))
    assert len(lines) == 2, lines
    assert any("pretests.log" in l for l in lines)
    assert any(".tests.log" in l for l in lines)
    for l in lines:
        assert "FACTORY_SKIP_LIVE=1" in l.split("-m pytest", 1)[0]


def test_merge_pytest_process_env_has_skip_live(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_SKIP_LIVE", raising=False)
    fake, out = _fake_py(tmp_path)
    tw = tmp_path / "tw"
    tw.mkdir()
    for line in _pytest_lines(MERGE_PR.read_text(encoding="utf-8")):
        out.unlink(missing_ok=True)
        env = {k: v for k, v in os.environ.items() if k != "FACTORY_SKIP_LIVE"}
        env.update(TW=str(tw), PY=str(fake), J=str(tmp_path), card="c", ts="1")
        r = subprocess.run(["bash", "-c", line + "; exit $?"], env=env, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        got = json.loads(out.read_text())
        assert got["skip"] == "1", line
        assert "-m pytest" in got["argv"]


def test_flake_retry_sets_skip_live(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_SKIP_LIVE", raising=False)
    text = MERGE_PR.read_text(encoding="utf-8")
    helper = text.split("_tolerate_live_flakes() {", 1)[1].split("\n}\n", 1)[0]
    body = helper.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    assert 'FACTORY_SKIP_LIVE="1"' in body
    script = tmp_path / "helper.py"
    script.write_text(body, encoding="utf-8")
    fake, out = _fake_py(tmp_path)
    flake = f"{LIVE}::test_strands_session_live_edit_one_line"
    log = tmp_path / "pretests.log"
    log.write_text(f"FAILED {flake} - AssertionError\n1 failed, 10 passed\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "FACTORY_SKIP_LIVE"}
    r = subprocess.run(
        [sys.executable, str(script), str(tmp_path), str(fake), str(log), "1", flake],
        env=env, capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "0"
    got = json.loads(out.read_text())
    assert got["skip"] == "1"
    assert flake in got["argv"]


def test_live_file_fully_skipped_with_skip_live():
    env = dict(os.environ, FACTORY_SKIP_LIVE="1", PYTHONDONTWRITEBYTECODE="1")
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rs", LIVE],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=120,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "2 skipped" in r.stdout, r.stdout
    assert "passed" not in r.stdout and "failed" not in r.stdout, r.stdout
    assert "FACTORY_SKIP_LIVE=1" in r.stdout or "FACTORY_RUN_LIVE=1" in r.stdout, r.stdout

def test_live_file_skipped_by_default(monkeypatch):
    """Host-suite default: live tests skip unless FACTORY_RUN_LIVE=1."""
    monkeypatch.delenv("FACTORY_SKIP_LIVE", raising=False)
    monkeypatch.delenv("FACTORY_RUN_LIVE", raising=False)
    env = {k: v for k, v in os.environ.items()
           if k not in ("FACTORY_SKIP_LIVE", "FACTORY_RUN_LIVE")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", LIVE, "-rs"],
        cwd=str(REPO), env=env, capture_output=True, text=True, timeout=120,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "2 skipped" in r.stdout, r.stdout
    assert "FACTORY_RUN_LIVE=1" in (r.stdout + r.stderr)


def test_live_file_runs_only_when_run_live_set(monkeypatch):
    """FACTORY_RUN_LIVE=1 is still honoured as an opt-in; SKIP_LIVE=1 wins."""
    from tests.test_strands_session_live import _live_enabled
    monkeypatch.delenv("FACTORY_SKIP_LIVE", raising=False)
    monkeypatch.setenv("FACTORY_RUN_LIVE", "1")
    assert _live_enabled() is True
    monkeypatch.setenv("FACTORY_SKIP_LIVE", "1")
    assert _live_enabled() is False
    monkeypatch.delenv("FACTORY_SKIP_LIVE", raising=False)
    monkeypatch.delenv("FACTORY_RUN_LIVE", raising=False)
    assert _live_enabled() is False

