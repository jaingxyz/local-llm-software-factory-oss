"""factory-84: overlap during review (flag overlap off|shadow|on).

Mocks only: fake cron/ps runners, memgate stubs, fake signal sender; no live model, no real
SIGSTOP. Covers selection rules, pause on each review outcome, resume, the watchdog/stall
excluding paused time, the kill switch / memory gate guard and "never two overlaps"."""
from __future__ import annotations

import re
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from factory.kanban import overlap as ov
from factory.kanban import parallel_slots as ps
from factory.kanban.orchestrator import tick
from factory.s0.stall import StallTracker

ROOT = Path(__file__).resolve().parents[1]
JOB_SH = ROOT / "ops" / "hermes" / "factory-job.sh"
MERGE_SH = ROOT / "ops" / "hermes" / "factory-merge-pr.sh"

X = "factory-90-reviewed"   # card under Claude review
Y = "factory-91-next"       # overlap candidate


class P:
    def __init__(self, out="", rc=0):
        self.stdout, self.returncode, self.stderr = out, rc, ""


def _gate(ok=True, seen=None):
    def fn(engine):
        if seen is not None:
            seen.append(engine)
        return ok, f"stub engine={engine}"
    return fn


class Sig:
    def __init__(self):
        self.sent = []

    def __call__(self, pid, sig):
        self.sent.append((pid, sig))


def _env(tmp_path: Path, mode="on", reviewing=True, reviewer="claude"):
    d = {k: tmp_path / k for k in ("tasks", "jobs", "scripts", "learn", "inbox", "wt")}
    for p in d.values():
        p.mkdir()
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_orchestrator: on\nkill_switch: off\nengine: strands\n" + (f"overlap: {mode}\n" if mode else ""))
    d["flags"] = flags
    (d["tasks"] / f"{X}.md").write_text(f"# {X}\nOrder: 1\n")
    (d["jobs"] / f"{X}.r1.status").write_text("running\n")
    (d["jobs"] / f"{X}.r1.log").write_text(f"=== now card={X} engine=strands round=1 mode=build\n")
    (d["scripts"] / f"fj-{X}-strands-r1.sh").write_text("#!/bin/bash\n")
    if reviewing:
        (d["jobs"] / f"{X}.r1.reviewing").write_text(f"reviewer={reviewer} ts=1\n")
    return d


def _card(d, name, body="", header=""):
    (d["tasks"] / f"{name}.md").write_text(f"# {name}{header}\nOrder: 5\n{body}")


PS_X = f"  100 1 /bin/bash /h/.hermes/bin/factory-job.sh {X} strands 1\n  101 100 claude -p READ-ONLY\n"


def _decide(d, eligible=(Y,), ps_out=PS_X, memgate=None, **kw):
    kw.setdefault("flags_path", str(d["flags"]))
    return ov.decide_overlap(list(eligible), {X: ("running", "", 1, "strands")}, [], set(),
                             str(d["tasks"]), str(d["jobs"]), scripts_dir=str(d["scripts"]),
                             inbox_dir=str(d["inbox"]), memgate_fn=memgate or _gate(True),
                             ps_out=ps_out, killed=kw.pop("killed", False), **kw)


# --- selection rules ---------------------------------------------------------------------

def test_selects_next_eligible_card_while_claude_reviews(tmp_path):
    d = _env(tmp_path)
    _card(d, Y)
    seen = []
    dec = _decide(d, memgate=_gate(True, seen))
    assert dec.allow and dec.card == Y and dec.for_card == X and dec.for_round == 1
    assert seen == ["strands"]  # memgate checked for the local engine only


def test_no_overlap_outside_review_phase(tmp_path):
    d = _env(tmp_path, reviewing=False)
    _card(d, Y)
    dec = _decide(d)
    assert not dec.allow and "no card in the Claude review phase" in dec.reason


def test_no_overlap_for_non_claude_reviewer(tmp_path):
    d = _env(tmp_path, reviewer="agy")
    _card(d, Y)
    assert not _decide(d).allow


def test_stale_review_marker_ignored(tmp_path):
    d = _env(tmp_path)
    (d["jobs"] / f"{X}.r1.status").write_text("done engine=strands tests=0 verdict=APPROVE\n")
    _card(d, Y)
    assert not _decide(d).allow


def test_never_picks_card_depending_on_reviewed_card(tmp_path):
    d = _env(tmp_path)
    _card(d, Y, f"Depends on: {X}\n")
    _card(d, "factory-92-free")
    dec = _decide(d, eligible=(Y, "factory-92-free"))
    assert dec.allow and dec.card == "factory-92-free"
    assert "depends on the card under review" in dec.skipped[Y]


