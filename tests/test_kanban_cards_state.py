"""Tests: Card state derivation and column mapping."""
import os
from pathlib import Path

from factory.kanban.cards import (
    derive_card_state,
    map_card_state_to_column,
)


def _setup_env(tmp_path: Path):
    tasks_dir = str(tmp_path / "tasks")
    jobs_dir = str(tmp_path / "jobs")
    os.makedirs(tasks_dir, exist_ok=True)
    os.makedirs(jobs_dir, exist_ok=True)
    return tasks_dir, jobs_dir


def test_derive_state_queued_and_held(tmp_path: Path):
    tasks_dir, jobs_dir = _setup_env(tmp_path)
    card = "factory-01"

    # Queued (no rounds)
    st, desc, rn, _ = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert st == "queued"
    assert rn == 0

    # Held via .hold
    open(os.path.join(tasks_dir, f"{card}.hold"), "w").close()
    st, desc, rn, _ = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert st == "held"
    assert map_card_state_to_column(st) == "scheduled"


def test_derive_state_running_and_review(tmp_path: Path):
    tasks_dir, jobs_dir = _setup_env(tmp_path)
    card = "factory-02"

    # Round 1 running (building)
    status_file = os.path.join(jobs_dir, f"{card}.r1.status")
    with open(status_file, "w") as f:
        f.write("running\nengine=strands\n")

    st, _, rn, eng = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert st == "building"
    assert rn == 1
    assert eng == "strands"
    assert map_card_state_to_column(st) == "running"

    # In-review once tests run
    log_file = os.path.join(jobs_dir, f"{card}.r1.log")
    with open(log_file, "w") as f:
        f.write("some log\nTESTS rc=0\n")

    st, _, rn, _ = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert st == "in-review"
    assert map_card_state_to_column(st) == "review"


def test_derive_state_approved_and_merged(tmp_path: Path):
    tasks_dir, jobs_dir = _setup_env(tmp_path)
    card = "factory-03"

    # Verdict APPROVE with tests=0 => approved
    status_file = os.path.join(jobs_dir, f"{card}.r1.status")
    with open(status_file, "w") as f:
        f.write("done engine=hermes tests=0 verdict=APPROVE\n")

    st, _, _, _ = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert st == "approved"
    assert map_card_state_to_column(st) == "review"

    # Verdict APPROVE with tests=1 => changes-requested (cannot merge)
    with open(status_file, "w") as f:
        f.write("done engine=hermes tests=1 verdict=APPROVE\n")

    st, _, _, _ = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert st == "changes-requested"
    assert map_card_state_to_column(st) == "review"

    # Status done with verdict=none at r1 => changes-requested (fix round queued)
    with open(status_file, "w") as f:
        f.write("done engine=hermes tests=1 verdict=none\n")

    st, _, _, _ = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert st == "changes-requested"
    assert map_card_state_to_column(st) == "review"

    # Status done with verdict=none at r4 => stuck (no more auto rounds)
    r4_status = os.path.join(jobs_dir, f"{card}.r4.status")
    with open(r4_status, "w") as f:
        f.write("done engine=hermes tests=1 verdict=none\n")

    st, _, rn, _ = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert st == "stuck"
    assert rn == 4
    assert map_card_state_to_column(st) == "blocked"
    os.remove(r4_status)

    # Merged into main
    st, _, _, _ = derive_card_state(card, tasks_dir, jobs_dir, {card})
    assert st == "merged"
    assert map_card_state_to_column(st) == "done"


def test_derive_state_failed_empty_round_and_stuck(tmp_path: Path):
    tasks_dir, jobs_dir = _setup_env(tmp_path)
    card = "factory-04"

    status_file = os.path.join(jobs_dir, f"{card}.r1.status")
    with open(status_file, "w") as f:
        f.write("failed empty round engine=strands rc=0\n")

    st, _, _, eng = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert st == "failed_empty_round"
    assert eng == "strands"
    assert map_card_state_to_column(st) == "blocked"


def test_derive_state_new_round_after_failed_marker(tmp_path: Path):
    tasks_dir, jobs_dir = _setup_env(tmp_path)
    card = "factory-05"

    # r1 failed and wrote .failed marker
    with open(os.path.join(tasks_dir, f"{card}.failed"), "w") as f:
        f.write("stuck\n")
    with open(os.path.join(jobs_dir, f"{card}.r1.status"), "w") as f:
        f.write("aborted stalled engine=hermes\n")

    # r2 is launched and running: card state must be building, not blocked
    with open(os.path.join(jobs_dir, f"{card}.r2.status"), "w") as f:
        f.write("running\nengine=strands\n")

    st, _, rn, eng = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert st == "building"
    assert rn == 2
    assert eng == "strands"

    # r2 finishes with APPROVE: card state is approved, ready for merge
    with open(os.path.join(jobs_dir, f"{card}.r2.status"), "w") as f:
        f.write("done engine=strands tests=0 verdict=APPROVE\n")

    st, _, rn, eng = derive_card_state(card, tasks_dir, jobs_dir, set())
    assert st == "approved"
    assert rn == 2
