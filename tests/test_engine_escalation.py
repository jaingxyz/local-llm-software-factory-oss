"""factory-50: after N failed local (strands/hermes) rounds the next round is built by claude.

No real engine, hermes, launchd or network: the board/cron runner is a stub,
the bash runner block runs with a fake $PY and a fake `hermes` on PATH, breaker
state lives in a temp dir and the kill file is the conftest temp KILL path.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from factory.breaker.store import EngineHealthStore
from factory.learn.decisions import DecisionStore
from factory.runner import auto_recovery, coder_fallback, escalation_route, wrappers
from factory.runner.agy_probe import ProbeResult
from factory.s0 import escalation

REPO_ROOT = Path(__file__).resolve().parent.parent
JOB_SH = REPO_ROOT / "ops" / "hermes" / "factory-job.sh"
CARD = "factory-97-esc"
OK = lambda: ProbeResult(True)  # noqa: E731
HEADER = "Data class: O. Engine allowlist: strands, claude. Round cap: 4."
STALLED = "aborted stalled"
CHANGES = "done engine=strands tests=0 review_route=claude verdict=CHANGES REQUESTED"
APPROVED = "done engine=strands tests=0 review_route=claude verdict=APPROVE"


class P:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr = rc, out, ""


@pytest.fixture
def env(tmp_path):
    d = {k: tmp_path / k for k in ("tasks", "jobs", "scripts", "learn", "health")}
    for p in d.values():
        p.mkdir()
    out = {k: str(v) for k, v in d.items()}
    for flag in ("off", "on"):
        f = tmp_path / f"flags-{flag}.yaml"
        f.write_text(f"kanban_orchestrator: on\nauto_stall_recovery: off\nlearning_log: on\n"
                     f"escalate_after_one_round: {flag}\n")
        out[f"flags_{flag}"] = str(f)
    return out


def _task(env, header=HEADER):
    Path(env["tasks"], f"{CARD}.md").write_text(f"# {CARD}\n{header}\n\n## Goal\nx\n")


def _round(env, rnd, status, engine="strands", engine_ran=True):
    log = f"=== Mon Nov 16 05:45:53 PST 2026 card={CARD} engine={engine} round={rnd} mode=build\n"
    if engine_ran:
        log += f"ENGINE START engine={engine}\nTraceback: boom\n"
    Path(env["jobs"], f"{CARD}.r{rnd}.log").write_text(log)
    Path(env["jobs"], f"{CARD}.r{rnd}.status").write_text(status + "\n")


def _route(env, rnd, engine="strands", flag="off", status=None):
    return escalation_route.decide(CARD, rnd, engine, env["jobs"], env["tasks"], status=status,
                                   flags_path=env[f"flags_{flag}"], health_dir=env["health"])


# --- s0 policy -------------------------------------------------------------------

def test_target_is_claude_by_default():
    assert escalation.ESCALATION_TARGET == "claude"
    assert escalation.FINAL_FALLBACK == "claude"
    assert escalation.escalation_target() == "claude"  # committed flag default
    assert "opt-in" in escalation.__doc__ or "Claude" in escalation.__doc__


@pytest.mark.parametrize("flag,n", [("off", 2), ("on", 1)])
def test_threshold_from_flag(env, flag, n):
    assert escalation.local_rounds_before_escalation(env[f"flags_{flag}"]) == n


def test_committed_flag_default_stays_off():
    assert escalation.local_rounds_before_escalation() == escalation.DEFAULT_ROUNDS


# --- routing decision ------------------------------------------------------------

def test_flag_off_one_failed_round_stays_local(env):
    _task(env)
    _round(env, 1, STALLED)
    d = _route(env, 1)
    assert (d.action, d.to_engine, d.failed_local, d.threshold) == ("stay", "strands", 1, 2)


def test_flag_off_two_failed_rounds_escalate(env):
    _task(env)
    _round(env, 1, STALLED)
    _round(env, 2, CHANGES)
    d = _route(env, 2)
    assert (d.action, d.to_engine, d.next_round, d.failed_local) == ("escalate", "claude", 3, 2)
    assert "reviewer stays claude" in d.reason


def test_flag_on_one_failed_round_escalates(env):
    _task(env)
    _round(env, 1, STALLED)
    assert _route(env, 1, flag="on").to_engine == "claude"


@pytest.mark.parametrize("status,counts", [
    (CHANGES, True),
    ("done engine=strands tests=1 review_route=claude verdict=APPROVE", True),  # tests failed
    ("done engine=strands tests=0 review_route=claude verdict=none", True),
    (APPROVED, False),
    (STALLED, True),
    ("aborted watchdog-timeout", True),
    ("failed empty round engine=strands rc=0", True),
    ("aborted preflight-headroom: insufficient", False),  # engine never started
    ("aborted preflight-refused", False),
    ("running", False),
])
def test_what_counts_as_a_failed_local_round(env, status, counts):
    _round(env, 1, status)
    assert escalation_route.round_failed(CARD, 1, env["jobs"]) is counts


def test_infra_abort_before_engine_phase_does_not_count(env):
    _round(env, 1, "aborted rc=1 (worktree)", engine_ran=False)
    assert not escalation_route.round_failed(CARD, 1, env["jobs"])


def test_cloud_rounds_do_not_count(env):
    _round(env, 1, STALLED)
    _round(env, 2, "done engine=claude tests=0 verdict=CHANGES REQUESTED", engine="claude")
    assert escalation_route.round_engine(CARD, 2, env["jobs"]) == "claude"
    assert escalation_route.count_failed_local_rounds(CARD, 2, env["jobs"]) == 1


def test_engine_read_from_status_without_log(env):
    Path(env["jobs"], f"{CARD}.r1.status").write_text(CHANGES + "\n")
    assert escalation_route.round_engine(CARD, 1, env["jobs"]) == "strands"


@pytest.mark.parametrize("engine", ["claude", "agy"])
def test_non_local_engine_never_reroutes(env, engine):
    _task(env)
    _round(env, 1, STALLED)
    _round(env, 2, STALLED)
    d = _route(env, 2, engine=engine, flag="on")
    assert (d.action, d.to_engine) == ("stay", engine)


def test_kill_switch_refuses_escalation(env):
    _task(env)
    _round(env, 1, STALLED)
    Path(os.environ["FACTORY_KILL_FILE"]).write_text("")
    d = _route(env, 1, flag="on")
    assert (d.action, d.to_engine) == ("stay", "strands")
    assert "kill switch" in d.reason


@pytest.mark.parametrize("state", ["open", "half_open"])
def test_open_claude_breaker_keeps_card_local(env, state):
    _task(env)
    _round(env, 1, STALLED)
    EngineHealthStore(env["health"]).update_engine("claude", state, reason="quota")
    d = _route(env, 1, flag="on")
    assert (d.action, d.to_engine) == ("stay", "strands")
    assert "breaker open" in d.reason


def test_claude_not_in_allowlist_stays_local(env):
    _task(env, "Data class: O. Engine allowlist: strands, hermes. Round cap: 4.")
    _round(env, 1, STALLED)
    assert _route(env, 1, flag="on").action == "stay"


def test_class_p_stays_local_unless_override(env):
    _task(env, "Data class: P. Round cap: 4.")
    _round(env, 1, STALLED)
    reason = _route(env, 1, flag="on").reason
    assert reason.startswith("claude refused") and "class P without Cloud coding override" in reason
    _task(env, "Data class: P. Round cap: 4.\nCloud coding override: the maintainer 2026-11-16 (test)")
    assert _route(env, 1, flag="on").action == "escalate"


@pytest.mark.parametrize("cap,rnd,action", [(4, 3, "escalate"), (4, 4, "cap"), (2, 2, "cap")])
def test_escalation_never_exceeds_round_cap(env, cap, rnd, action):
    _task(env, f"Data class: O. Engine allowlist: strands, claude. Round cap: {cap}.")
    for k in range(1, rnd + 1):
        _round(env, k, STALLED)
    d = _route(env, rnd)
    assert d.action == action
    if action == "cap":
        assert d.to_engine == "strands" and f"round cap {cap} reached" in d.reason



@pytest.mark.parametrize("engine", ["strands", "claude"])
@pytest.mark.parametrize("cap,rnd", [(2, 2), (3, 3)])
def test_card_round_cap_below_4_stops_every_engine(env, engine, cap, rnd):
    """factory-50 behaviour change (documented): a card `Round cap:` below 4 now stops fix rounds
    for every engine, escalation on or off; previously factory-job.sh only checked round < 4."""
    _task(env, f"Data class: O. Engine allowlist: strands, claude. Round cap: {cap}.")
    _round(env, rnd, CHANGES.replace("strands", engine), engine=engine)
    for flag in ("off", "on"):
        d = _route(env, rnd, engine=engine, flag=flag)
        assert d.action == "cap" and d.to_engine == engine and f"round cap {cap} reached" in d.reason


@pytest.mark.parametrize("rnd", [1, 2, 3])
def test_card_without_round_cap_keeps_old_limit_of_4(env, rnd):
    """Regression: no `Round cap:` line => default 4, same as the old hard-coded round < 4 check."""
    _task(env, "Data class: O. Engine allowlist: strands, claude.")
    _round(env, rnd, CHANGES, engine="claude")
    assert _route(env, rnd, engine="claude").action == "stay"


def test_cli_log_failure_is_reported_not_fatal(env, capsys, monkeypatch):
    _task(env)
    _round(env, 1, CHANGES)

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(escalation_route, "log_decision", boom)
    assert _cli(env, 1, flag="on") == 0
    cap = capsys.readouterr()
    assert cap.out.strip() == "claude" and "decision log write failed (OSError: disk full)" in cap.err

# --- coder_fallback (failed/stalled local rounds; factory-job.sh fin path) ------

def _fallback(env, rnd, flag="off", status=STALLED, crons=(), engine="strands"):
    return coder_fallback.decide(
        card=CARD, round=rnd, engine=engine, status=status,
        jobs_dir=env["jobs"], tasks_dir=env["tasks"], scripts_dir=env["scripts"],
        active_crons=set(crons), agent_running=lambda: False, probe=OK,
        state_dir=env["learn"], health_dir=env["health"], flags_path=env[f"flags_{flag}"],
    )


def test_stalled_strands_round_below_threshold_unchanged(env):
    """Regression: escalation not due => the exact pre-factory-50 decision."""
    _task(env)
    _round(env, 1, STALLED)
    d = _fallback(env, 1)
    assert (d.action, d.reason) == ("skip", "no agy fallback after engine strands (and no OOM crash)")
    assert not d.escalated


def test_stalled_strands_round_at_threshold_queues_claude(env):
    _task(env)
    _round(env, 1, CHANGES)
    _round(env, 2, STALLED)
    d = _fallback(env, 2)
    assert (d.action, d.to_engine, d.next_round, d.escalated) == ("queue", "claude", 3, True)
    calls = []
    applied = coder_fallback.apply(d, env["jobs"], env["scripts"], runner=lambda c: calls.append(c) or P(),
                                   state_dir=env["learn"], tasks_dir=env["tasks"])
    assert applied
    wrapper = Path(env["scripts"], f"fj-{CARD}-claude-r3.sh").read_text()
    assert "export FACTORY_REVIEWER=claude" in wrapper and f"factory-run-round.sh\" {CARD} claude 3" in wrapper
    assert any("via escalation coder claude" in " ".join(c) for c in calls)
    rows = [r for r in DecisionStore(state_dir=env["learn"]).read_all() if r.get("row_type") == "engine_fallback"]
    assert rows[-1]["escalated"] is True and rows[-1]["to_engine"] == "claude"
    assert "escalation after strands r2" in Path(env["jobs"], f"{CARD}.r3.note").read_text()


def test_escalation_respects_dedupe(env):
    _task(env)
    _round(env, 1, STALLED)
    d = _fallback(env, 1, flag="on", crons={f"fj-{CARD}-r2"})
    assert d.action == "skip" and "already queued" in d.reason


# --- orchestrator tick (fakes: board/cron runner) -------------------------------

def _board_runner(calls):
    def run(cmd):
        calls.append(cmd)
        if "boards" in cmd and "list" in cmd:
            return P(out="software-factory\n")
        if "pgrep" in cmd:
            return P(rc=1)
        if "cron" in cmd and "list" in cmd:
            return P(out="")
        if "create" in cmd and "cron" not in cmd:
            return P(out='{"id": "t_97"}')
        if "list" in cmd:
            return P(out="[]")
        return P(out="ok")
    return run


def _tick(env, flag):
    from factory.kanban.orchestrator import tick
    return tick(tasks_dir=env["tasks"], jobs_dir=env["jobs"], scripts_dir=env["scripts"],
                flags_path=env[f"flags_{flag}"], state_dir=env["learn"], runner=_board_runner([]),
                merged_cards_override=set(), agy_probe_fn=OK)


def test_orchestrator_tick_escalates_stalled_strands_round(env):
    _task(env)
    _round(env, 1, STALLED)
    res = _tick(env, "on")
    assert res == {"status": "fallback", "card": CARD, "round": 2, "engine": "claude"}
    assert Path(env["scripts"], f"fj-{CARD}-claude-r2.sh").exists()


def test_orchestrator_tick_flag_off_first_stall_unchanged(env):
    """Regression: with the default (off) one stalled strands round is not routed to claude."""
    _task(env)
    _round(env, 1, STALLED)
    res = _tick(env, "off")
    assert res.get("status") != "fallback"
    assert not list(Path(env["scripts"]).glob(f"fj-{CARD}-*-r2.sh"))


# --- CLI ----------------------------------------------------------------------

def _cli(env, rnd, flag="off", engine="strands"):
    return escalation_route.main(["--card", CARD, "--round", str(rnd), "--engine", engine,
                                  "--jobs-dir", env["jobs"], "--tasks-dir", env["tasks"],
                                  "--flags-path", env[f"flags_{flag}"], "--health-dir", env["health"],
                                  "--state-dir", env["learn"]])


def test_cli_prints_engine_and_logs_row(env, capsys):
    _task(env)
    _round(env, 1, CHANGES)
    assert _cli(env, 1) == 0 and capsys.readouterr().out.strip() == "strands"
    assert not DecisionStore(state_dir=env["learn"]).read_all()  # below N: nothing logged
    assert _cli(env, 1, flag="on") == 0 and capsys.readouterr().out.strip() == "claude"
    row = DecisionStore(state_dir=env["learn"]).read_all()[-1]
    assert row["row_type"] == "engine_escalation" and row["outcome"] == "escalate" and row["to_engine"] == "claude"


def test_cli_cap_exit_3(env, capsys):
    _task(env)
    _round(env, 4, CHANGES)
    assert _cli(env, 4) == 3


# --- factory-job.sh fix-round block (fake $PY, fake hermes) ---------------------

def _job_tail(tmp_path, py_out, py_rc, engine="strands", v="CHANGES REQUESTED", round_=2, guest="skip"):
    lines = JOB_SH.read_text().splitlines()
    ne = next(i for i, l in enumerate(lines) if l.startswith("next_engine(){"))
    tail = next(i for i, l in enumerate(lines) if l.startswith('if [ "$v" = APPROVE ]'))
    home = tmp_path / "home"
    (home / ".hermes" / "scripts").mkdir(parents=True)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "hermes").write_text(f'#!/bin/bash\necho "$*" >> "{tmp_path}/hermes.calls"\n')
    (bin_ / "hermes").chmod(0o755)
    fake_py = tmp_path / "fakepy"
    fake_py.write_text(f'#!/bin/bash\necho "$*" > "{tmp_path}/py.args"\n'
                       f'{"echo " + py_out if py_out else ":"}\nexit {py_rc}\n')
    fake_py.chmod(0o755)
    pre = (f'card={CARD} engine={engine} round={round_} mode=build v="{v}" trc=0 PRURL="" guest="{guest}"\n'
           f'PY="{fake_py}" J="{tmp_path}" T="{tmp_path}" S="{tmp_path}/s" WT="{tmp_path}" R="{tmp_path}"\n'
           'ORIG_REVIEWER=claude; unset FACTORY_REVIEWER\n'
           f'rep(){{ echo "$*" >> "{tmp_path}/rep.log"; }}\n')
    script = pre + "\n".join(lines[ne:ne + 2]) + "\n" + "\n".join(lines[tail:]) + "\n"
    env = {**os.environ, "HOME": str(home), "PATH": f"{bin_}:{os.environ['PATH']}"}
    p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=env)
    assert p.returncode == 0, p.stderr
    rep = (tmp_path / "rep.log").read_text() if (tmp_path / "rep.log").exists() else ""
    return home / ".hermes" / "scripts", rep, tmp_path


def test_job_fix_round_escalates_to_claude(tmp_path):
    scripts, rep, t = _job_tail(tmp_path, "claude", 0)
    w = (scripts / f"fj-{CARD}-claude-r3.sh").read_text()
    assert "export FACTORY_REVIEWER=claude" in w and f"factory-run-round.sh\" {CARD} claude 3" in w
    assert "escalated strands -> claude" in rep and "reviewer stays claude" in rep
    assert f"--name fj-{CARD}-r3" in (t / "hermes.calls").read_text()
    args = (t / "py.args").read_text()
    assert "-m factory.runner.escalation_route" in args and "--engine strands" in args and "--round 2" in args


def test_job_fix_round_same_engine_unchanged(tmp_path):
    """Regression: no escalation => same wrapper; queued text keeps factory-57 guest=."""
    scripts, rep, _ = _job_tail(tmp_path, "strands", 0)
    w = (scripts / f"fj-{CARD}-strands-r3.sh").read_text()
    assert w == wrappers.wrapper_text(CARD, "strands", 3, reviewer="claude")  # factory-63 detached wrapper
    assert rep.strip() == "queued fix round r3 via same engine strands (verdict CHANGES REQUESTED, tests rc=0, guest=skip)"


def test_job_fix_round_router_error_keeps_engine(tmp_path):
    scripts, rep, _ = _job_tail(tmp_path, "", 1)
    assert (scripts / f"fj-{CARD}-strands-r3.sh").exists()
    assert "via same engine strands" in rep


def test_job_fix_round_cap_reached_pings(tmp_path):
    scripts, rep, t = _job_tail(tmp_path, "strands", 3)
    assert not list(scripts.glob("fj-*"))
    assert not (t / "hermes.calls").exists()
    assert rep.startswith("needs-action") and "round cap reached" in rep and "no more automatic rounds" in rep


def test_job_approve_does_not_route(tmp_path):
    """APPROVE + green tests + guest=skip (factory-57) => done, next_engine is not called."""
    scripts, rep, t = _job_tail(tmp_path, "claude", 0, v="APPROVE")
    assert not (t / "py.args").exists() and rep.startswith("done APPROVED")


def test_job_approve_blocked_guest_does_not_route(tmp_path):
    """factory-57: approved + blocked guest => needs-action, no escalation / fix round."""
    scripts, rep, t = _job_tail(tmp_path, "claude", 0, v="APPROVE", guest="blocked")
    assert not (t / "py.args").exists()
    assert not list(scripts.glob("fj-*"))
    assert "needs-action" in rep and "guest suite failed (blocked)" in rep
    assert "no code fix round queued" in rep

# --- declared Engine-line fallback (empty/failed Hermes -> claude) ----------

HERMES_EMPTY = "failed empty round engine=hermes rc=1"
HERMES_FAIL = "aborted rc=1 (engine=hermes)"
HERMES_FB_HEADER = (
    "Data class: O. Engine: hermes (fallback: claude). "
    "Engine allowlist: hermes, claude, strands. Round cap: 4."
)


def test_declared_coder_fallback_parses_engine_line(tmp_path):
    from factory.runner import auto_recovery

    def _write(text):
        (tmp_path / "c.md").write_text(text)
        return auto_recovery.declared_coder_fallback("c", str(tmp_path), "hermes")

    assert _write("# c\nEngine: hermes (fallback: claude).\n") == "claude"
    assert _write("# c\nData class: O. Engine: hermes (fallback: claude). Engine allowlist: hermes, claude.\n") == "claude"
    assert _write("# c\nEngine: hermes (local).\n") is None
    assert _write("# c\nEngine: hermes.\n") is None
    assert _write("# c\nEngine: hermes (fallback: hermes).\n") is None
    assert auto_recovery.declared_coder_fallback("c", str(tmp_path), "claude") is None  # last file is hermes-only primary
    (tmp_path / "c.md").write_text("Engine: hermes (fallback: claude).\n")
    assert auto_recovery.declared_coder_fallback("c", str(tmp_path), "claude") is None
    assert auto_recovery.declared_coder_fallback("c", str(tmp_path), "hermes") == "claude"
    assert auto_recovery.declared_coder_fallback("c", str(tmp_path)) == "claude"


def test_empty_hermes_with_declared_claude_fallback_queues_r2(env):
    _task(env, HERMES_FB_HEADER)
    _round(env, 1, HERMES_EMPTY, engine="hermes")
    d = _fallback(env, 1, status=HERMES_EMPTY, engine="hermes")
    assert (d.action, d.to_engine, d.next_round, d.escalated, d.failure) == (
        "queue", "claude", 2, False, "empty round",
    )
    assert "card Engine line fallback: claude" in d.reason
    calls = []
    applied = coder_fallback.apply(d, env["jobs"], env["scripts"], runner=lambda c: calls.append(c) or P(),
                                   state_dir=env["learn"], tasks_dir=env["tasks"])
    assert applied
    wrapper = Path(env["scripts"], f"fj-{CARD}-claude-r2.sh").read_text()
    assert "export FACTORY_REVIEWER=claude" in wrapper and f"factory-run-round.sh\" {CARD} claude 2" in wrapper
    assert any("via fallback coder claude" in " ".join(c) for c in calls)
    assert not Path(env["tasks"], f"{CARD}.failed").exists()
    rows = [r for r in DecisionStore(state_dir=env["learn"]).read_all() if r.get("row_type") == "engine_fallback"]
    assert rows[-1]["to_engine"] == "claude" and rows[-1].get("escalated") is not True


def test_failed_hermes_with_declared_claude_fallback_queues_r2(env):
    _task(env, HERMES_FB_HEADER)
    _round(env, 1, HERMES_FAIL, engine="hermes")
    d = _fallback(env, 1, status=HERMES_FAIL, engine="hermes")
    assert (d.action, d.to_engine, d.next_round, d.escalated) == ("queue", "claude", 2, False)


def test_empty_hermes_without_declared_fallback_queues_automatic_claude(env):
    _task(env, "Data class: O. Engine: hermes. Engine allowlist: hermes, claude, strands. Round cap: 4.")
    _round(env, 1, HERMES_EMPTY, engine="hermes")
    d = _fallback(env, 1, status=HERMES_EMPTY, engine="hermes")
    assert (d.action, d.to_engine, d.next_round, d.escalated) == ("queue", "claude", 2, False)
    assert "empty round automatic fallback" in d.reason
    assert "card Engine line fallback" not in d.reason


def test_hermes_local_paren_is_not_declared_fallback_but_empty_still_queues_claude(env):
    _task(env, "Data class: O. Engine: hermes (local). Engine allowlist: hermes, claude. Round cap: 4.")
    _round(env, 1, HERMES_EMPTY, engine="hermes")
    d = _fallback(env, 1, status=HERMES_EMPTY, engine="hermes")
    # "(local)" is not a declared Engine-line fallback, but an empty round still
    # gets the one-shot automatic Claude fallback.
    assert auto_recovery.declared_coder_fallback(CARD, env["tasks"], "hermes") is None
    assert (d.action, d.to_engine) == ("queue", "claude")
    assert "empty round automatic fallback" in d.reason


def test_declared_claude_fallback_respects_round_cap(env):
    _task(env, "Data class: O. Engine: hermes (fallback: claude). Engine allowlist: hermes, claude. Round cap: 2.")
    _round(env, 2, HERMES_EMPTY, engine="hermes")
    d = _fallback(env, 2, status=HERMES_EMPTY, engine="hermes")
    assert d.action == "skip" and d.reason == "round cap 2 reached"


def test_declared_claude_fallback_refused_for_class_p(env):
    _task(env, "Data class: P. Engine: hermes (fallback: claude). Engine allowlist: hermes, claude. Round cap: 4.")
    _round(env, 1, HERMES_EMPTY, engine="hermes")
    d = _fallback(env, 1, status=HERMES_EMPTY, engine="hermes")
    assert d.action == "refused" and "class P" in d.reason


def test_declared_claude_fallback_skip_when_kill_switch_on(env):
    Path(os.environ["FACTORY_KILL_FILE"]).write_text("on\n")
    try:
        _task(env, HERMES_FB_HEADER)
        _round(env, 1, HERMES_EMPTY, engine="hermes")
        d = _fallback(env, 1, status=HERMES_EMPTY, engine="hermes")
        assert d.action == "skip" and "kill switch" in d.reason
    finally:
        Path(os.environ["FACTORY_KILL_FILE"]).write_text("")


def test_declared_claude_fallback_does_not_queue_on_oom_when_memory_degrade_on(env):
    """memory_degrade stays first: an OOM Hermes round must not hop to Claude only because of memory."""
    _task(env, HERMES_FB_HEADER)
    oom_log = (REPO_ROOT / "tests" / "fixtures" / "oom" / "mlx_ran_out_of_memory.log").read_text().replace("strands", "hermes")
    Path(env["jobs"], f"{CARD}.r1.log").write_text(oom_log)
    Path(env["jobs"], f"{CARD}.r1.status").write_text(HERMES_EMPTY + "\n")
    d = _fallback(env, 1, status=HERMES_EMPTY, engine="hermes")
    assert d.action == "skip" and "resumable" in d.reason
    assert d.to_engine != "claude" or d.action == "skip"


def test_orchestrator_tick_empty_hermes_declared_fallback_queues_claude(env):
    _task(env, HERMES_FB_HEADER)
    _round(env, 1, HERMES_EMPTY, engine="hermes")
    res = _tick(env, "off")
    assert res == {"status": "fallback", "card": CARD, "round": 2, "engine": "claude"}
    assert Path(env["scripts"], f"fj-{CARD}-claude-r2.sh").exists()
    assert not Path(env["tasks"], f"{CARD}.failed").exists()


def test_orchestrator_tick_empty_hermes_without_declared_fallback_still_marks_failed(env):
    """Regression: with no Engine-line fallback and flag off, an empty Hermes round still gets a .failed marker."""
    _task(env, "Data class: O. Engine: hermes. Engine allowlist: hermes, claude. Round cap: 4.")
    _round(env, 1, HERMES_EMPTY, engine="hermes")
    res = _tick(env, "off")
    assert res.get("status") != "fallback"
    assert Path(env["tasks"], f"{CARD}.failed").exists()
    assert not list(Path(env["scripts"]).glob(f"fj-{CARD}-*-r2.sh"))


# --- agy first, claude last (escalation_engine) -----------------------------------

def _route_agy(env, rnd=1, flag="on", probe=OK, engine="strands", flags_extra=None):
    flags = env[f"flags_{flag}"]
    if flags_extra:
        flags = str(Path(flags).with_name("flags-extra.yaml"))
        Path(flags).write_text(Path(env[f"flags_{flag}"]).read_text() + flags_extra)
    return escalation_route.decide(CARD, rnd, engine, env["jobs"], env["tasks"], flags_path=flags,
                                   health_dir=env["health"], probe=probe)


def test_escalation_goes_to_agy_when_allowlisted_and_signed_in(env):
    _task(env, "Data class: O. Engine allowlist: strands, claude, agy. Round cap: 4.")
    _round(env, 1, STALLED)
    d = _route_agy(env, flags_extra="escalation_engine: agy\n")
    assert (d.action, d.to_engine) == ("escalate", "agy")
    assert "reviewer stays claude" in d.reason


def test_escalation_falls_back_to_claude_when_agy_probe_fails(env):
    _task(env, "Data class: O. Engine allowlist: strands, claude, agy. Round cap: 4.")
    _round(env, 1, STALLED)
    d = _route_agy(env, probe=lambda: ProbeResult(False, "agy models rc=1: not signed in"),
                    flags_extra="escalation_engine: agy\n")
    assert (d.action, d.to_engine) == ("escalate", "claude")
    assert "agy headless unavailable" in d.reason and "not signed in" in d.reason


def test_escalation_skips_agy_when_not_in_allowlist(env):
    _task(env)  # allowlist: strands, claude
    _round(env, 1, STALLED)

    def boom():
        raise AssertionError("probe must not run for an allowlist-refused agy")
    d = _route_agy(env, probe=boom, flags_extra="escalation_engine: agy\n")
    assert (d.action, d.to_engine) == ("escalate", "claude")
    assert "agy not in card engine allowlist" in d.reason


def test_escalation_engine_flag_claude_is_the_rollback(env):
    _task(env, "Data class: O. Engine allowlist: strands, claude, agy. Round cap: 4.")
    _round(env, 1, STALLED)

    def boom():
        raise AssertionError("agy must not be tried with escalation_engine: claude")
    d = _route_agy(env, probe=boom, flags_extra="escalation_engine: claude\n")
    assert (d.action, d.to_engine) == ("escalate", "claude")


def test_escalation_engine_default_is_claude_even_when_agy_is_usable(env):
    _task(env, "Data class: O. Engine allowlist: strands, claude, agy. Round cap: 4.")
    _round(env, 1, STALLED)

    def boom():
        raise AssertionError("agy must not be tried when escalation_engine defaults to claude")
    d = _route_agy(env, probe=boom)
    assert (d.action, d.to_engine) == ("escalate", "claude")


def test_agy_ok_even_when_claude_breaker_open(env):
    from factory.breaker.store import EngineHealthStore
    EngineHealthStore(env["health"]).update_engine("claude", "open", reason="quota")
    _task(env, "Data class: O. Engine allowlist: strands, claude, agy. Round cap: 4.")
    _round(env, 1, STALLED)
    assert _route_agy(env, flags_extra="escalation_engine: agy\n").to_engine == "agy"


def test_neither_usable_stays_local(env):
    from factory.breaker.store import EngineHealthStore
    EngineHealthStore(env["health"]).update_engine("claude", "open", reason="quota")
    _task(env, "Data class: O. Engine allowlist: strands, claude, agy. Round cap: 4.")
    _round(env, 1, STALLED)
    d = _route_agy(env, probe=lambda: ProbeResult(False, "not signed in"),
                    flags_extra="escalation_engine: agy\n")
    assert (d.action, d.to_engine) == ("stay", "strands")
    assert "claude circuit breaker open" in d.reason


def test_wants_escalation_does_not_run_a_live_probe(env, monkeypatch):
    from factory.runner import agy_probe
    monkeypatch.setattr(agy_probe, "probe", lambda *a, **k: (_ for _ in ()).throw(AssertionError("live probe")))
    _task(env, "Data class: O. Engine allowlist: strands, claude, agy. Round cap: 4.")
    _round(env, 1, STALLED)
    assert escalation_route.wants_escalation(CARD, 1, "strands", STALLED, env["jobs"], env["tasks"],
                                             flags_path=env["flags_on"], health_dir=env["health"]) is True


AGY_HEADER = "Data class: O. Engine allowlist: strands, claude, agy. Round cap: 4."


def test_stalled_strands_round_at_threshold_queues_claude_and_wrapper_keeps_claude_reviewer(env):
    _task(env, AGY_HEADER)
    _round(env, 1, CHANGES)
    _round(env, 2, STALLED)
    d = _fallback(env, 2)
    assert (d.action, d.to_engine, d.next_round, d.escalated) == ("queue", "claude", 3, True)
    calls = []
    applied = coder_fallback.apply(d, env["jobs"], env["scripts"], runner=lambda c: calls.append(c) or P(),
                                   state_dir=env["learn"], tasks_dir=env["tasks"])
    assert applied
    wrapper = Path(env["scripts"], f"fj-{CARD}-claude-r3.sh").read_text()
    assert "export FACTORY_REVIEWER=claude" in wrapper and f"factory-run-round.sh\" {CARD} claude 3" in wrapper
    assert any("via escalation coder claude" in " ".join(c) for c in calls)


def test_stalled_strands_round_queues_agy_when_escalation_engine_is_agy(env):
    Path(env["flags_off"]).write_text(Path(env["flags_off"]).read_text() + "escalation_engine: agy\n")
    _task(env, AGY_HEADER)
    _round(env, 1, CHANGES)
    _round(env, 2, STALLED)
    d = _fallback(env, 2)
    assert (d.action, d.to_engine, d.next_round, d.escalated) == ("queue", "agy", 3, True)
    calls = []
    applied = coder_fallback.apply(d, env["jobs"], env["scripts"], runner=lambda c: calls.append(c) or P(),
                                   state_dir=env["learn"], tasks_dir=env["tasks"])
    assert applied
    wrapper = Path(env["scripts"], f"fj-{CARD}-agy-r3.sh").read_text()
    assert "export FACTORY_REVIEWER=claude" in wrapper and f"factory-run-round.sh\" {CARD} agy 3" in wrapper
    assert any("via escalation coder agy" in " ".join(c) for c in calls)


def test_escalation_to_agy_queues_claude_instead_when_agy_probe_fails(env):
    Path(env["flags_off"]).write_text(Path(env["flags_off"]).read_text() + "escalation_engine: agy\n")
    _task(env, AGY_HEADER)
    _round(env, 1, CHANGES)
    _round(env, 2, STALLED)
    d = coder_fallback.decide(CARD, 2, "strands", STALLED, env["jobs"], env["tasks"], env["scripts"],
                              active_crons=set(), agent_running=lambda: False,
                              probe=lambda: ProbeResult(False, "agy models rc=1: not signed in"),
                              state_dir=env["learn"], health_dir=env["health"], flags_path=env["flags_off"])
    assert (d.action, d.to_engine, d.next_round, d.escalated) == ("queue", "claude", 3, True)
    assert "agy unavailable" in d.reason


def test_escalation_honours_an_explicit_declared_claude_fallback(env):
    _task(env, "Data class: O. Engine: hermes (fallback: claude). Engine allowlist: hermes, claude, agy. Round cap: 4.")
    _round(env, 1, STALLED, engine="hermes")

    def boom():
        raise AssertionError("agy must not be probed when the card declares fallback: claude and claude is usable")
    d = _route_agy(env, probe=boom, engine="hermes")
    assert (d.action, d.to_engine) == ("escalate", "claude")
