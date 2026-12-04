"""factory-98: LoRA section of the factory-metrics dashboard.

Fixtures only: a fake KB reports/datasets dir and a fake Hermes home in tmp, an injected
:8000 probe and ps runner.  No network, no live factory, no training / promotion / rollback.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from factory.metrics import collector as col
from factory.metrics import lora_view as lv
from factory.tuning import job

REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "ops" / "hermes" / "plugins" / "factory-metrics"
TZ = ZoneInfo("America/Los_Angeles")
FUSED = "$HOME/.cache/factory-lora/fused/adapter-20261126-1"
SECRET = "PROMPT-SECRET-do-not-show"


def _ts(y, mo, d, h, mi, s=0) -> float:
    return datetime(y, mo, d, h, mi, s, tzinfo=TZ).timestamp()


def _w(path: Path, data, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


FAILED_RUN = f"""# Cron Job: qwen-lora-weekly

**Job ID:** 16583f8854d4
**Run Time:** 2026-11-26 20:47:05
**Schedule:** 0 2 * * 0

## Prompt

{SECRET}

## Response

L4 guard: none (no adapter served)
LoRA training 2026-11-26: SKIPPED — training failed: mlx_lm.lora rc=-6: [METAL] Command buffer execution failed: Insufficient Memory (00000008:kIOGPUCommandBufferCallbackErrorOutOfMemory) data=KBROOT/datasets/train-2026-11-26.jsonl
Script exited with code 0
"""

SKIP_RUN = """# Cron Job: qwen-lora-weekly

**Run Time:** 2026-11-22 02:00:01

## Response

