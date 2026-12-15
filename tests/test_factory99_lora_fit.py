"""factory-99: weekly LoRA training fits beside the live :8000 server.

Fixtures only: the GPU probe runs against a fake runner (no lsof / footprint /
ioreg / sysctl on the host), mlx_lm.lora is a stub, the pause file and every
state dir are under tmp_path, no round is ever really re-queued.  :8000 is
never contacted except through the fake OpenAI client of the dry-run.
"""
from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

# The real probe / model_info, captured before the autouse fixture swaps them.
from factory.tuning.gpu_fit import model_info as REAL_MODEL_INFO  # noqa: E402
from factory.tuning.gpu_fit import probe_gpu as REAL_PROBE_GPU  # noqa: E402

from tests.test_qwen_lora import (  # noqa: E402
    _Res,
    fitting_gpu,
    job,
    make_clients,
    make_dataset_file,
    make_flags,
    make_jobs,
    make_kb,
    measured_model,
    mock_factory_report,
)
from factory.runner import lora_pause, memory_degrade  # noqa: E402
from factory.tuning import gpu_fit, lora_config  # noqa: E402
from factory.tuning import job as jmod  # noqa: E402

__all__ = ["mock_factory_report"]  # autouse fixture re-used from test_qwen_lora

METAL_OOM = ("RuntimeError: [METAL] Command buffer execution failed: Insufficient Memory "
             "(00000008:kIOGPUCommandBufferCallbackErrorOutOfMemory)")
INCIDENT = gpu_fit.Rung("2026-11-26", 4, 8, 2048, 16, 100)

FOOTPRINT_8000 = """\
======================================================================
python3.12 [90290]: 64-bit    Footprint: 21 GB (16384 bytes per page)
======================================================================

  Dirty      Clean  Reclaimable    Regions    Category
    ---        ---          ---        ---    ---
  20 GB        0 B          0 B         42    IOAccelerator
 512 MB        0 B          0 B        120    MALLOC_LARGE
  96 MB       12 MB         0 B         88    __TEXT
    ---        ---          ---        ---    ---
  21 GB       12 MB         0 B        250    TOTAL
"""
IOREG = ('+-o AGXAcceleratorG15X  <class AGXAcceleratorG15X>\n'
         '    "PerformanceStatistics" = {"Alloc system memory"=23622320128,'
         '"In use system memory"=21474836480,"Device Utilization %"=3}\n')


def host_runner(calls, footprint=FOOTPRINT_8000, lsof="90290\n", sysctl=None, ioreg=IOREG,
                lora=None):
    """Fake host: read-only probes + idle factory + scripted mlx_lm.lora results."""
    sysctl = sysctl if sysctl is not None else "iogpu.wired_limit_mb: 49152\nhw.memsize: 68719476736\n"
    lora = list(lora or [])

    def run(cmd):
        calls.append(list(cmd))
        if cmd[0] == "sysctl":
            return _Res(0, sysctl)
        if cmd[0] == "lsof":
            return _Res(0 if lsof else 1, lsof)
        if cmd[0] == "footprint":
            return _Res(0 if footprint else 1, footprint)
        if cmd[0] == "ioreg":
            return _Res(0 if ioreg else 1, ioreg)
        if cmd[0] == "pgrep":
            return _Res(1, "")
        if cmd[0] == "ps":
            return _Res(0, "")
        if cmd[:3] == ["hermes", "cron", "list"]:
            return _Res(0, "")
        if len(cmd) > 2 and cmd[1:3] == ["-m", "mlx_lm.lora"]:
            cfg = yaml.safe_load(Path(cmd[cmd.index("--config") + 1]).read_text())
            calls.append(("yaml", cfg))
            if lora:
                step = lora.pop(0)
                if callable(step):
                    step = step(cfg)
                if step == "oom":
                    r = _Res(1, "")
                    r.stderr = METAL_OOM
                    return r
                if step == "error":
                    r = _Res(1, "")
                    r.stderr = "ValueError: bad dataset"
                    return r
            return _Res(0, "Iter 100: Train loss 0.420, Val loss 0.510")
        return _Res(1, "")
    return run


def lora_calls(calls):
    return [c for c in calls if isinstance(c, list) and c[1:3] == ["-m", "mlx_lm.lora"]]


def yamls(calls):
    return [c[1] for c in calls if isinstance(c, tuple) and c[0] == "yaml"]


def ready(tmp_path):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    recs = [{"id": str(i), "review": f"review {i}", "fix": f"fix {i}"} for i in range(350)]
    make_dataset_file(kb, "2026-10-31", recs)
    return kb, jobs, flags


def make_job(tmp_path, runner, gpu=None, requeue=None, **kw):
    kb, jobs, flags = ready(tmp_path)
    j = job(tmp_path, kb, jobs, flags=flags, runner=runner,
            evaluate_fn=lambda *a, **k: (0.5, 0.5))
    if gpu is not None:
        j._gpu_probe = gpu
    j._requeue = requeue
    return j, kb


def report_text(kb):
    return "".join(p.read_text() for p in (kb / "reports").glob("lora-*.md"))


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_METRICS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))


# ---------------------------------------------------------------------------
# 1. Config: explicit max_seq_length, defaults, ladder
# ---------------------------------------------------------------------------


def test_written_yaml_has_explicit_max_seq_length_and_default_rung(tmp_path):
    calls = []
    j, kb = make_job(tmp_path, host_runner(calls))
    rep = j.run()
    assert not rep.skipped, rep.skipped_reason
    (cfg,) = yamls(calls)
    assert cfg["max_seq_length"] == 768  # never mlx_lm's implicit 2048
    assert cfg["batch_size"] == 1 and cfg["num_layers"] == 4
    assert cfg["grad_checkpoint"] is True and cfg["lora_parameters"]["rank"] == 16
    on_disk = yaml.safe_load((lora_config.adapters_root(jmod.ADAPTERS_DIR, "mlx-community/Qwen3.6-35B-A3B-4bit") / rep.adapter_id / "lora_config.yaml").read_text())
    assert on_disk["max_seq_length"] == 768
    assert any("Trained with r0-default" in d for d in rep.details)


