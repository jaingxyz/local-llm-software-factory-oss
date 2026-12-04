"""factory-62: second coding slot behind flag parallel_slots (off|shadow|on).
Mocks only: fake cron/pgrep runners, memgate stubs, fake queue/holds; no live model."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from factory.kanban import parallel_slots as ps
from factory.kanban.orchestrator import tick

ROOT = Path(__file__).resolve().parents[1]
WAIT_SH = ROOT / "ops" / "hermes" / "factory-wait-for-idle-then.sh"

RUNNING = "factory-70-running"


class P:
    def __init__(self, out="", rc=0):
        self.stdout, self.returncode, self.stderr = out, rc, ""


def _env(tmp_path: Path, mode=None, running_engine="claude"):
    d = {k: tmp_path / k for k in ("tasks", "jobs", "scripts", "learn", "inbox")}
    for p in d.values():
        p.mkdir()
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_orchestrator: on\n" + (f"parallel_slots: {mode}\n" if mode else ""))
    d["flags"] = flags
    # One round in flight: status running, wrapper names its engine, its cron is live.
    (d["tasks"] / f"{RUNNING}.md").write_text(f"# {RUNNING}\nOrder: 1\n")
    (d["jobs"] / f"{RUNNING}.r1.status").write_text("running\n")
    (d["jobs"] / f"{RUNNING}.r1.log").write_text(f"=== now card={RUNNING} engine={running_engine} round=1 mode=build\n")
    (d["scripts"] / f"fj-{RUNNING}-{running_engine}-r1.sh").write_text("#!/bin/bash\n")
    return d


def _card(d, name, body=""):
    (d["tasks"] / f"{name}.md").write_text(f"# {name}\nOrder: 5\n{body}")


def _runner(calls, crons=f"  abc [active]\n    Name: fj-{RUNNING}-r1\n", pgrep_rc=1):
    def run(cmd):
        calls.append(cmd)
        if "boards" in cmd and "list" in cmd:
            return P("software-factory\n")
        if "cron" in cmd and "list" in cmd:
            return P(crons)
        if "list" in cmd:
            return P("[]")
        if "pgrep" in cmd:
            return P("", pgrep_rc)
        return P("ok")
    return run


def _tick(d, calls, memgate=None, **kw):
    return tick(tasks_dir=str(d["tasks"]), jobs_dir=str(d["jobs"]), scripts_dir=str(d["scripts"]),
                flags_path=str(d["flags"]), state_dir=str(d["learn"]), inbox_dir=str(d["inbox"]),
                runner=_runner(calls, **kw), merged_cards_override={"factory-22"}, memgate_fn=memgate)


def _rows():
    try:
        return [json.loads(l) for l in Path(ps.SHADOW_PATH).read_text().splitlines()]
    except FileNotFoundError:
        return []


def _gate(ok=True, seen=None):
    def fn(engine):
        if seen is not None:
            seen.append(engine)
        return ok, f"stub engine={engine}"
    return fn




# --- flag off: single slot, byte-identical ----------------------------------------------

@pytest.mark.parametrize("mode", [None, "off", "bogus"])
def test_flag_off_single_slot_unchanged(tmp_path, mode):
    d = _env(tmp_path, mode)
    _card(d, "factory-80-free")
    seen, calls = [], []
    res = _tick(d, calls, memgate=_gate(True, seen))
    assert res == {"status": "running", "action": "deferred", "reason": "local agent running or scheduled"}
    assert seen == [] and _rows() == []
    assert not list(d["scripts"].glob("fj-factory-80-free-*"))


def test_flag_off_matches_flag_absent_byte_for_byte(tmp_path, monkeypatch):
    # Board-mirror bodies include time.strftime("%F %T"). Freeze it so the two
    # ticks cannot disagree when they fall on different wall-clock seconds.
    monkeypatch.setattr("factory.kanban.orchestrator.time.strftime", lambda *a, **k: "2026-01-01 00:00:00")
    outs = []
    for i, mode in enumerate((None, "off")):
        base = tmp_path / str(i)
        base.mkdir()
        d = _env(base, mode)
        _card(d, "factory-80-free")
        calls = []
        outs.append((_tick(d, calls), [c for c in calls if "pgrep" not in c]))
    assert outs[0] == outs[1]


def test_flag_off_single_slot_still_starts_when_idle(tmp_path):
    d = _env(tmp_path, "off")
    (d["jobs"] / f"{RUNNING}.r1.status").write_text("done engine=claude tests=0 verdict=APPROVE\n")
    _card(d, "factory-80-free")
    res = _tick(d, [], crons="")
    assert res["status"] == "started" and "slot" not in res


# --- shadow: log only --------------------------------------------------------------------

def test_shadow_logs_would_start_and_defers(tmp_path):
    d = _env(tmp_path, "shadow")
    _card(d, "factory-80-free")
    seen = []
    res = _tick(d, [], memgate=_gate(True, seen))
    assert res["status"] == "running" and res["action"] == "deferred"
    assert not list(d["scripts"].glob("fj-factory-80-free-*"))
    (row,) = _rows()
    assert row["row_type"] == "parallel_slots" and row["mode"] == "shadow"
    assert row["decision"] == "start-second" and row["would_start"] is True
    assert row["next_card"] == "factory-80-free" and row["slots_total"] == 2 and row["slots_used"] == 1
    assert row["in_flight"] == {RUNNING: "claude"}
    assert seen == [row["engine"]]


# --- on: second slot ----------------------------------------------------------------------

def test_on_starts_independent_card_in_second_slot(tmp_path):
    d = _env(tmp_path, "on")
    _card(d, "factory-80-free")
    seen = []
    res = _tick(d, [], memgate=_gate(True, seen))
    assert res["status"] == "started" and res["card"] == "factory-80-free" and res["slot"] == 2
    assert seen == [res["engine"]]
    assert list(d["scripts"].glob("fj-factory-80-free-*-r1.sh"))
    assert _rows()[-1]["decision"] == "start-second"


def test_on_memgate_refusal_defers(tmp_path):
    d = _env(tmp_path, "on")
    _card(d, "factory-80-free")
    res = _tick(d, [], memgate=_gate(False))
    assert res["status"] == "running"
    assert "memgate refused" in _rows()[-1]["reason"]


def test_on_default_memgate_missing_fails_closed(tmp_path):
    d = _env(tmp_path, "on")
    _card(d, "factory-80-free")
    assert _tick(d, [])["status"] == "running"  # conftest points MEMGATE at a missing file
    assert "memgate not found" in _rows()[-1]["reason"]


def test_on_task_md_dependency_on_in_flight_card_never_parallel(tmp_path):
    d = _env(tmp_path, "on")
    # Depends on the in-flight card: not eligible at all, and no other card => defer
    _card(d, "factory-81-dep", f"Depends on: {RUNNING}\n")
    assert _tick(d, [], memgate=_gate(True))["status"] in ("idle", "running")
    assert not list(d["scripts"].glob("fj-factory-81-dep-*"))


def test_on_queue_after_chain_never_parallel(tmp_path):
    d = _env(tmp_path, "on")
    _card(d, "factory-82-seq")
    q = d["inbox"] / "state"
    q.mkdir()
    (q / "queue.json").write_text(json.dumps({"cards": [
        {"card": RUNNING, "order": "sequential"},
        {"card": "factory-82-seq", "after": RUNNING, "order": "sequential"}]}))
    _card(d, "factory-83-free")  # an independent card behind it still gets the second slot
    res = _tick(d, [], memgate=_gate(True))
    assert res["status"] == "started" and res["card"] == "factory-83-free" and res["slot"] == 2
    assert not list(d["scripts"].glob("fj-factory-82-seq-*"))


def test_on_two_in_flight_means_both_slots_busy(tmp_path):
    d = _env(tmp_path, "on")
    _card(d, "factory-80-free")
    (d["tasks"] / "factory-71-other.md").write_text("# x\n")
    (d["jobs"] / "factory-71-other.r1.status").write_text("running\n")
    (d["jobs"] / "factory-71-other.r1.log").write_text("=== card=factory-71-other engine=agy round=1\n")
    seen = []
    assert _tick(d, [], memgate=_gate(True, seen))["status"] == "running"
    assert seen == [] and "both slots busy" in _rows()[-1]["reason"]


def test_on_agent_running_without_known_card_fails_closed(tmp_path):
    d = _env(tmp_path, "on")
    (d["jobs"] / f"{RUNNING}.r1.status").write_text("done engine=claude tests=0 verdict=APPROVE\n")
    _card(d, "factory-80-free")
    # pgrep finds a process; no in-flight card or cron
    calls = []
    res = tick(tasks_dir=str(d["tasks"]), jobs_dir=str(d["jobs"]), scripts_dir=str(d["scripts"]),
               flags_path=str(d["flags"]), state_dir=str(d["learn"]), inbox_dir=str(d["inbox"]),
               runner=_runner(calls, crons=""), agent_check_runner=lambda c: P("4242\n", 0),
               merged_cards_override={"factory-22"}, memgate_fn=_gate(True))
    assert res["status"] == "running"
    assert "no in-flight card identified" in _rows()[-1]["reason"]


# --- decide/check unit tests --------------------------------------------------------------

def _states(**kw):
    return {c: (st, "", 1, eng) for c, (st, eng) in kw.items()}


def test_held_card_never_picked(tmp_path):
    (tmp_path / "factory-54.hold").write_text("")
    ok, why = ps.check_candidate("factory-54", "agy", {"a": "claude"}, tasks_dir=str(tmp_path),
                                 queue_after={}, merged_cards=set(), card_states={}, memgate_fn=_gate(True))
    assert not ok and why == "held"
    dec = ps.decide_second_slot(["factory-54"], _states(a=("building", "claude")), [], set(), str(tmp_path),
                                engine_for=lambda c: "agy", memgate_fn=_gate(True))
    assert not dec.allow and "held" in dec.skipped["factory-54"]


def test_transitive_chain_with_unmerged_card_refused(tmp_path):
    (tmp_path / "c3.md").write_text("# c3\nDepends on: factory-c2\n")
    (tmp_path / "factory-c2.md").write_text("# c2\n")
    qa = {"factory-c2": "factory-c1"}
    chain = ps.dependency_chain("c3", str(tmp_path), qa)
    assert chain == {"factory-c2", "factory-c1"}
    ok, why = ps.check_candidate("c3", "agy", {"x": "claude"}, tasks_dir=str(tmp_path), queue_after=qa,
                                 merged_cards={"factory-c2"}, card_states={}, memgate_fn=_gate(True))
    assert not ok and "factory-c1" in why
    ok, _ = ps.check_candidate("c3", "agy", {"x": "claude"}, tasks_dir=str(tmp_path), queue_after=qa,
                               merged_cards={"factory-c2", "factory-c1"}, card_states={}, memgate_fn=_gate(True))
    assert ok


def test_in_flight_card_waiting_on_candidate_refused(tmp_path):
    (tmp_path / "x.md").write_text("# x\nDepends on: factory-90\n")
    ok, why = ps.check_candidate("factory-90", "agy", {"x": "claude"}, tasks_dir=str(tmp_path), queue_after={},
                                 merged_cards=set(), card_states={}, memgate_fn=_gate(True))
    assert not ok and "x" in why


@pytest.mark.parametrize("running,cand,gate_ok,allow", [
    ("claude", "agy", True, True),      # cloud + cloud
    ("strands", "agy", True, True),     # local + cloud
    ("strands", "hermes", True, True),  # second local only when the memory gate passes
    ("strands", "hermes", False, False),
    ("agy", "strands", False, False),   # cloud still needs memgate cloud thresholds
    ("?", "strands", True, True),       # unknown counts as local
])
def test_local_and_cloud_slot_rules(tmp_path, running, cand, gate_ok, allow):
    seen = []
    ok, _ = ps.check_candidate("c", cand, {"r": running}, tasks_dir=str(tmp_path), queue_after={},
                               merged_cards=set(), card_states={}, memgate_fn=_gate(gate_ok, seen))
    assert ok is allow and seen == [cand]


def test_local_limit_two(tmp_path, monkeypatch):
    monkeypatch.setattr(ps, "SLOTS_TOTAL", 3)  # only reachable if slots grow; limit still holds
    seen = []
    ok, why = ps.check_candidate("c", "strands", {"a": "hermes", "b": "strands"}, tasks_dir=str(tmp_path),
                                 queue_after={}, merged_cards=set(), card_states={}, memgate_fn=_gate(True, seen))
    assert not ok and "local-model limit" in why and seen == []
    assert ps.check_candidate("c", "claude", {"a": "hermes", "b": "strands"}, tasks_dir=str(tmp_path),
                              queue_after={}, merged_cards=set(), card_states={}, memgate_fn=_gate(True))[0]


def test_in_flight_engine_from_wrapper_and_states(tmp_path):
    (tmp_path / "fj-c2-agy-r2.sh").write_text("")
    got = ps.in_flight_cards(_states(c1=("building", "strands"), c9=("approved", "claude")),
                             ["fj-c2-r2", "factory-kanban-orchestrator"], str(tmp_path))
    assert got == {"c1": "strands", "c2": "agy"}


def test_decide_never_raises(tmp_path):
    def boom(c):
        raise RuntimeError("x")
    dec = ps.decide_second_slot(["c"], _states(a=("building", "claude")), [], set(), str(tmp_path),
                                engine_for=boom, memgate_fn=_gate(True))
    assert not dec.allow and "fail closed" in dec.reason


def test_run_memgate_stub_runner_and_missing(tmp_path):
    seen = []
    ok, why = ps.run_memgate("strands", script="/x/memgate", runner=lambda c: seen.append(c) or P("memgate: ok\n", 0))
    assert ok and why == "memgate: ok" and seen == [["/x/memgate", "strands"]]
    assert not ps.run_memgate("agy", runner=lambda c: P("low\n", 1))[0]
    ok, why = ps.run_memgate("agy", script=str(tmp_path / "nope"))
    assert not ok and "not found" in why


# --- slot-aware idle check (factory-wait-for-idle-then.sh) --------------------------------

def _jobs(tmp_path, running=(("factory-70", "claude"),)):
    j = tmp_path / "jobs"
    j.mkdir(exist_ok=True)
    for c, e in running:
        (j / f"{c}.r1.status").write_text("running\n")
        (j / f"{c}.r1.log").write_text(f"=== now card={c} engine={e} round=1 mode=build\n")
    t = tmp_path / "tasks"
    t.mkdir(exist_ok=True)
    return str(j), str(t)


def _flags(tmp_path, mode):
    f = tmp_path / "flags.yaml"
    f.write_text(f"parallel_slots: {mode}\n")
    return str(f)


CMD = ["/h/.hermes/scripts/factory-job.sh", "factory-80", "agy", "2"]


def test_idle_off_defers_to_legacy(tmp_path):
    j, t = _jobs(tmp_path)
    seen = []
    assert ps.idle_check(CMD, j, t, flags_path=_flags(tmp_path, "off"), ps_out="",
                         merged_cards=set(), memgate_fn=_gate(True, seen)) == 2
    assert seen == [] and _rows() == []


def test_idle_shadow_logs_and_defers_to_legacy(tmp_path):
    j, t = _jobs(tmp_path)
    assert ps.idle_check(CMD, j, t, flags_path=_flags(tmp_path, "shadow"), ps_out="",
                         merged_cards=set(), memgate_fn=_gate(True)) == 2
    (row,) = _rows()
    assert row["source"] == "wait-for-idle" and row["decision"] == "start-second" and row["mode"] == "shadow"


def test_idle_on_one_running_free(tmp_path):
    j, t = _jobs(tmp_path)
    assert ps.idle_check(CMD, j, t, flags_path=_flags(tmp_path, "on"), ps_out="",
                         merged_cards=set(), memgate_fn=_gate(True)) == 0


def test_idle_on_own_card_stale_earlier_status_ignored(tmp_path):
    # r1 status still says running but no factory-job.sh for the card is alive: r1 crashed before fin().
    j, t = _jobs(tmp_path, running=(("factory-80", "agy"),))
    assert ps.idle_check(CMD, j, t, flags_path=_flags(tmp_path, "on"), ps_out="",
                         merged_cards=set(), memgate_fn=_gate(False)) == 0


def test_idle_on_two_running_busy(tmp_path):
    j, t = _jobs(tmp_path)
    ps_out = ("/bin/bash /h/.hermes/scripts/factory-job.sh factory-71 strands 1\n"
              "/bin/bash /h/.hermes/bin/factory-wait-for-idle-then.sh -- /h/factory-job.sh factory-99 agy 1\n")
    assert ps.idle_check(CMD, j, t, flags_path=_flags(tmp_path, "on"), ps_out=ps_out,
                         merged_cards=set(), memgate_fn=_gate(True)) == 1
    assert "both slots busy" in _rows()[-1]["reason"]


def test_idle_on_dependent_card_busy(tmp_path):
    j, t = _jobs(tmp_path)
    Path(t, "factory-80.md").write_text("# f80\nDepends on: factory-70\n")
    assert ps.idle_check(CMD, j, t, flags_path=_flags(tmp_path, "on"), ps_out="",
                         merged_cards=set(), memgate_fn=_gate(True)) == 1


def test_idle_on_memgate_refused_busy(tmp_path):
    j, t = _jobs(tmp_path)
    assert ps.idle_check(CMD, j, t, flags_path=_flags(tmp_path, "on"), ps_out="",
                         merged_cards=set(), memgate_fn=_gate(False)) == 1


def test_idle_on_nothing_running_free_without_memgate(tmp_path):
    j, t = _jobs(tmp_path, running=())
    seen = []
    assert ps.idle_check(CMD, j, t, flags_path=_flags(tmp_path, "on"), ps_out="",
                         merged_cards=set(), memgate_fn=_gate(False, seen)) == 0
    assert seen == []


# --- r2: same-card rounds never overlap; stray agents; shadow row rate limit ----------------

OWN_R1 = "/bin/bash /h/.hermes/scripts/factory-job.sh factory-80 agy 1\n"


def test_idle_on_own_card_live_round_busy(tmp_path):
    # r1 of factory-80 is still in review/fin() and queued r2 behind the wrapper; nothing else runs.
    j, t = _jobs(tmp_path, running=())
    assert ps.idle_check(CMD, j, t, flags_path=_flags(tmp_path, "on"), ps_out=OWN_R1,
                         merged_cards=set(), memgate_fn=_gate(True)) == 1
    assert "same card still running" in _rows()[-1]["reason"]


def test_idle_on_own_card_live_round_busy_even_with_stale_status(tmp_path):
    j, t = _jobs(tmp_path, running=(("factory-80", "agy"),))
    assert ps.idle_check(CMD, j, t, flags_path=_flags(tmp_path, "on"), ps_out=OWN_R1,
                         merged_cards=set(), memgate_fn=_gate(True)) == 1


def test_idle_on_own_card_current_round_status_running_busy(tmp_path):
    j, t = _jobs(tmp_path, running=())
    Path(j, "factory-80.r2.status").write_text("running\n")
    assert ps.idle_check(CMD, j, t, flags_path=_flags(tmp_path, "on"), ps_out="",
                         merged_cards=set(), memgate_fn=_gate(True)) == 1
    Path(j, "factory-80.r2.status").write_text("failed engine=agy rc=1\n")
    assert ps.idle_check(CMD, j, t, flags_path=_flags(tmp_path, "on"), ps_out="",
                         merged_cards=set(), memgate_fn=_gate(True)) == 1


def test_idle_own_slot_check_process_is_not_a_round(tmp_path):
    # The wrapper's own python check carries the factory-job.sh argv; it must not count as a round.
    j, t = _jobs(tmp_path, running=())
    ps_out = ("/v/python -m factory.kanban.parallel_slots idle --jobs-dir /j -- "
              "/h/.hermes/scripts/factory-job.sh factory-80 agy 2\n"
              "/bin/bash /h/.hermes/bin/factory-wait-for-idle-then.sh -- /h/factory-job.sh factory-80 agy 2\n")
    assert ps.idle_check(CMD, j, t, flags_path=_flags(tmp_path, "on"), ps_out=ps_out,
                         merged_cards=set(), memgate_fn=_gate(True)) == 0


PS_ATTRIBUTED = ("  100     1 /bin/bash /h/.hermes/scripts/factory-job.sh factory-70 strands 1\n"
                 "  101   100 /v/python -P /wt/factory/engine/strands_session.py /wt /j/p\n")
PS_STRAY = PS_ATTRIBUTED + "  200    50 hermes chat\n"


def test_unattributed_agents():
    assert ps.unattributed_agents(PS_ATTRIBUTED) == []
    stray = ps.unattributed_agents(PS_STRAY)
    assert len(stray) == 1 and "hermes chat" in stray[0]
    # pgrep for the agent pattern itself is noise
    assert ps.unattributed_agents("  300 1 pgrep -f factory-job.sh|hermes chat\n") == []
    assert ps.live_jobs(PS_STRAY) == {"factory-70": "strands"}


def test_idle_on_stray_agent_blocks_second_round(tmp_path):
    j, t = _jobs(tmp_path, running=())
    flags = _flags(tmp_path, "on")
    assert ps.idle_check(CMD, j, t, flags_path=flags, ps_out=PS_ATTRIBUTED,
                         merged_cards=set(), memgate_fn=_gate(True)) == 0
    assert ps.idle_check(CMD, j, t, flags_path=flags, ps_out=PS_STRAY,
                         merged_cards=set(), memgate_fn=_gate(True)) == 1
    assert "outside a known round" in _rows()[-1]["reason"]
    # A stray agent alone (no round running) is the old single-slot case: this round may start.
    assert ps.idle_check(CMD, j, t, flags_path=flags, ps_out="  200 50 hermes chat\n",
                         merged_cards=set(), memgate_fn=_gate(True)) == 0


def test_decide_stray_agent_or_missing_ps_fails_closed(tmp_path):
    st = _states(a=("building", "claude"))
    kw = dict(engine_for=lambda c: "agy", memgate_fn=_gate(True))
    assert ps.decide_second_slot(["c"], st, [], set(), str(tmp_path), ps_out="", **kw).allow
    dec = ps.decide_second_slot(["c"], st, [], set(), str(tmp_path), ps_out="  9 1 hermes chat\n", **kw)
    assert not dec.allow and "outside a known round" in dec.reason
    dec = ps.decide_second_slot(["c"], st, [], set(), str(tmp_path), agent_running=True, **kw)
    assert not dec.allow and "process list unavailable" in dec.reason
    # A live round not in card_states joins in_flight: two rounds => both slots busy.
    dec = ps.decide_second_slot(["c"], st, [], set(), str(tmp_path), ps_out=PS_ATTRIBUTED, **kw)
    assert not dec.allow and "both slots busy" in dec.reason


def test_on_orchestrator_stray_agent_defers(tmp_path):
    d = _env(tmp_path, "on")
    _card(d, "factory-80-free")
    calls = []
    base = _runner(calls)

    def run(cmd):
        return P(PS_STRAY.replace("factory-70", RUNNING)) if cmd[0] == "ps" and "-axo" in cmd else base(cmd)
    res = tick(tasks_dir=str(d["tasks"]), jobs_dir=str(d["jobs"]), scripts_dir=str(d["scripts"]),
               flags_path=str(d["flags"]), state_dir=str(d["learn"]), inbox_dir=str(d["inbox"]),
               runner=run, merged_cards_override={"factory-22"}, memgate_fn=_gate(True))
    assert res["status"] == "running"
    assert "outside a known round" in _rows()[-1]["reason"]
    assert not list(d["scripts"].glob("fj-factory-80-free-*"))


def test_idle_shadow_rows_rate_limited(tmp_path, monkeypatch):
    j, t = _jobs(tmp_path)
    flags = _flags(tmp_path, "shadow")
    now = [1000.0]
    monkeypatch.setattr(ps.time, "time", lambda: now[0])
    for _ in range(5):
        ps.idle_check(CMD, j, t, flags_path=flags, ps_out="", merged_cards=set(), memgate_fn=_gate(True))
        now[0] += 60
    assert len(_rows()) == 1
    # decision changes => a new row at once
    ps.idle_check(CMD, j, t, flags_path=flags, ps_out="", merged_cards=set(), memgate_fn=_gate(False))
    assert len(_rows()) == 2
    # unchanged, but the interval has passed => one heartbeat row
    now[0] += ps.WAIT_LOG_EVERY_S
    ps.idle_check(CMD, j, t, flags_path=flags, ps_out="", merged_cards=set(), memgate_fn=_gate(False))
    assert len(_rows()) == 3
    # another queued command is tracked separately
    other = ["/h/.hermes/scripts/factory-job.sh", "factory-81", "agy", "1"]
    ps.idle_check(other, j, t, flags_path=flags, ps_out="", merged_cards=set(), memgate_fn=_gate(False))
    assert len(_rows()) == 4


def test_wait_script_starts_when_slot_check_says_free(tmp_path):
    """A fake python answering rc 0 lets the waiter exec at once even with a running status."""
    home = tmp_path / "home"
    home.mkdir()
    j, _ = _jobs(tmp_path)
    fake_py = tmp_path / "fakepy"
    fake_py.write_text(f"#!/bin/bash\necho \"$@\" > {tmp_path / 'py-args'}\nexit 0\n")
    fake_py.chmod(0o755)
    env = dict(os.environ, HOME=str(home), FACTORY_JOBS_DIR=j, FACTORY_PYTHON=str(fake_py),
               FACTORY_REPO=str(ROOT))
    res = subprocess.run(["bash", str(WAIT_SH), "--", "echo", "STARTED"], env=env,
                         capture_output=True, text=True, timeout=30)
    assert "STARTED" in res.stdout
    args = (tmp_path / "py-args").read_text()
    assert "-m factory.kanban.parallel_slots idle --jobs-dir" in args and args.rstrip().endswith("-- echo STARTED")


def test_wait_script_keeps_legacy_idle_and_preds():
    sh = WAIT_SH.read_text()
    assert "idle() {" in sh and "card_terminal" in sh
    assert 'case "$rc" in 0) return 0;; 1) return 1;; esac\n  idle\n' in sh
    assert "if ! slot_idle \"$@\"; then ready=0; fi" in sh


def test_install_maps_wait_script():
    assert '"factory-wait-for-idle-then.sh:$BIN_DIR/factory-wait-for-idle-then.sh"' in (ROOT / "ops" / "install.sh").read_text()


# --- flag + per-card isolation ------------------------------------------------------------

def test_committed_flag_is_off():
    from factory.flags import FLAGS_PATH
    assert ps.slots_mode(FLAGS_PATH) == "off"
    assert ps.slots_mode(str(Path("/nonexistent/flags.yaml"))) == "off"


def test_job_files_are_per_card_round():
    """Two concurrent rounds never share a status/log/sampler file: everything under $J is $S.* or card-keyed."""
    sh = (ROOT / "ops" / "hermes" / "factory-job.sh").read_text()
    assert 'S="$J/$card.r$round"; log="$S.log"' in sh
    assert 'WT="$HOME/code/factory-wt/$card"' in sh
    assert '--out "$S.wired.json"' in sh
    import re
    for m in re.finditer(r'"\$J/([^"]*)"', sh):
        assert m.group(1).startswith("$card"), m.group(0)


def test_divergence_report_skips_parallel_slots_rows(tmp_path):
    from factory.kanban.divergence_report import read_rows
    p = tmp_path / "shadow.jsonl"
    ps.write_row(ps.SlotDecision(False, "x"), "shadow", path=str(p))
    with open(p, "a") as f:
        f.write(json.dumps({"tick_id": 1, "status": "idle"}) + "\n")
    assert read_rows(str(p)) == [{"tick_id": 1, "status": "idle"}]
