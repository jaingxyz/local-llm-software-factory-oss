"""factory-91: OOM is resumable - classification, WIP checkpoint + fresh session, continuation round,
factory pause/resume on memory headroom, no cloud escalation because of OOM, dashboard view.

Offline: no model, no Hermes, no cron. Probes are fakes; git runs in a temp repo only.
"""
from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from factory.metrics import collector
from factory.runner import coder_fallback, escalation_route, oom_health
from factory.runner import hermes_builder as hb
from factory.runner import memory_admission as ma
from factory.runner import memory_degrade as md
from factory.runner import scope

# Short scoped-home root (AF_UNIX path limit): /private/tmp on macOS, plain /tmp elsewhere.
_SHORT_TMP = "/private/tmp" if Path("/private/tmp").is_dir() else "/tmp"

REPO = Path(__file__).resolve().parents[1]
JOB_SH = REPO / "ops" / "hermes" / "factory-job.sh"
ORCH_SH = REPO / "scripts" / "factory-kanban-orchestrator.sh"
CARD = "factory-97-mem"
SID = "local-aaaa"
HERMES_OOM = f"""💻 $ pytest -q tests
⚠️ API call failed (attempt 3/3): APIError: Error code: 500 - {{'error': {{'message': 'The model ran out of memory during generation.'}}}}
Request was not processed.

Session:        {SID}
Messages:       41 (2 user, 19 tool calls)
"""
PROXY_BUSY = f"""⚠️ API call failed (attempt 3/3): Error code: 503 - busy: low memory - the local model is not taking this request now
Session:        {SID}
"""
OK_LOG = f"☤ Hermes\nDone.\n\nSession:        {SID}\nMessages:       9 (2 user, 6 tool calls)\n"
NARRATIVE = "I fixed the code path that reports 'ran out of memory' in the classifier.\nDone.\n"


def snap(head):
    return ma.MemorySnapshot(available_mb=head, free_pct=30, swap_used_mb=0) if head is not None else ma.MemorySnapshot()


def cfg(**kw):
    c = dict(ma.DEFAULTS)
    c.update(resume_headroom_mb=8000, pause_after_s=600, event_window_s=900, gate_wait_s=0, gate_interval_s=1,
             max_degrades=2, headroom_wait_s=60)
    c.update(kw)
    return c


@pytest.fixture
def store(tmp_path):
    return md.PauseStore(str(tmp_path / "state"))


@pytest.fixture
def degrade_on(monkeypatch):
    monkeypatch.setattr(md, "enabled", lambda flags_path=None: True)


def git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for args in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"]):
        subprocess.run(["git", "-C", str(path), *args], check=True)
    (path / "a.txt").write_text("one\n")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "init"], check=True)
    return path


def log_of(wt: Path) -> list[str]:
    return subprocess.run(["git", "-C", str(wt), "log", "--format=%s"], capture_output=True, text=True).stdout.splitlines()


# --- classification -----------------------------------------------------------------------------

@pytest.mark.parametrize("rc,text,oom", [
    (1, HERMES_OOM, True),
    (0, HERMES_OOM, True),              # rc 0 but "Request was not processed"
    (1, PROXY_BUSY, False),             # the admission proxy's refusal is not a model OOM (factory-233)
    (0, NARRATIVE, False),              # a finished session that only mentions OOM
    (1, "Error: model not found\n", False),
    (1, HERMES_OOM + "\n".join(f"line {i}" for i in range(40)), False),  # OOM far from the end
])
def test_session_oom(rc, text, oom):
    assert md.session_oom(rc, text) is oom


def test_hermes_classify_degrade_first_only_when_enabled():
    progress = {"tool_calls": 19}
    assert hb.classify(1, HERMES_OOM, progress, degrade=True)[0] == "degrade"
    assert hb.classify(1, HERMES_OOM, progress)[0] == "resume"          # factory-90 behaviour unchanged
    assert hb.classify(0, OK_LOG, progress, degrade=True)[0] == "done"


