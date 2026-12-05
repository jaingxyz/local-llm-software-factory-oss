"""Merge-progress watch: busy-but-not-shipping detection (card family retry/split loops)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from factory import progress_watch as pw

REPO = Path(__file__).resolve().parent.parent
NOW = time.time()  # real clock: task-file creation time (birthtime) cannot be faked
H = 3600.0


def _touch(p: Path, t: float, text: str = "") -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    os.utime(p, (t, t))
    return p


def _setup(tmp_path, merged_h_ago=7.5, queue=("x-1-recall-d",)):
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    jobs.mkdir(); tasks.mkdir()
    _touch(jobs / "x-1-recall-b.merged", NOW - merged_h_ago * H, "merged\n")
    q = tmp_path / "queue.json"
    q.write_text(json.dumps({"cards": [{"card": c} for c in queue]}))
    return jobs, tasks, q


def _run(tmp_path, jobs, tasks, q, hours=3.0, running=True):
    return pw.check(str(jobs), str(tasks), str(q), None, hours, NOW, running)


def test_family_root_strips_split_letters_only():
    assert pw.family_root("x-147-recall-c-a-a") == "x-147-recall"
    assert pw.family_root("x-147-recall-c") == "x-147-recall"
    assert pw.family_root("x-147-recall") == "x-147-recall"
    assert pw.family_root("factory-15-s5-decider-skeleton") == "factory-15-s5-decider-skeleton"


def test_recent_merge_is_ok(tmp_path):
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=1.0)
    assert _run(tmp_path, jobs, tasks, q)["status"] == "ok"


def test_empty_queue_and_nothing_running_is_ok_even_when_old(tmp_path):
    jobs, tasks, q = _setup(tmp_path, queue=())
    assert _run(tmp_path, jobs, tasks, q, running=False)["status"] == "ok"


def test_no_merge_for_hours_with_queue_flags_no_progress_even_with_active_logs(tmp_path):
    jobs, tasks, q = _setup(tmp_path)
    # a job log that changed a minute ago must not make it healthy
    _touch(jobs / "x-1-recall-c.r2.log", NOW - 60, "still going\n")
    res = _run(tmp_path, jobs, tasks, q)
    assert res["status"] == "no-progress" and res["family"] is None
    assert "7.5h" in res["summary"]


def test_split_and_retry_loop_names_the_family(tmp_path):
    jobs, tasks, q = _setup(tmp_path)
    for card, rnd, st, hrs in [("x-1-recall-c", 1, "done engine=hermes verdict=CHANGES", 6),
                               ("x-1-recall-c", 2, "aborted stalled", 5),
                               ("x-1-recall-c-a", 1, "failed empty round engine=hermes rc=0", 4),
                               ("x-1-recall-c-a", 2, "aborted stalled", 2),
                               ("x-1-recall-c-a-a", 1, "failed empty round engine=hermes rc=254", 1)]:
        _touch(jobs / f"{card}.r{rnd}.status", NOW - hrs * H, st)
    # status files before the merge do not count
    _touch(jobs / "x-1-recall-b.r1.status", NOW - 9 * H, "aborted stalled")
    _touch(tasks / "x-1-recall-f-a.md", NOW - 2 * H, "# planned slice, not a timeout split\n")
    for child in ("x-1-recall-c-a", "x-1-recall-c-a-a", "x-1-recall-c-b"):
        _touch(tasks / f"{child}.md", NOW - 2 * H, "# card\nSplit after a timeout (flag `hermes_timeout_split`).\n")
    _touch(tasks / "x-1-recall-c.md", NOW - 20 * H, "# root")
    res = _run(tmp_path, jobs, tasks, q)
    f = res["family"]
    assert res["status"] == "no-progress"
    assert f["family"] == "x-1-recall"
    assert f["rounds"] == 5 and f["bad_rounds"] == 4 and f["split_children"] == 3  # planned slice not counted
    assert "x-1-recall keeps looping" in res["summary"]


def test_done_marker_and_git_merge_count_as_progress(tmp_path):
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=7.5)
    assert _run(tmp_path, jobs, tasks, q)["status"] == "no-progress"
    _touch(tasks / "x-1-recall-c.done", NOW - 1 * H, "merged by hand\n")
    assert _run(tmp_path, jobs, tasks, q)["status"] == "ok"


def test_falls_back_to_git_merge_time_without_markers(tmp_path):
    repo = tmp_path / "r"; repo.mkdir()
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_COMMITTER_DATE="2027-01-01T00:00:00", GIT_AUTHOR_DATE="2027-01-01T00:00:00")
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], env=env, check=True, capture_output=True)
    run("init", "-q", "-b", "main"); run("commit", "-q", "--allow-empty", "-m", "base")
    run("checkout", "-q", "-b", "f"); run("commit", "-q", "--allow-empty", "-m", "feat")
    run("checkout", "-q", "main"); run("merge", "-q", "--no-ff", "f", "-m", "merge f")
    jobs = tmp_path / "jobs"; jobs.mkdir()
    t = pw.last_merge_time(str(jobs), str(repo))
    assert t is not None and abs(t - 1798761600) < 86400


def test_cli_exit_codes_and_json(tmp_path):
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=0.0)
    # recent marker -> ok (rc 0); an old marker -> no-progress (rc 3)
    _touch(jobs / "x-1-recall-b.merged", 1.0)  # epoch: extremely old
    cmd = [sys.executable, "-m", "factory.progress_watch", "--jobs-dir", str(jobs), "--tasks-dir", str(tasks),
           "--queue-file", str(q), "--json"]
    r = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True)
    assert r.returncode == 3 and json.loads(r.stdout)["status"] == "no-progress"


def test_reaper_sends_one_escalation_per_hour(tmp_path):
    home = tmp_path / "home"
    (home / ".hermes/bin").mkdir(parents=True)
    log = tmp_path / "reports.log"
    rep = home / ".hermes/bin/factory-report.sh"
    rep.write_text(f'#!/bin/bash\necho "$@" >> {log}\n'); rep.chmod(0o755)
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=0.0)
    _touch(jobs / "x-1-recall-b.merged", 1.0)
    # Isolated repo: no merge commits on main. Using the real checkout would let
    # last_merge_time see a recent hand or factory merge and treat the run as healthy.
    fake_repo = tmp_path / "repo"
    (fake_repo / "factory").mkdir(parents=True)
    (fake_repo / "factory" / "__init__.py").write_text("")
    (fake_repo / "factory" / "progress_watch.py").write_bytes((REPO / "factory" / "progress_watch.py").read_bytes())
    # The reaper also runs health_watch when a .merged marker exists; a stub keeps that path silent.
    (fake_repo / "factory" / "health_watch.py").write_text(
        'import sys\nprint("health watch: healthy: test stub")\nsys.exit(0)\n'
    )
    env = dict(os.environ, HOME=str(home), FACTORY_JOBS_DIR=str(jobs), FACTORY_TASKS_DIR=str(tasks),
               FACTORY_QUEUE_FILE=str(q), FACTORY_REPO=str(fake_repo), FACTORY_PY=sys.executable,
               HERMES_HOME=str(home / ".hermes"), REAPER_PS="echo")
    for _ in range(2):
        subprocess.run(["bash", str(REPO / "ops/hermes/factory-status-reaper.sh")], env=env,
                       capture_output=True, text=True, check=False)
    lines = log.read_text().splitlines()
    assert len(lines) == 1 and lines[0].startswith("factory escalation progress watch: no-progress")
