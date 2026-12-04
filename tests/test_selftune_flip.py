"""Tests for factory-68: self_tuning shadow -> on flip, rollback and auto-rollback.

conftest sets HERMES_HOME=<tmp>/hermes, so all state, backups and reports land under tmp.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from factory.flags import self_tuning_mode
from factory.selftune import apply as ap
from factory.selftune import flip as fl
from factory.selftune import shadow
from factory.selftune.paths import hermes_home, shadow_path

from tests.test_selftune_shadow import JOB_SH, REPO, _flags, _rows, _seed_telemetry


REAL_FLAGS = REPO / "config" / "factory-flags.yaml"


@pytest.fixture(autouse=True)
def _static_cap(monkeypatch):
    monkeypatch.delenv("STRANDS_TOKEN_CAP", raising=False)  # 65536 default


def _telemetry(n_extra: int = 3):
    """_rows() (6 approved strands peaks -> learned cap) padded to >= MIN_TELEMETRY_ROWS."""
    rows = _rows() + [{"v": 1, "card": "c", "round": 20 + i, "engine": "claude",
                       "status": "done", "verdict": "APPROVE"} for i in range(n_extra)]
    _seed_telemetry(rows)
    return rows


def _seed_shadow(n: int = fl.MIN_SHADOW_ROWS) -> None:
    p = shadow_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps({"ts": 1.0 + i, "card": "c", "applied_engine": "strands",
                                     "mode": "shadow", "recommendations": []}) + "\n"
                         for i in range(n)))


def _ready(tmp_path, mode: str = "shadow", extra: str = "") -> str:
    _telemetry()
    _seed_shadow()
    return _flags(tmp_path, mode, extra=extra)


def _reports(action: str = "") -> list:
    d = hermes_home() / "handoffs" / "reports"
    return sorted(d.glob(f"*-factory-68-selftune-{action}*.md")) if d.exists() else []


def _check(crit, name):
    return next(ok for n, ok, _ in crit.checks if n == name)


# ==============================================================================
# exit criteria
# ==============================================================================


def test_exit_criteria_pass_when_all_met(tmp_path):
    crit = fl.exit_criteria(_ready(tmp_path), 0)
    assert crit.ok, crit.failed
    assert crit.caps == {"strands": 32768}  # learned 13500 clamped up to half the static cap
    assert fl.exit_criteria_pass(_flags(tmp_path, "shadow"), 0) is True


@pytest.mark.parametrize("mode", ["on", "off"])
def test_exit_criteria_require_shadow(tmp_path, mode):
    crit = fl.exit_criteria(_ready(tmp_path, mode), 0)
    assert not crit.ok and not _check(crit, "flag is shadow")


def test_exit_criteria_missing_flags_file(tmp_path):
    _ready(tmp_path)
    crit = fl.exit_criteria(str(tmp_path / "nope.yaml"), 0)
    assert not crit.ok and not _check(crit, "flag is shadow")


def test_exit_criteria_require_tests(tmp_path):
    flags = _ready(tmp_path)
    for rc in (None, 1, 2):
        crit = fl.exit_criteria(flags, rc)
        assert crit.ok is False
        assert crit.failed == [f"self-tuning tests pass: {'not run' if rc is None else f'rc={rc}'}"]


def test_exit_criteria_require_shadow_rows(tmp_path):
    flags = _ready(tmp_path)
    _seed_shadow(fl.MIN_SHADOW_ROWS - 1)
    crit = fl.exit_criteria(flags, 0)
    assert not crit.ok and not _check(crit, "shadow rows")


def test_exit_criteria_require_telemetry_rows(tmp_path):
    flags = _ready(tmp_path)
    _seed_telemetry(_rows()[:6] + [{"engine": "claude", "verdict": "APPROVE"}])  # 7 rows, cap learnable
    crit = fl.exit_criteria(flags, 0)
    assert not crit.ok and not _check(crit, "telemetry rows") and _check(crit, "safe learned cap")


def test_exit_criteria_fail_with_only_static_caps(tmp_path):
    flags = _ready(tmp_path)
    # Mirrors the real data on 2026-11-20: 2 approved strands peaks (tuner needs 5).
    rows = [{"engine": "strands", "prompt_tokens_peak": 20000, "verdict": "APPROVE"}] * 2
    rows += [{"engine": "strands", "prompt_tokens_peak": 20000, "verdict": "CHANGES REQUESTED"}] * 20
    _seed_telemetry(rows)
    crit = fl.exit_criteria(flags, 0)
    assert not crit.ok and not _check(crit, "safe learned cap")
    assert "no learned cap yet" in " ".join(crit.failed)
    assert "need 5" in " ".join(crit.failed)


def test_exit_criteria_refuse_unsafe_learned_cap(tmp_path, monkeypatch):
    flags = _ready(tmp_path)
    bad = [shadow.EngineRecommendation("strands", 0, "degenerate", 6, "learned")]
    monkeypatch.setattr(fl, "learn", lambda rows, base: bad)
    crit = fl.exit_criteria(flags, 0)
    assert not crit.ok
    assert "refused by validate_recommendations" in " ".join(crit.failed)


def test_exit_criteria_ignore_learned_cap_for_uncapped_engine(tmp_path, monkeypatch):
    flags = _ready(tmp_path)
    recs = [shadow.EngineRecommendation("claude", 9000, "x", 6, "learned")]
    monkeypatch.setattr(fl, "learn", lambda rows, base: recs)
    crit = fl.exit_criteria(flags, 0)
    assert not crit.ok and crit.caps == {}


def test_exit_criteria_marker_blocks_unless_cleared(tmp_path):
    flags = _ready(tmp_path)
    fl.write_marker("earlier auto-rollback")
    assert not _check(fl.exit_criteria(flags, 0), "no rollback marker")
    assert fl.exit_criteria(flags, 0, allow_marker=True).ok


# ==============================================================================
# set_mode / backup
# ==============================================================================


def test_set_mode_keeps_comment_and_other_lines(tmp_path):
    p = tmp_path / "f.yaml"
    p.write_text("a: on\nself_tuning: shadow          # 43h4 off|shadow|on  rollback = set shadow\nb: off\n")
    assert fl.set_mode(str(p), "on")
    assert p.read_text() == "a: on\nself_tuning: on          # 43h4 off|shadow|on  rollback = set shadow\nb: off\n"
    assert self_tuning_mode(path=str(p)) == "on"
    assert fl.set_mode(str(p), "shadow")
    assert "self_tuning: shadow          # 43h4" in p.read_text()


def test_set_mode_real_flags_file_only_touches_value(tmp_path):
    p = tmp_path / "factory-flags.yaml"
    orig = REAL_FLAGS.read_text()
    p.write_text(orig)
    assert fl.set_mode(str(p), "on")
    a, b = orig.splitlines(), p.read_text().splitlines()
    diff = [(x, y) for x, y in zip(a, b) if x != y]
    assert len(a) == len(b) and len(diff) == 1
    old, new = diff[0]
    assert old.replace("self_tuning: shadow", "self_tuning: on", 1) == new
    assert "rollback = set shadow" in new  # 43h4 comment kept


def test_set_mode_appends_missing_and_rejects_bad_mode(tmp_path):
    p = tmp_path / "f.yaml"
    p.write_text("a: on")
    assert fl.set_mode(str(p), "on") and p.read_text() == "a: on\nself_tuning: on\n"
    assert fl.set_mode(str(p), "bogus") is False
    assert fl.set_mode(str(tmp_path / "missing.yaml"), "on") is False


def test_backup_goes_to_hermes_backups_and_never_overwrites(tmp_path):
    flags = _flags(tmp_path, "shadow")
    b1, b2 = fl.backup_flags(flags), fl.backup_flags(flags)
    assert b1 and b2 and b1 != b2
    assert b1.parent == hermes_home() / "backups"
    assert b1.read_text() == b2.read_text() == Path(flags).read_text()
    assert not list(Path(flags).parent.glob("*.bak*"))  # nothing beside the repo file (factory-78 hook)
    assert fl.backup_flags(str(tmp_path / "missing.yaml")) is None


# ==============================================================================
# flip
# ==============================================================================


def test_flip_succeeds_and_backs_up(tmp_path):
    flags = _ready(tmp_path)
    rc, rp, msg = fl.do_flip(flags, 0)
    assert rc == fl.RC_OK, msg
    assert self_tuning_mode(path=flags) == "on"
    bk = list((hermes_home() / "backups").glob("factory-flags.yaml.bak-*"))
    assert len(bk) == 1 and "self_tuning: shadow" in bk[0].read_text()
    text = rp.read_text()
    assert text.startswith("# factory-68: self_tuning flip - flipped shadow -> on")
    assert "strands=32768" in text and "[x] safe learned cap" in text


def test_flip_refused_changes_nothing(tmp_path):
    flags = _ready(tmp_path)
    before = Path(flags).read_text()
    rc, rp, msg = fl.do_flip(flags, 1)
    assert rc == fl.RC_REFUSED and "self-tuning tests pass" in msg
    assert Path(flags).read_text() == before
    assert not (hermes_home() / "backups").exists()
    assert rp.read_text().startswith("# factory-68: self_tuning flip - refused")


def test_reflip_when_on_is_refused_without_new_backup(tmp_path):
    flags = _ready(tmp_path)
    assert fl.do_flip(flags, 0)[0] == fl.RC_OK
    rc, _, msg = fl.do_flip(flags, 0)
    assert rc == fl.RC_REFUSED and "self_tuning=on" in msg
    assert len(list((hermes_home() / "backups").glob("*"))) == 1


def test_flip_clear_marker(tmp_path):
    flags = _ready(tmp_path)
    fl.write_marker("x")
    assert fl.do_flip(flags, 0)[0] == fl.RC_REFUSED
    assert fl.do_flip(flags, 0, clear=True)[0] == fl.RC_OK
    assert not ap.is_disabled()


# ==============================================================================
# rollback + marker honoured by the apply path
# ==============================================================================


def _go_live(tmp_path):
    flags = _ready(tmp_path)
    assert fl.do_flip(flags, 0)[0] == fl.RC_OK
    res = ap.run_selftune_apply("c", "strands", flags_path=flags)
    assert res.applied and res.caps == {"strands": 32768}
    assert ap.effective_caps(flags_path=flags) == {"strands": 32768}
    return flags


def test_manual_rollback(tmp_path):
    flags = _go_live(tmp_path)
    ok, rp = fl.rollback("manual", flags_path=flags)
    assert ok
    assert self_tuning_mode(path=flags) == "shadow"
    assert ap.is_disabled() and not ap.applied_path().exists()
    assert ap.effective_caps(flags_path=flags) == {}
    assert rp.read_text().startswith("# factory-68: self_tuning rollback - done")


def test_rollback_to_off(tmp_path):
    flags = _go_live(tmp_path)
    assert fl.rollback("manual", flags_path=flags, to="off")[0]
    assert self_tuning_mode(path=flags) == "off"


def test_marker_overrides_flag_on(tmp_path):
    flags = _go_live(tmp_path)
    fl.write_marker("auto")
    assert self_tuning_mode(path=flags) == "on"
    assert ap.effective_mode(flags) == "shadow"
    assert ap.effective_caps(flags_path=flags) == {}
    res = ap.run_selftune_apply("c", "strands", flags_path=flags)
    assert res.mode == "shadow" and not res.applied
    shadow.run_selftune_shadow("c", "strands", flags_path=flags)
    last = json.loads(shadow_path().read_text().splitlines()[-1])
    assert last["mode"] == "shadow" and "tuned_caps" not in last


# ==============================================================================
# health / auto-rollback
# ==============================================================================


@pytest.mark.parametrize("status,erc", [("failed engine=strands rc=137", 137),
                                        ("aborted rc=1 (exit)", None),
                                        ("failed empty round engine=strands rc=0", 0),
                                        ("done", 3)])
def test_health_auto_rollback_on_failed_round(tmp_path, status, erc):
    flags = _go_live(tmp_path)
    rc, msg = fl.health("card-x", "strands", round_=2, status=status, engine_rc=erc, flags_path=flags)
    assert rc == fl.RC_ROLLED_BACK, msg
    assert ap.is_disabled() and not ap.applied_path().exists()
    assert ap.effective_caps(flags_path=flags) == {}
    assert self_tuning_mode(path=flags) == "on"  # worktree flags file never edited
    rp = _reports("auto-rollback")
    assert len(rp) == 1
    t = rp[0].read_text()
    assert t.startswith("# factory-68: self_tuning auto-rollback - done") and "card-x r2" in t
    audit = [json.loads(l) for l in ap.audit_path().read_text().splitlines()]
    assert audit[-1]["action"] == "rollback" and "auto-rollback" in audit[-1]["reason"]


def test_health_ok_round_keeps_live(tmp_path):
    flags = _go_live(tmp_path)
    assert fl.health("c", "strands", status="done CHANGES REQUESTED", engine_rc=0, flags_path=flags)[0] == 0
    assert not ap.is_disabled() and ap.effective_caps(flags_path=flags)


def test_health_ignores_engines_on_static_cap(tmp_path):
    flags = _go_live(tmp_path)
    assert fl.health("c", "claude", status="failed engine=claude rc=1", engine_rc=1,
                     flags_path=flags)[0] == 0
    assert not ap.is_disabled()


@pytest.mark.parametrize("mode", ["shadow", "off"])
def test_health_noop_when_not_live(tmp_path, mode):
    flags = _ready(tmp_path, mode)
    assert fl.health("c", "strands", status="failed engine=strands rc=1", engine_rc=1,
                     flags_path=flags)[0] == 0
    assert not ap.is_disabled() and not _reports()


@pytest.mark.parametrize("content", ["{not json", json.dumps({"caps": "x"}),
                                     json.dumps({"caps": {"strands": 0}})])
def test_health_check_bad_applied_state(tmp_path, content):
    flags = _go_live(tmp_path)
    ap.applied_path().write_text(content)
    rc, msg = fl.health("c", "claude", status="done", flags_path=flags)
    assert rc == fl.RC_ROLLED_BACK and "health check" in msg
    assert ap.is_disabled()


# ==============================================================================
# reports
# ==============================================================================


def test_reports_never_overwrite(tmp_path):
    flags = _ready(tmp_path)
    paths = {fl.write_report("check", True, ["x"], flags_path=flags) for _ in range(5)}
    assert len(paths) == 5 and all(p.exists() for p in paths)


def test_report_titles_follow_action():
    assert fl.write_report("rollback", True, []).read_text().startswith("# factory-68: self_tuning rollback - done")
    assert fl.write_report("flip", False, []).read_text().startswith("# factory-68: self_tuning flip - refused")
    assert fl.write_report("check", False, []).read_text().startswith(
        "# factory-68: self_tuning check - criteria not met")


# ==============================================================================
# CLI
# ==============================================================================


def test_cli_flip_check_rollback(tmp_path, capsys):
    flags = _ready(tmp_path)
    assert fl.main(["check", "--flags-path", flags, "--tests-rc", "0"]) == 0
    assert self_tuning_mode(path=flags) == "shadow"
    assert fl.main(["flip", "--flags-path", flags, "--tests-rc", "1"]) == 1
    assert fl.main(["flip", "--flags-path", flags, "--tests-rc", "0"]) == 0
    assert self_tuning_mode(path=flags) == "on"
    assert fl.main(["check", "--flags-path", flags, "--tests-rc", "0"]) == 1
    assert fl.main(["rollback", "--flags-path", flags]) == 0
    assert self_tuning_mode(path=flags) == "shadow" and ap.is_disabled()


def test_cli_runs_tests_when_rc_not_given(tmp_path, monkeypatch):
    flags = _ready(tmp_path)
    calls = []
    monkeypatch.setattr(fl, "run_selftune_tests", lambda: calls.append(1) or 1)
    assert fl.main(["flip", "--flags-path", flags]) == 1
    assert calls == [1] and self_tuning_mode(path=flags) == "shadow"


@pytest.mark.parametrize("argv", [["flip", "--flag-path", "x"], ["rollback"], ["bogus"], [],
                                  ["health", "--card", "c"], ["check", "--flags-path", "x", "--extra"]])
def test_cli_rejects_bad_arguments(argv):
    with pytest.raises(SystemExit) as e:
        fl.main(argv)
    assert e.value.code == 2


def test_cli_health_subprocess(tmp_path):
    flags = _go_live(tmp_path)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    r = subprocess.run([sys.executable, "-m", "factory.selftune.flip", "health", "--card", "c",
                        "--engine", "strands", "--round", "1", "--engine-rc", "137",
                        "--status", "failed engine=strands rc=137", "--flags-path", flags],
                       cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == fl.RC_ROLLED_BACK, r.stderr
    assert "SELFTUNE auto-rollback" in r.stderr
    assert ap.is_disabled()


# ==============================================================================
# job wiring + committed flag
# ==============================================================================


def test_job_calls_health_hook_on_every_exit():
    sh = JOB_SH.read_text()
    fin = next(l for l in sh.splitlines() if l.lstrip().startswith("case \"$(cat \"$S.status\""))
    assert fin.rstrip().endswith("telemetry_write; selftune_health; }")
    line = next(l for l in sh.splitlines() if l.startswith("selftune_health(){"))
    for frag in ("factory.selftune.flip health", '--card "$card"', '--engine "$engine"', '--round "$round"',
                 '${erc:+--engine-rc "$erc"}', '--status "$(cat "$S.status"', "--flags-path", "|| true; }"):
        assert frag in line, frag


def test_job_health_hook_runs_in_bash(tmp_path):
    """Run the real selftune_health line: a failed strands round under a tuned cap rolls back."""
    flags = _go_live(tmp_path)
    wt = Path(flags).parents[1]
    line = next(l for l in JOB_SH.read_text().splitlines() if l.startswith("selftune_health(){"))
    status = tmp_path / "S.status"
    status.write_text("failed engine=strands rc=137\n")
    script = (f'PY={sys.executable}; WT={wt}; R={REPO}; card=c; engine=strands; round=3; erc=137; '
              f'S={tmp_path / "S"}; cd {REPO}\n{line}\nselftune_health; echo "rc=$?"')
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(REPO))
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=120, env=env)
    assert r.stdout.strip().endswith("rc=0"), r.stderr  # never fails the job
    assert ap.is_disabled() and "auto-rollback" in r.stderr