def test_ladder_shrinks_every_step_and_keeps_grad_checkpoint():
    info, snap = measured_model(), fitting_gpu()
    peaks = [gpu_fit.estimate_peak(r, info, snap).peak_mb for r in gpu_fit.LADDER]
    assert peaks == sorted(peaks, reverse=True) and len(set(peaks)) == len(peaks)
    for r in gpu_fit.LADDER:
        assert r.batch_size == 1 and r.max_seq_length <= 768 and r.note
    # rank only shrinks on the last rung, with a quality note
    assert [r.rank for r in gpu_fit.LADDER[:-1]] == [16] * (len(gpu_fit.LADDER) - 1)
    assert gpu_fit.LADDER[-1].rank < 16 and "weaker" in gpu_fit.LADDER[-1].note
    assert jmod.TrainingConfig("a", "d").gradient_checkpointing is True


def test_documented_estimates_stay_current():
    """docs/qwen-lora-tuning.md quotes these (GB, 1 decimal) for the 2026-11-26 measurements."""
    info, snap = measured_model(), fitting_gpu()
    got = {r.name: round(gpu_fit.estimate_peak(r, info, snap).peak_mb / 1024, 1)
           for r in (INCIDENT,) + gpu_fit.LADDER}
    assert got == {"2026-11-26": 48.3, "r0-default": 25.1, "r1-2layers": 24.0,
                   "r2-2layers-seq512": 23.3, "r3-smallest": 22.5}


def test_estimate_matches_the_26_nov_measurements():
    """Measured 2026-11-26: :8000 20 GB GPU, 48 GB ceiling; the b4/8-layer/2048 run OOM'd."""
    info = measured_model()
    snap = fitting_gpu()
    assert snap.free_mb == 49152 - 20480
    incident = gpu_fit.check_fit(INCIDENT, snap, info)
    assert not incident.fits and incident.estimate.peak_mb > 45000
    r0 = gpu_fit.check_fit(gpu_fit.LADDER[0], snap, info)
    assert r0.fits
    assert snap.free_mb - (r0.estimate.peak_mb + r0.margin_mb) >= 512  # not a hair's breadth
    # At 21 GB on :8000 the default no longer fits and pre-flight drops a rung.
    rung, results = gpu_fit.first_fit(gpu_fit.LADDER, fitting_gpu(server_gpu_mb=21504), info)
    assert not results[0].fits and rung is gpu_fit.LADDER[1]


# ---------------------------------------------------------------------------
# 2. Pre-flight
# ---------------------------------------------------------------------------


def test_preflight_skips_cleanly_when_gpu_free_too_low(tmp_path):
    calls = []
    j, kb = make_job(tmp_path, host_runner(calls), gpu=lambda: fitting_gpu(server_gpu_mb=30000))
    manifest = (kb / "datasets" / "manifest.json").read_text()
    rep = j.run()
    assert rep.skipped and rep.skipped_reason.startswith("pre-flight: no ladder rung fits beside :8000")
    assert lora_calls(calls) == []  # no train subprocess
    assert "NO FIT" in report_text(kb) and "Skipped: pre-flight" in report_text(kb)
    assert (kb / "datasets" / "manifest.json").read_text() == manifest  # retried next week


def test_preflight_picks_a_smaller_rung_when_the_default_does_not_fit(tmp_path):
    calls = []
    j, _ = make_job(tmp_path, host_runner(calls), gpu=lambda: fitting_gpu(server_gpu_mb=21504))
    rep = j.run()
    assert not rep.skipped
    (cfg,) = yamls(calls)
    assert (cfg["num_layers"], cfg["max_seq_length"]) == (2, 768)


@pytest.mark.parametrize("snap", [
    gpu_fit.GpuSnapshot(ceiling_mb=49152, errors=["no process listening on :8000"]),
    gpu_fit.GpuSnapshot(server_pids=[1], server_gpu_mb=20480, errors=["Metal ceiling unknown"]),
])
def test_preflight_fails_closed_when_measurement_unavailable(tmp_path, snap):
    calls = []
    j, kb = make_job(tmp_path, host_runner(calls), gpu=lambda: snap)
    rep = j.run()
    assert rep.skipped and rep.skipped_reason.startswith("pre-flight: cannot measure GPU memory")
    assert lora_calls(calls) == []
    assert "Skipped: pre-flight" in report_text(kb)


def test_preflight_fails_closed_when_probe_raises(tmp_path):
    calls = []

    def boom():
        raise OSError("footprint missing")
    j, _ = make_job(tmp_path, host_runner(calls), gpu=boom)
    rep = j.run()
    assert rep.skipped and "cannot measure" in rep.skipped_reason and lora_calls(calls) == []


def test_preflight_fails_closed_when_weights_size_unknown(tmp_path, monkeypatch):
    snap = gpu_fit.GpuSnapshot(ceiling_mb=49152, server_pids=[1], server_gpu_mb=0)
    res = gpu_fit.check_fit(gpu_fit.LADDER[0], snap, gpu_fit.ModelInfo())
    assert not res.available and not res.fits and "weights size unknown" in res.reason


def test_real_probe_reads_footprint_ioreg_and_ceiling():
    calls = []
    snap = REAL_PROBE_GPU(host_runner(calls))
    assert snap.ceiling_mb == 49152 and snap.server_pids == [90290]
    assert snap.server_gpu_mb == 20480 and snap.server_footprint_mb == 21504
    assert snap.host_in_use_mb == 20480 and snap.used_mb == 20480 and snap.available
    # read-only probes only
    assert {c[0] for c in calls} == {"sysctl", "lsof", "footprint", "ioreg"}


def test_real_probe_counts_the_larger_host_figure_and_default_ceiling():
    ioreg = IOREG.replace("21474836480", str(24 * 1024 ** 3))
    snap = REAL_PROBE_GPU(host_runner([], ioreg=ioreg, sysctl="iogpu.wired_limit_mb: 0\nhw.memsize: 68719476736\n"))
    assert snap.ceiling_mb == 49152  # 0 => 75 % of 64 GB
    assert snap.used_mb == 24576


