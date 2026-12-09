"""factory-66: qwen-lora-weekly import fix, dry-run, eval-gated promotion, auto-rollback."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tests.test_qwen_lora import (  # noqa: E402
    IDLE, _make_adapter, _passing_eval, _prior_promotion, _write_base_plist,
    job, make_clients, make_dataset_file, make_flags, make_jobs, make_kb,
    mock_factory_report, shell_env, sh,
)
from factory.tuning import job as jmod  # noqa: E402
from tests.lora_env import lora_test_env  # noqa: E402
from factory.tuning import promotion_gate as gate  # noqa: E402
from factory.tuning.job import PromotionDecision, load_promotion_state  # noqa: E402

__all__ = ["mock_factory_report", "shell_env"]  # fixtures re-used from test_qwen_lora

OPS = REPO / "ops" / "tuning"
AID = "adapter-20261031-1"


# ---------------------------------------------------------------------------
# 1. Import fix + dry-run from Hermes' cwd
# ---------------------------------------------------------------------------


def _cron_env(tmp_path: Path, flags_on: bool = False) -> dict:
    home = tmp_path / "home"
    hh = home / ".hermes"
    (hh / "bin").mkdir(parents=True)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    for name in ("hermes", "factory-report.sh", "launchctl"):
        f = fakebin / name
        f.write_text("#!/bin/bash\nexit 0\n")
        f.chmod(0o755)
    flags = tmp_path / "flags.yaml"
    flags.write_text("qwen_lora: on\n" if flags_on else "qwen_lora: off\n")
    kb = tmp_path / "kb"
    (kb / "datasets").mkdir(parents=True)
    (kb / "datasets" / "manifest.json").write_text(json.dumps({"new_since_last_training": 128}))
    return {
        "PATH": f"{fakebin}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "HERMES_HOME": str(hh),
        "GARVIS_VENV_PYTHON": sys.executable,
        "GARVIS_MEMORY_ROOT": str(kb),
        "KB_MEMORY_ROOT": str(kb),
        "FLAGS_PATH": str(flags),
        "FACTORY_REPORT": str(fakebin / "factory-report.sh"),
        "LA_DIR": str(tmp_path / "LaunchAgents"),
        "FACTORY_LORA_FUSED_MODELS_DIR": str(tmp_path / "fused"),
        "FACTORY_LORA_ADAPTERS_DIR": str(tmp_path / "adapters"),
        **lora_test_env(tmp_path),
    }


def test_bare_module_run_outside_repo_reproduces_the_15_nov_failure(tmp_path):
    """What the cron did before: `python -m factory.tuning.job` from Hermes' cwd."""
    env = _cron_env(tmp_path)
    r = subprocess.run([sys.executable, "-m", "factory.tuning.job"], cwd=tmp_path,
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode != 0
    assert "No module named 'factory'" in r.stderr


def test_cron_runs_from_foreign_cwd_without_pythonpath(tmp_path):
    env = _cron_env(tmp_path)
    r = subprocess.run(["bash", str(OPS / "lora-cron.sh"), "--dry-run"], cwd=tmp_path,
                       env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ModuleNotFoundError" not in r.stdout + r.stderr
    assert f"`factory` imported from {REPO}" in r.stdout
    assert "would skip: qwen_lora flag is off" in r.stdout


def test_wrapper_dry_run_via_env_changes_nothing(tmp_path):
    """The argument-less Hermes wrapper: LORA_DRY_RUN=1, copied out of the repo."""
    env = _cron_env(tmp_path, flags_on=True)
    scripts = Path(env["HERMES_HOME"]) / "scripts"
    scripts.mkdir()
    shutil.copy(OPS / "lora-cron-wrapper.sh", scripts / "lora-cron-wrapper.sh")
    kb = Path(env["GARVIS_MEMORY_ROOT"])
    before = sorted(p.relative_to(kb) for p in kb.rglob("*"))
    r = subprocess.run(
        ["bash", "lora-cron-wrapper.sh"], cwd=scripts,
        env={**env, "FACTORY_ROOT": str(REPO), "LORA_DRY_RUN": "1"},
        capture_output=True, text=True, timeout=120,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Dry-run: no training" in r.stdout
    assert "New pairs since last training: 128 (gate 133)" in r.stdout
    assert "Standing approval (FACTORY_LORA_STANDING_APPROVAL): on" in r.stdout
    # The KB is untouched (no datasets written, no manifest reset, no state).
    assert sorted(p.relative_to(kb) for p in kb.rglob("*")) == before
    reports = list((Path(env["HERMES_HOME"]) / "handoffs" / "reports").glob("*-qwen-lora-dry-run.md"))
    assert len(reports) == 1
    assert "Verdict" in reports[0].read_text()
    assert not (Path(env["LA_DIR"])).exists()


def test_cron_reports_an_import_error_loudly(tmp_path):
    env = _cron_env(tmp_path)
    bad_py = tmp_path / "badpy"
    bad_py.write_text("#!/bin/bash\n"
                      "if [[ \"$*\" == *'import factory.tuning.job'* ]]; then\n"
                      "  echo \"ModuleNotFoundError: No module named 'factory'\" >&2; exit 1\n"
                      "fi\nexit 0\n")
    bad_py.chmod(0o755)
    r = subprocess.run(["bash", str(OPS / "lora-cron.sh")], cwd=tmp_path,
                       env={**env, "GARVIS_VENV_PYTHON": str(bad_py)},
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 1
    assert "factory.tuning.job not importable" in r.stdout


def test_dry_run_verdict_and_no_side_effects(tmp_path, mock_factory_report):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    recs = [{"id": str(i), "review": f"review {i}", "fix": f"fix {i}"} for i in range(350)]
    make_dataset_file(kb, "2026-10-31", recs)
    manifest = (kb / "datasets" / "manifest.json").read_text()
    clients, log = make_clients()
    j = job(tmp_path, kb, jobs, flags=flags)
    j._client_factory = clients
    lines, verdict = j.dry_run()
    assert verdict.startswith("would train") or verdict == "would skip: mlx_lm not importable"
    text = "\n".join(lines)
    assert "127.0.0.1:8000/v1 serving qwen3.6-35b-4bit" in text
    assert "lora-candidate: http://127.0.0.1:8001/v1 not serving" in text
    assert (kb / "datasets" / "manifest.json").read_text() == manifest
    assert sorted(p.name for p in (kb / "datasets").iterdir()) == ["manifest.json", "review-fix-2026-10-31.jsonl"]
    assert mock_factory_report == []
    assert log == []  # no chat requests


# ---------------------------------------------------------------------------
# 2. Recorded eval gates promotion
# ---------------------------------------------------------------------------


def _decision(promoted=False, notify=False, reason="r", margin=0.0):
    return PromotionDecision(adapter_id=AID, date="2026-10-31", promoted=promoted,
                             notify=notify, reason=reason, margin=margin)


def test_failed_eval_is_recorded_and_blocks_promotion_and_factory_54(tmp_path):
    kb = make_kb(tmp_path)
    gate.record_eval(kb, AID, _decision(reason="benchmark regression"), 0.6, 0.5, 0.5, 0.5, 0.05)
    ok, why = gate.eval_beats_baseline(kb, AID)
    assert not ok and "did not beat the baseline" in why
    st = gate.l4_gate_status(kb)
    assert st["may_promote"] is False and "eval failed" in st["reason"]


def test_passing_eval_allows_promotion_until_this_card_promotes(tmp_path):
    kb = make_kb(tmp_path)
    assert gate.l4_gate_status(kb)["may_promote"] is True  # nothing recorded yet
    gate.record_eval(kb, AID, _decision(notify=True, margin=0.2), 0.5, 0.6, 0.5, 0.6, 0.05)
    assert gate.eval_beats_baseline(kb, AID)[0]
    assert gate.l4_gate_status(kb)["may_promote"] is True
    gate.mark_promoted(kb, AID)
    st = gate.l4_gate_status(kb)
    assert st["may_promote"] is False and "already promoted" in st["reason"]
    # A later eval never clears "promoted".
    gate.record_eval(kb, "adapter-20261107-1", _decision(promoted=True, margin=0.2), 0.5, 0.6, 0.5, 0.6, 0.05)
    assert gate.l4_gate_status(kb)["may_promote"] is False


def test_eval_without_benchmark_win_is_not_ok(tmp_path):
    kb = make_kb(tmp_path)
    gate.record_eval(kb, AID, _decision(promoted=True), None, None, 0.5, 0.6, 0.05)
    assert gate.eval_beats_baseline(kb, AID)[0] is False


def test_promote_script_refuses_without_recorded_eval_even_with_force(shell_env):
    env, hh = shell_env
    _make_adapter(env)
    (Path(env["GARVIS_MEMORY_ROOT"]) / "reports" / "lora-evals" / f"{AID}.json").unlink()
    _prior_promotion(env)
    plist = _write_base_plist(env)
    before = plist.read_bytes()
    r = sh("promote-adapter.sh", env, "--force", AID)
    assert r.returncode == 1
    assert "refusing to promote" in r.stderr and "no recorded eval" in r.stderr
    assert plist.read_bytes() == before
    assert not (hh / "launchctl-calls.log").exists()


@pytest.mark.parametrize("over", [{"beats_baseline": False}, {"rolled_back": True},
                                  {"benchmark_adapter": 0.4}])
def test_promote_script_refuses_failed_or_rolled_back_eval(shell_env, over):
    env, hh = shell_env
    _make_adapter(env)
    _passing_eval(env, **over)
    _prior_promotion(env)
    plist = _write_base_plist(env)
    before = plist.read_bytes()
    r = sh("promote-adapter.sh", env, "--force", AID)
    assert r.returncode == 1, r.stdout
    assert "refusing to promote" in r.stderr
    assert plist.read_bytes() == before


def test_promote_script_with_passing_eval_promotes(shell_env):
    env, hh = shell_env
    _make_adapter(env)
    _prior_promotion(env)
    _write_base_plist(env)
    r = sh("promote-adapter.sh", env, AID)
    assert r.returncode == 0, r.stderr
    assert "Eval gate: recorded eval beats baseline" in r.stdout
    assert "promoted successfully" in r.stdout


# ---------------------------------------------------------------------------
# 3. Weekly run: standing approval, record, guard
# ---------------------------------------------------------------------------


def _winning_run(tmp_path, monkeypatch, standing: bool, bench_live=None, base_up=True):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    recs = [{"id": str(i), "review": f"review {i}", "fix": f"fix {i}"} for i in range(350)]
    make_dataset_file(kb, "2026-10-31", recs)
    bench = [{"id": "b1", "messages": [{"role": "user", "content": "b"}]}]

    def mock_eval(ap, bp, hp):
        return (0.80, 0.75) if str(ap) == "/dev/null" else (0.85, 0.85)

    if standing:
        monkeypatch.setenv(gate.STANDING_APPROVAL_ENV, "1")
    else:
        monkeypatch.delenv(gate.STANDING_APPROVAL_ENV, raising=False)
    rollbacks = []
    recorder = jmod.promote_adapter  # mock_factory_report's recorder (never the real script)

    def promote_and_serve(adapter_id, kb_root=None, force=False):
        ok = recorder(adapter_id, kb_root=kb_root, force=force)
        # What promote-adapter.sh records once :8000 serves the fused copy.
        (kb / "reports" / gate.SERVING_STATE_FILE).write_text(json.dumps(
            {"current_model": str(jmod.FUSED_MODELS_DIR / adapter_id)}))
        return ok

    monkeypatch.setattr(jmod, "promote_adapter", promote_and_serve)
    monkeypatch.setattr(gate, "run_rollback", lambda k: (rollbacks.append(k) or (True, "rolled back")))
    monkeypatch.setattr(jmod, "run_benchmark", lambda *a, **k: bench_live)
    clients, _ = make_clients(base_up=base_up)
    j = job(tmp_path, kb, jobs, flags=flags, benchmark_records=bench, evaluate_fn=mock_eval)
    j._client_factory = clients
    j._sleep = lambda s: None
    return kb, j, rollbacks


def test_first_promotion_without_standing_approval_only_notifies(tmp_path, monkeypatch, mock_factory_report):
    kb, j, rollbacks = _winning_run(tmp_path, monkeypatch, standing=False)
    report = j.run()
    assert report.promoted is False
    assert mock_factory_report == []
    rec = gate.load_eval_record(kb, AID)
    assert rec["beats_baseline"] is True and rec["benchmark_base"] == 0.80
    assert gate.l4_gate_status(kb)["may_promote"] is True


def test_standing_approval_promotes_when_eval_beats_baseline(tmp_path, monkeypatch, mock_factory_report):
    kb, j, rollbacks = _winning_run(tmp_path, monkeypatch, standing=True, bench_live=0.85)
    report = j.run()
    assert report.promoted is True and report.rolled_back is False
    assert mock_factory_report == [(AID, True)]
    assert rollbacks == []
    assert any("L4 guard: ok" in d for d in report.details)
    st = gate.l4_gate_status(kb)
    assert st["may_promote"] is False and "already promoted" in st["reason"]
    reports = list((Path(os.environ["HERMES_HOME"]) / "handoffs" / "reports").glob("*-qwen-lora-weekly.md"))
    assert len(reports) == 1
    text = reports[0].read_text()
    assert "Benchmark: baseline 0.8000, candidate 0.8500" in text
    assert "Promoted: " + AID in text


def test_standing_approval_does_not_promote_a_losing_eval(tmp_path, monkeypatch, mock_factory_report):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    make_dataset_file(kb, "2026-10-31",
                      [{"id": str(i), "review": f"r {i}", "fix": f"f {i}"} for i in range(350)])
    monkeypatch.setenv(gate.STANDING_APPROVAL_ENV, "1")

    def mock_eval(ap, bp, hp):
        return (0.80, 0.75) if str(ap) == "/dev/null" else (0.70, 0.90)  # benchmark regression

    report = job(tmp_path, kb, jobs, flags=flags,
                 benchmark_records=[{"id": "b", "messages": [{"role": "user", "content": "b"}]}],
                 evaluate_fn=mock_eval).run()
    assert report.promoted is False
    assert mock_factory_report == []
    assert gate.load_eval_record(kb, AID)["beats_baseline"] is False
    assert gate.l4_gate_status(kb)["may_promote"] is False


def test_post_promotion_regression_auto_rolls_back(tmp_path, monkeypatch, mock_factory_report):
    kb, j, rollbacks = _winning_run(tmp_path, monkeypatch, standing=True, bench_live=0.70)
    report = j.run()
    assert rollbacks == [kb]
    assert report.promoted is False and report.rolled_back is True
    rec = gate.load_eval_record(kb, AID)
    assert rec["rolled_back"] is True and "eval regression" in rec["rollback_reason"]
    state = load_promotion_state(kb)
    assert state["rollbacks"][0]["adapter_id"] == AID
    # factory-54 stays non-promoting; the adapter can never be re-promoted.
    assert gate.l4_gate_status(kb)["may_promote"] is False
    assert gate.eval_beats_baseline(kb, AID)[0] is False
    rb = list((Path(os.environ["HERMES_HOME"]) / "handoffs" / "reports").glob("*-l4-auto-rollback.md"))
    assert rb and "eval regression" in rb[0].read_text()


# ---------------------------------------------------------------------------
# 4. Guard (auto-rollback) in isolation
# ---------------------------------------------------------------------------


def _serving(kb: Path, fused_root: Path, aid=AID):
    (kb / "reports").mkdir(parents=True, exist_ok=True)
    (kb / "reports" / gate.SERVING_STATE_FILE).write_text(
        json.dumps({"current_model": str(fused_root / aid)}))


def _guard(kb, fused_root, monkeypatch, bench_live=0.9, base_up=True, health_only=False):
    calls = []
    monkeypatch.setattr(jmod, "run_benchmark", lambda *a, **k: bench_live)
    clients, _ = make_clients(base_up=base_up)
    res = gate.guard_serving(kb, health_only=health_only, client_factory=clients,
                             rollback_fn=lambda k: (calls.append(k) or (True, "ok")),
                             health_timeout_s=0, sleep=lambda s: None, fused_root=fused_root)
    return res, calls


def _passing(kb):
    gate.record_eval(kb, AID, _decision(promoted=True, margin=0.2), 0.8, 0.85, 0.5, 0.6, 0.05)


def test_guard_noop_when_base_serving(tmp_path, monkeypatch):
    kb = make_kb(tmp_path)
    res, calls = _guard(kb, tmp_path / "fused", monkeypatch)
    assert res.action == "none" and calls == []


def test_guard_ok_when_healthy_and_not_regressed(tmp_path, monkeypatch):
    kb = make_kb(tmp_path)
    _passing(kb)
    _serving(kb, tmp_path / "fused")
    res, calls = _guard(kb, tmp_path / "fused", monkeypatch, bench_live=0.8)
    assert res.action == "ok" and calls == []


def test_guard_rolls_back_on_failed_health_check(tmp_path, monkeypatch):
    kb = make_kb(tmp_path)
    _passing(kb)
    _serving(kb, tmp_path / "fused")
    res, calls = _guard(kb, tmp_path / "fused", monkeypatch, base_up=False, health_only=True)
    assert res.action == "rolled_back" and calls == [kb]
    assert "health check failed" in res.reason
    assert load_promotion_state(kb)["rollbacks"][0]["ok"] is True


def test_guard_rolls_back_on_regression_and_when_eval_cannot_run(tmp_path, monkeypatch):
    kb = make_kb(tmp_path)
    _passing(kb)
    _serving(kb, tmp_path / "fused")
    res, calls = _guard(kb, tmp_path / "fused", monkeypatch, bench_live=0.79)
    assert res.action == "rolled_back" and "eval regression" in res.reason
    kb2 = make_kb(tmp_path / "two")
    _passing(kb2)
    _serving(kb2, tmp_path / "fused")
    res, calls = _guard(kb2, tmp_path / "fused", monkeypatch, bench_live=None)
    assert res.action == "rolled_back" and "failing closed" in res.reason


def test_guard_rolls_back_adapter_served_without_passing_eval(tmp_path, monkeypatch):
    kb = make_kb(tmp_path)
    _serving(kb, tmp_path / "fused")
    res, calls = _guard(kb, tmp_path / "fused", monkeypatch)
    assert res.action == "rolled_back" and "no passing eval" in res.reason


def test_guard_reports_failed_rollback(tmp_path, monkeypatch):
    kb = make_kb(tmp_path)
    _serving(kb, tmp_path / "fused")
    res = gate.guard_serving(kb, rollback_fn=lambda k: (False, "launchctl failed"),
                             fused_root=tmp_path / "fused")
    assert res.action == "rollback_failed"
    assert load_promotion_state(kb)["rollbacks"][0]["ok"] is False


def test_real_rollback_script_puts_base_back(shell_env):
    """run_rollback drives ops/tuning/rollback-adapter.sh (fake launchctl/curl)."""
    env, hh = shell_env
    _make_adapter(env)
    _prior_promotion(env)
    _write_base_plist(env)
    assert sh("promote-adapter.sh", env, AID).returncode == 0
    r = subprocess.run(
        [sys.executable, "-c",
         "import sys; from pathlib import Path; from factory.tuning import promotion_gate as g;"
         + "ok, out = g.run_rollback(Path(sys.argv[1])); print(ok); print(out)",
         env["GARVIS_MEMORY_ROOT"]],
        env={**env, "PYTHONPATH": str(REPO)}, cwd=REPO, capture_output=True, text=True, timeout=120,
    )
    assert r.stdout.startswith("True"), r.stdout + r.stderr
    assert "Rolled back to base model" in r.stdout
    state = json.loads((Path(env["GARVIS_MEMORY_ROOT"]) / "reports" / gate.SERVING_STATE_FILE).read_text())
    assert state["current_model"] == "qwen3.6-35b-4bit"


def test_cli_gate_status_and_eval_ok(tmp_path, monkeypatch, capsys):
    kb = make_kb(tmp_path)
    monkeypatch.setenv("KB_MEMORY_ROOT", str(kb))
    assert jmod.main(["eval-ok", AID]) == 1
    _passing(kb)
    assert jmod.main(["eval-ok", AID]) == 0
    capsys.readouterr()
    assert jmod.main(["gate-status"]) == 0
    assert json.loads(capsys.readouterr().out)["may_promote"] is True
