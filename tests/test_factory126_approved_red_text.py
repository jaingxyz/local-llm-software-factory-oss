"""factory-126: APPROVE + red tests says "approved, tests red" (and cap reached / not queued),
never "changes requested" or "fix round queued" when no round is queued."""
import json
import os
from pathlib import Path

from factory.kanban.cards import approved_red_tests_rc, derive_card_state
from factory.kanban.orchestrator import tick
from factory.learn.decisions import DecisionStore

TESTS_LOG = (
    "============ short test summary info ============\n"
    + "".join(f"FAILED tests/test_x.py::test_{i} - AssertionError\n" for i in range(7))
    + "FAILED tests/test_x.py::test_0 - AssertionError\n"  # duplicate id counts once
    + "7 failed, 900 passed\n"
)


def _env(tmp_path: Path, card: str, cap: int, rnd: int, status: str, tests_log: str = ""):
    handoffs = tmp_path / "handoffs"
    tasks_dir, jobs_dir = handoffs / "tasks", tmp_path / "jobs"
    scripts_dir, state_dir = tmp_path / "scripts", tmp_path / "learn"
    for d in (tasks_dir, jobs_dir, scripts_dir, state_dir):
        d.mkdir(parents=True)
    (tasks_dir / f"{card}.md").write_text(f"# {card}\nReviewer: claude. Base: main. Round cap: {cap}.\n")
    (jobs_dir / f"{card}.r{rnd}.status").write_text(status + "\n")
    if tests_log:
        (jobs_dir / f"{card}.r{rnd}.tests.log").write_text(tests_log)
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_orchestrator: true\nauto_stall_recovery: true\nlearning_log: on\n")
    return str(tasks_dir), str(jobs_dir), str(scripts_dir), str(flags), str(state_dir)


def _runner():
    board = []

    def run(cmd):
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "create" in cmd:
            board.append({"id": "t_1", "title": cmd[-1] if cmd else "", "status": "blocked"})
            return type("P", (), {"stdout": '{"id": "t_1"}', "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": json.dumps(board), "returncode": 0})()
        return type("P", (), {"stdout": "", "returncode": 1 if "pgrep" in cmd else 0})()
    return run


def _tick(tasks_dir, jobs_dir, scripts_dir, flags, state_dir):
    tick(tasks_dir=tasks_dir, jobs_dir=jobs_dir, scripts_dir=scripts_dir, flags_path=flags,
         state_dir=state_dir, runner=_runner(), report_runner=lambda cmd: None,
         merged_cards_override=set(), changes_requested_timeout_s=0.0)


# --- derive_card_state text -------------------------------------------------

def test_approved_red_under_cap_with_queued_round(tmp_path: Path):
    card = "factory-901"
    tasks_dir, jobs_dir, scripts_dir, _, _ = _env(
        tmp_path, card, cap=4, rnd=2, status="done engine=hermes tests=1 verdict=APPROVE")
    open(os.path.join(scripts_dir, f"fj-{card}-claude-r3.sh"), "w").close()
    st, desc, rn, _ = derive_card_state(card, tasks_dir, jobs_dir, set(), scripts_dir=scripts_dir)
    assert (st, rn) == ("changes-requested", 2)
    assert desc == "approved r2 but tests failed (rc=1); fix round r3 queued"


def test_approved_red_under_cap_queued_by_fix_round_request(tmp_path: Path):
    card = "factory-902"
    tasks_dir, jobs_dir, _, _, _ = _env(
        tmp_path, card, cap=4, rnd=2, status="done engine=hermes tests=1 verdict=APPROVE")
    req = tmp_path / "handoffs" / "requests"
    req.mkdir()
    (req / "x.yaml").write_text(f"id: x\naction: fix_round\ncard: {card}\nround: 3\nengine: claude\n")
    st, desc, _, _ = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert st == "changes-requested"
    assert desc.endswith("fix round r3 queued")


def test_approved_red_under_cap_not_queued(tmp_path: Path):
    card = "factory-903"
    tasks_dir, jobs_dir, _, _, _ = _env(
        tmp_path, card, cap=4, rnd=2, status="done engine=hermes tests=1 verdict=APPROVE")
    req = tmp_path / "handoffs" / "requests"
    req.mkdir()  # a request for another card / round does not count
    (req / "y.yaml").write_text(f"id: y\naction: fix_round\ncard: {card}-b\nround: 3\n")
    (req / "z.yaml").write_text(f"id: z\naction: fix_round\ncard: {card}\nround: 30\n")
    st, desc, _, _ = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert st == "changes-requested"  # state machine unchanged
    assert "queued" in desc and "fix round r3 queued" not in desc
    assert desc == "approved r2 but tests failed (rc=1); r3 not queued; branch not pushed"