def test_classify_round_reads_engine_section_end():
    head = f"=== card={CARD}\nENGINE START engine=hermes\n"
    assert md.classify_round(head + HERMES_OOM + "ENGINE EXIT 1\nSCOPE DONE x rc=1\n", 1)
    assert md.classify_round(head + "...\nDEGRADE GIVE-UP memory stayed short rc=1\nENGINE EXIT 1\n", 1)
    assert not md.classify_round(head + OK_LOG + "ENGINE EXIT 0\n", 0)
    assert not md.classify_round(HERMES_OOM + "ENGINE START engine=hermes\n" + OK_LOG + "ENGINE EXIT 0\n", 0)


def test_classify_round_recovered_by_fresh_session_is_not_oom():
    """Review r1 MAJOR: session 1 OOMs, the fresh session finishes with short output. The old OOM
    lines are within the last 30 lines but before the fresh-session marker: not OOM-ended."""
    from factory.runner import oom_health
    log = (f"=== card={CARD}\nENGINE START engine=hermes\nHERMES BUILDER route=proxy\n" + HERMES_OOM
           + "DEGRADE checkpoint attempt=1 sha=abc1234 committed\n"
           + "DEGRADE headroom=ok headroom_mb=12000 remaining_s=2000\n"
           + "DEGRADE fresh-session attempt=1/2 remaining_s=2000 prompt=x.degrade1.prompt oom\n"
           + OK_LOG + "ENGINE EXIT 0\nSCOPE DONE x rc=0\n")
    assert len(log.splitlines()) < 30
    assert not md.classify_round(log, 0)
    assert not md.classify_round(log, None)
    assert oom_health.classify_round_log(log) is None
    # ... but a fresh session that OOMs again, or an explicit give-up, still counts.
    again = log.replace(OK_LOG + "ENGINE EXIT 0\n", HERMES_OOM + "ENGINE EXIT 1\n")
    assert md.classify_round(again, 1)
    gave_up = log.replace("ENGINE EXIT 0\n", "DEGRADE GIVE-UP fresh sessions used up (2/2) rc=1\nENGINE EXIT 0\n")
    assert md.classify_round(gave_up, 0)


def test_classify_round_cli(tmp_path, capsys):
    log = tmp_path / "r1.log"
    log.write_text("ENGINE START engine=hermes\n" + HERMES_OOM + "ENGINE EXIT 1\n")
    assert md.main(["classify-round", "--log", str(log), "--rc", "1"]) == 0
    assert "class=oom" in capsys.readouterr().out
    log.write_text("ENGINE START engine=hermes\n" + OK_LOG)
    assert md.main(["classify-round", "--log", str(log), "--rc", "0"]) == 1


# --- checkpoint ----------------------------------------------------------------------------------

def test_checkpoint_commits_wip_and_is_noop_when_clean(tmp_path):
    wt = git_repo(tmp_path / "wt")
    assert md.checkpoint(str(wt), CARD, 2)[0] is None
    (wt / "a.txt").write_text("two\n")
    (wt / "new.py").write_text("x = 1\n")
    sha, detail = md.checkpoint(str(wt), CARD, 2)
    assert sha and detail == "committed"
    assert log_of(wt)[0].startswith(f"{CARD} r2: WIP checkpoint before memory degrade")
    assert subprocess.run(["git", "-C", str(wt), "status", "--porcelain"], capture_output=True,
                          text=True).stdout == ""


