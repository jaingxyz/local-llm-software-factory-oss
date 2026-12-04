"""Tests: decide() trigger / no-trigger conditions."""
from pathlib import Path

from factory.runner.auto_recovery import (
    _is_auto_recovery_enabled,
    decide,
    RecoveryPlan,
)


def _write_flags_on(tmp_path: Path) -> str:
    p = tmp_path / "factory-flags.yaml"
    p.write_text("auto_stall_recovery: on\nengine: strands\n")
    return str(p)


def test_decide_hermes_aborted_stalled_triggers(tmp_path):
    """hermes + 'aborted stalled' => RecoveryPlan."""
    flags_path = _write_flags_on(tmp_path)
    plan = decide(
        card="card-010", round=2, engine="hermes",
        status="aborted stalled", jobs_dir=str(tmp_path / "jobs"),
        tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
    )
    assert isinstance(plan, RecoveryPlan)
    assert plan.card == "card-010"
    assert plan.prev_round == 2
    assert plan.next_round == 3
    assert plan.engine == "strands"
    assert plan.stall_status == "aborted stalled"


def test_decide_hermes_stalled_triggers(tmp_path):
    """hermes + 'stalled' => RecoveryPlan."""
    flags_path = _write_flags_on(tmp_path)
    plan = decide(
        card="card-011", round=1, engine="hermes",
        status="stalled", jobs_dir=str(tmp_path / "jobs"),
        tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
    )
    assert isinstance(plan, RecoveryPlan)


def test_decide_hermes_watchdog_timeout_triggers(tmp_path):
    """hermes + 'aborted watchdog-timeout' => RecoveryPlan."""
    flags_path = _write_flags_on(tmp_path)
    plan = decide(
        card="card-012", round=3, engine="hermes",
        status="aborted watchdog-timeout",
        jobs_dir=str(tmp_path / "jobs"),
        tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
    )
    assert isinstance(plan, RecoveryPlan)


def test_decide_hermes_aborted_rc_triggers(tmp_path):
    """hermes + 'aborted rc=1' => RecoveryPlan."""
    flags_path = _write_flags_on(tmp_path)
    plan = decide(
        card="card-021", round=2, engine="hermes",
        status="aborted rc=1",
        jobs_dir=str(tmp_path / "jobs"),
        tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
    )
    assert isinstance(plan, RecoveryPlan)


def test_decide_hermes_failed_empty_round_triggers(tmp_path):
    """hermes + 'failed empty round engine=hermes rc=0' => RecoveryPlan."""
    flags_path = _write_flags_on(tmp_path)
    plan = decide(
        card="card-022", round=1, engine="hermes",
        status="failed empty round engine=hermes rc=0",
        jobs_dir=str(tmp_path / "jobs"),
        tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
    )
    assert isinstance(plan, RecoveryPlan)
    assert "failed empty round" in plan.stall_status


def test_decide_hermes_preflight_refused_no_trigger(tmp_path):
    """hermes + 'aborted preflight-refused' => NO trigger."""
    flags_path = _write_flags_on(tmp_path)
    plan = decide(
        card="card-023", round=1, engine="hermes",
        status="aborted preflight-refused",
        jobs_dir=str(tmp_path / "jobs"),
        tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
    )
    assert plan is None


def test_decide_hermes_fail_or_error_no_trigger(tmp_path):
    """hermes + 'fail' or 'error' (non-factory-job statuses) => NO trigger."""
    flags_path = _write_flags_on(tmp_path)
    for st in ("fail", "error", "unknown"):
        plan = decide(
            card="card-024", round=1, engine="hermes",
            status=st, jobs_dir=str(tmp_path / "jobs"),
            tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
        )
        assert plan is None


def test_decide_strands_engine_no_trigger(tmp_path):
    """strands engine => no trigger (only hermes)."""
    flags_path = _write_flags_on(tmp_path)
    plan = decide(
        card="card-015", round=1, engine="strands",
        status="aborted stalled", jobs_dir=str(tmp_path / "jobs"),
        tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
    )
    assert plan is None


def test_decide_ok_status_no_trigger(tmp_path):
    """Status 'ok' or done => no trigger."""
    flags_path = _write_flags_on(tmp_path)
    plan = decide(
        card="card-016", round=1, engine="hermes",
        status="done engine=hermes tests=0", jobs_dir=str(tmp_path / "jobs"),
        tasks_dir=str(tmp_path / "tasks"), flags_path=flags_path,
    )
    assert plan is None


def test_decide_empty_status_no_trigger(tmp_path):
    """Empty or None status => no trigger."""
    flags_path = _write_flags_on(tmp_path)
    assert decide("c", 1, "hermes", "", str(tmp_path), str(tmp_path), flags_path) is None
    assert decide("c", 1, "hermes", None, str(tmp_path), str(tmp_path), flags_path) is None
