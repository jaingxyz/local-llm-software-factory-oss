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


@pytest.fixture(autouse=True)
def _no_live_merge_helper(monkeypatch):
    """The progress watch asks whether a real factory-merge-pr.sh is alive; unit tests that do not
    pass their own proc_runner must not see the host's merge helper."""
    real = pw.merge_helper_running

    def guarded(jobs_dir, now, proc_runner=None):
        if proc_runner is None:
            return None
        return real(jobs_dir, now, proc_runner)

    monkeypatch.setattr(pw, "merge_helper_running", guarded)


def _clean_environ() -> dict:
    """os.environ without GIT_DIR/GIT_WORK_TREE, so the caller's git env cannot shadow a fake repo."""
    return {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE")}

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
    env = dict(_clean_environ(), GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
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
    # factory-merge-pr.sh runs this suite while it is alive: keep the CLI off the host's merge helper
    env = dict(_clean_environ(), FACTORY_PROGRESS_WATCH_NO_MERGE_PROC="1")
    r = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, env=env)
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
    env = dict(_clean_environ(), FACTORY_PROGRESS_WATCH_NO_MERGE_PROC="1",
               HOME=str(home), FACTORY_JOBS_DIR=str(jobs), FACTORY_TASKS_DIR=str(tasks),
               FACTORY_QUEUE_FILE=str(q), FACTORY_REPO=str(fake_repo), FACTORY_PY=sys.executable,
               HERMES_HOME=str(home / ".hermes"), REAPER_PS="echo")
    for _ in range(2):
        subprocess.run(["bash", str(REPO / "ops/hermes/factory-status-reaper.sh")], env=env,
                       capture_output=True, text=True, check=False)
    lines = log.read_text().splitlines()
    assert len(lines) == 1 and lines[0].startswith("factory escalation progress watch: no-progress")


# --- 2026-12-08: false "no progress" while a merge was in progress (any target repo) -------------

class _FakeProc:
    """proc_runner answering pgrep/ps like factory.merge_aware expects."""

    def __init__(self, answers):
        self.answers = answers

    def __call__(self, cmd):
        joined = " ".join(cmd)
        for prefix, (rc, out) in self.answers.items():
            if joined.startswith(prefix):
                return subprocess.CompletedProcess(cmd, rc, out, "")
        return subprocess.CompletedProcess(cmd, 1, "", "")


def _merge_helper(card, etime="05:00"):
    return _FakeProc({"pgrep -lf factory-merge-pr.sh": (0, f"4242 bash $HOME/.hermes/bin/factory-merge-pr.sh {card}\n"),
                      "ps -o etime=": (0, f"  {etime}\n")})


def _no_procs():
    return _FakeProc({})


def test_running_merge_helper_counts_as_progress(tmp_path):
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=7.5)
    res = pw.check(str(jobs), str(tasks), str(q), None, 3.0, NOW, True,
                   proc_runner=_merge_helper("factory-182-plum-session-store"))
    assert res["status"] == "ok"
    assert "merge helper running" in res["summary"]


def test_hung_merge_helper_does_not_hide_no_progress(tmp_path):
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=7.5)
    res = pw.check(str(jobs), str(tasks), str(q), None, 3.0, NOW, True,
                   proc_runner=_merge_helper("factory-182-plum-session-store", etime="02:00:00"))
    assert res["status"] == "no-progress"


def test_new_target_repo_merged_marker_counts_as_last_merge(tmp_path):
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=7.5)
    # a card for a brand-new target repo, no per-project config anywhere
    _touch(jobs / "factory-999-newapp-x.merged", NOW - 0.5 * H, "PR=https://github.com/example/newapp/pull/1\n")
    res = pw.check(str(jobs), str(tasks), str(q), None, 3.0, NOW, True, proc_runner=_no_procs())
    assert res["status"] == "ok"
    assert abs(res["last_merge_ts"] - (NOW - 0.5 * H)) < 2
    assert res["last_merge_source"] == "jobs/factory-999-newapp-x.merged"


def test_merge_pending_marker_counts_until_merged_marker_is_written(tmp_path):
    # target-repo merge: merge script exited 0, jobs/<card>.merge-pending written, .merged comes later
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=7.5)
    _touch(jobs / "factory-182-plum-session-store.merge-pending", NOW - 0.1 * H, "merge script ok\n")
    res = pw.check(str(jobs), str(tasks), str(q), None, 3.0, NOW, True, proc_runner=_no_procs())
    assert res["status"] == "ok"
    assert res["last_merge_source"] == "jobs/factory-182-plum-session-store.merge-pending"


def test_cleared_merge_pending_marker_still_counts_as_a_merge(tmp_path):
    # the pending marker is renamed to .merge-pending.cleared-<ts> once .merged is written; it still
    # records that the merge script finished ok
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=7.5)
    _touch(jobs / "factory-999-newapp-x.merge-pending.cleared-20261208-160824", NOW - 0.2 * H, "x\n")
    res = pw.check(str(jobs), str(tasks), str(q), None, 3.0, NOW, True, proc_runner=_no_procs())
    assert res["status"] == "ok"