def test_checkpoint_refuses_when_backup_files_are_tracked(tmp_path):
    wt = git_repo(tmp_path / "wt")
    (wt / "x.orig").write_text("old")
    subprocess.run(["git", "-C", str(wt), "add", "-f", "x.orig"], check=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-qm", "bak"], check=True)
    (wt / "a.txt").write_text("changed\n")
    sha, detail = md.checkpoint(str(wt), CARD, 1)
    assert sha is None and detail.startswith("refused: backup files tracked")


# --- in-round degrade (scope.run_hermes) ---------------------------------------------------------

class _CP:
    def __init__(self, rc):
        self.returncode, self.stdout = rc, None


_RT = ["/opt/rt/bin/python", "-I", "-c",
       "import hermes_bootstrap; runpy.run_module('hermes_cli.main', run_name='__main__', alter_sys=True)"]


@pytest.fixture
def hermes_env(tmp_path, monkeypatch):
    # factory-114: a sandboxed builder launch is scoped; keep it hermetic (temp scoped-home root,
    # never the real `hermes --print-runtime-command` or activation on the host).
    import shutil
    import tempfile
    root = tempfile.mkdtemp(prefix="fht", dir=_SHORT_TMP)
    monkeypatch.setattr(hb, "SCOPED_HOME_ROOT", root)
    monkeypatch.setattr(hb, "resolve_runtime", lambda env: (list(_RT), {}, "runtime=fake"))
    monkeypatch.setattr(hb, "activate_outside", lambda rt, env, log: hb.Activation(None, ["/opt/rt/lib"], {}))
    yield from _hermes_env(tmp_path)
    shutil.rmtree(root, ignore_errors=True)


def _hermes_env(tmp_path):
    home = tmp_path / "home"
    wt = git_repo(home / "code" / "factory-wt" / CARD)
    jobs = home / ".hermes" / "handoffs" / "jobs"
    jobs.mkdir(parents=True)
    prompt = jobs / f"{CARD}.r1.prompt"
    prompt.write_text("# card spec\ndo the card\n")
    hb.install(str(home), out=io.StringIO())
    spec = scope.Spec(card=CARD, round=1, engine="hermes", worktree=str(wt), jobs_dir=str(jobs),
                      repo=str(tmp_path), python="/venv/bin/python", home=str(home))
    yield dict(home=home, wt=wt, jobs=jobs, prompt=prompt, spec=spec)


def run_scripted(e, outputs, wait=lambda s: (True, snap(20000)), edits=None):
    calls, out = [], io.StringIO()

    def popen(argv, **kw):
        rc, text = outputs[min(len(calls), len(outputs) - 1)]
        calls.append({"argv": argv, **kw})
        if edits and len(calls) <= len(edits) and edits[len(calls) - 1]:
            edits[len(calls) - 1]()
        Path(kw["tee"]).write_text(text)
        return _CP(rc)

    cp = scope.run_hermes(e["spec"], str(e["prompt"]), ["SB", "-p", "P"], str(e["wt"]), {},
                          popen=popen, out=out, clock=lambda: 0.0, ensure=lambda **k: (True, "ok"),
                          degrade=True, route=None, wait_headroom=wait)
    return cp, calls, out.getvalue()


def test_oom_mid_round_checkpoints_and_continues_in_a_fresh_session(hermes_env):
    e = hermes_env
    edit = lambda: (e["wt"] / "work.py").write_text("half done\n")  # noqa: E731
    cp, calls, log = run_scripted(e, [(1, HERMES_OOM), (0, OK_LOG)], edits=[edit])
    assert cp.returncode == 0 and len(calls) == 2
    second = calls[1]["argv"]
    assert "--resume" not in second                      # a fresh, smaller session, never the full context
    dp = second[second.index("--query-file") + 1]
    assert dp.endswith(f"{CARD}.r1.degrade1.prompt")
    text = Path(dp).read_text()
    assert text.startswith("# card spec") and "HANDOFF (factory-91 memory degrade" in text
    assert "Keep tool output small" in text
    assert calls[1]["tee"].endswith(".hermes.degrade1.out") and calls[1]["deadline_s"] > 0
    assert log_of(e["wt"])[0].startswith(f"{CARD} r1: WIP checkpoint before memory degrade")
    assert "DEGRADE checkpoint attempt=1 sha=" in log and "DEGRADE fresh-session attempt=1/2" in log
    kinds = [(r["kind"], r.get("action")) for r in ma.EventLog().read()]
    assert ("checkpoint", None) in kinds and ("degrade", "fresh-session") in kinds


def test_memory_staying_short_gives_up_with_work_committed(hermes_env):
    e = hermes_env
    edit = lambda: (e["wt"] / "work.py").write_text("partial\n")  # noqa: E731
    cp, calls, log = run_scripted(e, [(1, HERMES_OOM)], wait=lambda s: (False, snap(900)), edits=[edit])
    assert len(calls) == 1 and cp.returncode == 1
    assert "DEGRADE GIVE-UP memory stayed short" in log
    assert log_of(e["wt"])[0].startswith(f"{CARD} r1: WIP checkpoint")


def test_fresh_sessions_are_capped(hermes_env):
    cp, calls, log = run_scripted(hermes_env, [(1, HERMES_OOM)])
    assert len(calls) == 1 + int(ma.load_config()["max_degrades"])
    assert md.GIVE_UP_MARK + " fresh sessions used up" in log


def test_degrade_off_keeps_factory90_behaviour(hermes_env):
    e = hermes_env
    calls, out = [], io.StringIO()

    def popen(argv, **kw):
        calls.append(argv)
        Path(kw["tee"]).write_text(HERMES_OOM)
        return _CP(1)

    scope.run_hermes(e["spec"], str(e["prompt"]), ["SB"], str(e["wt"]), {}, popen=popen, out=out,
                     clock=lambda: 0.0, ensure=lambda **k: (True, "ok"), degrade=False, route=None)
    assert len(calls) == 1 and "DEGRADE" not in out.getvalue()


def test_builder_route_uses_tagged_proxy_only_when_on_and_answering(tmp_path):
    on = tmp_path / "on.yaml"
    on.write_text("hermes_builder_proxy: on\n")
    off = tmp_path / "off.yaml"
    off.write_text("hermes_builder_proxy: off\n")
    assert hb.builder_route(CARD, 3, str(on), up=lambda: True) == f"http://127.0.0.1:18000/tag/hermes/{CARD}/3/v1"
    assert hb.builder_route(CARD, 3, str(on), up=lambda: False) is None
    assert hb.builder_route(CARD, 3, str(off), up=lambda: True) is None
    a = hb.builder_argv("/p", "/wt", proxy=True, base_url=hb.proxy_url(CARD, 3))
    assert a[a.index("--base-url") + 1].endswith(f"/tag/hermes/{CARD}/3/v1")


# --- round level: continuation + pause -----------------------------------------------------------

def _task(tmp_path, cap=3):
    tasks = tmp_path / "tasks"
    tasks.mkdir(exist_ok=True)
    (tasks / f"{CARD}.md").write_text(f"# {CARD}\nData class: O. Engine allowlist: claude. Round cap: {cap}.\n")
    return str(tasks)


def test_round_oom_with_headroom_queues_continuation_on_same_local_engine(tmp_path, store):
    wt = git_repo(tmp_path / "wt")
    (wt / "b.py").write_text("wip\n")
    queued = []
    act = md.round_oom(CARD, 1, "hermes", str(wt), store, cfg(), tasks_dir=_task(tmp_path),
                       probe_fn=lambda: snap(20000), queue=lambda item, **kw: queued.append(item) or True,
                       report=lambda *a, **k: None)
    assert act == "queued"
    assert [(q["card"], q["round"], q["engine"], q["kind"]) for q in queued] == [(CARD, 2, "hermes", "continue")]
    assert "ran out of model memory" in queued[0]["note"] and "WIP checkpoint after OOM" in queued[0]["note"]
    assert log_of(wt)[0].startswith(f"{CARD} r1: WIP checkpoint after OOM")
    assert not store.load()["paused"]


def test_round_oom_without_headroom_pauses_with_pending_and_posts_status(tmp_path, store):
    wt = git_repo(tmp_path / "wt")
    reports = []
    act = md.round_oom(CARD, 1, "hermes", str(wt), store, cfg(), tasks_dir=_task(tmp_path),
                       probe_fn=lambda: snap(900), queue=lambda *a, **k: pytest.fail("must not queue"),
                       report=lambda cmd, **kw: reports.append(cmd))
    assert act == "pending"
    st = store.load()
    assert st["paused"] and [(p["round"], p["kind"]) for p in st["pending"]] == [(2, "continue")]
    assert reports and reports[0][1:3] == ["factory-memory", "needs-action"] and "PAUSED" in reports[0][3]


def test_round_oom_at_round_cap_does_not_continue(tmp_path, store):
    wt = git_repo(tmp_path / "wt")
    act = md.round_oom(CARD, 3, "hermes", str(wt), store, cfg(), tasks_dir=_task(tmp_path, cap=3),
                       probe_fn=lambda: snap(20000), queue=lambda *a, **k: pytest.fail("no"))
    assert act == "cap"


_LOCK_WORKER = """
import sys, time
from factory.runner import memory_degrade as md
store = md.PauseStore(sys.argv[1])
for i in range(int(sys.argv[3])):
    with store.lock():
        d = store.load()
        time.sleep(0.002)  # widen the load/modify/save window
        store.add_pending(d, {"card": sys.argv[2], "round": i, "engine": "hermes"})
        store.save(d)
"""


def test_pause_store_lock_is_exclusive_across_processes(tmp_path):
    """Review r1: gate / tick / round-oom are separate processes; the pause file needs a file lock."""
    import sys
    st = tmp_path / "st"
    repo = str(Path(md.__file__).resolve().parents[2])
    env = {**__import__("os").environ, "PYTHONPATH": repo, "PYTHONDONTWRITEBYTECODE": "1"}
    procs = [subprocess.Popen([sys.executable, "-c", _LOCK_WORKER, str(st), f"card-{w}", "15"], env=env)
             for w in range(4)]
    assert [p.wait(timeout=60) for p in procs] == [0, 0, 0, 0]
    assert len(md.PauseStore(str(st)).load()["pending"]) == 60  # no lost updates


def test_round_oom_records_pending_when_resume_races(tmp_path, store):
    """The paused check and the pending add happen under one lock: a paused store gets r+1 pending."""
    wt = git_repo(tmp_path / "wt")
    md.pause(store, "test", report=lambda *a, **k: None)
    act = md.round_oom(CARD, 1, "hermes", str(wt), store, cfg(), tasks_dir=_task(tmp_path),
                       probe_fn=lambda: snap(20000), queue=lambda *a, **k: pytest.fail("paused: must not queue"),
                       report=lambda *a, **k: None)
    assert act == "pending" and [p["round"] for p in store.load()["pending"]] == [2]


def test_gate_runs_when_not_paused_and_defers_while_paused(store):
    assert md.gate(CARD, 2, "hermes", store, cfg(), probe_fn=lambda: pytest.fail("no probe")) == 0
    md.pause(store, "test", report=lambda *a, **k: None)
    rc = md.gate(CARD, 2, "hermes", store, cfg(gate_wait_s=0), probe_fn=lambda: snap(900),
                 sleep=lambda s: None, report=lambda *a, **k: None)
    assert rc == md.EXIT_PAUSED
    assert [(p["card"], p["round"], p["kind"]) for p in store.load()["pending"]] == [(CARD, 2, "rerun")]


def test_gate_resumes_when_headroom_is_back_and_requeues_pending(store):
    md.pause(store, "test", report=lambda *a, **k: None)
    d = store.load()
    store.add_pending(d, {"card": "other", "round": 4, "engine": "hermes", "kind": "continue"})
    store.add_pending(d, {"card": CARD, "round": 2, "engine": "hermes", "kind": "rerun"})  # the round starting now
    store.save(d)
    requeued, reports = [], []
    rc = md.gate(CARD, 2, "hermes", store, cfg(), probe_fn=lambda: snap(20000),
                 report=lambda cmd, **kw: reports.append(cmd), requeue=lambda i: requeued.append(i) or True)
    assert rc == 0 and not store.load()["paused"] and store.load()["pending"] == []
    assert [(i["card"], i["round"]) for i in requeued] == [("other", 4)]
    assert reports[-1][2] == "auto-fixed" and "RESUMED" in reports[-1][3]


def test_tick_pauses_only_after_sustained_shortage_with_refusals(store):
    t = {"now": 1000.0}
    probe = lambda: snap(900)  # noqa: E731
    kw = dict(probe_fn=probe, now=lambda: t["now"], report=lambda *a, **k: None)
    assert md.tick(store, cfg(), **kw) == 0 and store.load()["short_since"] == 1000.0
    t["now"] = 1000.0 + 700
    assert md.tick(store, cfg(), **kw) == 0          # short for long enough, but no refused/OOM request
    store.events.append("refused", engine="chat")
    rows = store.events.read()
    rows[-1]["ts"] = t["now"] - 10
    Path(store.events.path).write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert md.tick(store, cfg(), **kw) == md.EXIT_PAUSED
    assert store.load()["paused"]
    assert md.tick(store, cfg(), **kw) == md.EXIT_PAUSED   # stays paused while short


def test_tick_resumes_on_headroom_and_requeues(store):
    md.pause(store, "test", report=lambda *a, **k: None)
    d = store.load()
    store.add_pending(d, {"card": CARD, "round": 2, "engine": "hermes", "kind": "continue", "note": "n"})
    store.save(d)
    got = []
    assert md.tick(store, cfg(), probe_fn=lambda: snap(20000), report=lambda *a, **k: None,
                   requeue=lambda i: got.append(i) or True) == 0
    assert got and not store.load()["paused"]
    kinds = [r["kind"] for r in store.events.read()]
    assert kinds[-2:] == ["pause", "resume"] or kinds[-1] == "resume"


def test_failed_requeue_stays_pending(store):
    md.pause(store, "t", report=lambda *a, **k: None)
    d = store.load()
    store.add_pending(d, {"card": CARD, "round": 2, "engine": "hermes", "kind": "rerun"})
    store.save(d)
    md.resume(store, "back", report=lambda *a, **k: None, requeue=lambda i: False)
    st = store.load()
    assert not st["paused"] and [p["round"] for p in st["pending"]] == [2]


def test_queue_round_writes_wrapper_note_and_one_shot_cron(tmp_path):
    cmds = []

    class R:
        returncode = 0

    ok = md.queue_round({"card": CARD, "round": 2, "engine": "hermes", "note": "handoff"},
                        jobs_dir=str(tmp_path / "jobs"), scripts_dir=str(tmp_path / "scripts"),
                        runner=lambda cmd, **kw: cmds.append(cmd) or R())
    assert ok and (tmp_path / "jobs" / f"{CARD}.r2.note").read_text() == "handoff"
    assert (tmp_path / "scripts" / f"fj-{CARD}-hermes-r2.sh").exists()
    assert cmds[0][:4] == ["hermes", "cron", "create", "1m"] and f"fj-{CARD}-r2" in cmds[0]


def test_defer_records_pending_and_pauses(store):
    md.defer(CARD, 1, "strands", "preflight headroom insufficient", store, probe_fn=lambda: snap(900),
             report=lambda *a, **k: None)
    st = store.load()
    assert st["paused"] and st["pending"][0]["kind"] == "rerun"


def test_cli_round_oom_and_defer_report_off(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(md, "enabled", lambda flags_path=None: False)
    assert md.main(["round-oom", "--card", CARD, "--round", "1", "--engine", "hermes",
                    "--worktree", str(tmp_path)]) == md.EXIT_OFF
    assert md.main(["defer", "--card", CARD, "--round", "1", "--engine", "hermes"]) == md.EXIT_OFF
    assert md.main(["tick"]) == 0 and md.main(["gate", "--card", CARD, "--round", "1", "--engine", "x"]) == 0


# --- no cloud escalation because of OOM ----------------------------------------------------------

def _jobs(tmp_path, text, status):
    jobs = tmp_path / "jobs"
    jobs.mkdir(exist_ok=True)
    (jobs / f"{CARD}.r1.log").write_text(text)
    (jobs / f"{CARD}.r1.status").write_text(status + "\n")
    return str(jobs)


@pytest.mark.parametrize("status", ["failed empty round engine=hermes rc=1",
                                    "aborted oom-resumable engine=hermes rc=1",
                                    "aborted preflight-headroom"])
def test_coder_fallback_never_queues_a_cloud_coder_for_memory(tmp_path, degrade_on, status):
    log = f"=== card={CARD}\nENGINE START engine=hermes\nSession error: APIError('The model ran out of memory during generation.')\nENGINE EXIT 1\n"
    jobs = _jobs(tmp_path, log, status)
    tasks = _task(tmp_path)
    d = coder_fallback.decide(CARD, 1, "hermes", status, jobs, tasks, str(tmp_path / "s"), active_crons=set(),
                              health_dir=str(tmp_path / "h"), state_dir=str(tmp_path / "learn"))
    assert d.action == "skip" and "resumable" in d.reason and "no cloud fallback" in d.reason


def test_oom_resumable_round_does_not_count_toward_escalation(tmp_path):
    jobs = _jobs(tmp_path, "ENGINE START engine=hermes\nx\nENGINE EXIT 1\n", "aborted oom-resumable engine=hermes rc=1")
    assert escalation_route.round_failed(CARD, 1, jobs) is False
    assert coder_fallback.classify_failure("aborted oom-resumable engine=hermes rc=1") == "oom (resumable)"


def test_oom_health_does_not_trip_the_breaker_when_degrade_on(tmp_path, degrade_on):
    log = "ENGINE START engine=hermes\nSession error: APIError('The model ran out of memory during generation.')\n"
    flags = tmp_path / "f.yaml"
    flags.write_text("circuit_breaker: on\n")
    res = oom_health.record(CARD, "hermes", log, flags_path=str(flags), state_dir=str(tmp_path / "bs"))
    assert res == {"class": "oom", "engine": "qwen_local", "breaker": "degrade"}
    assert not (tmp_path / "bs" / "engine_health.json").exists()
    assert ma.EventLog().read()[-1]["kind"] == "oom"


# --- job script / orchestrator wiring (static) ---------------------------------------------------

def test_job_script_wiring_order():
    s = JOB_SH.read_text()
    gate = s.index("factory.runner.memory_degrade gate")
    assert s.index("memgate-end") < gate < s.index("kanban begin --pid") < s.index("trap 'rc=$?")
    cls = s.index("factory.runner.memory_degrade classify-round")
    assert s.index('echo "ENGINE EXIT $erc') < cls < s.index("EMPTY ROUND: no new commits")
    assert "memory_degrade round-oom" in s and 'aborted oom-resumable engine=$engine' in s
    assert s.index("memory_degrade defer") < s.index("coder_fallback || rep needs-action \"r$round engine=$engine preflight")


def test_orchestrator_wrapper_skips_tick_while_paused():
    s = ORCH_SH.read_text()
    assert s.index("factory.runner.memory_degrade tick") < s.index("factory.kanban.orchestrator")
    assert "-eq 6" in s


def test_flags_default_on_and_documented():
    import yaml
    flags = yaml.safe_load((REPO / "config" / "factory-flags.yaml").read_text())
    assert flags["memory_admission"] in (True, "on") and flags["memory_degrade"] in (True, "on")
    for doc in ("docs/oom-guard.md", "docs/engine-escalation.md", "docs/s2-coding-engine.md"):
        assert "factory-91" in (REPO / doc).read_text(), doc


# --- dashboard ------------------------------------------------------------------------------------

def test_memory_view_shows_headroom_queue_and_events(tmp_path):
    sd = str(tmp_path / "state")
    ma.write_state(sd, {"ts": 100.0, "mode": "on", "memory": snap(4321).as_dict(), "in_flight": 1, "queued": 2,
                        "big_in_flight": True})
    ev = ma.EventLog(sd)
    for k in ("queued", "refused", "oom", "degrade", "degrade"):
        ev.append(k, engine="hermes", card=CARD, round=1)
    md.pause(md.PauseStore(sd, ev), "low", report=lambda *a, **k: None)
    v = collector.memory_view(sd, now=__import__("time").time())
    assert v["headroom_mb"] == 4321 and v["in_flight"] == 1 and v["queued"] == 2 and v["paused"]
    assert v["counts"]["degrade"] == 2 and v["counts"]["refused"] == 1 and v["counts"]["pause"] == 1
    assert v["recent"][0]["kind"] == "pause"


def test_two_oom_resumable_rounds_in_a_row_leave_the_local_engine(tmp_path, degrade_on):
    st = "aborted oom-resumable engine=hermes rc=1"
    log = "=== card=%s\nENGINE START engine=hermes\nSession error: APIError('The model ran out of memory during generation.')\nENGINE EXIT 1\n" % CARD
    jobs = _jobs(tmp_path, log, st)
    (tmp_path / "jobs" / f"{CARD}.r1.status").write_text(st)
    assert coder_fallback.oom_resumable_streak(jobs, CARD, 1) == 1
    d1 = coder_fallback.decide(CARD, 1, "hermes", st, jobs, _task(tmp_path), str(tmp_path / "s"), active_crons=set(),
                               health_dir=str(tmp_path / "h"), state_dir=str(tmp_path / "learn"))
    assert d1.action == "skip" and "resumable" in d1.reason
    (tmp_path / "jobs" / f"{CARD}.r2.status").write_text(st)
    (tmp_path / "jobs" / f"{CARD}.r2.log").write_text(log)
    assert coder_fallback.oom_resumable_streak(jobs, CARD, 2) == 2
    d2 = coder_fallback.decide(CARD, 2, "hermes", st, jobs, _task(tmp_path), str(tmp_path / "s"), active_crons=set(),
                               health_dir=str(tmp_path / "h"), state_dir=str(tmp_path / "learn"))
    assert d2.action == "queue" and d2.to_engine == "claude"
    assert "no cloud fallback" not in d2.reason
    assert d2.failure == "oom (resumable)"


def test_round_oom_second_memory_stop_does_not_queue_or_pend_locally(tmp_path, store):
    """Production order: round-oom runs before the current status is written. A second stop
    must not queue hermes r+1 or pause with pending, even when headroom is short."""
    wt = git_repo(tmp_path / "wt")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / f"{CARD}.r1.status").write_text("aborted oom-resumable engine=hermes rc=1\n")
    queued = []
    act = md.round_oom(CARD, 2, "hermes", str(wt), store, cfg(), tasks_dir=_task(tmp_path),
                       jobs_dir=str(jobs), probe_fn=lambda: snap(900),
                       queue=lambda *a, **k: queued.append(a) or True, report=lambda *a, **k: None)
    assert act == "fallback" and queued == []
    assert not store.load()["paused"] and not store.load()["pending"]
    assert not (jobs / f"{CARD}.r3.note").exists()


def test_round_oom_then_decide_queues_claude_for_the_next_round(tmp_path, store, degrade_on):
    """The production order: round-oom, then the status write, then coder_fallback.decide."""
    st = "aborted oom-resumable engine=hermes rc=1"
    log = ("=== card=%s\nENGINE START engine=hermes\n"
           "Session error: APIError('The model ran out of memory during generation.')\n"
           "ENGINE EXIT 1\n") % CARD
    wt = git_repo(tmp_path / "wt")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / f"{CARD}.r1.status").write_text(st + "\n")
    (jobs / f"{CARD}.r1.log").write_text(log)
    act = md.round_oom(CARD, 2, "hermes", str(wt), store, cfg(), tasks_dir=_task(tmp_path),
                       jobs_dir=str(jobs), probe_fn=lambda: snap(900),
                       queue=lambda *a, **k: pytest.fail("must not queue locally"),
                       report=lambda *a, **k: None)
    assert act == "fallback"
    (jobs / f"{CARD}.r2.status").write_text(st + "\n")
    (jobs / f"{CARD}.r2.log").write_text(log)
    d = coder_fallback.decide(CARD, 2, "hermes", st, str(jobs), _task(tmp_path), str(tmp_path / "s"),
                              active_crons=set(), health_dir=str(tmp_path / "h"),
                              state_dir=str(tmp_path / "learn"))
    assert d.action == "queue" and d.to_engine == "claude" and d.next_round == 3


