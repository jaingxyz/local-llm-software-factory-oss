"""factory-61: guarded migration to the claim lane + rollback (fake Hermes home, fake CLI;
never touches ~/.hermes, the live board DB, config.yaml or cron)."""
import json
import os
import sqlite3
from pathlib import Path

import pytest

from fake_hermes_kanban import FakeHermes
from factory.kanban import claim_lane as cl
from factory.kanban import lane_migrate as lm
from factory.kanban.board import KanbanBoard

SYNC_LINE = ('( perl -e "alarm 240; exec @ARGV" "$HOME/.hermes/bin/factory-kanban-sync.sh" '
             '>>"$HOME/.hermes/handoffs/jobs/kanban-sync.log" 2>&1 || true ) </dev/null >/dev/null 2>&1 &\n')
CONFIG = "model: x\nkanban:\n  auto_decompose: false\n"


class Home:
    def __init__(self, tmp: Path):
        self.h = tmp / "hermes"
        self.repo = tmp / "repo"
        self.p = lm.Paths(str(self.h), str(self.repo), str(tmp / "factory-backups"))
        os.makedirs(self.p.board_dir)
        con = sqlite3.connect(self.p.db)
        con.execute("CREATE TABLE tasks (id TEXT, status TEXT)")
        con.execute("INSERT INTO tasks VALUES ('t_1', 'ready')")
        con.commit()
        con.close()
        Path(self.p.board_json).write_text(json.dumps({"slug": "software-factory", "name": "Software factory",
                                                       "description": "Read-only mirror", "icon": "x"}))
        Path(self.p.config).write_text(CONFIG)
        os.makedirs(self.p.inbox_state)
        Path(self.p.queue).write_text('{"cards": []}')
        Path(self.p.waiting).write_text("{}")
        os.makedirs(os.path.dirname(self.p.report_hook))
        Path(self.p.report_hook).write_text("#!/bin/bash\n# kanban mirror\n" + SYNC_LINE + "echo report\n")
        os.chmod(self.p.report_hook, 0o755)
        Path(self.p.sync_live).write_text("#!/bin/bash\necho sync\n")
        os.makedirs(self.p.jobs)
        os.makedirs(os.path.dirname(self.p.flags))
        Path(self.p.flags).write_text("version: 1\nkanban_orchestrator: on\nkanban_claim_lane: off      # factory-61\n")
        os.makedirs(os.path.dirname(self.p.job_script))
        Path(self.p.job_script).write_text("kanban(){ $PY -m factory.kanban.claim_lane; }\n")
        os.makedirs(os.path.dirname(self.p.lane_module))
        Path(self.p.lane_module).write_text("")
        self.fake = FakeHermes()
        self.board = KanbanBoard(runner=self.fake)

    def apply(self, stamp="20261116-120000"):
        return lm.apply(self.p, board=self.board, cron_runner=self.fake, agent_check_runner=self.fake, stamp=stamp)


@pytest.fixture
def home(tmp_path):
    return Home(tmp_path)


def _untouched(home):
    assert "kanban_claim_lane: off" in Path(home.p.flags).read_text()
    assert SYNC_LINE in Path(home.p.report_hook).read_text()
    assert os.path.exists(home.p.sync_live)
    assert not os.path.exists(home.p.backup_root)


def test_refuses_while_a_job_process_runs(home):
    home.fake.agent_running = True
    rc, log = home.apply()
    assert rc == 2 and any("factory-job.sh" in l for l in log)
    _untouched(home)


@pytest.mark.parametrize("cron", ["fj-factory-46b-x-r2", "fpw-factory-28-reboot", "wait-idle-46b"])
def test_refuses_until_one_shots_and_waiters_drain(home, cron):
    home.fake.crons = f"abc [active]\n  Name: {cron}\n"
    rc, log = home.apply()
    assert rc == 2 and any(cron in l for l in log)
    _untouched(home)
    assert not [c for c in home.fake.calls if c[:3] == ["hermes", "cron", "pause"]]  # waiters left alone