@pytest.mark.parametrize("kw,gap", [
    ({"lsof": ""}, "no process listening on :8000"),
    ({"footprint": "python [1]: Footprint: 1 GB\n"}, "no IOAccelerator row"),
    ({"sysctl": ""}, "Metal ceiling unknown"),
])
def test_real_probe_unavailable_pieces(kw, gap):
    snap = REAL_PROBE_GPU(host_runner([], **kw))
    assert not snap.available and any(gap in e for e in snap.errors)


def test_model_info_reads_hf_cache(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    snapdir = hub / "models--mlx-community--Qwen3.6-35B-A3B-4bit" / "snapshots" / "abc"
    snapdir.mkdir(parents=True)
    (snapdir / "model-00001.safetensors").write_bytes(b"\0" * (3 * 1024 * 1024))
    (snapdir / "config.json").write_text(json.dumps(
        {"model_type": "qwen3_5_moe", "text_config": {"vocab_size": 1000, "hidden_size": 64, "num_experts": 4}}))
    monkeypatch.setenv("HF_HUB_CACHE", str(hub))
    info = REAL_MODEL_INFO(jmod.BASE_MODEL)
    assert info.weights_mb == 4 and "safetensors" in info.weights_source
    assert info.arch["vocab_size"] == 1000 and info.arch["num_experts"] == 4
    assert info.arch["moe_intermediate_size"] == gpu_fit.DEFAULT_ARCH["moe_intermediate_size"]


# ---------------------------------------------------------------------------
# 3. :8000 is never killed, unloaded or restarted
# ---------------------------------------------------------------------------


def test_8000_never_sent_kill_or_unload(tmp_path, monkeypatch):
    calls = []
    j, _ = make_job(tmp_path, host_runner(calls, lora=["oom", "oom", "oom", "oom"]))
    monkeypatch.setattr(gpu_fit, "probe_gpu", REAL_PROBE_GPU)  # real probe, fake host
    j.run()
    j.dry_run()
    cmds = [c for c in calls if isinstance(c, list)]
    assert cmds
    for c in cmds:
        flat = " ".join(map(str, c))
        assert c[0] not in ("kill", "pkill", "killall", "launchctl", "rapid-mlx"), flat
        assert "unload" not in flat and "bootout" not in flat and jmod.main_label() not in flat, flat


# ---------------------------------------------------------------------------
# 4. Collector / factory-job pause and resume
# ---------------------------------------------------------------------------


def _hooks_during_training(seen):
    """mlx_lm.lora stub that checks every pause hook while 'training'."""
    def step(cfg):
        tp = lora_pause.TrainingPause()
        seen["held"] = tp.held()
        from factory.metrics import collector
        buf = io.StringIO()
        with redirect_stdout(buf):
            seen["collector_rc"] = collector.main(["refresh"])
            seen["tick_rc"] = memory_degrade.main(["tick"])
            seen["gate_rc"] = memory_degrade.main(["gate", "--card", "factory-77-x", "--round", "2",
                                                   "--engine", "hermes"])
        seen["out"] = buf.getvalue()
        return seen.get("result", "ok")
    return step


def test_collector_and_factory_jobs_paused_during_training_and_resumed(tmp_path):
    calls, seen, requeued = [], {}, []
    j, _ = make_job(tmp_path, host_runner(calls, lora=[_hooks_during_training(seen)]),
                    requeue=lambda item: requeued.append(item) or True)
    rep = j.run()
    assert not rep.skipped
    assert seen["held"] and seen["held"]["pid"] > 0
    assert seen["collector_rc"] == 0 and "refresh paused" in seen["out"]
    assert not (tmp_path / "state" / "metrics" / "factory-metrics.json").exists()
    assert seen["tick_rc"] == memory_degrade.EXIT_PAUSED and "LORA PAUSE tick skipped" in seen["out"]
    assert seen["gate_rc"] == memory_degrade.EXIT_PAUSED and "LORA PAUSE deferred factory-77-x r2" in seen["out"]
    # released afterwards, deferred round re-queued
    assert lora_pause.TrainingPause().held() is None
    assert [(i["card"], i["round"], i["engine"]) for i in requeued] == [("factory-77-x", 2, "hermes")]
    assert any("Resumed metrics collector and factory jobs; re-queued factory-77-x r2" in d for d in rep.details)


@pytest.mark.parametrize("case", ["error", "oom-all", "preflight-skip", "raises"])
def test_pause_released_on_skip_and_failure(tmp_path, monkeypatch, case):
    calls, seen = [], {}
    lora = {"error": ["error"], "oom-all": ["oom"] * 4}.get(case)
    j, _ = make_job(tmp_path, host_runner(calls, lora=lora),
                    gpu=(lambda: fitting_gpu(server_gpu_mb=40000)) if case == "preflight-skip" else None)
    if case == "raises":
        def boom(config):
            seen["held"] = lora_pause.TrainingPause().held()
            raise KeyError("unexpected")
        monkeypatch.setattr(j, "_train", boom)
    rep = j.run()
    assert rep.skipped
    assert lora_pause.TrainingPause().held() is None
    assert not lora_pause.TrainingPause().load()["active"]
    if case == "raises":
        assert seen["held"] and rep.skipped_reason.startswith("training failed")


def test_pause_not_held_by_dead_or_stale_owner(tmp_path):
    p = tmp_path / "p.json"
    tp = lora_pause.TrainingPause(p, pid_alive=lambda pid: False)
    tp.acquire("x")
    assert tp.held() is None and not tp.defer_round("c", 1, "hermes")
    t = [1000.0]
    tp = lora_pause.TrainingPause(p, pid_alive=lambda pid: True, now=lambda: t[0])
    tp.acquire("x")
    assert tp.held()
    t[0] += lora_pause.STALE_S + 1
    assert tp.held() is None


def test_broken_pause_file_never_blocks_rounds(tmp_path, monkeypatch):
    bad = tmp_path / "dir-not-file"
    (bad / "x").mkdir(parents=True)
    monkeypatch.setenv("FACTORY_LORA_PAUSE_FILE", str(bad))
    assert lora_pause.TrainingPause().held() is None
    from factory.metrics import collector
    monkeypatch.setattr(collector, "refresh", lambda src: {"gaps": []})
    assert collector.main(["refresh"]) == 0


def test_round_rechecked_after_pause_is_taken(tmp_path, monkeypatch):
    """A round that slipped in between the idle gate and the pause: no training, exit-2 style skip."""
    calls = []
    j, _ = make_job(tmp_path, host_runner(calls))
    seq = iter([True, False])
    monkeypatch.setattr(jmod, "is_factory_idle", lambda **kw: next(seq))
    rep = j.run()
    assert rep.skipped and rep.skipped_reason.startswith("factory is not idle")
    assert lora_calls(calls) == [] and lora_pause.TrainingPause().held() is None


# ---------------------------------------------------------------------------
# 5. OOM retry down the ladder
# ---------------------------------------------------------------------------


def test_oom_walks_each_ladder_step_then_trains(tmp_path):
    calls = []
    j, _ = make_job(tmp_path, host_runner(calls, lora=["oom", "oom", "oom", "ok"]))
    rep = j.run()
    assert not rep.skipped, rep.skipped_reason
    got = [(c["batch_size"], c["num_layers"], c["max_seq_length"], c["lora_parameters"]["rank"],
            c["iters"], c["grad_checkpoint"]) for c in yamls(calls)]
    assert got == [(r.batch_size, r.num_layers, r.max_seq_length, r.rank, r.iters, True) for r in gpu_fit.LADDER]
    assert sum("Metal OOM in mlx_lm.lora" in d for d in rep.details) == 3
    assert any("Trained with r3-smallest" in d for d in rep.details)


def test_oom_on_last_rung_skips_cleanly(tmp_path):
    calls = []
    j, kb = make_job(tmp_path, host_runner(calls, lora=["oom"] * 4))
    manifest = (kb / "datasets" / "manifest.json").read_text()
    rep = j.run()
    assert rep.skipped
    assert rep.skipped_reason.startswith("training failed: Metal OOM on every ladder rung")
    assert len(lora_calls(calls)) == len(gpu_fit.LADDER)
    assert "SKIPPED" in report_text(kb)
    assert (kb / "datasets" / "manifest.json").read_text() == manifest


def test_non_oom_failure_is_not_retried(tmp_path):
    calls = []
    j, _ = make_job(tmp_path, host_runner(calls, lora=["error", "ok"]))
    rep = j.run()
    assert rep.skipped and rep.skipped_reason.startswith("training failed") and "bad dataset" in rep.skipped_reason
    assert len(lora_calls(calls)) == 1


def test_oom_detection():
    assert gpu_fit.is_oom(METAL_OOM)
    assert not gpu_fit.is_oom("ValueError: bad dataset")


def test_main_exits_0_on_gpu_skip(tmp_path, monkeypatch):
    rep = jmod.TrainingReport(adapter_id="", date="d", skipped=True,
                              skipped_reason="pre-flight: no ladder rung fits beside :8000")
    monkeypatch.setattr(jmod.LoRATrainingJob, "run", lambda self: rep)
    monkeypatch.setattr(jmod.LoRATrainingJob, "_guard",
                        lambda self, health_only: type("G", (), {"summary": lambda s: "guard ok"})())
    assert jmod.main([]) == 0


# ---------------------------------------------------------------------------
# 6. Dry-run / fit-check: verdict without training
# ---------------------------------------------------------------------------


def _dry(tmp_path, gpu):
    calls = []
    j, kb = make_job(tmp_path, host_runner(calls), gpu=gpu)
    j._client_factory = make_clients()[0]
    lines, verdict = j.dry_run()
    return "\n".join(lines), verdict, calls, kb


def test_dry_run_reports_fit(tmp_path):
    text, verdict, calls, kb = _dry(tmp_path, fitting_gpu)
    assert "## GPU fit (factory-99; :8000 stays up)" in text
    assert ":8000 GPU (footprint IOAccelerator): 20480 MB" in text
    assert "Metal ceiling (iogpu.wired_limit_mb): 49152 MB" in text
    assert "**GPU fit:** FIT — r0-default" in text
    assert "| r0-default | batch 1, 4 layers, seq 768, rank 16, iters 100 |" in text
    assert verdict.startswith("would train with r0-default") or verdict == "would skip: mlx_lm not importable"
    assert lora_calls(calls) == [] and not list((kb / "reports").glob("lora-*.md"))
    assert lora_pause.TrainingPause().held() is None and not lora_pause.pause_path().exists()


def test_dry_run_reports_no_fit(tmp_path, monkeypatch):
    monkeypatch.setattr("importlib.util.find_spec", lambda name, *a: object())
    text, verdict, calls, _ = _dry(tmp_path, lambda: fitting_gpu(server_gpu_mb=40000))
    assert "**GPU fit:** NO FIT" in text and "| r3-smallest |" in text
    assert verdict.startswith("would skip (pre-flight): NO FIT")
    assert lora_calls(calls) == []


def test_dry_run_reports_unmeasurable_as_gap_not_number(tmp_path, monkeypatch):
    monkeypatch.setattr("importlib.util.find_spec", lambda name, *a: object())
    snap = gpu_fit.GpuSnapshot(ceiling_mb=49152, errors=["no process listening on :8000 (cannot measure its GPU footprint)"])
    text, verdict, calls, _ = _dry(tmp_path, lambda: snap)
    assert "GAP: no process listening on :8000" in text
    assert ":8000 GPU (footprint IOAccelerator): not measured" in text
    assert "UNKNOWN, fail closed" in text and verdict.startswith("would skip (pre-flight)")
    assert lora_calls(calls) == []


def test_fit_check_cli_exit_codes(monkeypatch, capsys):
    monkeypatch.setattr(jmod.LoRATrainingJob, "_gpu_snapshot", lambda self: fitting_gpu())
    assert jmod.main(["fit-check"]) == 0
    assert "GPU fit:** FIT" in capsys.readouterr().out
    monkeypatch.setattr(jmod.LoRATrainingJob, "_gpu_snapshot", lambda self: fitting_gpu(server_gpu_mb=45000))
    assert jmod.main(["fit-check"]) == 1


# ===========================================================================
# factory-100: post-train eval ignores the weekly run itself; pause held
# through serve/eval; --eval-only for an already-trained adapter.
#
# Fixtures only: the process tree, pgrep, `hermes cron list` and
# cron/jobs.json are fakes; mlx_lm.fuse / launchctl go to make_runner; the
# candidate and :8000 are FakeClient (no network); promotion is the
# mock_factory_report recorder (never promote-adapter.sh).
# ===========================================================================

from datetime import datetime, timezone  # noqa: E402

from factory.tuning import promotion_gate as gate  # noqa: E402
from tests.test_qwen_lora import (  # noqa: E402
    FakeClient,
    _adapter,
    _bench_records,
    make_benchmark_file,
    make_kb,
    make_runner,
)

INCIDENT_AT = datetime(2026, 11, 27, 8, 1, tzinfo=jmod.LA_TZ)  # 8:01 AM PT, outside dreaming
SELF = 400
# hermes gateway -> cron 16583f8854d4 -> wrapper -> lora-cron.sh -> python -m
# factory.tuning.job (pid 400, "self") -> mlx_lm.fuse.  Pid 200 is given a
# `hermes chat` command line so the agent pgrep pattern really matches an ancestor.
SELF_TREE = (
    "  PID  PPID ARGS\n"
    "  100     1 /opt/hermes/bin/python /opt/hermes/bin/hermes gateway run\n"
    "  200   100 hermes chat --cron 16583f8854d4 qwen-lora-weekly\n"
    "  300   200 bash $HOME/.hermes/scripts/lora-cron-wrapper.sh\n"
    "  310   300 bash /repo/ops/tuning/lora-cron.sh\n"
    "  400   310 /venv/bin/python -m factory.tuning.job\n"
    "  500   400 /venv/bin/python -m mlx_lm.fuse --model m --save-path /tmp/x.partial\n"
)
FACTORY_JOB = "  600   100 bash $HOME/.hermes/scripts/factory-job.sh factory-41-x hermes 2\n"
OTHER_CHAT = "  700     1 hermes chat -q someone-else\n"


def self_tree_runner(agent_pids="200 400 500", extra_ps="", cron_results=None,
                     dreaming=(), calls=None, tree=SELF_TREE):
    """Fake host while the weekly cron is in flight.

    *cron_results*: (rc, stdout) for successive `hermes cron list` calls (the
    last one repeats); default: the nested call fails (rc 1).  Every pid in
    *extra_ps* also matches the agent pgrep pattern.
    """
    cron_results = list(cron_results or [(1, "")])
    base = make_runner(calls=calls)
    extra_pids = [ln.split()[0] for ln in extra_ps.splitlines() if ln.strip()]

    def run(cmd):
        if cmd[0] == "pgrep":
            if calls is not None:
                calls.append(cmd)
            pat = cmd[-1]
            if pat == jmod._AGENT_PATTERN:
                pids = " ".join(agent_pids.split() + extra_pids)
                return _Res(0, pids) if pids else _Res(1, "")
            if any(d in pat for d in dreaming):
                return _Res(0, "4242\n")
            return _Res(1, "")
        if cmd[0] == "ps":
            return _Res(0, tree + extra_ps)
        if cmd[:3] == ["hermes", "cron", "list"]:
            if calls is not None:
                calls.append(cmd)
            rc, out = cron_results.pop(0) if len(cron_results) > 1 else cron_results[0]
            return _Res(rc, out)
        return base(cmd)
    return run


def write_cron_jobs(hh: Path, extra=()):
    p = hh / "cron" / "jobs.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    jobs = [
        {"id": "16583f8854d4", "name": "qwen-lora-weekly", "enabled": True, "state": "scheduled"},
        {"id": "k5", "name": "factory-kanban-orchestrator", "enabled": True, "state": "scheduled"},
        {"id": "old", "name": "fj-factory-90-x-r1", "enabled": False, "state": "completed"},
        {"id": "pz", "name": "fj-factory-46e-x-r1", "enabled": True, "state": "paused"},
    ] + list(extra)
    p.write_text(json.dumps({"jobs": jobs}))
    return p