def test_round_oom_first_memory_stop_still_queues_locally(tmp_path, store):
    wt = git_repo(tmp_path / "wt")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    queued = []
    act = md.round_oom(CARD, 1, "hermes", str(wt), store, cfg(), tasks_dir=_task(tmp_path),
                       jobs_dir=str(jobs), probe_fn=lambda: snap(20000),
                       queue=lambda item, **kw: queued.append(item) or True, report=lambda *a, **k: None)
    assert act == "queued" and queued[0]["engine"] == "hermes" and queued[0]["round"] == 2


def test_round_oom_keeps_local_path_when_no_cloud_target(tmp_path, store):
    """A hermes-only allowlist has no cloud fallback, so a second stop must not stall."""
    wt = git_repo(tmp_path / "wt")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / f"{CARD}.r1.status").write_text("aborted oom-resumable engine=hermes rc=1\n")
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / f"{CARD}.md").write_text(f"# {CARD}\nData class: O. Engine allowlist: hermes. Round cap: 4.\n")
    queued = []
    act = md.round_oom(CARD, 2, "hermes", str(wt), store, cfg(), tasks_dir=str(tasks),
                       jobs_dir=str(jobs), probe_fn=lambda: snap(20000),
                       queue=lambda item, **kw: queued.append(item) or True, report=lambda *a, **k: None)
    assert act == "queued" and queued[0]["engine"] == "hermes" and queued[0]["round"] == 3