def test_completed_one_shots_do_not_block(home):
    home.fake.crons = "abc [completed]\n  Name: fj-factory-50-x-r3\n"
    assert home.apply()[0] == 0


def test_refuses_when_cron_list_fails(home):
    home.fake.crons = "fj-garbage-without-header\n"
    rc, log = home.apply()
    assert rc == 2 and any("fail closed" in l for l in log)


@pytest.mark.parametrize("status", ["running", "failed engine=strands rc=1"])
def test_refuses_while_a_round_is_mid_flight(home, status):
    Path(home.p.jobs, "factory-46b-x.r2.status").write_text(status + "\n")
    rc, log = home.apply()
    assert rc == 2 and any("factory-46b-x.r2" in l for l in log)


@pytest.mark.parametrize("config,needle", [
    ("kanban:\n  auto_decompose: false\n  dispatch_profiles: [factory-worker]\n", "dispatch_profiles"),
    ("kanban:\n  auto_decompose: true\n", "auto_decompose"),
    ("model: x\n", "auto_decompose"),
])
def test_refuses_bad_home_config_and_never_writes_it(home, config, needle):
    Path(home.p.config).write_text(config)
    rc, log = home.apply()
    assert rc == 2 and any(needle in l for l in log)
    assert Path(home.p.config).read_text() == config


@pytest.mark.parametrize("what", ["job", "module"])
def test_refuses_before_install_and_merge(home, what):
    if what == "job":
        Path(home.p.job_script).write_text("#!/bin/bash\n# pre-factory-61 job\n")
    else:
        os.remove(home.p.lane_module)
    rc, log = home.apply()
    assert rc == 2 and any(("install.sh" if what == "job" else "merge factory-61") in l for l in log)
    _untouched(home)


def test_refuses_a_real_factory_worker_profile(home):
    os.makedirs(home.p.profile)
    rc, log = home.apply()
    assert rc == 2 and any("spawnable" in l for l in log)


def test_apply_backs_up_then_cuts_over(home):
    home.fake.add("factory-46c-x", assignee="factory-mirror")
    t_run = home.fake.add("factory-60-y", assignee="factory-mirror")
    home.board.claim(t_run, 900)                          # stale mirror claim, no job in flight
    home.fake.add("other-board-card", assignee="someone")
    rc, log = home.apply()
    assert rc == 0, log
    bdir = Path(home.p.backup_root) / "kanban-lane-20261116-120000"
    names = sorted(p.name for p in bdir.iterdir())
    for n in ("kanban.db", "board.json", "config.yaml", "queue.json", "waiting.json",
              "factory-report.sh", "factory-kanban-sync.sh", "factory-flags.yaml"):
        assert f"{n}.bak-before-factory-61" in names
    con = sqlite3.connect(str(bdir / "kanban.db.bak-before-factory-61"))
    assert con.execute("SELECT id FROM tasks").fetchall() == [("t_1",)]
    con.close()
    assert json.loads((bdir / "manifest.json").read_text())["files"]["kanban.db"] == home.p.db
    # phase 1: mirror retired, no silent fighter left behind
    rep = Path(home.p.report_hook).read_text()
    assert lm.SYNC_MARK + SYNC_LINE in rep and os.access(home.p.report_hook, os.X_OK)
    assert not os.path.exists(home.p.sync_live) and os.path.exists(home.p.sync_retired)
    # phase 2: board settings
    meta = json.loads(Path(home.p.board_json).read_text())
    assert meta["description"] == cl.BOARD_DESCRIPTION and meta["icon"] == "x"
    assert home.fake.by_title("factory-46c-x")["assignee"] == cl.ASSIGNEE
    assert home.fake.by_title("factory-60-y")["assignee"] == cl.ASSIGNEE
    assert home.fake.tasks[t_run]["status"] == "ready"
    assert home.fake.by_title("other-board-card")["assignee"] == "someone"
    # phase 3: flag on; config.yaml byte-identical; no dispatch_profiles; cron kept
    assert "kanban_claim_lane: on      # factory-61" in Path(home.p.flags).read_text()
    assert Path(home.p.config).read_text() == CONFIG
    assert not [c for c in home.fake.calls if c[:2] == ["hermes", "cron"] and c[2] != "list"]
    assert not os.path.exists(home.p.profile)
    assert json.loads(Path(home.p.jobs, lm.RECORD).read_text())["backup_dir"] == str(bdir)