def idle(runner, jobs_dir=None, now=INCIDENT_AT, cron_jobs=None):
    return jmod.is_factory_idle(runner=runner, jobs_dir=jobs_dir, now=now, exclude_self=True,
                                self_pid=SELF, cron_jobs_path=cron_jobs)


# -- 1. idle check: ignore self, not factory work ---------------------------


def test_idle_when_only_the_weekly_lora_run_is_in_flight(tmp_path):
    cj = write_cron_jobs(tmp_path / "hermes")
    assert idle(self_tree_runner(), cron_jobs=cj) is True
    # The strict (orchestrator) check used elsewhere is unchanged.
    assert jmod.is_factory_idle(runner=self_tree_runner(), now=INCIDENT_AT) is False


def test_nested_cron_list_failure_alone_does_not_mark_busy(tmp_path):
    cj = write_cron_jobs(tmp_path / "hermes")
    calls = []
    assert idle(self_tree_runner(calls=calls), cron_jobs=cj) is True
    assert len([c for c in calls if c[:3] == ["hermes", "cron", "list"]]) == jmod.CRON_LIST_ATTEMPTS
    # A retry that succeeds is used as-is (no jobs.json needed).
    ok = [(1, ""), (0, "16583f8854d4 [active]\n    Name: qwen-lora-weekly\n")]
    assert idle(self_tree_runner(cron_results=ok), cron_jobs=tmp_path / "missing.json") is True