def test_nothing_merging_and_old_markers_still_no_progress(tmp_path):
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=7.5)
    _touch(jobs / "factory-182-plum-session-store.merge-pending.cleared-20261208-120000", NOW - 5 * H, "x\n")
    res = pw.check(str(jobs), str(tasks), str(q), None, 3.0, NOW, True, proc_runner=_no_procs())
    assert res["status"] == "no-progress"


def test_env_override_skips_live_merge_helper_check(tmp_path, monkeypatch):
    # subprocess: the in-process autouse fixture does not apply, and a fake pgrep on PATH reports a helper
    fake_bin = tmp_path / "bin"; fake_bin.mkdir()
    pg = fake_bin / "pgrep"
    pg.write_text("#!/bin/sh\necho \"4242 bash $HOME/.hermes/bin/factory-merge-pr.sh factory-999-newapp-x\"\n")
    pg.chmod(0o755)
    ps = fake_bin / "ps"
    ps.write_text("#!/bin/sh\necho \"  05:00\"\n")
    ps.chmod(0o755)
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    jobs.mkdir(); tasks.mkdir()
    q = tmp_path / "queue.json"
    q.write_text(json.dumps({"cards": [{"card": "factory-999-newapp-x"}]}))
    cmd = [sys.executable, "-m", "factory.progress_watch", "--jobs-dir", str(jobs), "--tasks-dir", str(tasks),
           "--queue-file", str(q), "--json"]
    base = {k: v for k, v in _clean_environ().items() if k != pw.NO_MERGE_PROC_ENV}
    base["PATH"] = f"{fake_bin}:{os.environ.get('PATH', '')}"
    seen = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, env=base)
    skipped = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True,
                             env=dict(base, FACTORY_PROGRESS_WATCH_NO_MERGE_PROC="1"))
    assert json.loads(seen.stdout)["merge_helper"] == "merge helper running for factory-999-newapp-x"
    assert json.loads(skipped.stdout)["merge_helper"] is None


def test_live_helper_with_no_merge_on_record_is_ok(tmp_path):
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    jobs.mkdir(); tasks.mkdir()
    q = tmp_path / "queue.json"
    q.write_text(json.dumps({"cards": [{"card": "factory-999-newapp-x"}]}))
    res = pw.check(str(jobs), str(tasks), str(q), None, 3.0, NOW, True,
                   proc_runner=_merge_helper("factory-999-newapp-x"))
    assert res["status"] == "ok" and res["last_merge_ts"] is None
    assert res["merge_helper"] == "merge helper running for factory-999-newapp-x"
    assert "a merge in progress counts as progress" in res["summary"]


def test_live_helper_with_recent_merge_reports_last_merge(tmp_path):
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=1.0)
    res = pw.check(str(jobs), str(tasks), str(q), None, 3.0, NOW, True,
                   proc_runner=_merge_helper("factory-182-plum-session-store"))
    assert res["status"] == "ok" and "under the 3h line" in res["summary"]
    assert res["merge_helper"]


def test_cleared_marker_source_is_reported(tmp_path):
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=7.5)
    _touch(jobs / "factory-999-newapp-x.merge-pending.cleared-20261208-160824", NOW - 0.2 * H, "x\n")
    res = pw.check(str(jobs), str(tasks), str(q), None, 3.0, NOW, True, proc_runner=_no_procs())
    assert res["last_merge_source"] == "jobs/factory-999-newapp-x.merge-pending.cleared-20261208-160824"


def _merge_log(jobs, card, started, written):
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(started))
    return _touch(jobs / f"{card}.merge-{stamp}.log", written, "=== merge\n")


def test_old_helper_with_fresh_own_log_is_progressing(tmp_path):
    # helper alive 2h, but its own merge log was written 5 min ago: progressing, not hung
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=7.5)
    _merge_log(jobs, "factory-182-plum-session-store", NOW - 2 * H, NOW - 300)
    res = pw.check(str(jobs), str(tasks), str(q), None, 3.0, NOW, True,
                   proc_runner=_merge_helper("factory-182-plum-session-store", etime="02:00:00"))
    assert res["status"] == "ok"


def test_old_helper_with_old_own_log_is_hung(tmp_path):
    jobs, tasks, q = _setup(tmp_path, merged_h_ago=7.5)
    _merge_log(jobs, "factory-182-plum-session-store", NOW - 2 * H, NOW - 90 * 60)
    res = pw.check(str(jobs), str(tasks), str(q), None, 3.0, NOW, True,
                   proc_runner=_merge_helper("factory-182-plum-session-store", etime="02:00:00"))
    assert res["status"] == "no-progress"
