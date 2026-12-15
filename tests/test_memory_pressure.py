"""Memory-pressure detector, routing and the guarded model-server restart (docs/oom-guard.md).

Hermetic: host memory is passed in or faked, launchctl / HTTP / lsof are fakes, every path is
under tmp_path. Nothing here touches the model server.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory import memory_pressure as mp
from factory.model import server_restart as sr
from factory.runner import coder_fallback
from factory.runner import memory_admission as ma
from factory.runner import memory_degrade as md

REPO = Path(__file__).resolve().parent.parent
CARD = "factory-170-mem"
GB = 1024
RAM = 64 * GB
NOW = 1_800_000_000.0
OOM = "aborted oom-resumable engine=hermes rc=1"


def cfg(**kw):
    c = dict(mp.DEFAULTS)
    c.update(kw)
    return c


def jobs(tmp_path, statuses=()):
    j = tmp_path / "jobs"
    j.mkdir(exist_ok=True)
    for rnd, st in enumerate(statuses, start=1):
        p = j / f"{CARD}.r{rnd}.status"
        p.write_text(st + "\n")
        os.utime(p, (NOW - 60, NOW - 60))
    return str(j)


def host(wired_gb):
    return mp.Host(wired_mb=int(wired_gb * GB), total_mb=RAM)


@pytest.fixture
def degrade_on(monkeypatch):
    monkeypatch.setattr(md, "enabled", lambda flags_path=None: True)


def _tick(j, wired_gb, now, posts, **kw):
    return mp.tick(j, cfg(), host=host(wired_gb) if wired_gb is not None else mp.Host(), now=now,
                   post=posts.append, restart=kw.pop("restart", lambda reason: SimpleNamespace(record=None)),
                   maintenance=kw.pop("maintenance", lambda: None))


# --- (a)-(d) detection -------------------------------------------------------------------------

def test_ok_when_memory_is_fine(tmp_path):
    a = mp.assess(jobs(tmp_path, ["review APPROVE"]), host(20), {}, cfg(), NOW)
    assert a.level == "ok" and not a.restart_due and a.cards == []


def test_two_oom_aborts_in_a_row_are_elevated_and_route_to_claude(tmp_path, degrade_on):
    j = jobs(tmp_path, [OOM, OOM])
    a = mp.assess(j, host(20), {}, cfg(), NOW)
    assert a.level == "elevated" and a.cards == [CARD] and a.restart_due
    assert "2 rounds in a row" in a.reason
    # The route is PR #264's path: coder_fallback walks the chain to claude.
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / f"{CARD}.md").write_text(f"# {CARD}\nData class: O. Engine allowlist: hermes, claude. Round cap: 4.\n")
    (tmp_path / "jobs" / f"{CARD}.r2.log").write_text(
        f"=== card={CARD}\nENGINE START engine=hermes\nThe model ran out of memory during generation.\nENGINE EXIT 1\n")
    d = coder_fallback.decide(CARD, 2, "hermes", OOM, j, str(tasks), str(tmp_path / "s"), active_crons=set(),
                              health_dir=str(tmp_path / "h"), state_dir=str(tmp_path / "learn"))
    assert d.action == "queue" and d.to_engine == "claude"


def test_one_oom_abort_and_low_wired_memory_stays_ok(tmp_path):
    assert mp.assess(jobs(tmp_path, [OOM]), host(20), {}, cfg(), NOW).level == "ok"


def test_deferred_low_memory_counts_as_a_memory_stop(tmp_path):
    a = mp.assess(jobs(tmp_path, ["deferred: low memory", OOM]), host(20), {}, cfg(), NOW)
    assert a.level == "elevated"


def test_old_statuses_do_not_count(tmp_path):
    j = jobs(tmp_path, [OOM, OOM])
    for p in Path(j).glob("*.status"):
        os.utime(p, (NOW - 7 * 3600, NOW - 7 * 3600))
    assert mp.assess(j, host(20), {}, cfg(), NOW).level == "ok"


def test_wired_above_limit_for_n_ticks_is_critical(tmp_path):
    j = jobs(tmp_path)
    posts = []
    levels = [_tick(j, 58, NOW + 300 * i, posts).level for i in range(3)]
    assert levels == ["elevated", "elevated", "critical"]
    assert mp.critical(j, now=NOW + 700)
    assert not mp.critical(j, now=NOW + 600 + 16 * 60)  # a stale reading never routes


def test_missing_vm_stat_is_unknown_not_pressure(tmp_path):
    def runner(argv, **kw):
        raise FileNotFoundError(argv[0])
    h = mp.read_host(runner)
    assert h.wired_mb is None and h.wired_frac is None
    j = jobs(tmp_path)
    posts = []
    a = mp.tick(j, cfg(), host=h, now=NOW, post=posts.append, restart=lambda r: pytest.fail("restart"),
                maintenance=lambda: None)
    assert a.level == "unknown" and not a.restart_due and posts == []
    assert not (Path(j) / mp.LOG_FILE).exists()


def test_env_overrides_thresholds():
    c = mp.config({"FACTORY_MEMORY_PRESSURE_WIRED_FRAC": "0.9", "FACTORY_MEMORY_PRESSURE_OOM_STREAK": "3",
                   "FACTORY_MEMORY_PRESSURE_WIRED_TICKS": "bad"})
    assert c["wired_frac"] == 0.9 and c["oom_streak"] == 3 and c["wired_ticks"] == mp.DEFAULTS["wired_ticks"]


def test_read_host_parses_vm_stat_and_sysctl():
    vm = "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 1000.\nPages wired down: 2097152.\n"

    def runner(argv, **kw):
        out = vm if argv[0] == "vm_stat" else f"hw.memsize: {64 * 1024 ** 3}\n"
        return subprocess.CompletedProcess(argv, 0, out, "")
    h = mp.read_host(runner)
    assert h.total_mb == RAM and h.wired_mb == 32 * GB and h.wired_frac == pytest.approx(0.5)


# --- (e) note, log, de-duplication -------------------------------------------------------------

def test_note_is_posted_once_and_not_repeated(tmp_path):
    j = jobs(tmp_path, [OOM, OOM])
    posts = []
    for i in range(3):
        _tick(j, 20, NOW + 300 * i, posts)
    assert len(posts) == 1
    note = posts[0]
    assert "Memory pressure is elevated" in note and "Claude is handling the next round" in note
    assert "owner's approval" in note and CARD not in note and "factory-" not in note
    log = (Path(j) / mp.LOG_FILE).read_text().splitlines()
    assert len(log) == 1 and "level=elevated" in log[0] and CARD in log[0]
    lines = mp.status_lines(j, maintenance={})
    assert sum("Memory pressure is elevated" in ln for ln in lines) == 1


def test_rising_wired_ticks_do_not_repost_the_same_note(tmp_path):
    j = jobs(tmp_path)
    posts = []
    for i in range(5):
        _tick(j, 58, NOW + 300 * i, posts)
    assert [p.split(":")[0] for p in posts] == ["Memory pressure is elevated", "Memory pressure is critical"]


def test_clear_is_reported_once(tmp_path):
    j = jobs(tmp_path)
    posts = []
    _tick(j, 58, NOW, posts)
    _tick(j, 20, NOW + 300, posts)
    _tick(j, 20, NOW + 600, posts)
    assert len(posts) == 2 and "cleared" in posts[1]


def test_approval_file_is_only_reported(tmp_path):
    j = jobs(tmp_path, [OOM, OOM])
    (tmp_path / "approvals").mkdir()
    (tmp_path / "approvals" / "restart-model-server.ok").write_text("ok\n")
    posts = []
    _tick(j, 20, NOW, posts)
    assert "approval file is present" in posts[0] and "does not change the budget" in posts[0]


def test_maintenance_pause_is_in_status_and_checkin(tmp_path):
    j = jobs(tmp_path)
    posts = []
    held = {"job": "memory-dreaming", "pid": 1, "started": NOW}
    _tick(j, 20, NOW, posts, maintenance=lambda: held)
    _tick(j, 20, NOW + 300, posts, maintenance=lambda: held)
    assert posts == ["Factory paused: Hermes maintenance (memory-dreaming)."]
    assert "Factory paused: Hermes maintenance (memory-dreaming)." in mp.status_lines(j, maintenance=held)


# --- (g) routing under critical, and recovery --------------------------------------------------

def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    for args in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"]):
        subprocess.run(["git", "-C", str(path), *args], check=True)
    (path / "a.txt").write_text("one\n")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "init"], check=True)
    return path


def _md_cfg():
    c = dict(ma.DEFAULTS)
    c.update(resume_headroom_mb=8000, pause_after_s=600, event_window_s=900, gate_wait_s=0, gate_interval_s=1)
    return c


def _tasks(tmp_path, allow):
    t = tmp_path / "tasks"
    t.mkdir(exist_ok=True)
    (t / f"{CARD}.md").write_text(f"# {CARD}\nData class: O. Engine allowlist: {allow}. Round cap: 4.\n")
    return str(t)


def _set_level(j, level, now):
    mp.save_state(j, {"level": level, "ts": now})


def test_critical_sends_the_first_memory_stop_to_claude(tmp_path, monkeypatch):
    monkeypatch.setattr(mp.time, "time", lambda: NOW)
    j = jobs(tmp_path)
    _set_level(j, "critical", NOW)
    store = md.PauseStore(str(tmp_path / "state"))
    queued = []
    act = md.round_oom(CARD, 1, "hermes", str(_git_repo(tmp_path / "wt")), store, _md_cfg(),
                       tasks_dir=_tasks(tmp_path, "hermes, claude"), jobs_dir=j,
                       probe_fn=lambda: ma.MemorySnapshot(available_mb=20000),
                       queue=lambda item, **kw: queued.append(item) or True, report=lambda *a, **k: None)
    assert act == "fallback" and queued == []


def test_critical_never_loops_local_rounds_and_recovery_reenables_them(tmp_path, monkeypatch):
    monkeypatch.setattr(mp.time, "time", lambda: NOW)
    j = jobs(tmp_path)
    tasks = _tasks(tmp_path, "hermes")  # no cloud target: the card cannot leave the local engine
    store = md.PauseStore(str(tmp_path / "state"))
    wt = str(_git_repo(tmp_path / "wt"))
    queued = []
    kw = dict(tasks_dir=tasks, jobs_dir=j, probe_fn=lambda: ma.MemorySnapshot(available_mb=20000),
              queue=lambda item, **k: queued.append(item) or True, report=lambda *a, **k: None)
    _set_level(j, "critical", NOW)
    assert md.round_oom(CARD, 1, "hermes", wt, store, _md_cfg(), **kw) == "pending"
    assert queued == [] and store.load()["paused"]
    # Headroom is back but pressure is still critical: the pause holds.
    requeued = []
    assert md.tick(store, _md_cfg(), probe_fn=lambda: ma.MemorySnapshot(available_mb=20000),
                   report=lambda *a, **k: None, requeue=lambda i: requeued.append(i) or True, jobs_dir=j) == 6
    assert md.gate(CARD, 2, "hermes", store, _md_cfg(), probe_fn=lambda: ma.MemorySnapshot(available_mb=20000),
                   report=lambda *a, **k: None, jobs_dir=j) == 6
    # Back to ok: the pause ends and the local continuation is re-queued.
    _set_level(j, "ok", NOW)
    assert md.tick(store, _md_cfg(), probe_fn=lambda: ma.MemorySnapshot(available_mb=20000),
                   report=lambda *a, **k: None, requeue=lambda i: requeued.append(i) or True, jobs_dir=j) == 0
    assert [(i["round"], i["engine"]) for i in requeued] == [(2, "hermes")]
    # And a fresh one-off memory stop stays local again.
    store2 = md.PauseStore(str(tmp_path / "state2"))
    assert md.round_oom(CARD, 1, "hermes", wt, store2, _md_cfg(), **kw) == "queued"
    assert queued[-1]["engine"] == "hermes"


# --- guarded restart ---------------------------------------------------------------------------

class FakeHost:
    """conns: requests the server's /v1/status reports running (0 = idle); None = no status
    signal and lsof fails (unknown). lsof/ps go to self.probes, launchctl to self.calls.
    status: a full /v1/status body (or None for no signal) overrides conns; lsof/ps answer
    from self.lsof (port -> -Fpcn text) and self.ps."""

    def __init__(self, conns=0, verify_ok=(True,), local_round=False, maintenance=None):
        self.calls = []
        self.probes = []
        self.conns = conns
        self.status = "from-conns"
        self.lsof = {}
        self.ps = ""
        self.verify_ok = list(verify_ok)
        self.local_round = local_round
        self.maint = maintenance
        self.t = 0.0
        self.escalations = []
        self.listening = True    # :8000 accepts connections
        self.stuck_open = False  # bootout does not close :8000

    def run(self, argv, **kw):
        if argv[0] == "lsof":
            self.probes.append(list(argv))
            if self.status == "from-conns" and self.conns is None:
                return subprocess.CompletedProcess(argv, 2, "", "lsof: failed")
            out = self.lsof.get(int(argv[2].split(":")[1]), "")
            return subprocess.CompletedProcess(argv, 0 if out else 1, out, "")
        if argv[0] == "ps":
            self.probes.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, self.ps, "")
        self.calls.append(list(argv))
        if argv[:2] == ["launchctl", "bootout"] and not self.stuck_open:
            self.listening = False
        if argv[:2] == ["launchctl", "bootstrap"]:
            self.listening = True
        return subprocess.CompletedProcess(argv, 0, "", "")

    def http(self, url, body=None, timeout=30):
        if url.endswith("/v1/status"):
            status = self.status
            if status == "from-conns":
                status = None if self.conns is None else {
                    "status": "processing" if self.conns else "idle", "num_running": self.conns,
                    "num_waiting": 0}
            return (200, json.dumps(status)) if status is not None else (0, "")
        # verify_ok[i]: whether the server answers after the (i+1)-th bootstrap
        n = sum(c[:2] == ["launchctl", "bootstrap"] for c in self.calls)
        ok = self.verify_ok[min(max(n - 1, 0), len(self.verify_ok) - 1)]
        if url.endswith("/v1/models"):
            return (200, json.dumps({"data": [{"id": "m"}]})) if ok else (0, "")
        return (200, "{}") if ok else (500, "")

    def sleep(self, s):
        self.t += s

    def deps(self, now=NOW):
        return sr.Deps(run=self.run, http=self.http,
                       local_round=lambda: self.local_round, maintenance=lambda: self.maint,
                       wired_mb=lambda: 40 * GB, escalate=self.escalations.append, sleep=self.sleep,
                       clock=lambda: self.t, now=lambda: now, uid=501,
                       port_open=lambda port: port == sr.SERVER_PORT and self.listening)

    def launchctl(self):
        return [c[1:] for c in self.calls if c[0] == "launchctl"]


@pytest.fixture
def plists(tmp_path):
    plist = tmp_path / "agents" / "server.plist"
    plist.parent.mkdir()
    plist.write_text("current\n")
    good = tmp_path / "backup" / "new.plist"
    good.parent.mkdir()
    good.write_text("known-good\n")
    return dict(plist=str(plist), rollback=str(good), backup_dir=str(tmp_path / "bak"))


def test_restart_bootouts_and_bootstraps_the_same_plist_and_verifies(tmp_path, plists):
    fh = FakeHost()
    res = sr.guarded_restart("wired memory stayed high", jobs(tmp_path), fh.deps(), **plists)
    assert res.action == "restarted"
    assert fh.launchctl() == [["bootout", f"gui/501/{sr.label()}"], ["bootstrap", "gui/501", plists["plist"]]]
    assert Path(plists["plist"]).read_text() == "current\n"  # plist never edited on this path
    rec = sr.load_state(str(tmp_path / "jobs"))["restarts"][-1]
    assert rec["outcome"] == "restarted" and rec["wired_before_mb"] == 40 * GB
    assert "restarted automatically" in sr.describe(rec) and "40.0 GB before" in sr.describe(rec)


@pytest.mark.parametrize("conns", [1, None])
def test_restart_refused_with_in_flight_requests_or_unknown_connections(tmp_path, plists, conns):
    fh = FakeHost(conns=conns)
    res = sr.guarded_restart("x", jobs(tmp_path), fh.deps(), **plists)
    assert res.action == "refused" and fh.calls == []
    assert not (tmp_path / "jobs" / sr.STATE_FILE).exists()


def test_restart_refused_while_a_local_round_runs(tmp_path, plists):
    fh = FakeHost(local_round=True)
    assert sr.guarded_restart("x", jobs(tmp_path), fh.deps(), **plists).action == "refused" and fh.calls == []


def test_restart_refused_during_hermes_maintenance(tmp_path, plists):
    fh = FakeHost(maintenance={"job": "skill-curation"})
    res = sr.guarded_restart("x", jobs(tmp_path), fh.deps(), **plists)
    assert res.action == "refused" and "maintenance" in res.reason and fh.calls == []


def test_restart_is_rate_limited(tmp_path, plists):
    j = jobs(tmp_path)
    fh = FakeHost()
    assert sr.guarded_restart("x", j, fh.deps(now=NOW), **plists).action == "restarted"
    n = len(fh.calls)
    res = sr.guarded_restart("x", j, fh.deps(now=NOW + 2 * 3600), **plists)
    assert res.action == "refused" and "rate-limited" in res.reason and len(fh.calls) == n
    assert sr.guarded_restart("x", j, fh.deps(now=NOW + 3 * 3600 + 1), **plists).action == "restarted"


def test_restart_disabled_by_env(tmp_path, plists, monkeypatch):
    monkeypatch.setenv("FACTORY_MODEL_RESTART", "off")
    fh = FakeHost()
    assert sr.guarded_restart("x", jobs(tmp_path), fh.deps(), **plists).action == "refused" and fh.calls == []


def test_failed_verification_rolls_back_to_known_good_plist_and_escalates(tmp_path, plists):
    fh = FakeHost(verify_ok=(False, True))
    res = sr.guarded_restart("x", jobs(tmp_path), fh.deps(), verify_s=30, **plists)
    assert res.action == "rolled-back"
    assert Path(plists["plist"]).read_text() == "known-good\n"
    backups = list(Path(plists["backup_dir"]).iterdir())
    assert len(backups) == 1 and backups[0].read_text() == "current\n" and ".bak-before-rollback-" in backups[0].name
    assert [c[0] for c in fh.launchctl()] == ["bootout", "bootstrap", "bootout", "bootstrap"]
    assert len(fh.escalations) == 1 and "model server restart failed" in fh.escalations[0]


def test_failed_rollback_still_escalates(tmp_path, plists):
    fh = FakeHost(verify_ok=(False,))
    res = sr.guarded_restart("x", jobs(tmp_path), fh.deps(), verify_s=30, **plists)
    assert res.action == "failed" and "needs the owner" in fh.escalations[0]


def test_local_round_running_reads_status_and_log_engine(tmp_path):
    j = tmp_path / "jobs"
    j.mkdir()
    (j / "c.r1.status").write_text("running\n")
    (j / "c.r1.log").write_text("=== Sat card=c engine=claude round=1 mode=x\n")
    assert not sr.local_round_running(str(j))
    (j / "c.r1.log").write_text("=== Sat card=c engine=hermes round=1 mode=x\n")
    assert sr.local_round_running(str(j))


# --- guarded stop / start (the LoRA job frees :8000 through these) ------------------------------

def test_stop_bootouts_only_the_server_label_and_confirms_the_port_closed(tmp_path, plists):
    fh = FakeHost()
    res = sr.guarded_stop("LoRA training needs memory", jobs(tmp_path), fh.deps())
    assert res.action == "stopped"
    assert fh.launchctl() == [["bootout", f"gui/501/{sr.label()}"]]
    assert Path(plists["plist"]).read_text() == "current\n"
    rec = sr.load_state(jobs(tmp_path))["restarts"][-1]
    assert rec["kind"] == "stop" and rec["outcome"] == "stopped"
    assert "stopped automatically" in sr.describe(rec)


def test_stop_that_leaves_the_port_open_is_failed(tmp_path):
    fh = FakeHost()
    fh.stuck_open = True
    res = sr.guarded_stop("x", jobs(tmp_path), fh.deps(), stop_s=10)
    assert res.action == "failed" and "still open" in res.reason


@pytest.mark.parametrize("case", ["busy", "unknown", "local-round", "maintenance", "off", "rate-limited"])
def test_stop_is_refused_by_every_guard_and_touches_nothing(tmp_path, monkeypatch, case):
    j = jobs(tmp_path)
    fh = FakeHost(conns={"busy": 1, "unknown": None}.get(case, 0), local_round=case == "local-round",
                  maintenance={"job": "skill-curation"} if case == "maintenance" else None)
    if case == "off":
        monkeypatch.setenv("FACTORY_MODEL_RESTART", "off")
    if case == "rate-limited":
        Path(j).mkdir(parents=True, exist_ok=True)
        (Path(j) / sr.STATE_FILE).write_text(json.dumps({"restarts": [{"ts": NOW - 3600, "outcome": "restarted"}]}))
    res = sr.guarded_stop("x", j, fh.deps())
    assert res.action == "refused" and res.reason and fh.calls == []


GATEWAY = 43360  # the launcher holding an idle keep-alive to :8000


def _gateway_socket(fh, parent_of_self=True):
    fh.lsof = {sr.SERVER_PORT: f"p{GATEWAY}\ncpython3.14\nn127.0.0.1:50100->127.0.0.1:8000\n"}
    me = os.getpid()
    fh.ps = f"{me} {GATEWAY if parent_of_self else 1}\n{GATEWAY} 1\n"


def test_stop_proceeds_when_the_signal_is_idle_despite_the_gateway_keep_alive(tmp_path):
    fh = FakeHost()
    _gateway_socket(fh)
    res = sr.guarded_stop("x", jobs(tmp_path), fh.deps())
    assert res.action == "stopped"
    assert fh.probes == []  # the in-flight signal answered: sockets are not looked at
    assert fh.t >= sr.INFLIGHT_SAMPLE_GAP_S  # two samples, the gap on the injected clock


def test_stop_without_signal_ignores_the_launching_ancestors_socket(tmp_path):
    fh = FakeHost()
    fh.status = None
    _gateway_socket(fh)
    assert sr.guarded_stop("x", jobs(tmp_path), fh.deps()).action == "stopped"
    fh2 = FakeHost()
    fh2.status = None
    _gateway_socket(fh2, parent_of_self=False)  # same socket, but not our launcher
    (tmp_path / "b").mkdir()
    res = sr.guarded_stop("x", jobs(tmp_path / "b"), fh2.deps())
    assert res.action == "refused" and "python3.14 (pid 43360)" in res.reason and fh2.calls == []


def test_stop_refused_when_a_request_is_waiting(tmp_path):
    fh = FakeHost()
    fh.status = {"status": "idle", "num_running": 0, "num_waiting": 1}
    res = sr.guarded_stop("x", jobs(tmp_path), fh.deps())
    assert res.action == "refused" and "1 waiting" in res.reason and fh.calls == []


def test_start_is_never_refused_and_updates_the_stop_record(tmp_path, plists, monkeypatch):
    j = jobs(tmp_path)
    fh = FakeHost()
    assert sr.guarded_stop("LoRA", j, fh.deps()).action == "stopped"
    monkeypatch.setenv("FACTORY_MODEL_RESTART", "off")
    fh.conns, fh.local_round, fh.maint = 3, True, {"job": "m"}
    res = sr.guarded_start("LoRA", j, fh.deps(now=NOW + 60), **plists)
    assert res.action == "restarted"
    assert fh.launchctl()[-1] == ["bootstrap", "gui/501", plists["plist"]]
    recs = sr.load_state(j)["restarts"]
    assert len(recs) == 1 and recs[0]["kind"] == "stop" and recs[0]["restore"] == "restarted"


def test_stop_plus_start_count_as_one_restart_for_the_rate_limit(tmp_path, plists):
    j = jobs(tmp_path)
    fh = FakeHost()
    assert sr.guarded_stop("x", j, fh.deps(now=NOW)).action == "stopped"
    assert sr.guarded_start("x", j, fh.deps(now=NOW + 600), **plists).action == "restarted"
    assert len(sr.load_state(j)["restarts"]) == 1
    late = sr.guarded_stop("x", j, fh.deps(now=NOW + 2 * 3600))
    assert late.action == "refused" and "rate-limited" in late.reason
    assert sr.guarded_restart("x", j, fh.deps(now=NOW + 2 * 3600), **plists).action == "refused"
    assert sr.guarded_stop("x", j, fh.deps(now=NOW + 3 * 3600 + 1)).action == "stopped"


def test_failed_start_rolls_back_and_escalates(tmp_path, plists):
    j = jobs(tmp_path)
    fh = FakeHost(verify_ok=(False, True))
    sr.guarded_stop("x", j, fh.deps())
    res = sr.guarded_start("x", j, fh.deps(), verify_s=30, **plists)
    assert res.action == "rolled-back" and Path(plists["plist"]).read_text() == "known-good\n"
    assert [c[0] for c in fh.launchctl()] == ["bootout", "bootstrap", "bootout", "bootstrap"]
    assert len(fh.escalations) == 1 and "model server restart failed" in fh.escalations[0]
    fh2 = FakeHost(verify_ok=(False,))
    (tmp_path / "b").mkdir()
    res2 = sr.guarded_start("x", jobs(tmp_path / "b"), fh2.deps(), verify_s=30, **plists)
    assert res2.action == "failed" and "needs the owner" in fh2.escalations[0]


def test_tick_restarts_once_per_trigger_and_reports_it(tmp_path):
    j = jobs(tmp_path, [OOM, OOM])
    posts, calls = [], []

    def restart(reason):
        calls.append(reason)
        rec = {"ts": NOW, "reason": reason, "outcome": "restarted", "wired_before_mb": 50 * GB,
               "wired_after_mb": 30 * GB}
        state = {"restarts": [rec]}
        (Path(j) / sr.STATE_FILE).write_text(json.dumps(state))
        return sr.Result("restarted", reason, rec)
    _tick(j, 20, NOW, posts, restart=restart)
    _tick(j, 20, NOW + 300, posts, restart=restart)  # same streak: already answered by the restart
    assert len(calls) == 1
    assert len(posts) == 1 and "restarted automatically" in posts[0] and "50.0 GB before, 30.0 GB after" in posts[0]
    assert any("restarted automatically" in ln for ln in mp.status_lines(j, maintenance={}))


# --- (f) only the guarded function restarts the model server -----------------------------------

FEATURE_FILES = ("factory/memory_pressure.py", "factory/maintenance/lock.py", "factory/model/server_restart.py")
FORBIDDEN = ("launchctl", "rapid-mlx", "kill", "pkill", "killall")


def _strings_by_function(path: Path):
    tree = ast.parse(path.read_text())
    out = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    out.append((node.name, sub.value))
                if isinstance(sub, ast.Attribute) and sub.attr in ("kill", "killpg"):
                    out.append((node.name, f"os.{sub.attr}"))
    return out


def _command_words(text: str):
    return {w for w in text.replace("/", " ").split() if w}


def test_no_feature_code_path_runs_launchctl_kill_or_rapid_mlx_outside_the_guard():
    for rel in FEATURE_FILES:
        for fn, text in _strings_by_function(REPO / rel):
            words = _command_words(text)
            if text.startswith("os.kill"):
                pytest.fail(f"{rel}:{fn} calls {text}")
            hits = words & set(FORBIDDEN)
            if not hits:
                continue
            assert rel == "factory/model/server_restart.py" and fn == "_launchctl" and hits == {"launchctl"}, \
                f"{rel}:{fn} mentions {hits} outside the guarded restart"


def test_launchctl_helper_is_reached_only_from_the_guarded_functions():
    tree = ast.parse((REPO / "factory/model/server_restart.py").read_text())
    callers = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            names = {n.func.id for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
            callers[node.name] = names

    def who(name):
        return {f for f, names in callers.items() if name in names}
    assert who("_launchctl") == {"_bootout", "_bootstrap"}
    assert who("_bootout") == {"_reload", "guarded_stop"}
    assert who("_bootstrap") == {"_reload", "guarded_start"}
    assert who("_reload") == {"guarded_restart", "_verify_or_roll_back"}
    assert who("_verify_or_roll_back") == {"guarded_restart", "guarded_start"}


def test_only_memory_pressure_and_the_lora_job_import_the_restart_module():
    users = []
    for path in (REPO / "factory").rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "server_restart" in text and path.name != "server_restart.py":
            users.append(str(path.relative_to(REPO)))
    assert sorted(users) == ["factory/memory_pressure.py", "factory/tuning/job.py"]
    job = (REPO / "factory/tuning/job.py").read_text()
    used = set(re.findall(r"server_restart\.(\w+)\(", job))  # what the job calls there
    # busy_reason is the shared read-only idle probe; it never stops or starts anything
    assert used <= {"guarded_stop", "guarded_start", "Deps", "busy_reason"}, used
    # the job's own launchctl calls are for the candidate server only, never the :8000 label
    hits = {fn for fn, text in _strings_by_function(REPO / "factory/tuning/job.py") if "launchctl" in _command_words(text)}
    assert hits == {"_candidate_alive", "serve_candidate", "stop_candidate"}, hits
