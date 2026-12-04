"""Tests for factory-49: self_tuning: on apply path (bounds, audit, rollback, job wiring).

conftest sets HERMES_HOME=<tmp>/hermes, so all state lands under tmp.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from factory.flags import self_tuning_mode
from factory.selftune import apply as ap
from factory.selftune import shadow
from factory.selftune.apply import (
    MIN_CAP,
    UnsafeRecommendation,
    applied_path,
    apply_recommendations,
    read_applied,
    audit_path,
    cap_floor,
    effective_caps,
    rollback_to_shadow,
    run_selftune_apply,
    validate_recommendations,
)
from factory.selftune.paths import digest_path, shadow_path
from factory.selftune.shadow import main, run_selftune_shadow
from factory.selftune.tuner import EngineRecommendation, learn

from tests.test_selftune_shadow import REPO, _flags, _run_job_hooks, _seed_telemetry, _shadow_rows

BASE = {"strands": 16384}  # cap_floor = 8192 (MIN_FRACTION)


def _rec(engine="strands", cap=13500, src="learned", n=6):
    return EngineRecommendation(engine=engine, cap=cap, why="test", n=n, cap_source=src)


def _audit():
    p = audit_path()
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []


# ==============================================================================
# Validation bounds
# ==============================================================================


def test_validate_within_bounds():
    assert validate_recommendations([_rec(cap=13500)], BASE) == {"strands": 13500}
    assert validate_recommendations([_rec(cap=8192)], BASE) == {"strands": 8192}
    assert validate_recommendations([_rec(cap=16384)], BASE) == {"strands": 16384}
    # Below half the static cap (but >= MIN_CAP): clamped up to cap_floor, not applied as-is.
    assert cap_floor(16384) == 8192 and cap_floor(1500) == MIN_CAP
    assert validate_recommendations([_rec(cap=MIN_CAP)], BASE) == {"strands": 8192}
    assert validate_recommendations([_rec(cap=8191)], BASE) == {"strands": 8192}


@pytest.mark.parametrize("cap", [MIN_CAP - 1, 0, -5, 16385, 65536, 10**9, "13500", 13500.0, True, None])
def test_validate_refuses_unsafe(cap):
    with pytest.raises(UnsafeRecommendation):
        validate_recommendations([_rec(cap=cap)], BASE)


def test_validate_skips_non_applicable():
    recs = [_rec(src="static", cap=65536), _rec("hermes", cap=9000),
            _rec("claude", cap=None, src="none")]
    assert validate_recommendations(recs, BASE) == {}
    # Static cap disabled (STRANDS_TOKEN_CAP<=0): never impose one.
    assert validate_recommendations([_rec(cap=13500)], {}) == {}


# ==============================================================================
# Apply / refuse / rollback
# ==============================================================================


def test_apply_writes_state_and_audit():
    res = apply_recommendations([_rec(cap=13500), _rec("hermes", cap=9000)], BASE,
                                card="c", engine="strands")
    assert res.applied and res.caps == {"strands": 13500} and not res.rolled_back
    state = json.loads(applied_path().read_text())
    assert state["caps"] == {"strands": 13500} and state["baseline"] == {"strands": 16384}
    (row,) = _audit()
    assert row["action"] == "apply" and row["caps"] == {"strands": 13500}
    assert row["previous"] == {} and row["card"] == "c"


def test_unsafe_refuses_whole_batch_and_rolls_back():
    apply_recommendations([_rec(cap=13500)], BASE, card="c", engine="strands")
    res = apply_recommendations([_rec(cap=500)], BASE, card="c2", engine="strands")
    assert not res.applied and res.rolled_back and "floor" in res.error
    assert not applied_path().exists()  # static caps again
    rows = _audit()
    assert [r["action"] for r in rows] == ["apply", "rollback"]
    assert rows[1]["removed"] is True and rows[1]["previous"] == {"strands": 13500}
    assert rows[1]["reason"].startswith("refused:")


def test_no_learned_cap_drops_stale_state():
    apply_recommendations([_rec(cap=13500)], BASE, card="c", engine="strands")
    res = apply_recommendations([_rec(src="static", cap=65536)], BASE, card="c", engine="strands")
    assert res.rolled_back and not applied_path().exists()


def test_manual_rollback_cli(capsys):
    apply_recommendations([_rec(cap=13500)], BASE, card="c", engine="strands")
    assert main(["rollback"]) == 0
    assert "removed applied caps" in capsys.readouterr().out
    assert not applied_path().exists()
    assert _audit()[-1]["action"] == "rollback" and _audit()[-1]["reason"] == "manual"
    assert rollback_to_shadow() is False  # idempotent


def test_run_apply_error_rolls_back(tmp_path, monkeypatch):
    apply_recommendations([_rec(cap=13500)], BASE, card="c", engine="strands")

    def boom(*a, **k):
        raise RuntimeError("bad telemetry")

    monkeypatch.setattr(ap, "read_rows", boom)
    res = run_selftune_apply("c", "strands", flags_path=_flags(tmp_path, "on"), baseline=BASE)
    assert res.rolled_back and "bad telemetry" in res.error
    assert not applied_path().exists()


def test_write_error_reported_as_error_not_refused(tmp_path, monkeypatch, capsys):
    """Only an unsafe value is a "refusal"; a state-write failure prints "error"."""
    monkeypatch.delenv("STRANDS_TOKEN_CAP", raising=False)
    _seed_telemetry()

    def nowrite(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ap, "_write_applied", nowrite)
    res = apply_recommendations([_rec(cap=13500)], BASE, card="c", engine="strands")
    assert res.rolled_back and res.error and not res.refused
    assert main(["--card", "c", "--engine", "strands", "--flags-path", _flags(tmp_path, "on")]) == 0
    err = capsys.readouterr().err
    assert "SELFTUNE APPLY error (disk full)" in err and "refused" not in err


# ==============================================================================
# No ratchet: an applied cap censors later telemetry; the cap must level off
# ==============================================================================


def _capped_rows(cap, n=20):
    """Approved strands rounds run under *cap*: TokenCapHook trims, so peaks <= cap."""
    return [{"v": 1, "card": "c", "round": i, "engine": "strands",
             "prompt_tokens_peak": cap - (i % 5) * 100, "status": "done",
             "verdict": "APPROVE", "duration_s": 30.0} for i in range(n)]


def test_cap_levels_off_over_apply_relearn_cycles():
    """apply -> capped telemetry -> re-learn, many times: the cap never drifts down."""
    base = {"strands": 65536}
    first = learn(_capped_rows(60000), base)  # uncapped-era data: p90*0.9 ~ 54000
    res = apply_recommendations(first, base, card="c", engine="strands")
    cap0 = res.caps["strands"]
    assert cap_floor(65536) <= cap0 < 65536
    seen = [cap0]
    for _ in range(25):
        cur = read_applied()["caps"]["strands"]
        recs = learn(_capped_rows(cur), base)  # censored at cur: would learn ~0.9*cur
        assert next(r for r in recs if r.engine == "strands").cap < cur
        res = apply_recommendations(recs, base, card="c", engine="strands")
        assert res.applied and not res.rolled_back
        seen.append(res.caps["strands"])
    assert seen == [cap0] * len(seen)  # held, not ratcheted toward MIN_CAP
    assert [r["action"] for r in _audit()] == ["apply"]  # unchanged rounds: no audit spam


def test_held_cap_can_rise_and_floor_bounds_first_apply():
    base = {"strands": 65536}
    apply_recommendations([_rec(cap=40000)], base, card="c", engine="strands")
    res = apply_recommendations([_rec(cap=30000)], base, card="c", engine="strands")
    assert res.caps == {"strands": 40000}  # lower learned cap held off
    res = apply_recommendations([_rec(cap=50000)], base, card="c", engine="strands")
    assert res.caps == {"strands": 50000}  # rising back toward static is allowed
    rows = _audit()
    assert [r["caps"] for r in rows] == [{"strands": 40000}, {"strands": 50000}]
    rollback_to_shadow()
    # Even from scratch a tiny learned cap is clamped to half the static cap.
    res = apply_recommendations([_rec(cap=2000)], base, card="c", engine="strands")
    assert res.caps == {"strands": 32768}


def test_held_cap_not_kept_when_baseline_lowered():
    apply_recommendations([_rec(cap=40000)], {"strands": 65536}, card="c", engine="strands")
    res = apply_recommendations([_rec(cap=12000)], BASE, card="c", engine="strands")
    assert res.caps == {"strands": 12000}  # 40000 > new static 16384: not held


# ==============================================================================
# effective_caps: only when the flag is on now (instant rollback)
# ==============================================================================


def test_effective_caps_gated_on_flag(tmp_path):
    apply_recommendations([_rec(cap=13500)], BASE, card="c", engine="strands")
    assert effective_caps(_flags(tmp_path, "on"), baseline=BASE) == {"strands": 13500}
    for mode in ("shadow", "off"):
        assert effective_caps(_flags(tmp_path, mode, name=mode), baseline=BASE) == {}


def test_effective_caps_revalidates_stored_state(tmp_path):
    applied_path().parent.mkdir(parents=True, exist_ok=True)
    applied_path().write_text(json.dumps({"caps": {"strands": 999999, "hermes": 4096}}))
    assert effective_caps(_flags(tmp_path, "on"), baseline=BASE) == {}
    applied_path().write_text("not json")
    assert effective_caps(_flags(tmp_path, "on"), baseline=BASE) == {}


def test_caps_cli(tmp_path, capsys):
    on, sh = _flags(tmp_path, "on"), _flags(tmp_path, "shadow", name="sh")
    # The CLI re-validates against the real static cap (65536 by default).
    apply_recommendations([_rec(cap=40000)], {"strands": 65536},
                          card="c", engine="strands")
    assert main(["caps", "--engine", "strands", "--flags-path", on]) == 0
    assert capsys.readouterr().out.strip() == "STRANDS_TOKEN_CAP=40000"
    for argv in (["caps", "--engine", "strands", "--flags-path", sh],
                 ["caps", "--engine", "hermes", "--flags-path", on]):
        assert main(argv) == 0
        assert capsys.readouterr().out == ""


# ==============================================================================
# Shadow unchanged; on records + applies
# ==============================================================================


def test_shadow_never_applies(tmp_path, monkeypatch):
    _seed_telemetry()

    def boom(*a, **k):
        raise AssertionError("apply must not run in shadow")

    monkeypatch.setattr(ap, "apply_recommendations", boom)
    recs = run_selftune_shadow("c", "strands", flags_path=_flags(tmp_path, "shadow"))
    assert recs
    (row,) = _shadow_rows()
    assert row["mode"] == "shadow" and "tuned_caps" not in row
    assert "Shadow only" in digest_path().read_text()
    assert not applied_path().exists() and not audit_path().exists()
    assert run_selftune_apply("c", "strands", flags_path=_flags(tmp_path, "shadow")).applied is False
    assert not applied_path().exists() and not audit_path().exists()


def test_on_applies_learned_cap(tmp_path, monkeypatch):
    monkeypatch.delenv("STRANDS_TOKEN_CAP", raising=False)
    _seed_telemetry()
    flags = _flags(tmp_path, "on")
    recs = run_selftune_shadow("c", "strands", flags_path=flags)
    learned = next(r for r in recs if r.engine == "strands")
    assert learned.cap_source == "learned" and MIN_CAP <= learned.cap <= 65536
    tuned = max(learned.cap, cap_floor(65536))
    (row,) = _shadow_rows()
    assert row["mode"] == "on" and row["tuned_caps"] == {"strands": tuned}
    assert f"strands={tuned}" in digest_path().read_text()
    assert effective_caps(flags) == {"strands": tuned}
    assert _audit()[-1]["action"] == "apply"


def test_on_refuses_unsafe_learned_cap(tmp_path, monkeypatch, capsys):
    """A learned cap above the static cap (apply may only tighten) is refused."""
    monkeypatch.setenv("STRANDS_TOKEN_CAP", "4096")
    _seed_telemetry()
    flags = _flags(tmp_path, "on")
    assert main(["--card", "c", "--engine", "strands", "--flags-path", flags]) == 0
    assert "SELFTUNE APPLY refused" in capsys.readouterr().err
    assert not applied_path().exists() and effective_caps(flags) == {}
    (row,) = _shadow_rows()
    assert row["tuned_caps"] == {}
    assert _audit()[-1]["action"] == "rollback"


def test_committed_flag_not_on():
    p = REPO / "config" / "factory-flags.yaml"
    assert yaml.safe_load(p.read_text())["self_tuning"] != "on"
    assert self_tuning_mode(path=str(p)) != "on"


# ==============================================================================
# Job wiring
# ==============================================================================


def test_job_on_exports_tuned_cap(tmp_path):
    res, wt, hh = _run_job_hooks(tmp_path, "on")
    assert res.returncode == 0, res.stderr
    state = json.loads((hh / "state" / "self-tuning-applied.json").read_text())
    cap = state["caps"]["strands"]
    assert f"SELFTUNE APPLY engine=strands STRANDS_TOKEN_CAP={cap}" in res.stdout
    assert f"CAP={cap}" in res.stdout
    assert "ENGINE START engine=strands" in res.stdout
    assert not list(wt.glob("state/self-tuning*"))


def test_job_caps_line_after_selftune_before_engine():
    sh = (REPO / "ops" / "hermes" / "factory-job.sh").read_text()
    i = sh.index('$PY -m factory.selftune --card')
    j = sh.index('$PY -m factory.selftune caps')
    assert i < j < sh.index("ENGINE START engine=$engine")
    line = next(l for l in sh.splitlines() if "factory.selftune caps" in l)
    assert '|| stc=""' in line and "STRANDS_TOKEN_CAP=[0-9]*" in line


@pytest.mark.parametrize("out,exported", [
    ("STRANDS_TOKEN_CAP=40000", "40000"),
    ("STRANDS_TOKEN_CAP=40000\nSTRAY", "unset"),
    ("STRANDS_TOKEN_CAP=40000x", "unset"),
    ("STRANDS_TOKEN_CAP=", "unset"),
    ("STRANDS_TOKEN_CAP=4 0", "unset"),
    ("", "unset"),
])
def test_job_caps_guard_exports_only_digits(tmp_path, out, exported):
    """The job-script case guard exports the cap only when the value is all digits."""
    line = next(l for l in (REPO / "ops" / "hermes" / "factory-job.sh").read_text().splitlines()
                if "factory.selftune caps" in l)
    fake = tmp_path / "py.sh"
    fake.write_text("#!/bin/bash\nprintf '%b' \"$FAKE_OUT\"\n")
    fake.chmod(0o755)
    script = f'PY="{fake}"; engine=strands; WT=/x\n{line}\necho "CAP=${{STRANDS_TOKEN_CAP:-unset}}"\n'
    res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                         env={"PATH": os.environ.get("PATH", ""), "FAKE_OUT": out})
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip().splitlines()[-1] == f"CAP={exported}"