def test_transitive_dependency_on_reviewed_card_refused(tmp_path):
    d = _env(tmp_path)
    _card(d, "factory-89-mid", f"Depends on: {X}\n")
    _card(d, Y, "Depends on: factory-89-mid\n")
    dec = _decide(d)
    assert not dec.allow and "depends on the card under review" in dec.skipped[Y]


@pytest.mark.parametrize("header,marker,why", [
    ("", "hold", "held"),
    (" — add cloud_cell burst runner", None, "cloud_cell"),
    (" — security hardening of the gateway", None, "security"),
    ("\nSpend: $40 approved", None, "spend"),
    ("", "spend", "spend"),
])
def test_excluded_cards(tmp_path, header, marker, why):
    d = _env(tmp_path)
    _card(d, Y, header=header)
    if marker:
        (d["tasks"] / f"{Y}.{marker}").write_text("x\n")
    dec = _decide(d)
    assert not dec.allow and dec.skipped[Y] == why


def test_body_mentions_and_zero_spend_are_not_exclusions(tmp_path):
    d = _env(tmp_path)
    _card(d, Y, "## Scope\nNever print secrets; security review later; cloud_cell untouched.\n",
          header="\n$0. No new cloud spend.\nSpend: $0")
    assert _decide(d).allow


def test_strands_must_be_allowed(tmp_path):
    from factory.kanban.cards import CardMetadata
    d = _env(tmp_path)
    _card(d, Y)
    meta = {Y: CardMetadata(card=Y, engine_allowlist=["claude", "agy"])}
    dec = _decide(d, metadata_map=meta)
    assert not dec.allow and "strands not in engine allowlist" in dec.skipped[Y]


def test_memgate_failing_no_overlap(tmp_path):
    d = _env(tmp_path)
    _card(d, Y)
    dec = _decide(d, memgate=_gate(False))
    assert not dec.allow and "memgate refused" in dec.skipped[Y]


def test_kill_switch_no_overlap(tmp_path):
    d = _env(tmp_path)
    _card(d, Y)
    dec = _decide(d, killed=True)
    assert not dec.allow and "kill switch" in dec.reason


def test_kill_switch_from_flags_file(tmp_path):
    d = _env(tmp_path)
    d["flags"].write_text("kill_switch: on\noverlap: on\n")
    assert ov.kill_switch_on(str(d["flags"])) is True


def test_other_round_in_flight_no_overlap(tmp_path):
    d = _env(tmp_path)
    _card(d, Y)
    extra = PS_X + "  200 1 /bin/bash factory-job.sh factory-70-other claude 2\n"
    dec = _decide(d, ps_out=extra)
    assert not dec.allow and "other rounds in flight" in dec.reason


def test_stray_agent_or_missing_ps_fails_closed(tmp_path):
    d = _env(tmp_path)
    _card(d, Y)
    assert not _decide(d, ps_out=PS_X + "  300 1 hermes chat --query x\n").allow
    assert not _decide(d, ps_out=None).allow


def test_strands_broken_no_overlap(tmp_path):
    d = _env(tmp_path)
    _card(d, Y)
    assert not _decide(d, strands_broken=True).allow


def test_never_two_overlaps(tmp_path):
    d = _env(tmp_path)
    _card(d, Y)
    _card(d, "factory-92-free")
    dec = _decide(d)
    assert ov.begin(str(d["jobs"]), dec, 1)
    assert not ov.begin(str(d["jobs"]), dec, 1)  # the record itself refuses a second
    dec2 = _decide(d, eligible=("factory-92-free",))
    assert not dec2.allow and "overlap already running" in dec2.reason


def test_dead_overlap_record_does_not_block_forever(tmp_path):
    d = _env(tmp_path)
    _card(d, Y)
    J = str(d["jobs"])
    ov.begin(J, _decide(d), 1)
    ov.register(J, Y, 1, 4242)
    assert ov.enforce(J, killed=False, memgate_fn=_gate(True), ps_out=PS_X) == "cleared: overlap job gone"
    assert ov.load_state(J) is None


def test_decide_never_raises(tmp_path):
    d = _env(tmp_path)
    dec = ov.decide_overlap(None, {}, [], set(), str(d["tasks"]), str(d["jobs"]), ps_out=PS_X, killed=False)
    assert not dec.allow


# --- orchestrator tick ---------------------------------------------------------------------

def _runner(calls, ps_text=PS_X):
    def run(cmd):
        calls.append(cmd)
        if "boards" in cmd and "list" in cmd:
            return P("software-factory\n")
        if "cron" in cmd and "list" in cmd:
            return P("")
        if "list" in cmd:
            return P("[]")
        if "pgrep" in cmd:
            return P("100\n", 0)
        if cmd and cmd[0] == "ps":
            return P(ps_text)
        return P("ok")
    return run


