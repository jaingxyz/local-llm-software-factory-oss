"""factory-43a: round status `failed` on engine exit != 0, strands -> claude -> agy chain.

The factory-job.sh pieces are extracted from the real script and run under bash with
stubs, so the tests exercise the shipped shell code (no hermes/gh/LLM, no network).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from factory.kanban.cards import derive_card_state
from factory.runner import auto_recovery

REPO_ROOT = Path(__file__).resolve().parents[1]
JOB_SH = REPO_ROOT / "ops" / "hermes" / "factory-job.sh"


def _line(prefix: str) -> str:
    return next(l for l in JOB_SH.read_text().splitlines() if l.lstrip().startswith(prefix))


def _fin() -> str:
    lines = JOB_SH.read_text().splitlines()
    i = next(i for i, l in enumerate(lines) if l.startswith("fin(){"))
    return "\n".join(lines[i:i + 2])


def _bash(script: str, status_file: Path, initial: str = "running") -> subprocess.CompletedProcess:
    status_file.write_text(initial + "\n")
    pre = f'engine=strands round=1 card=c log=/dev/null S="{status_file.with_suffix("")}"\n'
    return subprocess.run(["bash", "-c", pre + script], capture_output=True, text=True, timeout=30)


# --- round status ----------------------------------------------------------------

def test_engine_exit_hook_runs_right_after_engine_exit():
    sh = JOB_SH.read_text()
    i = sh.index('echo "ENGINE EXIT $erc $(date)"')
    assert sh[i:].splitlines()[1].strip() == 'mark_engine_exit "$erc"'
    assert sh.index('mark_engine_exit "$erc"') < sh.index("EMPTY ROUND: no new commits")


@pytest.mark.parametrize("rc", [1, 2, 137])
def test_status_failed_on_nonzero_exit(tmp_path, rc):
    st = tmp_path / "c.r1.status"
    r = _bash(_line('ERX=""; mark_engine_exit') + f"\nmark_engine_exit {rc}; echo \"ERX=$ERX\"", st)
    assert r.returncode == 0, r.stderr
    assert st.read_text().strip() == f"failed engine=strands rc={rc}"
    assert f"ERX=engine_rc={rc} " in r.stdout


def test_status_unchanged_on_zero_exit(tmp_path):
    st = tmp_path / "c.r1.status"
    r = _bash(_line('ERX=""; mark_engine_exit') + '\nmark_engine_exit 0; echo "rc=$? ERX=[$ERX]"', st)
    assert r.returncode == 0, r.stderr
    assert st.read_text() == "running\n"
    assert "rc=0 ERX=[]" in r.stdout  # helper never fails the job (no set -e surprises)


@pytest.mark.parametrize("rc,expected", [
    (0, "done engine=strands tests=0 guest=skip review_route=x verdict=APPROVE"),
    (1, "done engine=strands engine_rc=1 tests=0 guest=skip review_route=x verdict=APPROVE"),
])
def test_final_status_records_engine_rc(tmp_path, rc, expected):
    st = tmp_path / "c.r1.status"
    script = "\n".join([_line('ERX=""; mark_engine_exit'), f"mark_engine_exit {rc}",
                        "trc=0 guest=skip route=x v=APPROVE", _line('echo "done engine=$engine')])
    r = _bash(script, st)
    assert r.returncode == 0, r.stderr
    assert st.read_text().strip() == expected


def test_review_only_final_status_unchanged(tmp_path):
    """review-only mode never runs the engine: no engine_rc field."""
    st = tmp_path / "c.r1.status"
    script = "\n".join([_line('ERX=""; mark_engine_exit'), "trc=1 guest=blocked route=x v=", _line('echo "done engine=$engine')])
    _bash(script, st)
    assert st.read_text().strip() == "done engine=strands tests=1 guest=blocked review_route=x verdict=none"


_FIN_STUBS = 'rep(){ echo "REP $*"; }; coder_fallback(){ echo FALLBACK; }; WD=""\n'


def test_fin_treats_crash_after_engine_failure_as_abnormal(tmp_path):
    st = tmp_path / "c.r1.status"
    r = _bash(_FIN_STUBS + _fin() + "\nfin 1 exit", st, initial="failed engine=strands rc=1")
    assert "ABNORMAL EXIT rc=1 status=failed engine=strands rc=1" in r.stdout
    assert st.read_text().strip() == "aborted rc=1 (exit)"
    assert "REP failed" in r.stdout and "FALLBACK" in r.stdout


@pytest.mark.parametrize("initial", ["failed empty round engine=strands rc=1",
                                     "failed some-future-reason",
                                     "done engine=strands engine_rc=1 tests=0 review_route=x verdict=none",
                                     "aborted stalled"])
def test_fin_leaves_terminal_statuses_alone(tmp_path, initial):
    st = tmp_path / "c.r1.status"
    r = _bash(_FIN_STUBS + _fin() + "\nfin 0 exit", st, initial=initial)
    assert "ABNORMAL EXIT" not in r.stdout
    assert st.read_text().strip() == initial


def _derive(tmp_path, status: str):
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    jobs.mkdir(exist_ok=True); tasks.mkdir(exist_ok=True)
    (jobs / "c.r1.status").write_text(status + "\n")
    (jobs / "c.r1.log").write_text("ENGINE EXIT 1\n")
    return derive_card_state("c", str(tasks), str(jobs), set())


def test_kanban_reads_new_statuses(tmp_path):
    # mid-round mark: tests/review still running -> same column as `running` after ENGINE EXIT
    assert _derive(tmp_path, "failed engine=strands rc=1")[0] == "in-review"
    assert _derive(tmp_path, "failed empty round engine=strands rc=1")[0] == "failed_empty_round"
    key, _, n, eng = _derive(tmp_path, "done engine=strands engine_rc=1 tests=0 review_route=x verdict=APPROVE")
    assert (key, n, eng) == ("approved", 1, "strands")


def _fake_runner(cmd):
    P = lambda out, rc=0: type("P", (), {"stdout": out, "returncode": rc})()
    if "boards" in cmd and "list" in cmd:
        return P("software-factory\n")
    if "create" in cmd:
        return P('{"id": "t_01"}')
    if "list" in cmd:
        return P("[]")
    if "cron" in cmd:
        return P("")
    if "pgrep" in cmd:
        return P("", 1)
    return P("ok")


@pytest.mark.parametrize("auto_rec", ["off", "on"])
@pytest.mark.parametrize("engine", ["strands", "hermes", "claude"])
def test_orchestrator_does_not_escalate_mid_round_engine_failure(tmp_path, auto_rec, engine):
    """A round that is still in tests/review after a non-zero engine exit is not `stuck`."""
    from factory.kanban.orchestrator import tick
    tasks, jobs, scripts, learn = (tmp_path / d for d in ("tasks", "jobs", "scripts", "learn"))
    for d in (tasks, jobs, scripts, learn):
        d.mkdir()
    flags = tmp_path / "flags.yaml"
    flags.write_text(f"kanban_orchestrator: true\nauto_stall_recovery: {auto_rec}\nlearning_log: on\n")
    (tasks / "factory-99.md").write_text("# factory-99\n")
    (jobs / "factory-99.r1.status").write_text(f"failed engine={engine} rc=1\n")
    (jobs / "factory-99.r1.log").write_text(f"card=factory-99 engine={engine}\nENGINE START\nENGINE EXIT 1\n")
    reports = []
    tick(tasks_dir=str(tasks), jobs_dir=str(jobs), scripts_dir=str(scripts), flags_path=str(flags),
         state_dir=str(learn), runner=_fake_runner, report_runner=reports.append,
         merge_runner=lambda cmd: reports.append(["MERGE", *cmd]), merged_cards_override=set(),
         agy_probe_fn=lambda: (_ for _ in ()).throw(AssertionError("no fallback probe mid-round")))
    assert not any("needs-action" in c for c in reports), reports
    assert not (tasks / "factory-99.failed").exists()
    assert not list(jobs.glob("factory-99.r2.*"))  # no fallback / recovery round queued
    assert (jobs / "factory-99.r1.status").read_text().strip() == f"failed engine={engine} rc=1"


def test_coder_fallback_ignores_mid_round_mark():
    from factory.runner.coder_fallback import classify_failure
    assert classify_failure("failed engine=claude rc=1") is None
    assert classify_failure("aborted rc=1 (exit)") == "failed rc=1"


# --- fallback chain ----------------------------------------------------------------

def test_fallback_chain_order_strands_claude_agy(tmp_path):
    strands = str(tmp_path / "flags.yaml")
    open(strands, "w").write("engine: strands\n")
    walk, e = [], "hermes"
    while e and len(walk) < 10:
        walk.append(e)
        e = auto_recovery.next_fallback_coder(e, strands)
    assert walk == ["hermes", "strands", "claude"]  # terminates: no automatic claude -> agy hop
    assert auto_recovery.next_fallback_coder("strands", strands) == "claude"
    assert auto_recovery.next_fallback_coder("STRANDS", strands) == "claude"
    assert list(auto_recovery.CODER_FALLBACK_CHAIN)[-2:] == ["hermes", "strands"]


# --- other status readers treat the mid-round mark like `running` -------------------

def test_boot_recover_marks_failed_engine_round_interrupted(tmp_path):
    from tests.test_boot_recover import Env
    e = Env(tmp_path)
    st = e.round("factory-99", 1, status="failed engine=strands rc=1")
    e.run()
    lines = st.read_text().splitlines()
    assert lines[0].startswith("interrupted boot-recover")
    assert lines[1] == "was: failed engine=strands rc=1"
    assert e.relaunches() == [["factory-99", "strands", "1"]]


@pytest.mark.parametrize("status,locked", [("failed engine=strands rc=1", True),
                                           ("failed empty round engine=strands rc=1", False)])
def test_round_locks_hold_during_mid_round_mark(tmp_path, status, locked):
    from factory.memory.dreaming import job as dreaming_job
    (tmp_path / "c.r1.status").write_text(status + "\n")
    reasons = dreaming_job.busy_reasons(runner=_fake_runner, jobs_dir=tmp_path)
    assert any("round lock" in r for r in reasons) is locked
    for sh in ("enable-memory.sh", "enable-dreaming.sh"):
        assert 'running*|started*|"failed engine="*' in (REPO_ROOT / "ops" / "memory" / sh).read_text()