def test_cron_probe_still_fails_closed_when_factory_work_cannot_be_ruled_out(tmp_path):
    assert idle(self_tree_runner(), cron_jobs=tmp_path / "missing.json") is False
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert idle(self_tree_runner(), cron_jobs=bad) is False
    why = jmod.factory_busy_reason(runner=self_tree_runner(), now=INCIDENT_AT, exclude_self=True,
                                   self_pid=SELF, cron_jobs_path=bad)
    assert "cron probe failed" in why


@pytest.mark.parametrize("busy", ["factory-job", "fj-cron-list", "fj-jobs-json", "status",
                                  "dreaming-window", "dreaming-process", "dreaming-lock",
                                  "other-chat"])
def test_real_factory_work_still_blocks_alongside_the_weekly_run(tmp_path, busy):
    hh = tmp_path / "hermes"
    jobs = make_jobs(tmp_path)
    kw = {}
    now = INCIDENT_AT
    extra = []
    if busy == "factory-job":
        kw["extra_ps"] = FACTORY_JOB  # a sibling under the same Hermes gateway
    elif busy == "other-chat":
        kw["extra_ps"] = OTHER_CHAT
    elif busy == "fj-cron-list":
        kw["cron_results"] = [(0, "abc [active]\n    Name: fj-factory-41-x-r2\n")]
    elif busy == "fj-jobs-json":
        extra = [{"id": "f41", "name": "fj-factory-41-x-r2", "enabled": True, "state": "scheduled"}]
    elif busy == "status":
        (jobs / "factory-41-x.r2.status").write_text("running engine=hermes\n")
    elif busy == "dreaming-window":
        now = datetime(2026, 11, 27, 4, 0, tzinfo=jmod.LA_TZ)
    elif busy == "dreaming-process":
        kw["dreaming"] = ("factory.memory.dreaming",)
    elif busy == "dreaming-lock":
        lock = hh / "logs" / "dreaming-state" / "running.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text("pid=1\n")
    cj = write_cron_jobs(hh, extra)
    assert idle(self_tree_runner(**kw), jobs_dir=jobs, now=now, cron_jobs=cj) is False


