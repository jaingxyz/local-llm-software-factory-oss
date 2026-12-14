"""Pressure-aware swap admission, one admission predicate, fail-fast on admission-starved rounds,
round causes (docs/oom-guard.md "Admission gate and fail fast").

Synthetic fixtures only: fake probes and clocks, temporary state/jobs directories, a throwaway
`sleep` child process for the SIGINT path. Nothing here talks to :8000 or :18000.
"""
from __future__ import annotations

import io
import os
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

import pytest

from factory.runner import coder_fallback
from factory.runner import hermes_builder as hb
from factory.runner import memory_admission as ma
from factory.runner import memory_degrade as md
from factory.runner import scope

REPO = Path(__file__).resolve().parent.parent
JOB = REPO / "ops" / "hermes" / "factory-job.sh"
CARD = "factory-t-ref"


def cfg(**kw):
    c = dict(ma.DEFAULTS)
    c.update(kw)
    return c


def snap(head=15000, free_pct=48, swap=26000, rate=None, limit=None):
    return ma.MemorySnapshot(available_mb=head, free_pct=free_pct, swap_used_mb=swap,
                             wired_mb=(limit - head - 1) if limit else None, wired_limit_mb=limit,
                             swap_out_rate=rate)


EST = ma.Estimate(0, 0, 500)   # need 500 MB (+ margin_mb)


# --- A: pressure-aware swap rule -----------------------------------------------------------

def test_stale_swap_with_headroom_and_no_swap_out_admits():
    d = ma.fits(EST, snap(head=15000, swap=26000, rate=0.0), cfg())
    assert d.fits and d.note == "stale-swap" and "stale swap" in d.reason
    # an unknown swap-out rate counts as no pressure
    d = ma.fits(EST, snap(head=15000, swap=26000, rate=None), cfg())
    assert d.fits and d.note == "stale-swap"


def test_swap_with_low_headroom_or_swap_out_activity_refuses():
    need = EST.need_mb + ma.DEFAULTS["margin_mb"]
    tight = need + ma.DEFAULTS["swap_guard_mb"] - 1
    d = ma.fits(EST, snap(head=tight, swap=26000, rate=0.0), cfg())
    assert not d.fits and "swap guard" in d.reason
    d = ma.fits(EST, snap(head=15000, swap=26000, rate=201.0), cfg())
    assert not d.fits and "swap-out 201 pages/s > 200" in d.reason
    # reserved memory of in-flight requests counts against the guard too
    assert not ma.fits(EST, snap(head=15000, swap=26000), cfg(), reserved_mb=6000).fits


def test_free_pct_floor_still_refuses_and_probe_failure_fails_open():
    d = ma.fits(EST, snap(head=15000, free_pct=4, swap=26000, rate=0.0), cfg())
    assert not d.fits and "memory free 4%" in d.reason
    d = ma.fits(EST, ma.MemorySnapshot(), cfg())
    assert d.fits and d.probe_failed


def _old_fits(est, s, c, reserved_mb=0):
    """The rule before the pressure-aware change, verbatim."""
    head = s.headroom_mb
    if head is None:
        return ma.Decision(True, "probe unavailable (fail open)", None, probe_failed=True)
    need = est.need_mb + int(c["margin_mb"])
    if s.wired_limit_mb and need > s.wired_limit_mb:
        return ma.Decision(False, f"request needs ~{need}MB > Metal ceiling {s.wired_limit_mb}MB", head, never=True)
    if s.free_pct is not None and s.free_pct < int(c["min_free_pct"]):
        return ma.Decision(False, f"memory free {s.free_pct}% < {c['min_free_pct']}%", head)
    max_swap = int(c["max_swap_mb"] or 0)
    if max_swap and s.swap_used_mb is not None and s.swap_used_mb > max_swap:
        return ma.Decision(False, f"swap used {s.swap_used_mb}MB > {max_swap}MB", head)
    left = head - reserved_mb
    if left < need:
        return ma.Decision(False, f"headroom {left}MB (probe {head}MB - reserved {reserved_mb}MB) < need {need}MB", head)
    return ma.Decision(True, f"headroom {left}MB >= need {need}MB", head)