def _tick(d, memgate=None):
    return tick(tasks_dir=str(d["tasks"]), jobs_dir=str(d["jobs"]), scripts_dir=str(d["scripts"]),
                flags_path=str(d["flags"]), state_dir=str(d["learn"]), inbox_dir=str(d["inbox"]),
                runner=_runner([]), merged_cards_override={"factory-22"}, memgate_fn=memgate)


def _rows():
    try:
        return [json.loads(l) for l in Path(ps.SHADOW_PATH).read_text().splitlines()]
    except FileNotFoundError:
        return []


@pytest.mark.parametrize("mode", [None, "off"])
def test_tick_flag_off_unchanged(tmp_path, mode):
    d = _env(tmp_path, mode)
    _card(d, Y)
    res = _tick(d, memgate=_gate(True))
    assert res["status"] == "running" and res["action"] == "deferred"
    assert not [r for r in _rows() if r.get("row_type") == "overlap"]
    assert ov.load_state(str(d["jobs"])) is None


def test_tick_shadow_logs_only(tmp_path):
    d = _env(tmp_path, "shadow")
    _card(d, Y)
    res = _tick(d, memgate=_gate(True))
    assert res["status"] == "running"
    row = [r for r in _rows() if r.get("row_type") == "overlap"][-1]
    assert row["would_start"] is True and row["next_card"] == Y and row["for_card"] == X
    assert ov.load_state(str(d["jobs"])) is None
    assert not list(d["scripts"].glob(f"fj-{Y}-*"))


def test_tick_on_starts_overlap_on_strands(tmp_path):
    d = _env(tmp_path, "on")
    _card(d, Y)
    res = _tick(d, memgate=_gate(True))
    assert res["status"] == "started" and res["card"] == Y and res["engine"] == "strands"
    assert res["overlap"] is True and res["for_card"] == X
    assert list(d["scripts"].glob(f"fj-{Y}-strands-r1.sh"))
    st = ov.load_state(str(d["jobs"]))
    assert st["card"] == Y and st["round"] == 1 and st["for_card"] == X
    # Next tick: never a second overlap.
    _card(d, "factory-92-free")
    res2 = _tick(d, memgate=_gate(True))
    assert res2["status"] == "running"


def test_tick_on_starts_overlap_on_hermes(tmp_path):
    # engine: hermes + overlap: on schedules fj-<card>-hermes-rN.sh, not strands.
    d = _env(tmp_path, "on")
    d["flags"].write_text(
        "kanban_orchestrator: on\nkill_switch: off\noverlap: on\nengine: hermes\n"
    )
    _card(d, Y)
    res = _tick(d, memgate=_gate(True))
    assert res["status"] == "started" and res["card"] == Y and res["engine"] == "hermes"
    assert res["overlap"] is True and res["for_card"] == X
    assert list(d["scripts"].glob(f"fj-{Y}-hermes-r1.sh"))
    assert not list(d["scripts"].glob(f"fj-{Y}-strands-r1.sh"))
    st = ov.load_state(str(d["jobs"]))
    assert st["card"] == Y and st["engine"] == "hermes" and st["for_card"] == X


def test_tick_on_kill_switch_no_overlap(tmp_path):
    d = _env(tmp_path, "on")
    d["flags"].write_text("kanban_orchestrator: on\nkill_switch: on\noverlap: on\n")
    _card(d, Y)
    res = _tick(d, memgate=_gate(True))
    assert res.get("card") != Y and ov.load_state(str(d["jobs"])) is None


# --- pause / resume -----------------------------------------------------------------------

def _running_overlap(tmp_path, engine_phase=True):
    d = _env(tmp_path)
    _card(d, Y)
    J = str(d["jobs"])
    wt = d["wt"] / Y
    wt.mkdir()
    dec = _decide(d)
    assert ov.begin(J, dec, 1, worktree=str(wt))
    ov.register(J, Y, 1, 500, wd_pid=501, worktree=str(wt))
    if engine_phase:
        (d["jobs"] / f"{Y}.r1.phase").write_text("engine\n")
    return d, J, wt


PS_Y = ("  500 1 /bin/bash factory-job.sh factory-91-next strands 1\n"
        "  501 500 /bin/bash factory-job.sh factory-91-next strands 1\n"   # watchdog subshell
        "  502 501 sleep 300\n"
        "  503 500 python -m factory.selftune.wired_sampler --pid 500\n"
        "  504 500 python -m factory.runner.scope run --card factory-91-next\n"
        "  505 504 sandbox-exec -p prof python strands_session.py wt p\n"
        "  506 505 python strands_session.py wt p\n")


