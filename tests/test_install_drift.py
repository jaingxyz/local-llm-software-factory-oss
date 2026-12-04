"""Tests for factory.install_drift: parse the install FILES table, classify
stale / missing / host-diverged / ok, and never overwrite the host copy."""
from __future__ import annotations

import os
import time
from pathlib import Path

from factory import install_drift as idr

REPO = Path(__file__).resolve().parents[1]


def test_parse_files_table_matches_repo_install_sh():
    entries = idr.parse_files_table((REPO / "ops" / "install.sh").read_text())
    srcs = [s for s, _ in entries]
    dests = [d for _, d in entries]
    assert "factory-job.sh" in srcs
    assert "factory-merge-pr.sh" in srcs
    assert "factory-status-reaper.sh" in srcs
    assert any(d == "$SCRIPTS_DIR/factory-job.sh" for d in dests)
    assert any(d == "$BIN_DIR/factory-merge-pr.sh" for d in dests)
    # new-round.sh is installed to both bin and scripts
    assert dests.count("$BIN_DIR/new-round.sh") == 1
    assert dests.count("$SCRIPTS_DIR/new-round.sh") == 1
    assert len(entries) >= 12


def test_check_ok_and_does_not_write(tmp_path):
    repo, hermes = tmp_path / "repo", tmp_path / "hermes"
    (repo / "ops" / "hermes").mkdir(parents=True)
    src = repo / "ops" / "hermes" / "factory-job.sh"
    src.write_text("#!/bin/bash\necho job\n")
    dest = hermes / "scripts" / "factory-job.sh"
    dest.parent.mkdir(parents=True)
    dest.write_text(src.read_text())
    install = repo / "ops" / "install.sh"
    install.write_text('declare -a FILES=(\n  "factory-job.sh:$SCRIPTS_DIR/factory-job.sh"\n)\n')
    before = dest.stat().st_mtime
    res = idr.check(str(repo), hermes_home=str(hermes), install_sh=str(install))
    assert res["status"] == "ok"
    assert res["files"][0]["status"] == "ok"
    assert dest.read_text() == src.read_text()
    assert dest.stat().st_mtime == before  # not overwritten


def test_check_reports_stale_missing_and_host_diverged(tmp_path):
    repo, hermes = tmp_path / "repo", tmp_path / "hermes"
    (repo / "ops" / "hermes").mkdir(parents=True)
    job = repo / "ops" / "hermes" / "factory-job.sh"
    merge = repo / "ops" / "hermes" / "factory-merge-pr.sh"
    report = repo / "ops" / "hermes" / "factory-report.sh"
    job.write_text("repo-job\n")
    merge.write_text("repo-merge\n")
    report.write_text("repo-report\n")
    (hermes / "scripts").mkdir(parents=True)
    (hermes / "bin").mkdir(parents=True)
    # stale: dest older and different
    stale = hermes / "scripts" / "factory-job.sh"
    stale.write_text("old-job\n")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    os.utime(job, (time.time(), time.time()))
    # missing: factory-merge-pr.sh not installed
    # host-diverged: dest newer and different
    host = hermes / "bin" / "factory-report.sh"
    host.write_text("host-only-report\n")
    future = time.time() + 3600
    os.utime(host, (future, future))
    os.utime(report, (time.time() - 7200, time.time() - 7200))
    install = repo / "ops" / "install.sh"
    install.write_text(
        'declare -a FILES=(\n'
        '  "factory-job.sh:$SCRIPTS_DIR/factory-job.sh"\n'
        '  "factory-merge-pr.sh:$BIN_DIR/factory-merge-pr.sh"\n'
        '  "factory-report.sh:$BIN_DIR/factory-report.sh"\n'
        ')\n'
    )
    res = idr.check(str(repo), hermes_home=str(hermes), install_sh=str(install))
    assert res["status"] == "drift"
    by_src = {f["src"]: f["status"] for f in res["files"]}
    assert by_src["ops/hermes/factory-job.sh"] == "stale"
    assert by_src["ops/hermes/factory-merge-pr.sh"] == "missing"
    assert by_src["ops/hermes/factory-report.sh"] == "host-diverged"
    # still never overwrites
    assert stale.read_text() == "old-job\n"
    assert host.read_text() == "host-only-report\n"
    assert not (hermes / "bin" / "factory-merge-pr.sh").exists()


def test_check_skips_when_install_sh_missing(tmp_path):
    res = idr.check(str(tmp_path / "no-repo"), hermes_home=str(tmp_path / "hermes"))
    assert res["status"] == "skipped"
    assert res["files"] == []


def test_cli_exit_codes(tmp_path):
    import subprocess, sys
    repo, hermes = tmp_path / "repo", tmp_path / "hermes"
    (repo / "ops" / "hermes").mkdir(parents=True)
    src = repo / "ops" / "hermes" / "factory-job.sh"
    src.write_text("job\n")
    dest = hermes / "scripts" / "factory-job.sh"
    dest.parent.mkdir(parents=True)
    dest.write_text("job\n")
    install = repo / "ops" / "install.sh"
    install.write_text('declare -a FILES=(\n  "factory-job.sh:$SCRIPTS_DIR/factory-job.sh"\n)\n')
    cmd = [sys.executable, "-m", "factory.install_drift", "--repo", str(repo),
           "--hermes-home", str(hermes), "--install-sh", str(install)]
    env = dict(os.environ, PYTHONPATH=str(REPO))
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=str(REPO), env=env)
    assert r.returncode == 0, r.stderr
    dest.write_text("stale\n")
    os.utime(dest, (time.time() - 3600, time.time() - 3600))
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=str(REPO), env=env)
    assert r.returncode == 1
    assert "stale" in r.stdout

def test_classify_stale_when_host_is_newer_than_commit_but_older_than_repo_file(tmp_path):
    """A stale install after the PR commit was authored must not be called host-diverged."""
    src = tmp_path / "repo-file.sh"
    dest = tmp_path / "host-file.sh"
    src.write_text("new\n")
    dest.write_text("old\n")
    now = time.time()
    os.utime(src, (now, now))
    os.utime(dest, (now - 60, now - 60))  # newer than a days-old commit, older than repo file
    assert idr.classify(src, dest, repo_ts=now - 86400) == "stale"
    os.utime(dest, (now + 60, now + 60))
    assert idr.classify(src, dest) == "host-diverged"