def test_apply_is_idempotent(home):
    assert home.apply("20261116-120000")[0] == 0
    rep, flags, meta = (Path(home.p.report_hook).read_text(), Path(home.p.flags).read_text(),
                        Path(home.p.board_json).read_text())
    rc, log = home.apply("20261116-130000")
    assert rc == 0
    assert Path(home.p.report_hook).read_text() == rep and rep.count(lm.SYNC_MARK) == 1
    assert Path(home.p.flags).read_text() == flags and Path(home.p.board_json).read_text() == meta
    assert not any("reassigned" in l or "reclaimed" in l for l in log)


def test_rollback_restores_and_releases_claims(home):
    assert home.apply()[0] == 0
    # post-cutover activity: description edited, a live claim exists
    t = home.fake.add("factory-61-z")
    home.board.claim(t, 3600)
    con = sqlite3.connect(home.p.db)
    con.execute("UPDATE tasks SET status='running'")
    con.commit()
    con.close()
    n = len(home.fake.calls)
    rc, log = lm.rollback(home.p, board=home.board, runner=home.fake)
    assert rc == 0
    assert home.fake.calls[n] == ["hermes", "cron", "pause", lm.ORCHESTRATOR_CRON_ID]
    assert "kanban_claim_lane: off" in Path(home.p.flags).read_text()
    con = sqlite3.connect(home.p.db)
    assert con.execute("SELECT status FROM tasks").fetchall() == [("ready",)]
    con.close()
    assert json.loads(Path(home.p.board_json).read_text())["description"] == "Read-only mirror"
    assert SYNC_LINE in Path(home.p.report_hook).read_text() and lm.SYNC_MARK not in Path(home.p.report_hook).read_text()
    assert os.path.exists(home.p.sync_live)
    assert home.fake.tasks[t]["status"] == "ready"
    assert any("reclaim" in c and "rollback" in c for c in home.fake.calls)
    assert any("git revert" in l for l in log)


def test_rollback_keeps_a_changed_config_unless_asked(home):
    assert home.apply()[0] == 0
    Path(home.p.config).write_text(CONFIG + "other: change\n")
    lm.rollback(home.p, board=home.board, runner=home.fake)
    assert "other: change" in Path(home.p.config).read_text()
    lm.rollback(home.p, board=home.board, runner=home.fake, restore_config=True)
    assert Path(home.p.config).read_text() == CONFIG


# --- review r1 fixes: realistic installed hook, honest rollback log, clean flags checkout ----------

REPO_HOOK = (Path(__file__).resolve().parents[1] / "ops" / "hermes" / "factory-report.sh").read_text()


def test_installed_gated_hook_is_left_alone_and_rollback_reports_mirror_on(home):
    """Cutover step 1 installs the factory-61 hook (flag-gated mirror call) before Phase 0."""
    Path(home.p.report_hook).write_text(REPO_HOOK)
    rc, log = home.apply()
    assert rc == 0, log
    assert Path(home.p.report_hook).read_text() == REPO_HOOK  # gated call is inert once the flag is on
    assert lm.SYNC_MARK not in REPO_HOOK
    assert not os.path.exists(home.p.sync_live) and os.path.exists(home.p.sync_retired)
    rc, log = lm.rollback(home.p, board=home.board, runner=home.fake)
    assert rc == 0
    assert os.path.exists(home.p.sync_live) and "kanban_claim_lane: off" in Path(home.p.flags).read_text()
    assert any(l.startswith("factory-kanban-sync.sh mirror back on") for l in log), log
    assert not any("call back on" in l for l in log)