def test_factory_job_ancestor_is_never_excluded(tmp_path):
    """Only lora-run ancestors are ignored; a factory-job.sh above us still counts."""
    cj = write_cron_jobs(tmp_path / "hermes")
    tree = SELF_TREE.replace("bash /repo/ops/tuning/lora-cron.sh",
                             "bash factory-job.sh factory.tuning.job-card hermes 1")
    assert idle(self_tree_runner(agent_pids="310", tree=tree), cron_jobs=cj) is False


def test_agent_probe_failure_fails_closed(tmp_path):
    cj = write_cron_jobs(tmp_path / "hermes")
    inner = self_tree_runner()

    def run(cmd):
        if cmd[0] == "pgrep" and cmd[-1] == jmod._AGENT_PATTERN:
            return _Res(3, "")
        return inner(cmd)

    assert idle(run, cron_jobs=cj) is False


def test_serve_candidate_ignores_the_weekly_run_but_not_a_factory_job(tmp_path):
    aid = "adapter-20261031-1"
    _adapter(tmp_path, aid)
    cj = write_cron_jobs(tmp_path / "hermes")
    factory_fn, _ = make_clients()
    cand = jmod.serve_candidate(aid, runner=self_tree_runner(), client_factory=factory_fn,
                                timeout_s=0, sleep=lambda s: None, self_pid=SELF, cron_jobs_path=cj)
    assert cand.endpoint.base_url == "http://127.0.0.1:8001/v1"
    assert jmod.stop_candidate(runner=make_runner())
    calls = []
    with pytest.raises(jmod.CandidateServeError, match="not idle: a factory job"):
        jmod.serve_candidate(aid, runner=self_tree_runner(extra_ps=FACTORY_JOB, calls=calls),
                             client_factory=factory_fn, self_pid=SELF, cron_jobs_path=cj)
    assert not [c for c in calls if c[0] == "launchctl" or c[1:3] == ["-m", "mlx_lm.fuse"]]


# -- 2. full weekly run: eval happens; pause held through serve/eval --------


def _weekly(tmp_path, runner, **client_kw):
    kb, jobs, flags = ready(tmp_path)
    jmod.save_promotion_state(  # not the first promotion
        {"promotions": [{"adapter_id": "adapter-20261024-1", "date": "2026-10-24"}]}, kb_root=kb)
    factory_fn, log = make_clients(**client_kw)
    j = jmod.LoRATrainingJob(
        kb_root=str(kb), flags_path=str(flags), jobs_dir=str(jobs), runner=runner,
        now=datetime(2026, 10, 31, 15, 0, tzinfo=timezone.utc),
        benchmark_path=str(make_benchmark_file(kb, _bench_records())),
        client_factory=factory_fn, sleep=lambda s: None, self_pid=SELF,
        requeue=lambda item: True,
    )
    return j, kb, log


def test_weekly_run_evaluates_when_nested_cron_list_fails(tmp_path, mock_factory_report):
    """The 27 Nov 2026 failure: trained, then 'Candidate not served: factory is not idle'."""
    write_cron_jobs(tmp_path / "hermes")
    j, kb, log = _weekly(tmp_path, self_tree_runner())
    rep = j.run()
    assert not rep.skipped
    assert not any("Candidate not served" in d for d in rep.details), rep.details
    assert rep.benchmark_score_adapter == 1.0 and rep.benchmark_score_base is not None
    assert rep.promoted is True and mock_factory_report == [(rep.adapter_id, True)]
    assert gate.load_eval_record(kb, rep.adapter_id)["beats_baseline"] is True


def test_weekly_run_still_refuses_to_serve_when_a_factory_job_appears(tmp_path, mock_factory_report):
    """A factory job that shows up after training still blocks the candidate."""
    write_cron_jobs(tmp_path / "hermes")
    state = {"trained": False}
    quiet, busy = self_tree_runner(), self_tree_runner(extra_ps=FACTORY_JOB)

    def run(cmd):
        if len(cmd) > 2 and cmd[1:3] == ["-m", "mlx_lm.lora"]:
            state["trained"] = True
        return (busy if state["trained"] else quiet)(cmd)

    j, kb, log = _weekly(tmp_path, run)
    rep = j.run()
    assert any("Candidate not served: factory is not idle" in d for d in rep.details)
    assert rep.promoted is False and mock_factory_report == [] and log == []