def _no_git(cmd):
    return P("")


def test_pause_target_selection_spares_watchdog_and_sampler():
    assert sorted(ov.pause_targets(PS_Y, 500, 501)) == [504, 505, 506]
    assert ov.pause_targets(PS_Y, None) == []


@pytest.mark.parametrize("verdict,tests_rc,reason", [
    ("APPROVE", 0, "merge-gate"),
    ("CHANGES REQUESTED", 0, "fix-round"),
    ("APPROVE", 1, "fix-round"),
    ("EMPTY", None, "fix-round (empty round)"),
    ("none", 0, "fix-round"),
])
def test_review_outcome_pauses_overlap(tmp_path, verdict, tests_rc, reason):
    d, J, wt = _running_overlap(tmp_path)
    sig = Sig()
    out = ov.review_done(J, X, 1, verdict, tests_rc, ps_out=PS_Y, wait_s=0, kill_fn=sig,
                         sleep_fn=lambda s: None, git_runner=_no_git)
    assert out == "paused-sigstop"  # no safe-point ack within wait_s => fallback
    st = ov.load_state(J)
    assert st["holds"][X]["reason"] == reason
    assert sorted(st["stopped"]) == [504, 505, 506]
    assert all(s == signal.SIGSTOP for _, s in sig.sent)
    assert (wt / ov.PAUSE_REL).exists()
    assert st["intervals"][-1][1] is None and st["pauses"] == 1