def test_rollback_says_so_when_the_hook_has_no_mirror_call(home):
    assert home.apply()[0] == 0
    Path(home.p.report_hook).write_text("#!/bin/bash\necho report\n")
    bdir = Path(home.p.backup_root) / "kanban-lane-20261116-120000"
    (bdir / "factory-report.sh.bak-before-factory-61").write_text("#!/bin/bash\necho report\n")
    rc, log = lm.rollback(home.p, board=home.board, runner=home.fake)
    assert rc == 0
    assert any(l.startswith("mirror NOT back on") and "install.sh" in l for l in log), log


def _git(stdout="", rc=0):
    calls = []

    def run(cmd):
        calls.append(cmd)
        from types import SimpleNamespace
        return SimpleNamespace(returncode=rc, stdout=stdout, stderr="")
    return run, calls


def test_apply_refuses_when_the_flags_checkout_is_dirty(home):
    os.makedirs(home.repo / ".git")
    run, calls = _git(" M factory/kanban/orchestrator.py\n")
    rc, log = lm.apply(home.p, board=home.board, cron_runner=home.fake, agent_check_runner=home.fake,
                       stamp="20261116-120000", git_runner=run)
    assert rc == 2 and any("uncommitted changes" in l for l in log)
    assert calls and calls[0][:4] == ["git", "-C", str(home.repo), "status"]
    _untouched(home)


def test_apply_on_clean_checkout_prints_the_flag_commit_step(home):
    os.makedirs(home.repo / ".git")
    run, _ = _git("")
    rc, log = lm.apply(home.p, board=home.board, cron_runner=home.fake, agent_check_runner=home.fake,
                       stamp="20261116-120000", git_runner=run)
    assert rc == 0, log
    hint = [l for l in log if l.startswith("NEXT: commit the flag")]
    assert hint and "config/factory-flags.yaml" in hint[0] and "kanban_claim_lane on" in hint[0]


def test_apply_fails_closed_when_git_status_fails(home):
    os.makedirs(home.repo / ".git")
    run, _ = _git("", rc=128)
    rc, log = lm.apply(home.p, board=home.board, cron_runner=home.fake, agent_check_runner=home.fake,
                       stamp="20261116-120000", git_runner=run)
    assert rc == 2 and any("git status failed" in l for l in log)


# --- factory-230: every factory board is backed up and restored ----------------------------------

def _board_db(home, slug, status):
    d = Path(home.h) / "kanban" / "boards" / slug
    d.mkdir(parents=True)
    con = sqlite3.connect(str(d / "kanban.db"))
    con.execute("CREATE TABLE tasks (id TEXT, status TEXT)")
    con.execute("INSERT INTO tasks VALUES ('t_9', ?)", (status,))
    con.commit()
    con.close()
    return d / "kanban.db"


def test_apply_and_rollback_cover_every_target_board(home):
    target = _board_db(home, "plumerize", "ready")
    _board_db(home, "lineage-x", "ready")
    _board_db(home, "default", "ready")
    assert home.apply()[0] == 0
    bdir = Path(home.p.backup_root) / "kanban-lane-20261116-120000"
    names = sorted(p.name for p in bdir.iterdir())
    assert "kanban-plumerize.db.bak-before-factory-61" in names
    assert not [n for n in names if "lineage" in n or "kanban-default" in n]
    con = sqlite3.connect(str(target))
    con.execute("UPDATE tasks SET status='blocked'")   # the lane wrote to the target board
    con.commit()
    con.close()
    rc, log = lm.rollback(home.p, board=home.board, runner=home.fake)
    assert rc == 0 and f"restored {target}" in log
    con = sqlite3.connect(str(target))
    assert con.execute("SELECT status FROM tasks").fetchall() == [("ready",)]
    con.close()