def test_pause_held_through_serve_and_eval_and_released_after_stop(tmp_path, mock_factory_report):
    seen = {"fuse": None, "bootstrap": None, "bootout": None, "chat": []}
    base = make_runner()

    def run(cmd):
        held = lora_pause.TrainingPause().held() is not None
        if len(cmd) > 2 and cmd[1:3] == ["-m", "mlx_lm.fuse"]:
            seen["fuse"] = held
        if cmd[:2] == ["launchctl", "bootstrap"]:
            seen["bootstrap"] = held
        if cmd[:2] == ["launchctl", "bootout"]:
            seen["bootout"] = held
        return base(cmd)

    class Watch(FakeClient):
        def chat(self, messages, model=None, **kw):
            seen["chat"].append(lora_pause.TrainingPause().held() is not None)
            return super().chat(messages, model=model, **kw)

    j, kb, _ = _weekly(tmp_path, run)
    j._client_factory = lambda ep: Watch(ep, [])
    rep = j.run()
    assert not rep.skipped and rep.benchmark_score_adapter == 1.0
    assert seen["fuse"] and seen["bootstrap"] and seen["bootout"]
    assert seen["chat"] and all(seen["chat"])
    assert lora_pause.TrainingPause().held() is None
    d = rep.details
    served = next(i for i, x in enumerate(d) if x.startswith("Candidate adapter-"))
    resumed = next(i for i, x in enumerate(d) if x.startswith("Resumed metrics collector"))
    assert served < resumed


def test_pause_released_when_serve_or_eval_fails(tmp_path, mock_factory_report, monkeypatch):
    j, kb, _ = _weekly(tmp_path, make_runner())
    seen = {}

    def boom(*a, **k):
        seen["held"] = lora_pause.TrainingPause().held() is not None
        raise ValueError("benchmark exploded")

    monkeypatch.setattr(jmod, "benchmark_arm", boom)
    rep = j.run()
    assert seen["held"] is True
    assert lora_pause.TrainingPause().held() is None
    assert rep.promoted is False and mock_factory_report == []
    assert any("Candidate eval failed: ValueError" in d for d in rep.details)
    assert not jmod.candidate_plist_path().exists()


# -- 3. --eval-only ----------------------------------------------------------

EID = "adapter-20261127-1"


def trained_adapter(tmp_path, aid=EID, weights=True):
    d = tmp_path / "adapters" / lora_config.base_slug("mlx-community/Qwen3.6-35B-A3B-4bit") / aid
    d.mkdir(parents=True, exist_ok=True)
    if weights:
        (d / "adapters.safetensors").write_text("w")
    (d / "lora_config.yaml").write_text(yaml.safe_dump({
        "model": "mlx-community/Qwen3.6-35B-A3B-4bit", "num_layers": 4, "batch_size": 1, "max_seq_length": 768,
        "iters": 100, "lora_parameters": {"rank": 16}}))
    return d


def eval_job(tmp_path, runner, bench=True, prior=False, **client_kw):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    ds = kb / "datasets"
    with open(ds / "heldout-2026-11-27.jsonl", "w") as f:
        for i in range(5):
            f.write(json.dumps({"id": f"h{i}", "messages": [
                {"role": "user", "content": f"review {i}"},
                {"role": "assistant", "content": f"fix {i}"}]}) + "\n")
    (ds / "manifest.json").write_text(json.dumps({"new_since_last_training": 7}))
    if prior:
        jmod.save_promotion_state({"promotions": [{"adapter_id": "adapter-20261024-1"}]}, kb_root=kb)
    factory_fn, log = make_clients(**client_kw)
    j = jmod.LoRATrainingJob(
        kb_root=str(kb), flags_path=str(flags), jobs_dir=str(jobs), runner=runner,
        now=datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc),
        benchmark_path=str(make_benchmark_file(kb, _bench_records())) if bench else "",
        client_factory=factory_fn, sleep=lambda s: None, self_pid=SELF,
        requeue=lambda item: True,
    )
    return j, kb, log


@pytest.fixture
def no_training(monkeypatch):
    def nope(*a, **k):
        raise AssertionError("eval-only must not train")
    monkeypatch.setattr(jmod.LoRATrainingJob, "_train", nope)
    monkeypatch.setattr(jmod.LoRATrainingJob, "_train_ladder", nope)


def test_eval_only_win_with_standing_approval_promotes_without_training(
        tmp_path, monkeypatch, mock_factory_report, no_training):
    monkeypatch.setenv(gate.STANDING_APPROVAL_ENV, "1")
    trained_adapter(tmp_path)
    write_cron_jobs(tmp_path / "hermes")
    calls, seen = [], []

    class Watch(FakeClient):
        def chat(self, messages, model=None, **kw):
            seen.append(lora_pause.TrainingPause().held() is not None)
            return super().chat(messages, model=model, **kw)

    j, kb, _ = eval_job(tmp_path, self_tree_runner(calls=calls))  # nested cron list fails too
    j._client_factory = lambda ep: Watch(ep, [])
    rep = j.eval_only(EID)
    assert not rep.skipped and rep.adapter_id == EID
    assert rep.benchmark_score_adapter == 1.0 and rep.heldout_score_adapter > rep.heldout_score_base
    assert rep.promoted is True and mock_factory_report == [(EID, True)]
    assert gate.eval_beats_baseline(kb, EID)[0] is True
    assert lora_calls(calls) == []
    fuse = [c for c in calls if c[1:3] == ["-m", "mlx_lm.fuse"]]
    assert len(fuse) == 1 and fuse[0][fuse[0].index("--adapter-path") + 1].endswith(EID)
    assert seen and all(seen) and lora_pause.TrainingPause().held() is None
    assert not jmod.candidate_plist_path().exists()  # candidate stopped
    assert json.loads((kb / "datasets" / "manifest.json").read_text())["new_since_last_training"] == 7
    assert any("Eval-only (no training)" in d for d in rep.details)
    reports = list((tmp_path / "hermes" / "handoffs" / "reports").glob("*-qwen-lora-eval-only.md"))
    assert len(reports) == 1 and f"Promoted: {EID}" in reports[0].read_text()


def test_eval_only_win_without_standing_approval_only_notifies(
        tmp_path, monkeypatch, mock_factory_report, no_training):
    monkeypatch.delenv(gate.STANDING_APPROVAL_ENV, raising=False)
    notified = []
    monkeypatch.setattr(jmod.LoRATrainingJob, "_notify_candidate", lambda self, a, d: notified.append(a))
    trained_adapter(tmp_path)
    j, kb, _ = eval_job(tmp_path, make_runner())
    rep = j.eval_only(EID)
    assert rep.promoted is False and mock_factory_report == [] and notified == [EID]


