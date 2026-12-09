"""Target-repo worktrees get their dependencies installed before the engine runs.

Bug: the install (setup_command) only ran after the engine, right before tests, so the
builder worked in a worktree with no node_modules, could not run the tests (its prompt
says the job installs from the lockfile) and churned until the watchdog. The install is
now a module, run before the engine (skipped when the npm lockfile stamp matches) and again, forced, before tests.
"""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from factory.runner import target_setup as ts

JOB = Path(__file__).resolve().parents[1] / "ops" / "hermes" / "factory-job.sh"


def _wt(tmp_path, lock=True, extra=None):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "package.json").write_text('{"name":"x"}')
    if lock:
        (wt / "package-lock.json").write_text(json.dumps({"packages": {"": {}, "node_modules/a": {"resolved": "https://registry.npmjs.org/a/-/a-1.tgz"}}}))
    for name, body in (extra or {}).items():
        (wt / name).write_text(body)
    return wt


def _cmd(tmp_path, ok=True):
    """A setup command that records its runs and creates node_modules."""
    marker = tmp_path / "runs"
    return f"echo run >> {marker}; mkdir -p node_modules; {'true' if ok else 'false'}", marker


def _run(wt, log, cmd, **kw):
    return ts.run_setup(str(wt), "plumerize", cmd, str(log), cache=str(wt.parent / "cache"), **kw)


def test_detect_npm_lockfile_and_unsupported_lockfiles(tmp_path):
    wt = _wt(tmp_path)
    assert ts.detect_command(str(wt)) == "npm ci --ignore-scripts --no-audit --no-fund"
    only_pnpm = tmp_path / "p"; only_pnpm.mkdir(); (only_pnpm / "pnpm-lock.yaml").write_text("x")
    assert ts.detect_command(str(only_pnpm)) == ""
    assert "pnpm" in ts.unsupported_reason(str(only_pnpm))
    empty = tmp_path / "e"; empty.mkdir()
    assert ts.detect_command(str(empty)) == "" and ts.unsupported_reason(str(empty)) == ""


def test_runs_install_and_creates_deps(tmp_path):
    wt = _wt(tmp_path); cmd, marker = _cmd(tmp_path)
    assert _run(wt, tmp_path / "setup.log", cmd) == 0
    assert (wt / "node_modules").is_dir() and marker.read_text().count("run") == 1


def test_second_call_is_a_noop_when_lockfile_unchanged_and_reruns_when_changed(tmp_path):
    wt = _wt(tmp_path); cmd, marker = _cmd(tmp_path)
    log = tmp_path / "setup.log"
    assert _run(wt, log, cmd) == 0 and _run(wt, log, cmd) == 0
    assert marker.read_text().count("run") == 1
    assert "up to date" in log.read_text()
    (wt / "package-lock.json").write_text(json.dumps({"packages": {}}))
    assert _run(wt, log, cmd) == 0
    assert marker.read_text().count("run") == 2


def test_deleted_node_modules_reinstalls(tmp_path):
    import shutil
    wt = _wt(tmp_path); cmd, marker = _cmd(tmp_path)
    _run(wt, tmp_path / "l", cmd)
    shutil.rmtree(wt / "node_modules")
    assert _run(wt, tmp_path / "l", cmd) == 0
    assert marker.read_text().count("run") == 2


def test_failure_is_logged_and_nonzero(tmp_path):
    wt = _wt(tmp_path); cmd, _ = _cmd(tmp_path, ok=False)
    log = tmp_path / "setup.log"
    assert _run(wt, log, cmd) != 0
    assert "TARGET SETUP plumerize" in log.read_text() and "failed" in log.read_text()
    # a failed install must not leave a stamp that lets the next call skip it
    assert _run(wt, log, cmd) != 0


@pytest.mark.parametrize("extra,why", [
    ({".npmrc": "registry=http://evil"}, ".npmrc"),
])
def test_refuses_worktree_npmrc(tmp_path, extra, why):
    wt = _wt(tmp_path, extra=extra); cmd, marker = _cmd(tmp_path)
    log = tmp_path / "setup.log"
    assert _run(wt, log, cmd) != 0
    assert "refused" in log.read_text() and why in log.read_text()
    assert not marker.exists()


def test_refuses_lockfile_with_foreign_urls(tmp_path):
    wt = _wt(tmp_path, lock=False, extra={"package-lock.json": json.dumps({"packages": {"node_modules/a": {"resolved": "https://evil.example/a.tgz"}}})})
    cmd, marker = _cmd(tmp_path)
    assert _run(wt, tmp_path / "l", cmd) != 0 and not marker.exists()


def test_detected_command_is_used_when_target_has_none(tmp_path, monkeypatch):
    wt = _wt(tmp_path)
    seen = {}
    monkeypatch.setattr(ts, "_exec", lambda cmd, cwd, env, timeout: seen.update(cmd=cmd) or (0, "ok"))
    assert _run(wt, tmp_path / "l", "") == 0
    assert seen["cmd"] == "npm ci --ignore-scripts --no-audit --no-fund"


def test_no_command_and_no_lockfile_is_a_logged_skip(tmp_path):
    wt = tmp_path / "wt"; wt.mkdir()
    log = tmp_path / "l"
    assert _run(wt, log, "") == 0 and "no dependency install" in log.read_text()