def test_safe_point_ack_means_no_sigstop(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    sig = Sig()

    def engine_acks(_s):  # the Strands hook reaches its safe point
        (wt / ov.ACK_REL).write_text("1\n")

    out = ov.hold(J, X, "fix-round", 1, ps_out=PS_Y, wait_s=30, kill_fn=sig, sleep_fn=engine_acks,
                  git_runner=_no_git)
    assert out == "paused-safe" and sig.sent == []
    assert ov.load_state(J)["pause_mode"] == "safe"


def test_pause_checkpoints_worktree_without_touching_it(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    for c in (["git", "init", "-q"], ["git", "-c", "user.name=t", "-c", "user.email=t@x", "commit",
                                       "-q", "--allow-empty", "-m", "base"]):
        subprocess.run(c, cwd=wt, check=True)
    (wt / "f.txt").write_text("base\n")
    subprocess.run(["git", "add", "f.txt"], cwd=wt, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-q", "-m", "f"], cwd=wt, check=True)
    (wt / "f.txt").write_text("uncommitted work\n")
    ov.hold(J, X, "fix-round", 1, ps_out=PS_Y, wait_s=0, kill_fn=Sig(), sleep_fn=lambda s: None)
    cp = ov.load_state(J)["checkpoint"]
    assert cp["ref"] == f"refs/factory/overlap/{Y}-r1" and cp["stash"]
    assert (wt / "f.txt").read_text() == "uncommitted work\n"  # worktree untouched
    show = subprocess.run(["git", "show", f"{cp['ref']}:f.txt"], cwd=wt, capture_output=True, text=True)
    assert show.stdout == "uncommitted work\n"


def test_overlap_card_never_holds_itself_and_no_state_is_noop(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    assert ov.review_done(J, Y, 1, "CHANGES REQUESTED", ps_out=PS_Y, wait_s=0, kill_fn=Sig()) == "none"
    ov.clear_state(J)
    assert ov.review_done(J, X, 1, "APPROVE", 0) == "none"
    assert ov.release(J, X) == "none"


def test_resume_sigconts_and_removes_pause_file(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    sig = Sig()
    t = [1000.0]
    ov.hold(J, X, "fix-round", 1, ps_out=PS_Y, wait_s=0, kill_fn=sig, sleep_fn=lambda s: None,
            git_runner=_no_git, now_fn=lambda: t[0])
    t[0] = 1600.0
    assert ov.release(J, X, kill_fn=sig, now_fn=lambda: t[0]) == "resumed"
    st = ov.load_state(J)
    assert st["holds"] == {} and st["stopped"] == [] and st["intervals"] == [[1000.0, 1600.0]]
    assert sorted(p for p, s in sig.sent if s == signal.SIGCONT) == [504, 505, 506]
    assert not (wt / ov.PAUSE_REL).exists()


def test_resume_only_when_every_hold_is_gone(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    kw = dict(ps_out=PS_Y, wait_s=0, kill_fn=Sig(), sleep_fn=lambda s: None, git_runner=_no_git)
    ov.hold(J, X, "fix-round", 1, **kw)
    assert ov.hold(J, ov.GUARD, "kill switch on", **kw) == "held"
    assert ov.release(J, X, kill_fn=Sig()) == "held"
    assert ov.is_paused(ov.load_state(J))
    assert ov.release(J, ov.GUARD, kill_fn=Sig()) == "resumed"


def test_fix_round_goes_first_then_resume_at_its_review(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    kw = dict(ps_out=PS_Y, wait_s=0, kill_fn=Sig(), sleep_fn=lambda s: None, git_runner=_no_git)
    ov.review_done(J, X, 1, "CHANGES REQUESTED", 0, **kw)
    # r1 of X ends with its fix round queued: hold kept.
    (d["scripts"] / f"fj-{X}-strands-r2.sh").write_text("#!/bin/bash\n")
    assert ov.round_end(J, X, 1, "done engine=strands tests=0 verdict=CHANGES", str(d["scripts"]),
                        kill_fn=Sig()) == "kept: fix round queued"
    assert ov.is_paused(ov.load_state(J))
    # X r2 (the fix round) reaches review: overlap resumes.
    assert ov.review_start(J, X, 2, kill_fn=Sig()) == "resumed"
    assert not ov.is_paused(ov.load_state(J))


def test_approve_keeps_hold_until_merge_gate_releases(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    kw = dict(ps_out=PS_Y, wait_s=0, kill_fn=Sig(), sleep_fn=lambda s: None, git_runner=_no_git)
    ov.review_done(J, X, 1, "APPROVE", 0, **kw)
    assert ov.round_end(J, X, 1, "done engine=strands tests=0 guest=skip review_route=r verdict=APPROVE",
                        str(d["scripts"]), kill_fn=Sig()) == "kept: merge pending"
    # factory-merge-pr.sh: pause (already held) ... merge-gate suites ... release on exit.
    assert ov.hold(J, X, "merge-gate", **kw) == "held"
    assert ov.is_paused(ov.load_state(J))
    assert ov.release(J, X, kill_fn=Sig(), reason="merge gate finished") == "resumed"


def test_merge_script_refused_gate_still_releases_hold(tmp_path):
    """A merge refused at the Claude gate (before the merge-gate suites) must not leave the overlap
    paused until the 3 h safety net: factory-merge-pr.sh's EXIT trap is installed before any fail()."""
    home = tmp_path / "home"
    jobs = home / ".hermes" / "handoffs" / "jobs"
    jobs.mkdir(parents=True)
    (home / ".hermes" / "bin").mkdir()
    rep = home / ".hermes" / "bin" / "factory-report.sh"
    rep.write_text("#!/bin/bash\nexit 0\n")
    rep.chmod(0o755)
    (home / "code").mkdir()
    (home / "code" / "local-llm-software-factory").symlink_to(ROOT)
    wt = tmp_path / "wt"
    wt.mkdir()
    J = str(jobs)
    ov.save_state(J, {"card": Y, "round": 1, "for_card": X, "for_round": 1, "started": 1.0,
                      "worktree": str(wt)})
    assert ov.hold(J, X, "merge-gate", 1, ps_out="", wait_s=0, kill_fn=Sig(),
                   sleep_fn=lambda s: None, git_runner=_no_git) == "paused-soft"
    env = dict(os.environ, HOME=str(home), HERMES_HOME=str(home / ".hermes"),
               FACTORY_PYTHON=sys.executable, PYTHONDONTWRITEBYTECODE="1")
    r = subprocess.run(["bash", str(MERGE_SH), X], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 1  # no round status => factory-71 gate refuses before the suites
    logs = list(jobs.glob(f"{X}.merge-*.log"))
    assert logs and "FAIL: no round status" in logs[0].read_text()
    st = ov.load_state(J)
    assert st and not ov.is_paused(st), st


def test_round_end_with_nothing_queued_releases(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    kw = dict(ps_out=PS_Y, wait_s=0, kill_fn=Sig(), sleep_fn=lambda s: None, git_runner=_no_git)
    ov.review_done(J, X, 3, "CHANGES REQUESTED", 0, **kw)
    assert ov.round_end(J, X, 3, "done engine=strands tests=0 verdict=CHANGES", str(d["scripts"]),
                        kill_fn=Sig()) == "resumed"


def test_hold_timeout_releases(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    kw = dict(ps_out=PS_Y, wait_s=0, kill_fn=Sig(), sleep_fn=lambda s: None, git_runner=_no_git)
    ov.hold(J, X, "merge-gate", 1, now_fn=lambda: 1000.0, **kw)
    ov.enforce(J, killed=False, memgate_fn=_gate(True), ps_out=PS_Y, kill_fn=Sig(),
               now=1000.0 + ov.HOLD_MAX_S + 1)
    assert not ov.is_paused(ov.load_state(J))


def test_overlap_round_end_writes_summary_and_clears(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    st = ov.load_state(J)
    st["started"], st["intervals"], st["pauses"] = 1000.0, [[1100.0, 1400.0]], 1
    ov.save_state(J, st)
    assert ov.round_end(J, Y, 1, "done engine=strands", kill_fn=Sig(), now_fn=lambda: 2000.0) == "ended"
    assert ov.load_state(J) is None
    summ = json.loads((d["jobs"] / f"{Y}.r1.overlap.json").read_text())
    assert summ == {"overlap": True, "for_card": X, "overlap_s": 700.0, "overlap_paused_s": 300.0,
                    "overlap_pauses": 1, "checkpoint": None}
    events = [json.loads(l)["event"] for l in Path(ov.events_path()).read_text().splitlines()]
    assert events[0] == "start" and events[-1] == "end"


def test_round_end_of_paused_overlap_sigconts_never_kills(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    sig = Sig()
    ov.hold(J, X, "fix-round", 1, ps_out=PS_Y, wait_s=0, kill_fn=sig, sleep_fn=lambda s: None, git_runner=_no_git)
    ov.round_end(J, Y, 1, "aborted", kill_fn=sig)
    assert {s for _, s in sig.sent} <= {signal.SIGSTOP, signal.SIGCONT}
    assert sorted(p for p, s in sig.sent if s == signal.SIGCONT) == [504, 505, 506]


def test_pause_resume_events_logged(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    ov.hold(J, X, "fix-round", 1, ps_out=PS_Y, wait_s=0, kill_fn=Sig(), sleep_fn=lambda s: None, git_runner=_no_git)
    ov.release(J, X, kill_fn=Sig())
    rows = [json.loads(l) for l in Path(ov.events_path()).read_text().splitlines()]
    pause = [r for r in rows if r["event"] == "pause"][0]
    assert pause["holder"] == X and pause["mode"] == "sigstop" and pause["card"] == Y
    assert [r for r in rows if r["event"] == "resume"]


# --- kill switch / memory gate guard -------------------------------------------------------

@pytest.mark.parametrize("killed,gate_ok,why", [(True, True, "kill switch on"), (False, False, "memory gate failing")])
def test_guard_pauses_running_overlap_and_releases_when_clear(tmp_path, killed, gate_ok, why):
    d, J, wt = _running_overlap(tmp_path)
    kw = dict(ps_out=PS_Y, kill_fn=Sig(), wait_s=0, sleep_fn=lambda s: None, git_runner=_no_git)
    out = ov.enforce(J, killed=killed, memgate_fn=_gate(gate_ok), **kw)
    assert out.startswith("guard: paused")
    assert ov.load_state(J)["holds"][ov.GUARD]["reason"].startswith(why)
    assert ov.enforce(J, killed=False, memgate_fn=_gate(True), **kw) == "guard: resumed"


def test_guard_ok_is_noop(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    assert ov.enforce(J, killed=False, memgate_fn=_gate(True), ps_out=PS_Y) == "ok"
    assert ov.enforce(str(tmp_path / "none"), killed=True) == "none"


# --- paused time excluded from watchdog and stall check -------------------------------------

def test_paused_between_clips_and_counts_open_interval():
    iv = [[100.0, 200.0], [300.0, None]]
    assert ov.paused_between(iv, 0, 1000) == 100 + 700
    assert ov.paused_between(iv, 150, 350) == 50 + 50
    assert ov.paused_between([], 0, 10) == 0


def test_stall_tracker_excludes_paused_seconds():
    t = StallTracker(started=0.0, stall_minutes=10, initial_head="a")
    assert t.stalled(700.0)
    assert not t.stalled(700.0, paused_s=200.0)
    t.observe(650.0, head="b")  # unchanged: progress still resets the clock
    assert not t.stalled(700.0)


def test_stall_check_reads_paused_time_from_overlap_state(tmp_path, monkeypatch):
    from factory.runner.stall import _stall_check
    d, J, wt = _running_overlap(tmp_path)
    flags = tmp_path / "f.yaml"
    flags.write_text("stall_detection: on\n")
    monkeypatch.setenv("FACTORY_STALL_MINUTES", "10")
    sd = str(tmp_path / "stall")
    base = ["--card", Y, "--flags-path", str(flags), "--state-dir", sd]
    assert _stall_check(base, now=1000.0, head="h", worktree_fp=None) == 0
    st = ov.load_state(J)
    st["intervals"] = [[1100.0, None]]  # paused since 1100
    ov.save_state(J, st)
    # 15 min later, 13+ of them paused: not stalled when the jobs dir is given ...
    assert _stall_check(base + ["--jobs-dir", J, "--round", "1"], now=1900.0, head="h", worktree_fp=None) == 0
    # ... and stalled without the overlap state (unchanged behaviour).
    assert _stall_check(base, now=1900.0, head="h", worktree_fp=None) == 4


def test_paused_s_cli_for_watchdog(tmp_path, capsys):
    d, J, wt = _running_overlap(tmp_path)
    st = ov.load_state(J)
    st["intervals"] = [[1000.0, 1300.0]]
    ov.save_state(J, st)
    assert ov.main(["paused-s", "--card", Y, "--round", "1", "--since", "900", "--jobs-dir", J]) == 0
    assert capsys.readouterr().out.strip() == "300"
    assert ov.main(["paused-s", "--card", X, "--round", "1", "--jobs-dir", J]) == 0
    assert capsys.readouterr().out.strip() == "0"


def test_wait_while_paused_blocks_until_release(tmp_path):
    d, J, wt = _running_overlap(tmp_path)
    ov.hold(J, X, "fix-round", 1, ps_out=PS_Y, wait_s=0, kill_fn=Sig(), sleep_fn=lambda s: None, git_runner=_no_git)
    calls = []

    def sleep(s):
        calls.append(s)
        if len(calls) == 3:
            ov.release(J, X, kill_fn=Sig())

    ov.wait_while_paused(J, Y, 1, poll_s=1, sleep_fn=sleep)
    assert len(calls) == 3


def test_job_watchdog_subtracts_paused_seconds(tmp_path):
    """Run the shipped watchdog loop with fake sleep/ovl/kanban. LIMIT=600 s in 300 s steps: without pauses
    it times out after 2 steps; with 900 s paused (steps 1-3) it times out only after 5."""
    lines = JOB_SH.read_text().splitlines()
    i = next(i for i, l in enumerate(lines) if l.startswith("PAUSED=0; T0="))
    j = next(i for i, l in enumerate(lines) if l.startswith(") & WD=$!"))
    loop = "\n".join(lines[i:j + 1])
    assert "ELAPSED - PAUSED" in loop and "ovl paused-s" in loop and "ovl enforce" in loop

    def run(ovl_flag):
        script = (
            f'S="{tmp_path}/x"; OVL={ovl_flag}; ME=$$; card=c; round=1; engine=strands; LIMIT=600; ELAPSED=0\n'
            'sleep(){ :; }; kanban(){ [ "$1" = heartbeat ] && echo HB; }; rep(){ :; }; pkill(){ :; }; kill(){ :; }\n'
            f'C="{tmp_path}/n"; echo 0 > "$C"; rm -f "$S.status"\n'
            'ovl(){ case "$1" in paused-s) N=$(( $(cat "$C") + 1 )); echo $N > "$C"; echo $(( N <= 3 ? N*300 : 900 ));; esac; }\n'
            + loop + "\nwait $WD\n")
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        return out.stdout.count("HB"), "WATCHDOG timeout" in out.stdout

    assert run("") == (2, True)
    assert run("1") == (5, True)


def test_job_script_wiring():
    s = JOB_SH.read_text()
    assert 'ovl review-start --card "$card" --round "$round"' in s
    assert 'ovl review-done --card "$card" --round "$round" --verdict "${v:-none}"' in s
    assert 'ovl review-done --card "$card" --round "$round" --verdict EMPTY' in s
    assert 'ovl round-end --card "$card" --round "$round"' in s
    assert 'ovl wait-resume' in s and '"$S.reviewing"' in s
    assert re.search(r'stall-check .*--jobs-dir "\$J" --round "\$round".*\); src=\$\?', s)  # stall check sees paused time
    # review-done runs after the fix round is queued (never delays it)
    assert s.index("hermes cron create 1m --name \"fj-$card-r$nr\"") < s.index('--verdict "${v:-none}" --tests-rc')
    m = MERGE_SH.read_text()
    assert "ovl pause --holder \"$card\" --reason merge-gate" in m and "ovl release --holder" in m
    assert m.index("ovl pause --holder") < m.index("pretests.log")  # held before the merge-gate suites
    for p in (JOB_SH, MERGE_SH):
        assert subprocess.run(["bash", "-n", str(p)]).returncode == 0


# --- telemetry -------------------------------------------------------------------------------

def test_round_telemetry_overlap_fields(tmp_path):
    from factory.runner.hooks import main as hooks_main
    from factory.selftune import telemetry
    f = tmp_path / "c.r1.overlap.json"
    f.write_text(json.dumps({"overlap": True, "overlap_s": 700.0, "overlap_paused_s": 300.0, "overlap_pauses": 2}))
    assert hooks_main(["round-telemetry", "--card", "c", "--round", "1", "--engine", "strands",
                       "--overlap-file", str(f)]) == 0
    assert hooks_main(["round-telemetry", "--card", "d", "--round", "1", "--engine", "claude"]) == 0
    rows = telemetry.read_rows()
    assert [(r["card"], r["overlap"], r["overlap_s"], r["overlap_paused_s"], r["overlap_pauses"]) for r in rows] == [
        ("c", True, 700.0, 300.0, 2), ("d", False, None, None, None)]


# --- Strands safe-point hook ------------------------------------------------------------------

def test_strands_pause_hook_checkpoints_and_blocks(tmp_path):
    sys.path.insert(0, str(ROOT / "factory" / "engine"))
    from factory.engine import strands_session as ss
    (tmp_path / ".factory").mkdir()
    pause = tmp_path / ".factory" / "overlap.pause"
    pause.write_text("{}\n")
    seen = []

    def sleep(_s):
        seen.append((tmp_path / ".factory" / "overlap.paused").exists())
        pause.unlink()

    class Ev:
        class agent:
            messages = [{"role": "user", "content": [{"text": "task"}]}]

    h = ss.OverlapPauseHook(workdir=str(tmp_path), sleep=sleep)
    h.on_safe_point(Ev())
    assert seen == [True]  # ack written while blocked
    cp = json.loads((tmp_path / ".factory" / "overlap-checkpoint.json").read_text())
    assert cp["messages"][0]["role"] == "user"
    assert not (tmp_path / ".factory" / "overlap.paused").exists()
    h.on_safe_point(Ev())  # no pause file: returns at once
    assert any(isinstance(x, ss.OverlapPauseHook) for x in ss._agent_hooks("SP"))


# --- skill update script -----------------------------------------------------------------------

def test_skill_update_backs_up_first_and_is_idempotent(tmp_path):
    script = ROOT / "ops" / "hermes" / "apply-skill-overlap.py"
    base = tmp_path / "skills" / "software-factory" / "software-factory-ops"
    (base / "references").mkdir(parents=True)
    (base / "SKILL.md").write_text("# ops\nrules\n")
    (base / "references" / "lessons-learned.md").write_text("- old lesson\n")
    env = dict(os.environ, HERMES_HOME=str(tmp_path))
    r = subprocess.run([sys.executable, str(script), "--dry-run"], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "dry-run" in r.stdout and (base / "SKILL.md").read_text() == "# ops\nrules\n"
    r = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    backups = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert len(backups) == 2 and all("bak-before-factory84-overlap" in b for b in backups)
    skill = (base / "SKILL.md").read_text()
    assert skill.startswith("# ops\nrules\n") and "## Overlap during review (factory-84)" in skill
    assert (base / "references" / "lessons-learned.md").read_text().startswith("- old lesson\n- [2026-11-21]")
    r = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True)
    assert "already has" in r.stdout and (base / "SKILL.md").read_text() == skill


def test_overlap_uses_hermes_when_flag_is_hermes_even_if_allowlist_omits_it(tmp_path):
    from factory.kanban.cards import CardMetadata
    d = _env(tmp_path)
    d["flags"].write_text("kanban_orchestrator: on\nkill_switch: off\noverlap: on\nengine: hermes\n")
    _card(d, Y)
    seen = []
    meta = {Y: CardMetadata(card=Y, engine_allowlist=["claude", "strands"])}
    dec = _decide(d, metadata_map=meta, memgate=_gate(True, seen))
    assert dec.allow and dec.card == Y
    assert seen == ["hermes"]
    assert "on hermes" in dec.reason


def test_overlap_strands_only_allowlist_is_skipped_when_flag_is_hermes(tmp_path):
    from factory.kanban.cards import CardMetadata
    d = _env(tmp_path)
    d["flags"].write_text("kanban_orchestrator: on\nkill_switch: off\noverlap: on\nengine: hermes\n")
    _card(d, Y)
    meta = {Y: CardMetadata(card=Y, engine_allowlist=["strands"])}
    dec = _decide(d, metadata_map=meta)
    assert not dec.allow and "only strands" in dec.skipped[Y]


def test_overlap_paid_only_allowlist_is_skipped_when_flag_is_hermes(tmp_path):
    from factory.kanban.cards import CardMetadata
    d = _env(tmp_path)
    d["flags"].write_text("kanban_orchestrator: on\nkill_switch: off\noverlap: on\nengine: hermes\n")
    _card(d, Y)
    for allow in (["agy"], ["claude"], ["claude", "agy"]):
        meta = {Y: CardMetadata(card=Y, engine_allowlist=allow)}
        dec = _decide(d, metadata_map=meta)
        assert not dec.allow, allow
        assert "no local builder" in dec.skipped[Y], (allow, dec.skipped)