@pytest.mark.parametrize("why", ["margin", "no-benchmark"])
def test_eval_only_miss_does_not_promote(tmp_path, monkeypatch, mock_factory_report, no_training, why):
    monkeypatch.setenv(gate.STANDING_APPROVAL_ENV, "1")
    trained_adapter(tmp_path)
    if why == "margin":
        j, kb, _ = eval_job(tmp_path, make_runner(), prior=True, candidate_answers=False)
    else:
        j, kb, _ = eval_job(tmp_path, make_runner(), prior=True, bench=False)
    rep = j.eval_only(EID)
    assert not rep.skipped and rep.promoted is False and mock_factory_report == []
    assert gate.eval_beats_baseline(kb, EID)[0] is False
    if why == "no-benchmark":
        assert "no benchmark configured" in rep.eval_error
        assert any(d.startswith("Not promoted: eval error: ") for d in rep.details)
    assert not jmod.fused_model_dir(EID).exists()  # not kept: fused copy removed
    assert lora_pause.TrainingPause().held() is None


@pytest.mark.parametrize("case", ["bad-id", "traversal", "missing", "no-weights"])
def test_eval_only_bad_adapter_fails_cleanly(tmp_path, mock_factory_report, no_training, case):
    aid = {"bad-id": "adapter-x", "traversal": "../adapter-20261127-1"}.get(case, EID)
    if case == "no-weights":
        trained_adapter(tmp_path, weights=False)
    calls = []
    j, kb, _ = eval_job(tmp_path, make_runner(calls=calls))
    rep = j.eval_only(aid)
    assert rep.skipped and not rep.promoted
    expect = {"bad-id": "invalid adapter id", "traversal": "invalid adapter id",
              "missing": "adapter not found", "no-weights": "no trained weights"}[case]
    assert expect in rep.skipped_reason
    assert calls == [] and mock_factory_report == []
    assert not lora_pause.pause_path().exists()
    assert gate.load_eval_record(kb, EID) is None


def test_eval_only_waits_when_factory_busy(tmp_path, mock_factory_report, no_training):
    trained_adapter(tmp_path)
    calls = []
    busy = make_runner(crons="abc [active]\n    Name: fj-factory-41-x-r2\n", calls=calls)
    j, kb, _ = eval_job(tmp_path, busy)
    rep = j.eval_only(EID)
    assert rep.skipped and rep.skipped_reason.startswith("factory is not idle")
    assert not [c for c in calls if c[0] == "launchctl" or c[1:3] == ["-m", "mlx_lm.fuse"]]
    assert not lora_pause.pause_path().exists()


def test_eval_only_cli_exit_codes(monkeypatch, capsys):
    assert jmod.main(["--eval-only"]) == 1
    assert jmod.main(["--eval-only", "not-an-adapter"]) == 1
    assert "invalid adapter id" in capsys.readouterr().out
    monkeypatch.setattr(jmod.LoRATrainingJob, "eval_only",
                        lambda self, aid: self._skip("factory is not idle (active round or cron)"))
    assert jmod.main(["--eval-only", EID]) == 2
    monkeypatch.setattr(jmod.LoRATrainingJob, "eval_only",
                        lambda self, aid: jmod.TrainingReport(adapter_id=aid, date="2026-11-27"))
    assert jmod.main(["--eval-only", EID]) == 0


def test_cron_script_maps_lora_eval_only_env(tmp_path):
    """LORA_EVAL_ONLY maps to --eval-only (checked statically; never run against the host)."""
    text = (REPO / "ops" / "tuning" / "lora-cron.sh").read_text()
    assert 'set -- --eval-only "$LORA_EVAL_ONLY"' in text
    wrapper = (REPO / "ops" / "tuning" / "lora-cron-wrapper.sh").read_text()
    assert "LORA_EVAL_ONLY=adapter-20261127-1" in wrapper


# ===========================================================================
# 7. Regression: clock-independent autouse fixture
# ===========================================================================


class _Clock0330(datetime):
    """Wall clock frozen at 03:30 PT, inside the dreaming window."""

    @classmethod
    def now(cls, tz=None):
        t = datetime(2026, 11, 30, 3, 30, tzinfo=jmod.LA_TZ)
        return t.astimezone(tz) if tz else t.replace(tzinfo=None)


def test_fixture_makes_serve_candidate_clock_independent_at_0330pt(tmp_path, monkeypatch):
    """factory-125: with the real clock at 03:30 PT, serve_candidate is not refused."""
    monkeypatch.setattr(jmod, "datetime", _Clock0330)
    assert jmod.datetime.now(jmod.LA_TZ).hour == 3
    # Explicit `now` still reaches the real window check.
    assert jmod.in_dreaming_window(datetime(2026, 11, 30, 3, 30, tzinfo=jmod.LA_TZ)) is True
    assert jmod.in_dreaming_window() is False
    assert jmod._is_dreaming_running() is False  # no real pgrep

    aid = "adapter-20261031-1"
    _adapter(tmp_path, aid)
    cj = write_cron_jobs(tmp_path / "hermes")
    factory_fn, _ = make_clients()
    cand = jmod.serve_candidate(aid, runner=self_tree_runner(), client_factory=factory_fn,
                                timeout_s=0, sleep=lambda s: None, self_pid=SELF, cron_jobs_path=cj)
    assert cand.endpoint.base_url == "http://127.0.0.1:8001/v1"


@pytest.mark.live_dreaming_probes
def test_without_fixture_real_clock_in_window_still_refuses(tmp_path, monkeypatch):
    """Production behaviour unchanged: inside 03:00-05:30 PT the candidate is refused."""
    monkeypatch.setattr(jmod, "datetime", _Clock0330)
    assert jmod.in_dreaming_window() is True
    aid = "adapter-20261031-1"
    _adapter(tmp_path, aid)
    cj = write_cron_jobs(tmp_path / "hermes")
    factory_fn, _ = make_clients()
    calls = []
    with pytest.raises(jmod.CandidateServeError, match="dreaming"):
        jmod.serve_candidate(aid, runner=self_tree_runner(calls=calls), client_factory=factory_fn,
                             timeout_s=0, sleep=lambda s: None, self_pid=SELF, cron_jobs_path=cj)
    assert not [c for c in calls if c[0] == "launchctl" or c[1:3] == ["-m", "mlx_lm.fuse"]]