LoRA training 2026-11-22: SKIPPED — only 40 new pairs since last training (need >= 133)
"""


def _ps(lines: list[str]):
    def run(cmd):
        assert cmd == ["ps", "-axo", "args"]
        return SimpleNamespace(returncode=0, stdout="\n".join(lines) + "\n")
    return run


def _no_probe(url):
    return None


@pytest.fixture
def lora(tmp_path: Path):
    kb, hh = tmp_path / "kb", tmp_path / "hh"
    rep = kb / "reports"
    _w(rep / "lora-serving-state.json", {"current_model": FUSED, "base_model": "qwen3.6-35b-4bit",
                                         "previous_model": "qwen3.6-35b-4bit"})
    _w(kb / "datasets" / "manifest.json", {"new_since_last_training": 140,
                                           "last_training_at": "2026-11-20T10:00:00+00:00"})
    _w(hh / "cron" / "jobs.json", {"jobs": [
        {"id": "aaaa", "name": "other", "script": "x.sh"},
        {"id": "16583f8854d4", "name": "qwen-lora-weekly", "enabled": True, "state": "scheduled",
         "schedule": {"kind": "cron", "expr": "0 2 * * 0", "display": "0 2 * * 0"},
         "script": "lora-cron-wrapper.sh", "prompt": SECRET, "env": {"TOKEN": SECRET},
         "last_run_at": "2026-11-26T20:47:05-08:00", "next_run_at": "2026-11-29T02:00:00-08:00",
         "last_status": "ok"}]})
    out = hh / "cron" / "output" / "16583f8854d4"
    _w(out / "2026-11-26_20-47-05.md", FAILED_RUN.replace("KBROOT", str(kb)), _ts(2026, 11, 26, 21, 12, 5))
    _w(out / "2026-11-22_02-00-01.md", SKIP_RUN, _ts(2026, 11, 22, 2, 0, 31))
    _w(rep / "lora-2026-11-26.md", "# LoRA training report — 2026-11-26\n\n"
       "LoRA training 2026-11-26: SKIPPED — training failed: Insufficient Memory\n\n")
    _w(hh / "handoffs" / "reports" / "20261126-204800-qwen-lora-dry-run.md",
       "# qwen-lora dry-run\n\n- Verdict: would train\n")
    _w(rep / "lora-evals" / "adapter-20261126-1.json", {
        "adapter_id": "adapter-20261126-1", "recorded_at": "2026-11-27T03:00:00+00:00",
        "benchmark_base": 0.50, "benchmark_adapter": 0.55, "heldout_base": 0.40, "heldout_adapter": 0.44,
        "margin": 0.1, "margin_required": 0.05, "beats_baseline": True, "reason": "promoted"})
    _w(rep / "lora-promotion-state.json", {
        "promotions": [{"adapter_id": "adapter-20261126-1", "date": "2026-11-27"}],
        "rollbacks": [{"adapter_id": "adapter-20261119-1", "at": "2026-11-20T02:30:00+00:00",
                       "reason": "health check failed", "ok": True}],
        "l4_gate": {"eval": "passed", "eval_adapter_id": "adapter-20261126-1", "promoted": True,
                    "secret_field": SECRET}})
    _w(hh / "handoffs" / "reports" / "20261120-023000-l4-auto-rollback.md",
       "# L4 auto-rollback guard — rolled_back\n\n- Adapter: adapter-20261119-1\n- Reason: health check failed\n")
    return SimpleNamespace(kb=kb, hh=hh, rep=rep, out=out, tmp=tmp_path)


def _view(w, probe=_no_probe, runner=None):
    return lv.lora_view(runner=runner, probe=probe, kb=str(w.kb), hh=str(w.hh), probe_url=lv.PROBE_URL)


def _sources(g):
    return {x["source"] for x in g}


# --------------------------------------------------------------------------- 1. serving

def test_serving_adapter_state_and_live_agree(lora):
    v, _ = _view(lora, probe=lambda url: [FUSED])
    s = v["serving"]
    assert s["state"]["kind"] == "adapter" and s["state"]["adapter_id"] == "adapter-20261126-1"
    assert s["live"]["kind"] == "adapter" and s["live"]["source"] == "/v1/models"
    assert s["agree"] is True and s["note"] is None


def test_serving_base_from_both(lora):
    _w(lora.rep / "lora-serving-state.json", {"current_model": "qwen3.6-35b-4bit"})
    v, _ = _view(lora, probe=lambda url: ["qwen3.6-35b-4bit"])
    s = v["serving"]
    assert s["state"]["kind"] == "base" and s["live"]["kind"] == "base" and s["agree"] is True


def test_serving_disagreement_is_labelled_not_guessed(lora):
    v, _ = _view(lora, probe=lambda url: ["qwen3.6-35b-4bit"])
    s = v["serving"]
    assert s["agree"] is False and "DISAGREE" in s["note"]
    assert s["state"]["kind"] == "adapter" and s["live"]["kind"] == "base"  # both shown


def test_serving_live_from_serve_args_when_probe_down(lora):
    ps = _ps(["/u/.local/bin/rapid-mlx serve qwen3.6-35b-4bit --port 8000 --no-spec-decode",
              f"/u/.local/bin/rapid-mlx serve {FUSED} --port 8001"])
    v, g = _view(lora, runner=ps)
    s = v["serving"]
    assert s["live"]["kind"] == "base" and s["live"]["source"] == "serve args"
    assert s["agree"] is False and "lora_serving_live" in _sources(g)


def test_serving_missing_state_and_probe_are_gaps(lora):
    (lora.rep / "lora-serving-state.json").unlink()
    v, g = _view(lora)
    assert v["serving"]["state"] is None and v["serving"]["live"] is None and v["serving"]["agree"] is None
    assert {"lora_serving_state", "lora_serving_live"} <= _sources(g)


def test_probe_off_never_calls_probe(lora):
    called = []
    v, g = lv.lora_view(probe=lambda u: called.append(u), kb=str(lora.kb), hh=str(lora.hh), probe_url="off")
    assert called == [] and any("disabled" in x["detail"] for x in g)


def test_default_probe_refuses_non_loopback():
    assert lv.default_probe("http://example.com:8000/v1/models") is None


# --------------------------------------------------------------------------- 2. pairs

def test_pairs_gate_met(lora):
    v, _ = _view(lora)
    p = v["pairs"]
    assert p["new_since_last_training"] == 140 and p["min_pairs"] == job.MIN_PAIRS == 133
    assert p["gate_met"] is True and p["short_by"] == 0 and p["last_training_at"].startswith("2026-11-20")


def test_pairs_gate_unmet_matches_job_counter(lora):
    _w(lora.kb / "datasets" / "manifest.json", {"new_since_last_training": 40})
    v, _ = _view(lora)
    assert v["pairs"]["new_since_last_training"] == job.count_new_pairs(lora.kb) == 40
    assert v["pairs"]["gate_met"] is False and v["pairs"]["short_by"] == 93


def test_pairs_missing_manifest_is_gap_not_zero(lora):
    (lora.kb / "datasets" / "manifest.json").unlink()
    v, g = _view(lora)
    assert job.count_new_pairs(lora.kb) == 0  # the job's own fallback
    assert v["pairs"]["new_since_last_training"] is None and v["pairs"]["gate_met"] is None
    assert "lora_pairs" in _sources(g)


def test_pairs_never_opens_dataset_files(lora, monkeypatch):
    _w(lora.kb / "datasets" / "review-fix-2026-11-26.jsonl", '{"review": "' + SECRET + '"}\n')
    real = open
    opened = []

    def spy(p, *a, **k):
        opened.append(str(p))
        return real(p, *a, **k)

    monkeypatch.setattr("builtins.open", spy)
    v, _ = _view(lora)
    assert not any(p.endswith(".jsonl") for p in opened)
    assert SECRET not in json.dumps(v)


# --------------------------------------------------------------------------- 3. cron

def test_cron_last_and_next_times_and_no_script_or_prompt(lora):
    v, _ = _view(lora)
    c = v["cron"]
    assert c["found"] and c["id"] == "16583f8854d4" and c["schedule"] == "0 2 * * 0"
    assert c["last_run_at"] == "2026-11-26T20:47:05-08:00" and c["next_run_at"] == "2026-11-29T02:00:00-08:00"
    assert c["enabled"] is True and c["last_status"] == "ok"
    blob = json.dumps(v)
    assert SECRET not in blob and "lora-cron-wrapper.sh" not in blob and "TOKEN" not in blob


def test_cron_missing_is_gap(lora):
    (lora.hh / "cron" / "jobs.json").unlink()
    v, g = _view(lora)
    assert v["cron"]["last_run_at"] is None and v["cron"]["next_run_at"] is None
    assert "lora_cron" in _sources(g)


# --------------------------------------------------------------------------- 4. runs

def test_wrapper_ok_but_training_failed_is_a_failed_run(lora):
    v, _ = _view(lora)
    runs = v["runs"]
    assert [r["started_at"] for r in runs] == ["2026-11-26T20:47:05-08:00", "2026-11-22T02:00:01-08:00"]
    r = runs[0]
    assert r["status"] == "training_failed" and r["oom"] is True and r["wrapper_rc"] == 0
    assert r["duration_s"] == 25 * 60 and "Insufficient Memory" in r["detail"]
    assert str(lora.kb) not in r["detail"] and "$KB_MEMORY_ROOT" in r["detail"]  # KB path redacted
    assert runs[1]["status"] == "skipped" and runs[1]["duration_s"] == 30 and "only 40 new pairs" in runs[1]["detail"]
    assert v["last_training_failed"]["started_at"] == "2026-11-26T20:47:05-08:00"
    assert SECRET not in json.dumps(v)


def test_training_report_and_handoff_reports(lora):
    v, _ = _view(lora)
    by = {r["source"]: r for r in v["reports"]}
    assert by["training report"]["status"] == "training_failed"
    assert by["dry-run report"]["status"] == "dry_run"


@pytest.mark.parametrize("text,status", [
    ("LoRA training 2026-11-29: SKIPPED — training failed: boom\nexit 0", "training_failed"),
    ("[METAL] Insufficient Memory\nLoRA training 2026-11-29: adapter=adapter-20261129-1 train=100", "training_failed"),
    ("Error: factory.tuning.job not importable\nModuleNotFoundError: factory", "error"),
    ("LoRA training 2026-11-29: adapter=adapter-20261129-1 train=100 promoted=adapter-20261129-1", "promoted"),
    ("LoRA training 2026-11-29: adapter=adapter-20261129-1 train=100 valid=20", "trained"),
    ("Skipped: mlx_lm module not importable", "skipped"),
    ("", "unknown"),
])
def test_classify_output(text, status):
    assert lv.classify_output(text)["status"] == status


def test_prompt_section_never_classified():
    assert lv.classify_output("## Prompt\nSKIPPED — training failed\n## Response\nok\n")["status"] == "unknown"


def test_missing_cron_output_is_gap(lora):
    import shutil
    shutil.rmtree(lora.hh / "cron" / "output")
    v, g = _view(lora)
    assert v["runs"] == [] and "lora_runs" in _sources(g)


# --------------------------------------------------------------------------- 5. evals

def test_eval_win_with_margin(lora):
    v, _ = _view(lora)
    e = v["evals"][0]
    assert v["promotion_margin"] == job.PROMOTION_MARGIN == 0.05 and v["margin_source"] == "PROMOTION_MARGIN"
    assert e["margin_computed"] == pytest.approx(0.1) and e["would_promote"] is True and e["missing"] == []


def test_eval_miss_below_margin(lora):
    _w(lora.rep / "lora-evals" / "adapter-20261126-1.json", {
        "adapter_id": "adapter-20261126-1", "benchmark_base": 0.5, "benchmark_adapter": 0.5,
        "heldout_base": 0.40, "heldout_adapter": 0.41})
    v, _ = _view(lora)
    e = v["evals"][0]
    assert e["would_promote"] is False and "insufficient margin" in e["would_promote_reason"]


def test_eval_margin_env_override(lora, monkeypatch):
    monkeypatch.setenv("FACTORY_LORA_PROMOTION_MARGIN", "0.2")
    v, _ = _view(lora)
    assert v["promotion_margin"] == 0.2 and v["margin_source"] == "FACTORY_LORA_PROMOTION_MARGIN"
    assert v["evals"][0]["would_promote"] is False


def test_eval_missing_scores_are_gaps_not_zero(lora):
    _w(lora.rep / "lora-evals" / "adapter-20261126-1.json", {
        "adapter_id": "adapter-20261126-1", "benchmark_base": None, "benchmark_adapter": None,
        "heldout_base": 0.4, "heldout_adapter": 0.5})
    _w(lora.rep / "lora-evals" / "adapter-20261127-1.json", {
        "adapter_id": "adapter-20261127-1", "benchmark_base": 0.5, "benchmark_adapter": 0.6})
    v, g = _view(lora)
    by = {e["adapter_id"]: e for e in v["evals"]}
    a, b = by["adapter-20261126-1"], by["adapter-20261127-1"]
    assert a["benchmark_base"] is None and a["would_promote"] is False and "refuses" in a["would_promote_reason"]
    assert b["heldout_base"] is None and b["would_promote"] is None
    assert sum(1 for x in g if x["source"] == "lora_evals") == 2


def test_no_evals_is_gap(lora):
    import shutil
    shutil.rmtree(lora.rep / "lora-evals")
    v, g = _view(lora)
    assert v["evals"] == [] and "lora_evals" in _sources(g)


def test_rolled_back_eval_never_would_promote(lora):
    p = lora.rep / "lora-evals" / "adapter-20261126-1.json"
    d = json.loads(p.read_text())
    d.update(rolled_back=True, rollback_reason="benchmark regressed")
    _w(p, d)
    v, _ = _view(lora)
    assert v["evals"][0]["would_promote"] is False and v["evals"][0]["rolled_back"] is True


# --------------------------------------------------------------------------- 6. history

def test_promotion_and_rollback_history(lora):
    v, _ = _view(lora)
    h = v["history"]
    assert h["promotions"] == [{"adapter_id": "adapter-20261126-1", "date": "2026-11-27"}]
    assert h["rollbacks"][0]["adapter_id"] == "adapter-20261119-1" and h["rollbacks"][0]["ok"] is True
    assert h["l4_gate"] == {"eval": "passed", "eval_adapter_id": "adapter-20261126-1", "promoted": True}
    g = h["guard_reports"][0]
    assert g["action"] == "rolled_back" and g["adapter_id"] == "adapter-20261119-1"
    assert g["at"] == "2026-11-20T02:30:00-08:00"


def test_missing_promotion_state_is_gap(lora):
    (lora.rep / "lora-promotion-state.json").unlink()
    v, g = _view(lora)
    assert v["history"]["promotions"] is None and v["history"]["rollbacks"] is None
    assert "lora_promotion_state" in _sources(g)


# --------------------------------------------------------------------------- 7. rollback command

def test_rollback_command_shown_never_executed(lora, monkeypatch):
    ran = []

    def boom(*a, **k):
        ran.append(a)
        raise AssertionError("lora view must not run commands")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    v, _ = _view(lora, runner=_ps([]))
    assert v["rollback_command"] == "bash ops/tuning/rollback-adapter.sh" and ran == []
    assert "never runs" in v["rollback_note"]
    src = (REPO / "factory" / "metrics" / "lora_view.py").read_text()
    assert "subprocess" not in src and "run_rollback" not in src
    js = (PLUGIN / "dashboard" / "dist" / "index.js").read_text()
    assert "l.rollback_command" in js and "LoraView" in js
    assert not re.search(r"fetchJSON\([^)]*rollback", js)
    api = (PLUGIN / "dashboard" / "plugin_api.py").read_text()
    assert "rollback" not in api


# --------------------------------------------------------------------------- empty world + collector wiring

def test_everything_missing_is_gaps_and_nulls(tmp_path: Path):
    v, g = lv.lora_view(probe=_no_probe, kb=str(tmp_path / "nokb"), hh=str(tmp_path / "nohh"))
    assert v["pairs"]["new_since_last_training"] is None and v["cron"]["next_run_at"] is None
    assert v["runs"] == [] and v["evals"] == [] and v["history"]["promotions"] is None
    assert {"lora_serving_state", "lora_serving_live", "lora_pairs", "lora_cron", "lora_runs",
            "lora_reports", "lora_evals", "lora_promotion_state"} <= _sources(g)


def test_collector_snapshot_carries_lora(tmp_path: Path, monkeypatch, lora):
    monkeypatch.setenv("FACTORY_METRICS_LORA_KB_ROOT", str(lora.kb))
    monkeypatch.setenv("HERMES_HOME", str(lora.hh))
    src = col.Sources(jobs_dir=str(tmp_path / "j"), tasks_dir=str(tmp_path / "t"), kanban_db=str(tmp_path / "k.db"),
                      repo_dir=str(tmp_path), serve_log=str(tmp_path / "s.log"), bench_glob=str(tmp_path / "x*"),
                      health_log=None, state_dir=str(tmp_path / "state"))
    snap = col.refresh(src, runner=lambda cmd: SimpleNamespace(returncode=1, stdout=""))
    assert snap["lora"]["pairs"]["gate_met"] is True and snap["lora"]["runs"][0]["status"] == "training_failed"
    assert "lora_serving_live" in _sources(snap["gaps"])  # conftest turns the :8000 probe off
    ev = json.loads(Path(src.events_path()).read_text())
    assert ev["lora"] == snap["lora"] and ev["lora_gaps"]
    from factory.metrics import window
    w = window.window_view(ev, window.parse_window("24h", now=ev["generated_ts"]),
                           now=ev["generated_ts"])
    assert w["lora"] == snap["lora"] and "lora_serving_live" in _sources(w["gaps"])


# --------------------------------------------------------------------------- plugin API auth unchanged

def test_plugin_api_routes_and_auth_unchanged(monkeypatch, tmp_path: Path):
    from test_factory_58_metrics import _load_plugin_api
    api = _load_plugin_api(monkeypatch)
    assert set(api.router.routes) == {("GET", "/snapshot"), ("POST", "/refresh"), ("GET", "/health")}
    src = (PLUGIN / "dashboard" / "plugin_api.py").read_text()
    assert "PUBLIC_API_PATHS" not in src and not re.search(r"^\s*(from|import)\s+factory\b", src, re.M)
    snap = tmp_path / "m" / "factory-metrics.json"
    _w(snap, {"kind": "factory.metrics_snapshot", "lora": {"rollback_command": lv.ROLLBACK_COMMAND}, "gaps": []})
    monkeypatch.setenv("FACTORY_METRICS_SNAPSHOT", str(snap))
    monkeypatch.setattr(api, "CONFIG_FILE", tmp_path / "none.json")
    assert api.snapshot()["lora"]["rollback_command"] == lv.ROLLBACK_COMMAND


def test_docs_describe_lora_section():
    doc = (REPO / "docs" / "factory-metrics-dashboard.md").read_text()
    for needle in ("LoRA", "lora-serving-state.json", "16583f8854d4", "rollback-adapter.sh", "MIN_PAIRS"):
        assert needle in doc, needle
    design = (REPO / "docs" / "design" / "factory-design-consolidated.md").read_text()
    assert "factory-98" in design