def test_legacy_mode_reproduces_the_old_rule_exactly():
    import itertools
    c = cfg(admission_swap_mode="legacy")
    n = 0
    for head, free_pct, swap, rate, reserved, limit in itertools.product(
            [None, 500, 2000, 9000, 15000, 60000], [None, 3, 48], [None, 0, 16384, 26000],
            [None, 0.0, 900.0], [0, 3000], [None, 48000, 1000]):
        s = ma.MemorySnapshot() if head is None else snap(head, free_pct, swap, rate, limit)
        assert ma.fits(EST, s, c, reserved) == _old_fits(EST, s, c, reserved), (head, free_pct, swap, rate)
        n += 1
    assert n == 1296


def test_defaults_and_yaml_carry_the_new_keys():
    loaded = ma.load_config(str(REPO / "config" / "memory-admission.yaml"))
    for k, v in {"admission_swap_mode": "pressure", "swap_guard_mb": 8192, "swap_out_pages_per_s_max": 200,
                 "swap_rate_window_s": 60, "admission_starved_after": 2, "max_swap_mb": 16384}.items():
        assert ma.DEFAULTS[k] == v and loaded[k] == v


VM_SWAP = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               65536.
Pages inactive:                          131072.
Pages wired down:                       1966080.
Swapins:                                  1000.
Swapouts:                                 {n}.
"""


def test_swap_out_rate_from_vm_stat_samples():
    assert ma.parse_swapouts(VM_SWAP.format(n=4321)) == 4321
    assert ma.parse_swapouts("Pages free: 1.") is None
    hist, t = deque(), [100.0]
    n = [5000]

    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, VM_SWAP.format(n=n[0]) if argv[0] == "vm_stat" else "", "")

    first = ma.probe(runner=run, now=lambda: t[0], rate_window_s=60, history=hist)
    assert first.swap_out_rate is None                       # no earlier sample: unknown
    t[0], n[0] = 130.0, 5000 + 30 * 300
    assert ma.probe(runner=run, now=lambda: t[0], rate_window_s=60, history=hist).swap_out_rate == 300.0
    t[0] = 165.0                                             # base: newest sample >= 60 s old is t=100
    rate = ma.probe(runner=run, now=lambda: t[0], rate_window_s=60, history=hist).swap_out_rate
    assert rate == pytest.approx(9000 / 65.0)
    t[0] = 200.0                                             # base t=130: nothing swapped out since
    assert ma.probe(runner=run, now=lambda: t[0], rate_window_s=60, history=hist).swap_out_rate == 0.0


def test_proxy_records_admitted_stale_swap_event(tmp_path):
    ev = ma.EventLog(str(tmp_path))
    ctl = ma.AdmissionController(cfg(queue_timeout_s=0.1, poll_interval_s=0.01), probe_fn=lambda: snap(rate=0.0),
                                 events=ev, mode_fn=lambda: "on", state_directory=str(tmp_path))
    t = ctl.admit(EST, {"engine": "hermes", "card": CARD, "round": "1"})
    ctl.release(t)
    rows = ev.read()
    assert [(r["kind"], r.get("note")) for r in rows] == [("admitted", "stale-swap")]
    assert ma.read_state(str(tmp_path))["swap_mode"] == "pressure"


def test_proxy_reload_line_only_for_state_from_older_code():
    assert ma.proxy_reload_line(None) == ""
    assert ma.proxy_reload_line({"mode": "on", "swap_mode": "pressure"}) == ""
    line = ma.proxy_reload_line({"mode": "on", "counters": {}})
    assert line.startswith("Needs manual install: :18000 proxy reload")


# --- B: one predicate for the job gate and the degrade headroom wait ------------------------

def test_check_cli_refuses_after_the_bounded_wait():
    t, out = [0.0], io.StringIO()

    def sleep(s):
        t[0] += s

    rc = ma.check_cli(500, None, 90, cfg=cfg(gate_interval_s=30), probe_fn=lambda: snap(head=5000),
                      sleep=sleep, clock=lambda: t[0], current_mode="on", out=out)
    assert rc == ma.CHECK_REFUSED_RC and 90 <= t[0] < 120
    assert "fits=0" in out.getvalue() and "swap guard" in out.getvalue()
    assert "out of memory" not in out.getvalue()            # never looks like a model OOM to the log classifiers


def test_check_cli_admits_stale_swap_and_respects_modes():
    kw = dict(cfg=cfg(), sleep=lambda s: None, clock=lambda: 0.0, out=io.StringIO())
    assert ma.check_cli(500, None, 0, probe_fn=lambda: snap(), current_mode="on", **kw) == 0
    bad = lambda: snap(head=1000)  # noqa: E731
    assert ma.check_cli(500, None, 0, probe_fn=bad, current_mode="shadow", **kw) == 0
    assert ma.check_cli(500, None, 0, probe_fn=bad, current_mode="off", **kw) == 0
    assert ma.check_cli(500, None, 0, probe_fn=ma.MemorySnapshot, current_mode="on", **kw) == 0  # fail open


def test_check_cli_sizes_the_request_from_the_prompt_file(tmp_path):
    p = tmp_path / "r1.prompt"
    p.write_text("x" * 40000)
    out = io.StringIO()
    ma.check_cli(None, str(p), 0, cfg=cfg(), probe_fn=lambda: snap(), sleep=lambda s: None,
                 clock=lambda: 0.0, current_mode="on", out=out)
    need = ma.estimate({"prompt": "x" * 40000}, cfg()).need_mb
    assert f"need_mb={need}" in out.getvalue() and need > 0


def test_job_gate_and_degrade_wait_share_the_predicate(monkeypatch):
    seen = []
    real = ma.fits

    def spy(est, s, c, reserved_mb=0):
        seen.append(est.need_mb)
        return ma.Decision(False, "refused by spy", s.headroom_mb)

    monkeypatch.setattr(ma, "fits", spy)
    c = cfg(gate_interval_s=1)
    ok, _ = md.wait_for_headroom(c, 0, probe_fn=lambda: snap(head=60000, swap=0), sleep=lambda s: None,
                                 clock=lambda: 0.0)
    rc = ma.check_cli(500, None, 0, cfg=c, probe_fn=lambda: snap(head=60000, swap=0), sleep=lambda s: None,
                      clock=lambda: 0.0, current_mode="on", out=io.StringIO())
    assert not ok and rc == ma.CHECK_REFUSED_RC and seen == [0, 500]
    monkeypatch.setattr(ma, "fits", real)
    # same snapshot, real predicate: stale swap with headroom passes both
    ok, _ = md.wait_for_headroom(c, 0, probe_fn=lambda: snap(), sleep=lambda s: None, clock=lambda: 0.0)
    assert ok
    # swap under pressure fails both (headroom 15000 >= resume_headroom_mb, but swap-out storm)
    ok, _ = md.wait_for_headroom(c, 0, probe_fn=lambda: snap(rate=5000.0), sleep=lambda s: None, clock=lambda: 0.0)
    assert not ok


def test_job_script_gates_local_rounds_before_any_session_and_routes_to_fallback():
    text = JOB.read_text()
    gate = text.index("factory.runner.memory_admission check --prompt-file")
    assert gate < text.index("factory.runner.preflight_headroom --card") < text.index('ENGINE START engine=$engine')
    block = text[gate:text.index("factory.runner.preflight_headroom --card")]
    assert "_mac -eq 7" in block and "coder_fallback" in block and "exit 0" in block
    assert ("failed empty round engine=$engine rc=0 cause=admission-refused reason=local-admission-refused"
            in block)
    # the gate sits in the hermes|strands branch of the build path, after the coder_fallback helper exists
    assert text.index("coder_fallback(){") < gate
    assert text.rfind("case \"$engine\" in hermes|strands)", 0, gate) > text.rfind("if [ \"$mode\" = build ]", 0, gate)


@pytest.fixture
def fb_env(tmp_path):
    d = {k: tmp_path / k for k in ("tasks", "jobs", "scripts", "learn", "health")}
    for p in d.values():
        p.mkdir()
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_orchestrator: on\nauto_stall_recovery: off\nlearning_log: on\n"
                     "escalate_after_one_round: off\n")
    (d["tasks"] / f"{CARD}.md").write_text(
        f"# {CARD}\nData class: O. Engine: hermes (fallback: claude). "
        "Engine allowlist: hermes, claude, strands. Round cap: 4.\n\n## Goal\nx\n")
    out = {k: str(v) for k, v in d.items()}
    out["flags"] = str(flags)
    return out


def test_refused_gate_status_queues_the_claude_fallback_without_an_engine_phase(fb_env):
    st = "failed empty round engine=hermes rc=0 cause=admission-refused reason=local-admission-refused"
    Path(fb_env["jobs"], f"{CARD}.r1.log").write_text(
        f"=== card={CARD} engine=hermes round=1 mode=build\n"
        "admission-check: fits=0 mode=on reason=swap used 26000MB > 16384MB and swap-out 900 pages/s > 200\n"
        "LOCAL ADMISSION REFUSED engine=hermes: no hermes session started\n")
    Path(fb_env["jobs"], f"{CARD}.r1.status").write_text(st + "\n")
    d = coder_fallback.decide(card=CARD, round=1, engine="hermes", status=st, jobs_dir=fb_env["jobs"],
                              tasks_dir=fb_env["tasks"], scripts_dir=fb_env["scripts"], active_crons=set(),
                              agent_running=lambda: False, probe=lambda: None, state_dir=fb_env["learn"],
                              health_dir=fb_env["health"], flags_path=fb_env["flags"])
    assert (d.action, d.to_engine, d.next_round, d.failure) == ("queue", "claude", 2, "empty round")
    assert not d.oom


# --- C: fail fast inside a round -----------------------------------------------------------

class _CP:
    def __init__(self, rc):
        self.returncode, self.stdout = rc, ""


PROXY_BUSY = ("⚠️ API call failed (attempt {i}/3): Error code: 503 - busy: low memory - the local model is not "
              "taking this request now (swap used 26000MB > 16384MB)\n")


@pytest.fixture
def run_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    wt = tmp_path / "wt"
    wt.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run(["git", "-C", str(wt), "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    prompt = jobs / f"{CARD}.r1.prompt"
    prompt.write_text("# card spec\n")
    monkeypatch.setattr(hb, "installed", lambda home=None: False)
    spec = scope.Spec(card=CARD, round=1, engine="hermes", worktree=str(wt), jobs_dir=str(jobs),
                      repo=str(tmp_path), python=sys.executable, home=str(home))
    return dict(spec=spec, wt=wt, prompt=prompt, jobs=jobs)


def test_proxy_refusing_everything_ends_the_round_early_without_a_fresh_session(run_env):
    """A proxy refusing every request (each refusal after its 300 s queue wait): the watch stops the
    session after the 2nd refusal, i.e. ~10 min into an 80 min budget; no degrade fresh session."""
    e, calls, out = run_env, [], io.StringIO()
    t = [0.0]
    ev = ma.EventLog()

    def popen(argv, **kw):
        calls.append(kw)
        watch = kw["watch"]
        tee = Path(kw["tee"])
        text = ""
        for i in range(1, 17):                 # up to 80 min of 300 s refusals
            t[0] += 300
            ev.append("refused", engine="hermes", card=CARD, round="1", reason="busy", waited_s=300)
            text += PROXY_BUSY.format(i=(i - 1) % 3 + 1)
            tee.write_text(text)
            if watch():                         # the launcher's watcher thread would SIGINT here
                return _CP(130)
        return _CP(254)

    env = {"FACTORY_RUN_BUDGET": "4800"}
    cp = scope.run_hermes(e["spec"], str(e["prompt"]), ["SB"], str(e["wt"]), env, popen=popen, out=out,
                          clock=lambda: t[0], ensure=lambda **k: (True, "ok"), degrade=True, route=None)
    log = out.getvalue()
    assert cp.returncode == 130 and len(calls) == 1
    assert t[0] <= 15 * 60
    assert f"{md.STARVED_MARK} session stopped: refused=2 admitted=0 tool_calls=0" in log
    assert "DEGRADE" not in log and "RESUME" not in log
    full = f"ENGINE START engine=hermes\n{Path(calls[0]['tee']).read_text()}{log}ENGINE EXIT 130\n"
    assert md.round_cause(full, 130) == "admission-starved"
    assert not md.classify_round(full, 130)      # job.sh does not take the OOM continuation path
    kinds = [(r["kind"], r.get("action")) for r in ev.read()]
    assert ("degrade", "admission-starved") in kinds and ("degrade", "fresh-session") not in kinds


def test_watch_does_not_stop_a_session_that_got_admitted_or_edited(run_env):
    e = run_env
    ev = ma.EventLog()
    results = []

    def popen(argv, **kw):
        ev.append("admitted", engine="hermes", card=CARD, round="1", note="stale-swap")
        for _ in range(3):
            ev.append("refused", engine="hermes", card=CARD, round="1")
        results.append(kw["watch"]())
        return _CP(0)

    scope.run_hermes(e["spec"], str(e["prompt"]), ["SB"], str(e["wt"]), {}, popen=popen, out=io.StringIO(),
                     clock=lambda: 0.0, ensure=lambda **k: (True, "ok"), degrade=True, route=None)
    assert results == [None]
    assert md.admission_starved([{"kind": "refused", "card": CARD, "round": "1"}] * 2, CARD, 1, 0, 2) \
        == "refused=2 admitted=0 tool_calls=0"
    assert md.admission_starved([{"kind": "refused", "card": CARD, "round": "1"}] * 2, CARD, 1, 3, 2) is None
    assert md.admission_starved([{"kind": "refused", "card": "other", "round": "1"}] * 5, CARD, 1, 0, 2) is None
    assert md.admission_starved([], CARD, 1, 0, 0, PROXY_BUSY * 9) is None   # 0 = off

    def popen_edit(argv, **kw):
        for _ in range(3):
            ev.append("refused", engine="hermes", card=CARD, round="1")
        (e["wt"] / "new.py").write_text("x\n")
        results.append(kw["watch"]())
        return _CP(0)

    scope.run_hermes(e["spec"], str(e["prompt"]), ["SB"], str(e["wt"]), {}, popen=popen_edit,
                     out=io.StringIO(), clock=lambda: 0.0, ensure=lambda **k: (True, "ok"), degrade=True,
                     route=None)
    assert results == [None, None]


def test_run_forwarding_watch_stops_the_engine_with_sigint(tmp_path):
    t0 = time.monotonic()
    cp = scope.run_forwarding([sys.executable, "-c", "import time; time.sleep(60)"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              watch=lambda: "starved", watch_interval_s=0.2)
    assert time.monotonic() - t0 < 20
    assert cp.returncode != 0


def test_proxy_503_is_not_a_model_oom():
    text = PROXY_BUSY.format(i=3) + "Session:        20261213_000000_abcdef\n"
    assert not md.session_oom(1, text)
    assert hb.classify(1, text, {"tool_calls": 0}, degrade=True)[0] != "degrade"
    full = "ENGINE START engine=hermes\n" + text + "ENGINE EXIT 1\n"
    assert not md.classify_round(full, 1)
    assert md.round_cause(full, 1) == "admission-refused"


# --- E: causes and the 7-day status line ---------------------------------------------------

def test_round_cause_labels():
    start = "ENGINE START engine=hermes\n"
    assert md.round_cause(start + "Request was not processed: ran out of memory\nENGINE EXIT 1\n", 1) == "oom"
    assert md.round_cause(start + "time budget nearly exhausted\nENGINE EXIT 254\n", 254) == "budget-expired"
    assert md.round_cause(start + "explored a lot\nENGINE EXIT 0\n", 0) == "no-edit"
    assert set(md.CAUSES) == {"admission-starved", "admission-refused", "budget-expired", "no-edit",
                              "noop-verified", "oom", "stall"}


def test_job_status_lines_carry_cause():
    text = JOB.read_text()
    assert 'failed empty round engine=$engine rc=$erc cause=$_cause' in text
    assert "memory_degrade round-cause --log" in text
    assert "aborted oom-resumable engine=$engine rc=$erc cause=oom" in text
    assert "RCAUSE=noop-verified" in text and "${RCAUSE:+cause=$RCAUSE }" in text
    status = (REPO / "scripts" / "factory-status.sh").read_text()
    assert "memory_degrade local-rounds" in status and "memory_admission status-line" in status


def test_local_rounds_line_counts_productive_and_empty_by_cause(tmp_path):
    rows = {
        "a.r1.status": "done engine=hermes tests=0 guest=skip review_route=claude verdict=APPROVE",
        "a.r2.status": "done engine=hermes cause=noop-verified tests=0 verdict=APPROVE",
        "b.r1.status": "failed empty round engine=hermes rc=130 cause=admission-starved",
        "b.r2.status": "failed empty round engine=hermes rc=0 cause=admission-refused reason=local-admission-refused",
        "c.r1.status": "failed empty round engine=hermes rc=254 cause=budget-expired",
        "c.r2.status": "failed empty round engine=hermes rc=0",
        "d.r1.status": "aborted oom-resumable engine=hermes rc=1 cause=oom",
        "e.r1.status": "done engine=claude tests=0 verdict=APPROVE",            # cloud: not counted
        "f.r1.status": "failed empty round engine=hermes rc=0 cause=no-edit",   # older than 7 days
        "f.r1.log": "not a status file",
    }
    for name, line in rows.items():
        (tmp_path / name).write_text(line + "\n")
    old = time.time() - 8 * 86400
    os.utime(tmp_path / "f.r1.status", (old, old))
    line = md.local_rounds_line(str(tmp_path))
    assert line == ("local rounds 7d: productive 1, empty 6 by cause (admission-refused 1, admission-starved 1, "
                    "budget-expired 1, no-edit 1, noop-verified 1, oom 1)")
    assert md.local_rounds_line(str(tmp_path / "missing")) == "local rounds 7d: productive 0, empty 0 by cause"