def test_approved_red_at_cap(tmp_path: Path):
    card = "factory-904"
    tasks_dir, jobs_dir, _, _, _ = _env(
        tmp_path, card, cap=3, rnd=3, status="done engine=claude tests=1 guest=skip verdict=APPROVE")
    st, desc, rn, eng = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert (st, rn, eng) == ("changes-requested", 3, "claude")
    assert desc == "approved r3 but tests failed (rc=1); r4 not queued (Round cap 3 reached); branch not pushed"


def test_approved_red_tests_rc_helper(tmp_path: Path):
    card = "factory-905"
    _, jobs_dir, _, _, _ = _env(tmp_path, card, cap=3, rnd=1, status="done engine=claude tests=2 verdict=APPROVE")
    assert approved_red_tests_rc(card, jobs_dir, 1) == 2
    for st in ("done engine=claude tests=0 verdict=APPROVE",
               "done engine=claude tests=1 verdict=CHANGES_REQUESTED",
               "done engine=claude tests=1 local_verdict=APPROVE verdict=CHANGES",
               "running engine=claude"):
        Path(jobs_dir, f"{card}.r1.status").write_text(st + "\n")
        assert approved_red_tests_rc(card, jobs_dir, 1) is None, st


# --- orchestrator .failed text -------------------------------------------------

def test_failed_marker_approved_red_at_cap(tmp_path: Path):
    card = "factory-906"
    env = _env(tmp_path, card, cap=3, rnd=3,
               status="done engine=claude tests=1 verdict=APPROVE", tests_log=TESTS_LOG)
    tasks_dir, _, _, flags, state_dir = env
    _tick(*env)
    failed = Path(tasks_dir, f"{card}.failed").read_text().strip()
    assert failed == (
        "stuck: approved r3 but tests failed (rc=1); r4 not queued (Round cap 3 reached); "
        "branch not pushed; 7 failed test(s): tests/test_x.py::test_0, tests/test_x.py::test_1, "
        "tests/test_x.py::test_2, tests/test_x.py::test_3, tests/test_x.py::test_4, ..."
    )
    assert "changes requested" not in failed
    rows = [r for r in DecisionStore(flags_path=flags, state_dir=state_dir).read_all()
            if r.get("action") == "escalation"]
    assert len(rows) == 1 and rows[0]["reason"].startswith("approved r3 but tests failed")


def test_failed_marker_approved_red_no_tests_log(tmp_path: Path):
    card = "factory-907"
    env = _env(tmp_path, card, cap=3, rnd=3, status="done engine=claude tests=1 verdict=APPROVE")
    _tick(*env)
    failed = Path(env[0], f"{card}.failed").read_text().strip()
    assert failed == "stuck: approved r3 but tests failed (rc=1); r4 not queued (Round cap 3 reached); branch not pushed"


def test_failed_marker_real_changes_verdict_unchanged(tmp_path: Path):
    card = "factory-908"
    env = _env(tmp_path, card, cap=3, rnd=2,
               status="done engine=hermes tests=1 verdict=CHANGES_REQUESTED", tests_log=TESTS_LOG)
    _tick(*env)
    failed = Path(env[0], f"{card}.failed").read_text().strip()
    assert failed == "stuck: changes requested r2 (engine=hermes) timed out with no next round queued"


def test_approved_red_tests_rc_falls_back_to_round_log(tmp_path: Path):
    card = "factory-909"
    _, jobs_dir, _, _, _ = _env(tmp_path, card, cap=3, rnd=1, status="done engine=claude verdict=APPROVE")
    assert approved_red_tests_rc(card, jobs_dir, 1) is None  # no tests= and no log
    Path(jobs_dir, f"{card}.r1.log").write_text("ENGINE EXIT 0\nTESTS rc=1\n")
    assert approved_red_tests_rc(card, jobs_dir, 1) == 1
    Path(jobs_dir, f"{card}.r1.log").write_text("TESTS rc=0\n")
    assert approved_red_tests_rc(card, jobs_dir, 1) is None


def test_board_text_lists_failed_ids_when_not_queued(tmp_path: Path):
    card = "factory-910"
    tasks_dir, jobs_dir, _, _, _ = _env(
        tmp_path, card, cap=3, rnd=3, status="done engine=claude tests=1 verdict=APPROVE", tests_log=TESTS_LOG)
    _, desc, _, _ = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert desc.startswith(
        "approved r3 but tests failed (rc=1); r4 not queued (Round cap 3 reached); branch not pushed")
    assert "7 failed test(s): tests/test_x.py::test_0" in desc
