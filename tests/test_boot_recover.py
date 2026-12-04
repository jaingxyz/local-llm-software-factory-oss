"""Card 28: ops/hermes/factory-boot-recover.sh — offline tests (fake ps, hermes, new-round.sh, report)."""
import json
import os
import subprocess
import sys
import time

from tests.toolchain_env import broken_shim_dir

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, "ops", "hermes", "factory-boot-recover.sh")

LOGGER = """#!{py}
import json, os, sys
open(os.environ["{var}"], "a").write(json.dumps(sys.argv[1:]) + "\\n")
sys.exit(int(os.environ.get("{var}_RC", "0")))
"""


class Env:
    def __init__(self, tmp_path):
        self.home = tmp_path / "home"
        self.jobs = self.home / ".hermes" / "handoffs" / "jobs"
        self.tasks = self.home / ".hermes" / "handoffs" / "tasks"
        self.scripts = self.home / ".hermes" / "scripts"
        for d in (self.jobs, self.tasks, self.scripts):
            d.mkdir(parents=True)
        bin_ = tmp_path / "bin"
        bin_.mkdir()
        self.calls, self.reports = tmp_path / "new-round.calls", tmp_path / "report.calls"
        self.ps, self.crons = tmp_path / "ps.txt", tmp_path / "crons.txt"
        self.ps.write_text("1 /sbin/launchd\n")
        self.crons.write_text("")
        for name, var in (("new-round.sh", "NR_LOG"), ("factory-report.sh", "REP_LOG")):
            p = bin_ / name
            p.write_text(LOGGER.format(py=sys.executable, var=var))
            p.chmod(0o755)
        hermes = bin_ / "hermes"
        hermes.write_text(f"#!/bin/sh\n[ \"$1 $2\" = 'cron list' ] && exec cat '{self.crons}'\nexit 1\n")
        hermes.chmod(0o755)
        # Configured interpreter. A PATH-front python3 that exits non-zero stands in for
        # Apple's /usr/bin/python3 CLT shim; the script must run this interpreter.
        self.py_log = tmp_path / "configured-python.log"
        configured = tmp_path / "configured-python"
        qpy = sys.executable.replace("'", "'\\''")
        configured.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$*\" >> '{self.py_log}'\n"
            f"exec '{qpy}' \"$@\"\n"
        )
        configured.chmod(0o755)
        shim = broken_shim_dir(tmp_path)
        self.env = dict(os.environ, HOME=str(self.home), NEW_ROUND=str(bin_ / "new-round.sh"),
                        FACTORY_REPORT=str(bin_ / "factory-report.sh"), HERMES_BIN=str(hermes),
                        BOOT_RECOVER_PS=f"cat {self.ps}", BOOT_TIME=str(time.time() - 600),
                        NR_LOG=str(self.calls), REP_LOG=str(self.reports),
                        FACTORY_PYTHON=str(configured),
                        PATH=f"{shim}:{os.environ.get('PATH', '')}")
        for k in ("FACTORY_JOBS_DIR", "FACTORY_TASKS_DIR", "BOOT_RECOVER_STALE_MIN",
                  "BOOT_RECOVER_MAX_AGE_H", "GARVIS_VENV_PYTHON"):
            self.env.pop(k, None)

    def round(self, card, rnd, status="running", engine="strands", mode="build", age=3600):
        st, log = self.jobs / f"{card}.r{rnd}.status", self.jobs / f"{card}.r{rnd}.log"
        st.write_text(status + "\n")
        log.write_text(f"=== Thu Oct 29 card={card} engine={engine} round={rnd} mode={mode}\nstuff\n")
        (self.tasks / f"{card}.md").write_text("# card\n")
        t = time.time() - age
        for p in (st, log):
            os.utime(p, (t, t))
        return st

    def run(self, *args):
        before = self.py_log.read_text() if self.py_log.exists() else ""
        res = subprocess.run(["bash", SCRIPT, *args], env=self.env, capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, res.stderr
        after = self.py_log.read_text() if self.py_log.exists() else ""
        assert after != before, (
            "factory-boot-recover.sh did not run FACTORY_PYTHON "
            f"(stderr={res.stderr!r})"
        )
        return res.stdout

    def relaunches(self):
        return [json.loads(l) for l in self.calls.read_text().splitlines()] if self.calls.exists() else []


def test_stale_round_marked_interrupted_and_relaunched_once(tmp_path):
    e = Env(tmp_path)
    st = e.round("factory-50-a", 2)
    out = e.run()
    lines = st.read_text().splitlines()
    assert lines[0].startswith("interrupted boot-recover") and "status predates boot" in lines[0]
    assert lines[1] == "was: running"  # original content kept
    assert "BOOT-RECOVER: round marked interrupted" in (e.jobs / "factory-50-a.r2.log").read_text()
    assert "stuff" in (e.jobs / "factory-50-a.r2.log").read_text()
    assert e.relaunches() == [["factory-50-a", "strands", "2"]]
    assert (e.jobs / "factory-50-a.r2.boot-recovered").exists()
    assert "relaunched via new-round.sh" in out
    assert "relaunched" in (e.jobs / "boot-recover.log").read_text()
    # idempotent: a second pass changes nothing and does not relaunch again
    before = st.read_text()
    assert e.run() == ""
    assert st.read_text() == before
    assert len(e.relaunches()) == 1


def test_live_round_never_touched(tmp_path):
    e = Env(tmp_path)
    st = e.round("factory-51-b", 1)
    e.ps.write_text(f"/bin/bash {e.home}/.hermes/scripts/factory-job.sh factory-51-b strands 1 build\n")
    e.run()
    assert st.read_text() == "running\n"
    assert e.relaunches() == []


def test_orphaned_engine_in_worktree_counts_as_live(tmp_path):
    e = Env(tmp_path)
    st = e.round("factory-51-c", 1)
    e.ps.write_text(f"python strands_session.py {e.home}/code/factory-wt/factory-51-c prompt\n")
    e.run()
    assert st.read_text() == "running\n"
    assert e.relaunches() == []


def test_recent_round_without_process_left_alone(tmp_path):
    e = Env(tmp_path)
    st = e.round("factory-52-c", 1, age=60)  # newer than boot and idle < 20 min
    e.run()
    assert st.read_text() == "running\n"
    assert e.relaunches() == []


def test_crash_without_reboot_detected_after_idle(tmp_path):
    e = Env(tmp_path)
    e.env["BOOT_TIME"] = str(time.time() - 86400)
    st = e.round("factory-52-d", 1, age=30 * 60)
    e.run()
    assert st.read_text().startswith("interrupted boot-recover") and "idle 30m" in st.read_text()
    assert e.relaunches() == [["factory-52-d", "strands", "1"]]


def test_held_card_marked_but_not_relaunched(tmp_path):
    e = Env(tmp_path)
    st = e.round("factory-53-d", 1)
    (e.tasks / "factory-53-d.hold").write_text("parked\n")
    out = e.run()
    assert st.read_text().startswith("interrupted boot-recover")
    assert "held card; not relaunched" in out
    assert e.relaunches() == []
    assert (e.tasks / "factory-53-d.hold").exists()


def test_held_via_superseded_spec_and_mirror_state(tmp_path):
    e = Env(tmp_path)
    e.round("factory-53-e", 1)
    (e.tasks / "factory-53-e.md").write_text("# SUPERSEDED by factory-60\n")
    e.round("factory-53-f", 1)
    (e.jobs / "kanban-sync-state.json").write_text(json.dumps({"factory-53-f": {"key": "held"}}))
    e.run()
    assert e.relaunches() == []


def test_dry_run_writes_nothing(tmp_path):
    e = Env(tmp_path)
    st = e.round("factory-54-e", 3, engine="hermes")
    out = e.run("--dry-run")
    assert "[dry-run] factory-54-e r3: marked interrupted" in out
    assert "would relaunch" in out and "factory-54-e hermes 3" in out
    assert st.read_text() == "running\n"
    assert e.relaunches() == []
    assert not (e.jobs / "boot-recover.log").exists()
    assert not (e.jobs / "factory-54-e.r3.boot-recovered").exists()


def test_one_local_agent_at_a_time(tmp_path):
    e = Env(tmp_path)
    e.round("factory-55-f", 1)
    e.round("factory-56-g", 4)
    out = e.run()
    assert e.relaunches() == [["factory-55-f", "strands", "1"]]
    assert "factory-56-g r4: relaunch deferred" in out
    assert (e.jobs / "factory-56-g.r4.status").read_text().startswith("interrupted boot-recover")
    # the first relaunch's cron is still pending -> the second stays deferred
    e.crons.write_text("abc123 [active]\n  Name: fj-factory-55-f-r1\n")
    assert "relaunch deferred (active cron fj-factory-55-f-r1)" in e.run()
    assert len(e.relaunches()) == 1
    # a live local agent on another card also defers it
    e.crons.write_text("")
    e.ps.write_text("/bin/bash factory-job.sh factory-99-z strands 1 build\n")
    assert "a local agent is running" in e.run()
    assert len(e.relaunches()) == 1
    # slot free -> the deferred round is relaunched on a later pass
    e.ps.write_text("1 /sbin/launchd\n")
    e.run()
    assert e.relaunches()[-1] == ["factory-56-g", "strands", "4"]


def test_unreadable_cron_list_fails_closed(tmp_path):
    e = Env(tmp_path)
    e.round("factory-57-h", 1)
    e.env["HERMES_BIN"] = "/nonexistent/hermes"
    assert "cannot read hermes cron list" in e.run()
    assert e.relaunches() == []


def test_process_list_failure_does_nothing(tmp_path):
    e = Env(tmp_path)
    st = e.round("factory-58-i", 1)
    e.env["BOOT_RECOVER_PS"] = "false"
    assert "fail closed" in e.run()
    assert st.read_text() == "running\n"


def test_reviewer_and_review_only_passed_through(tmp_path):
    e = Env(tmp_path)
    e.round("factory-59-j", 2, engine="claude", mode="review-only")
    (e.scripts / "fj-factory-59-j-claude-r2.sh").write_text("#!/bin/bash\nexport FACTORY_REVIEWER=claude\n")
    e.run()
    assert e.relaunches() == [["factory-59-j", "claude", "2", "--reviewer", "claude", "--review-only"]]


def test_relaunch_failure_reported_and_not_retried(tmp_path):
    e = Env(tmp_path)
    e.round("factory-60-k", 1)
    e.env["NR_LOG_RC"] = "1"
    assert "relaunch FAILED rc=1" in e.run()
    assert len(e.relaunches()) == 1
    reports = [json.loads(l) for l in e.reports.read_text().splitlines()]
    assert reports[0][:2] == ["factory-60-k", "needs-action"]
    e.run()
    assert len(e.relaunches()) == 1  # once only


def test_old_rounds_not_relaunched(tmp_path):
    e = Env(tmp_path)
    st = e.round("factory-61-l", 1, age=5 * 86400)
    assert "older than 48h; not relaunched" in e.run()
    assert st.read_text().startswith("interrupted boot-recover")
    assert e.relaunches() == []


def test_finished_rounds_ignored(tmp_path):
    e = Env(tmp_path)
    st = e.round("factory-62-m", 1, status="done engine=strands tests=0 verdict=APPROVE")
    assert e.run() == ""
    assert st.read_text().startswith("done")