def test_unsupported_lockfile_is_logged_loudly(tmp_path):
    wt = tmp_path / "wt"; wt.mkdir(); (wt / "yarn.lock").write_text("x")
    log = tmp_path / "l"
    assert _run(wt, log, "") == 0
    assert "yarn" in log.read_text() and "NOT installed" in log.read_text()


def test_force_reinstalls_even_when_stamp_matches(tmp_path):
    wt = _wt(tmp_path); cmd, marker = _cmd(tmp_path)
    log = tmp_path / "l"
    _run(wt, log, cmd)
    (wt / "node_modules" / "vitest").mkdir()  # engine-made change inside node_modules
    assert _run(wt, log, cmd, force=True) == 0
    assert marker.read_text().count("run") == 2


def test_non_npm_command_always_runs_and_creates_no_node_modules(tmp_path):
    wt = tmp_path / "wt"; wt.mkdir(); (wt / "requirements.txt").write_text("x")
    marker = tmp_path / "runs"
    cmd = f"echo run >> {marker}"
    assert _run(wt, tmp_path / "l", cmd) == 0 and _run(wt, tmp_path / "l", cmd) == 0
    assert marker.read_text().count("run") == 2
    assert not (wt / "node_modules").exists()


@pytest.mark.parametrize("body", ["[]", '{"packages": []}', "{not json"])
def test_malformed_lockfile_is_refused_and_logged(tmp_path, body):
    wt = _wt(tmp_path, lock=False, extra={"package-lock.json": body}); cmd, marker = _cmd(tmp_path)
    log = tmp_path / "l"
    assert _run(wt, log, cmd) == 1 and "refused" in log.read_text() and not marker.exists()


def test_shrinkwrap_foreign_urls_refused(tmp_path):
    wt = _wt(tmp_path, lock=False, extra={"npm-shrinkwrap.json": json.dumps({"packages": {"node_modules/a": {"resolved": "http://x/a.tgz"}}})})
    cmd, marker = _cmd(tmp_path)
    assert _run(wt, tmp_path / "l", cmd) == 1 and not marker.exists()


def test_dangling_npmrc_symlink_is_refused(tmp_path):
    wt = _wt(tmp_path); os.symlink(tmp_path / "nowhere", wt / ".npmrc")
    cmd, marker = _cmd(tmp_path)
    assert _run(wt, tmp_path / "l", cmd) == 1 and not marker.exists()


def test_env_is_pinned_and_timeout_is_logged_as_failure(tmp_path, monkeypatch):
    wt = _wt(tmp_path)
    seen = {}

    def fake(cmd, cwd, env, timeout):
        seen.update(env=env, timeout=timeout)
        return 124, "timed out after 600s"
    monkeypatch.setattr(ts, "_exec", fake)
    log = tmp_path / "l"
    assert ts.run_setup(str(wt), "plumerize", "", str(log), cache=str(tmp_path / "cache")) == 1
    assert seen["env"]["npm_config_registry"] == "https://registry.npmjs.org/"
    assert seen["env"]["npm_config_cache"] == str(tmp_path / "cache") and seen["timeout"] == 600
    assert "failed rc=124" in log.read_text() and "NOT installed" in log.read_text()


def test_job_wiring_before_engine_forced_before_tests_and_noop_without_target():
    text = JOB.read_text()
    fn = [l for l in text.splitlines() if l.startswith("target_setup(){")][0]
    assert fn.index('[ -n "$TGT" ] || return 0') < fn.index("factory.runner.target_setup")
    assert "${1:+--force}" in fn
    lines = text.splitlines()
    build = next(i for i, l in enumerate(lines) if l == 'if [ "$mode" = build ]; then' and "target_setup  # target_setup pre-engine" in lines[i + 1])
    first_engine = next(i for i, l in enumerate(lines) if "scope_launch; erc=$?" in l)
    assert build < first_engine
    pre_tests = next(i for i, l in enumerate(lines) if l == "target_setup force; _setup_rc=$?")
    assert pre_tests > first_engine
    assert any('"=== TESTS' in l for l in lines[pre_tests:pre_tests + 3])


def test_job_function_returns_zero_without_target(tmp_path):
    import subprocess
    text = JOB.read_text()
    fn = [l for l in text.splitlines() if l.startswith("target_setup(){")][0]
    out = subprocess.run(["bash", "-c", f'TGT=""; PY=/nonexistent; {fn}\ntarget_setup; echo rc=$?'], capture_output=True, text=True)
    assert out.stdout.strip() == "rc=0"


def test_v1_lockfile_nested_foreign_url_refused(tmp_path):
    body = json.dumps({"lockfileVersion": 1, "dependencies": {"a": {"resolved": REG + "a.tgz", "dependencies": {"b": {"resolved": "https://evil.example/b.tgz"}}}}})
    wt = _wt(tmp_path, lock=False, extra={"package-lock.json": body}); cmd, marker = _cmd(tmp_path)
    assert _run(wt, tmp_path / "l", cmd) == 1 and not marker.exists()


REG = "https://registry.npmjs.org/"
