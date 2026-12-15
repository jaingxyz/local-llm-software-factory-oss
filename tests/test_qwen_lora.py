"""Tests for factory.tuning — QLoRA fine-tuning of Qwen on review/fix pairs (card 38).

Rules:
- tmp_path trees only: temp KB root, temp HERMES_HOME. The real
  ~/code/garvis-memory and ~/.hermes are never touched.
- Process and cron checks run through a stub runner (no real pgrep/hermes),
  so results do not depend on what is running on the machine.
- The model is a fake callable; no network. Cost: $0.
- MLX/training and the server are never started — all tests mock these.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tests.toolchain_env import broken_shim_dir  # noqa: E402
from tests.lora_env import lora_test_env  # noqa: E402

from factory.tuning import (  # noqa: E402
    LoRATrainingJob,
    PromotionDecision,
    TrainingConfig,
    TrainingReport,
    compute_promotion_decision,
    convert_to_chat_format,
    count_new_pairs,
    dedupe_records,
    evaluate_adapter,
    has_prior_promotion,
    is_factory_idle,
    LA_TZ,
    is_lora_enabled,
    load_jsonl,
    load_promotion_state,
    load_heldout_ids,
    persist_heldout_ids,
    promote_adapter,
    record_promotion,
    save_promotion_state,
    split_dataset,
    update_manifest_after_training,
    build_serve_invocation,
    validate_adapter_id,
    PROMOTION_STATE_FILE,
    CandidateServeError,
    candidate_endpoint,
    candidate_plist_path,
    extract_code_files,
    fuse_adapter,
    fused_model_dir,
    run_benchmark,
    score_canary_cards,
    serve_candidate,
    stop_candidate,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def mock_factory_report(tmp_path, monkeypatch):
    """Safety: shadow factory-report.sh and redirect ADAPTERS_DIR to tmp_path."""
    adapters_dir = tmp_path / "adapters"
    adapters_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FACTORY_LORA_ADAPTERS_DIR", str(adapters_dir))
    import factory.tuning.job as jmod
    import factory.tuning as fmod
    monkeypatch.setattr(jmod, "ADAPTERS_DIR", adapters_dir)
    monkeypatch.setattr(fmod, "ADAPTERS_DIR", adapters_dir)
    # Safety: fused copies and the candidate LaunchAgent plist stay in
    # tmp_path; the real ~/Library/LaunchAgents is never written.
    fused_dir = tmp_path / "fused"
    monkeypatch.setenv("FACTORY_LORA_FUSED_MODELS_DIR", str(fused_dir))
    monkeypatch.setattr(jmod, "FUSED_MODELS_DIR", fused_dir)
    monkeypatch.setattr(fmod, "FUSED_MODELS_DIR", fused_dir)
    monkeypatch.setenv("LA_DIR", str(tmp_path / "LaunchAgents"))
    monkeypatch.setenv("FACTORY_LORA_FUSE_MIN_FREE_GB", "0")
    monkeypatch.delenv("FACTORY_LORA_CANDIDATE_PORT", raising=False)
    monkeypatch.delenv("FACTORY_LORA_PROMOTION_MARGIN", raising=False)
    fake_rapid = tmp_path / "fake-rapid-mlx"
    fake_rapid.write_text("#!/bin/bash\nexit 0\n")
    fake_rapid.chmod(0o755)
    monkeypatch.setenv("RAPID_MLX_BIN", str(fake_rapid))

    fake_report = tmp_path / "mock-factory-report.sh"
    fake_report.write_text("#!/bin/bash\nexit 0\n")
    fake_report.chmod(0o755)
    monkeypatch.setenv("FACTORY_REPORT", str(fake_report))
    fakebin = tmp_path / "test_fakebin"
    fakebin.mkdir(exist_ok=True)
    f = fakebin / "factory-report.sh"
    f.write_text("#!/bin/bash\nexit 0\n")
    f.chmod(0o755)
    path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{fakebin}:{path}")

    # Safety: the job's only promotion path is promote-adapter.sh, which
    # reloads the real LaunchAgent.  Replace it with a recorder.
    promote_calls = []

    def fake_promote(adapter_id, kb_root=None, force=False):
        promote_calls.append((adapter_id, force))
        jmod.record_promotion(adapter_id, kb_root)
        return True

    monkeypatch.setattr(jmod, "promote_adapter", fake_promote)

    # factory-99 safety: the GPU pre-flight never runs lsof/footprint/ioreg
    # or reads the real HF cache, and the training pause file is in tmp_path
    # (the real ~/.hermes pause never changes; no round is ever re-queued).
    from factory.tuning import gpu_fit
    monkeypatch.setattr(gpu_fit, "probe_gpu", lambda runner=None, port=8000: fitting_gpu())
    monkeypatch.setattr(gpu_fit, "model_info", lambda base_model: measured_model())
    monkeypatch.setenv("FACTORY_LORA_PAUSE_FILE", str(tmp_path / "lora-training-pause.json"))
    from factory.runner import memory_degrade
    monkeypatch.setattr(memory_degrade, "queue_round", lambda item, **kw: False)
    return promote_calls


def record_base(adapter_dir, base="mlx-community/Qwen3.6-35B-A3B-4bit"):
    """An adapter folder records the base it was trained on (lora_config.yaml 'model')."""
    cfg = Path(adapter_dir) / "lora_config.yaml"
    if not cfg.exists():
        cfg.write_text(json.dumps({"model": base}))


def fitting_gpu(server_gpu_mb=20480, ceiling_mb=49152):
    """GPU snapshot as measured on 2026-11-26 (:8000 20 GB IOAccelerator, 48 GB ceiling)."""
    from factory.tuning import gpu_fit
    return gpu_fit.GpuSnapshot(ceiling_mb=ceiling_mb, server_pids=[90290],
                               server_gpu_mb=server_gpu_mb, server_footprint_mb=21504)


def measured_model():
    from factory.tuning import gpu_fit
    return gpu_fit.ModelInfo(weights_mb=19800, weights_source="fixture")


def gen_output(text):
    """What ``mlx_lm.generate`` prints: separators, text, then stats."""
    return (
        "==========\n" + text + "\n==========\n"
        "Prompt: 42 tokens, 120.5 tokens-per-sec\n"
        "Generation: 12 tokens, 33.1 tokens-per-sec\n"
        "Peak memory: 19.8 GB\n"
    )


class _Res:
    def __init__(self, rc=0, stdout=""):
        self.returncode, self.stdout = rc, stdout


def make_runner(pids="", ps="", crons="", cron_rc=0, calls=None):
    """Stub for subprocess: pgrep / ps / hermes cron list."""
    def run(cmd):
        if calls is not None:
            calls.append(cmd)
        if cmd[0] == "pgrep":
            return _Res(0, pids) if pids else _Res(1, "")
        if cmd[0] == "ps":
            return _Res(0, ps)
        if cmd[:3] == ["hermes", "cron", "list"]:
            return _Res(cron_rc, crons)
        if len(cmd) > 2 and cmd[1:3] == ["-m", "mlx_lm.lora"]:
            return _Res(0, "Iter 100: Train loss 0.420, Val loss 0.510")
        if len(cmd) > 2 and cmd[1:3] == ["-m", "mlx_lm.generate"]:
            prompt = cmd[cmd.index("--prompt") + 1]
            if "--adapter-path" in cmd:
                # The adapter reproduces the reference fix ("fix <n>").
                return _Res(0, gen_output(prompt.replace("review", "fix")))
            return _Res(0, gen_output("unrelated base answer"))
        if len(cmd) > 2 and cmd[1:3] == ["-m", "mlx_lm.fuse"]:
            out = Path(cmd[cmd.index("--save-path") + 1])
            out.mkdir(parents=True, exist_ok=True)
            (out / "model.safetensors").write_text("fused")
            return _Res(0, "")
        if cmd[0] == "launchctl":
            return _Res(0, "")
        return _Res(1, "")
    return run


CHAT_CHECK_ANSWERS = {
    "Say hi.": "Hi there!",
    "Write a Python function add(a, b) that returns the sum of a and b.":
        "```python\ndef add(a, b):\n    return a + b\n```",
}


class FakeClient:
    """OpenAI-compatible stub for one endpoint (no network).

    :8000 always answers as the base; the candidate port answers only once
    its LaunchAgent plist exists (i.e. after serve_candidate wrote it).  The
    candidate turns "review" into "fix" (the reference answer); the base
    doesn't.  For canary-card prompts the candidate returns a passing test.
    """

    def __init__(self, endpoint, log, candidate_answers=True, base_up=True):
        self.endpoint, self.log = endpoint, log
        self.candidate_answers, self.base_up = candidate_answers, base_up

    @property
    def is_candidate(self):
        return ":8000/" not in self.endpoint.base_url

    def models(self):
        if self.is_candidate:
            if not candidate_plist_path().exists():
                raise OSError("connection refused")
            return [str(fused_model_dir("adapter-20261031-1"))]
        if not self.base_up:
            raise OSError("connection refused")
        return ["qwen3.6-35b-4bit"]

    def chat(self, messages, model=None, **kw):
        prompt = messages[-1]["content"]
        self.log.append((self.endpoint.base_url, model, prompt))
        if prompt in CHAT_CHECK_ANSWERS:  # post-promotion chat smoke check: a clean answer
            return {"choices": [{"message": {"content": CHAT_CHECK_ANSWERS[prompt]},
                                 "finish_reason": "stop"}]}
        if self.is_candidate and self.candidate_answers:
            if "# file:" in prompt:
                text = "```python\n# file: test_card.py\ndef test_ok():\n    assert True\n```"
            else:
                text = prompt.replace("review", "fix")
        else:
            text = "unrelated base answer"
        return {"choices": [{"message": {"content": text}}]}


def make_clients(log=None, **kw):
    log = [] if log is None else log
    return (lambda ep: FakeClient(ep, log, **kw)), log


IDLE = make_runner()


def make_kb(tmp_path: Path) -> Path:
    root = tmp_path / "kb"
    for t in ("policy", "preference", "fact", "episodic", "trace", "reports", "datasets"):
        (root / t).mkdir(parents=True)
    return root


def make_flags(tmp_path: Path, extra: str = "") -> Path:
    p = tmp_path / "factory-flags.yaml"
    p.write_text("kb_mcp: on\npersonal_memory: readonly\n" + extra)
    return p


def make_jobs(tmp_path: Path) -> Path:
    j = tmp_path / "hermes" / "handoffs" / "jobs"
    j.mkdir(parents=True)
    return j


def make_dataset_file(
    kb_root: Path, date: str, records: list[dict]
) -> Path:
    """Write a review-fix JSONL file to the datasets directory."""
    datasets_dir = kb_root / "datasets"
    path = datasets_dir / f"review-fix-{date}.jsonl"
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")
    # Also write manifest
    manifest = {
        "total_pairs": len(records),
        "new_since_last_training": len(records),
        "files": {path.name: len(records)},
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    (datasets_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return path


def make_benchmark_file(kb_root: Path, records: list[dict]) -> Path:
    """Write a benchmark JSONL file."""
    datasets_dir = kb_root / "datasets"
    path = datasets_dir / "lora-benchmark.jsonl"
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")
    return path


def job(
    tmp_path, kb, jobs, now=None, runner=IDLE,
    flags=None, benchmark_records=None, evaluate_fn=None,
):
    """Create a LoRATrainingJob with test defaults."""
    flags_path = str(flags or make_flags(tmp_path))
    benchmark_path = None
    if benchmark_records:
        benchmark_path = str(make_benchmark_file(kb, benchmark_records))
    return LoRATrainingJob(
        kb_root=str(kb),
        flags_path=flags_path,
        jobs_dir=str(jobs),
        runner=runner,
        now=now or datetime(2026, 10, 31, 8, 0, tzinfo=timezone.utc),
        benchmark_path=benchmark_path,
        evaluate_fn=evaluate_fn,
    )


# ---------------------------------------------------------------------------
# Flag checks
# ---------------------------------------------------------------------------


def test_lora_flag_off_by_default(tmp_path):
    flags = make_flags(tmp_path)
    assert is_lora_enabled(flags_path=str(flags)) is False


def test_lora_flag_on_when_set(tmp_path):
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    assert is_lora_enabled(flags_path=str(flags)) is True


def test_lora_flag_invalid_falls_back_to_off(tmp_path):
    flags = make_flags(tmp_path, "qwen_lora: maybe\n")
    assert is_lora_enabled(flags_path=str(flags)) is False


# ---------------------------------------------------------------------------
# Idle gate
# ---------------------------------------------------------------------------


# Clock anchors in America/Los_Angeles so idle tests do not depend on
# the machine's wall clock (the 03:00–05:30 PT dreaming window).
_OUTSIDE = datetime(2026, 11, 26, 11, 18, tzinfo=LA_TZ)
_SUNDAY_2AM = datetime(2026, 11, 29, 2, 0, tzinfo=LA_TZ)
_WINDOW_START = datetime(2026, 11, 26, 3, 0, tzinfo=LA_TZ)
_WINDOW_MID = datetime(2026, 11, 26, 4, 15, tzinfo=LA_TZ)
_WINDOW_END = datetime(2026, 11, 26, 5, 30, tzinfo=LA_TZ)
_BEFORE_WINDOW = datetime(2026, 11, 26, 2, 59, tzinfo=LA_TZ)
_AFTER_WINDOW = datetime(2026, 11, 26, 5, 31, tzinfo=LA_TZ)
_DREAMING_CRONS = "  abc [active]\n    Name:      garvis-dreaming\n"


def _dreaming_runner(pgrep_patterns=(), crons=_DREAMING_CRONS):
    """Stub runner: enabled garvis-dreaming, optional live dreaming pgrep hits.

    Unlike make_runner(pids=...), pgrep for factory-job / agents stays empty
    so a dreaming-process test does not also trip is_local_agent_running.
    """
    def run(cmd):
        if cmd and cmd[0] == "pgrep":
            pat = cmd[2] if len(cmd) > 2 else ""
            if any(p in pat for p in pgrep_patterns):
                return _Res(0, "4242\n")
            return _Res(1, "")
        if cmd and cmd[0] == "ps":
            return _Res(0, "  PID  PPID ARGS\n")
        if cmd[:3] == ["hermes", "cron", "list"]:
            return _Res(0, crons)
        return _Res(1, "")
    return run


def test_idle_when_nothing_runs():
    assert is_factory_idle(runner=IDLE, now=_OUTSIDE) is True


def test_not_idle_when_agent_process_runs():
    runner = make_runner(pids="4242\n", ps="  PID  PPID ARGS\n 4242 1 bash factory-job.sh c hermes 2\n")
    assert is_factory_idle(runner=runner, now=_OUTSIDE) is False


def test_not_idle_when_fj_cron_scheduled():
    runner = make_runner(crons="  abc [active]\n    Name:      fj-factory-40-x-r2\n")
    assert is_factory_idle(runner=runner, now=_OUTSIDE) is False


def test_idle_when_non_fj_cron_only():
    runner = make_runner(crons="  abc [active]\n    Name:      hermes-sweep\n    Name:      kanban-tick\n")
    assert is_factory_idle(runner=runner, now=_OUTSIDE) is True


def test_idle_when_garvis_dreaming_only_scheduled_outside_window():
    """Regression: an enabled garvis-dreaming schedule is not itself busy."""
    runner = _dreaming_runner()
    assert is_factory_idle(runner=runner, now=_OUTSIDE) is True
    assert is_factory_idle(runner=runner, now=_SUNDAY_2AM) is True
    assert is_factory_idle(runner=runner, now=_BEFORE_WINDOW) is True
    assert is_factory_idle(runner=runner, now=_AFTER_WINDOW) is True


def test_not_idle_inside_dreaming_window_even_if_schedule_only():
    runner = _dreaming_runner()
    assert is_factory_idle(runner=runner, now=_WINDOW_START) is False
    assert is_factory_idle(runner=runner, now=_WINDOW_MID) is False
    assert is_factory_idle(runner=runner, now=_WINDOW_END) is False


def test_not_idle_when_dreaming_process_runs_outside_window():
    for pat in ("garvis-dreaming", "dreaming-cron.sh", "factory.memory.dreaming"):
        runner = _dreaming_runner(pgrep_patterns=(pat,))
        assert is_factory_idle(runner=runner, now=_SUNDAY_2AM) is False, pat


def test_not_idle_when_dreaming_lock_held_outside_window(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    lock = tmp_path / "hermes" / "logs" / "dreaming-state" / "running.lock"
    lock.parent.mkdir(parents=True)
    runner = _dreaming_runner()
    assert is_factory_idle(runner=runner, now=_SUNDAY_2AM) is True
    lock.write_text("pid=4242\n")
    assert is_factory_idle(runner=runner, now=_SUNDAY_2AM) is False


def test_not_idle_when_status_file_running(tmp_path):
    jobs = make_jobs(tmp_path)
    (jobs / "factory-38.r1.status").write_text("running\n")
    assert is_factory_idle(runner=IDLE, jobs_dir=jobs, now=_OUTSIDE) is False


def test_idle_when_status_file_done(tmp_path):
    jobs = make_jobs(tmp_path)
    (jobs / "factory-38.r1.status").write_text("done approved\n")
    assert is_factory_idle(runner=IDLE, jobs_dir=jobs, now=_OUTSIDE) is True


def test_fail_closed_when_cron_list_fails():
    runner = make_runner(cron_rc=1)
    assert is_factory_idle(runner=runner, now=_OUTSIDE) is False


# ---------------------------------------------------------------------------
# Data pipeline: count, convert, dedupe, split
# ---------------------------------------------------------------------------


def test_count_new_pairs_from_manifest(tmp_path):
    kb = make_kb(tmp_path)
    datasets_dir = kb / "datasets"
    manifest = {"new_since_last_training": 500}
    (datasets_dir / "manifest.json").write_text(json.dumps(manifest))
    assert count_new_pairs(kb_root=kb) == 500


def test_count_new_pairs_zero_when_no_manifest(tmp_path):
    kb = make_kb(tmp_path)
    assert count_new_pairs(kb_root=kb) == 0


def test_update_manifest_resets_counter(tmp_path):
    kb = make_kb(tmp_path)
    datasets_dir = kb / "datasets"
    manifest = {"new_since_last_training": 500, "total_pairs": 1000}
    (datasets_dir / "manifest.json").write_text(json.dumps(manifest))
    update_manifest_after_training(kb_root=kb)
    updated = json.loads((datasets_dir / "manifest.json").read_text())
    assert updated["new_since_last_training"] == 0
    assert "last_training_at" in updated


def test_convert_to_chat_format(tmp_path):
    kb = make_kb(tmp_path)
    datasets_dir = kb / "datasets"
    input_path = datasets_dir / "input.jsonl"
    output_path = datasets_dir / "output.jsonl"
    records = [
        {"id": "c1", "card": "factory-38", "round": 1,
         "review": "bug here", "fix": "fixed it"},
        {"id": "c2", "card": "factory-38", "round": 2,
         "review": "another bug", "fix": "another fix"},
    ]
    with open(input_path, "w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")

    count = convert_to_chat_format(input_path, output_path)
    assert count == 2
    chat_records = load_jsonl(output_path)
    assert len(chat_records) == 2
    # Check chat format
    sys_msg = chat_records[0]["messages"][0]
    assert sys_msg["role"] == "system"
    user_msg = chat_records[0]["messages"][1]
    assert user_msg["role"] == "user"
    assert "bug here" in user_msg["content"]
    assistant_msg = chat_records[0]["messages"][2]
    assert assistant_msg["role"] == "assistant"
    assert "fixed it" in assistant_msg["content"]


def test_convert_to_chat_format_empty_file(tmp_path):
    kb = make_kb(tmp_path)
    datasets_dir = kb / "datasets"
    input_path = datasets_dir / "empty.jsonl"
    output_path = datasets_dir / "empty-out.jsonl"
    input_path.write_text("")
    count = convert_to_chat_format(input_path, output_path)
    assert count == 0


def test_dedupe_records(tmp_path):
    kb = make_kb(tmp_path)
    datasets_dir = kb / "datasets"
    input_path = datasets_dir / "input.jsonl"
    records = [
        {"id": "1", "review": "a", "fix": "b"},
        {"id": "2", "review": "a", "fix": "b"},  # duplicate
        {"id": "3", "review": "c", "fix": "d"},
        {"id": "4", "review": "c", "fix": "d"},  # duplicate
    ]
    with open(input_path, "w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")

    removed = dedupe_records(input_path)
    assert removed == 2
    remaining = load_jsonl(input_path)
    assert len(remaining) == 2


def test_dedupe_records_no_duplicates(tmp_path):
    kb = make_kb(tmp_path)
    datasets_dir = kb / "datasets"
    input_path = datasets_dir / "input.jsonl"
    records = [
        {"id": "1", "review": "a", "fix": "b"},
        {"id": "2", "review": "c", "fix": "d"},
    ]
    with open(input_path, "w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")

    removed = dedupe_records(input_path)
    assert removed == 0


def test_split_dataset(tmp_path):
    kb = make_kb(tmp_path)
    datasets_dir = kb / "datasets"
    input_path = datasets_dir / "input.jsonl"
    # Create 100 records
    records = [{"id": str(i), "messages": [{"role": "user", "content": f"msg {i}"}]}
               for i in range(100)]
    with open(input_path, "w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")

    train_path = datasets_dir / "train.jsonl"
    valid_path = datasets_dir / "valid.jsonl"
    heldout_path = datasets_dir / "heldout.jsonl"

    tc, vc, hc, _ = split_dataset(input_path, train_path, valid_path, heldout_path, heldout_count=50)
    # 100 records, hold out 50, remaining 50, 80% = 40 train, 10 valid
    assert hc == 50
    assert tc == 40
    assert vc == 10
    assert load_jsonl(train_path)[0]["id"] == "0"
    assert load_jsonl(heldout_path)[0]["id"] == "50"


def test_split_dataset_fewer_than_heldout(tmp_path):
    kb = make_kb(tmp_path)
    datasets_dir = kb / "datasets"
    input_path = datasets_dir / "input.jsonl"
    records = [{"id": str(i), "messages": [{"role": "user", "content": f"msg {i}"}]}
               for i in range(10)]
    with open(input_path, "w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")

    train_path = datasets_dir / "train.jsonl"
    valid_path = datasets_dir / "valid.jsonl"
    heldout_path = datasets_dir / "heldout.jsonl"

    tc, vc, hc, _ = split_dataset(input_path, train_path, valid_path, heldout_path, heldout_count=50)
    # All 10 go to heldout, 0 train, 0 valid
    assert tc == 0
    assert vc == 0
    assert hc == 10


def test_heldout_never_in_train(tmp_path):
    kb = make_kb(tmp_path)
    datasets_dir = kb / "datasets"
    input_path = datasets_dir / "input.jsonl"
    records = [{"id": str(i), "messages": [{"role": "user", "content": f"msg {i}"}]}
               for i in range(100)]
    with open(input_path, "w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")

    train_path = datasets_dir / "train.jsonl"
    valid_path = datasets_dir / "valid.jsonl"
    heldout_path = datasets_dir / "heldout.jsonl"

    split_dataset(input_path, train_path, valid_path, heldout_path, heldout_count=50)
    train_ids = {r["id"] for r in load_jsonl(train_path)}
    heldout_ids = {r["id"] for r in load_jsonl(heldout_path)}
    assert train_ids.isdisjoint(heldout_ids)


def test_load_jsonl_empty_file(tmp_path):
    kb = make_kb(tmp_path)
    datasets_dir = kb / "datasets"
    path = datasets_dir / "empty.jsonl"
    path.write_text("")
    assert load_jsonl(path) == []


def test_load_jsonl_nonexistent_file(tmp_path):
    kb = make_kb(tmp_path)
    datasets_dir = kb / "datasets"
    path = datasets_dir / "nonexistent.jsonl"
    assert load_jsonl(path) == []


# ---------------------------------------------------------------------------
# Evaluation (mock)
# ---------------------------------------------------------------------------


def test_evaluate_returns_na_when_no_benchmark(tmp_path):
    kb = make_kb(tmp_path)
    adapter_dir = kb / "adapters" / "test-adapter"
    adapter_dir.mkdir(parents=True)
    record_base(adapter_dir)
    bs, hs = evaluate_adapter(adapter_dir, None)
    assert bs is None and hs == 0.0


def test_evaluate_with_custom_fn(tmp_path):
    kb = make_kb(tmp_path)
    adapter_dir = kb / "adapters" / "test-adapter"
    adapter_dir.mkdir(parents=True)
    record_base(adapter_dir)

    def custom_eval(ap, bp, base_model):
        return (0.85, 0.72)

    bs, hs = evaluate_adapter(
        adapter_dir, kb / "datasets" / "benchmark.jsonl",
        kb / "datasets" / "heldout.jsonl",
        evaluate_fn=custom_eval,
    )
    assert bs == 0.85 and hs == 0.72


# ---------------------------------------------------------------------------
# Promotion decision
# ---------------------------------------------------------------------------


def test_promotion_decision_no_regression_no_heldout(tmp_path):
    kb = make_kb(tmp_path)
    decision = compute_promotion_decision(
        adapter_id="adapter-20261031-1",
        date="2026-10-31",
        benchmark_score_base=0.80,
        benchmark_score_adapter=0.85,
        heldout_score_base=0.0,  # no held-out set
        heldout_score_adapter=0.0,
        promotion_state_path=kb / "reports" / PROMOTION_STATE_FILE,
        first_promotion=True,
    )
    assert decision.promoted is False  # first promotion: notify
    assert decision.notify is True
    assert decision.first_promotion is True
    assert "candidate ready" in decision.reason


def test_promotion_decision_first_promotion_notifies(tmp_path):
    kb = make_kb(tmp_path)
    decision = compute_promotion_decision(
        adapter_id="adapter-20261031-1",
        date="2026-10-31",
        benchmark_score_base=0.80,
        benchmark_score_adapter=0.90,
        heldout_score_base=0.75,
        heldout_score_adapter=0.85,
        promotion_state_path=kb / "reports" / PROMOTION_STATE_FILE,
        first_promotion=True,
    )
    assert decision.notify is True
    assert decision.promoted is False
    assert "first promotion" in decision.reason


def test_promotion_decision_subsequent_promotes(tmp_path):
    kb = make_kb(tmp_path)
    # Simulate prior promotion
    save_promotion_state({"promotions": [{"adapter_id": "old-adapter", "date": "2026-10-30"}]}, kb_root=kb)

    decision = compute_promotion_decision(
        adapter_id="adapter-20261031-1",
        date="2026-10-31",
        benchmark_score_base=0.80,
        benchmark_score_adapter=0.90,
        heldout_score_base=0.75,
        heldout_score_adapter=0.85,
        promotion_state_path=kb / "reports" / PROMOTION_STATE_FILE,
        first_promotion=False,
    )
    assert decision.promoted is True
    assert decision.notify is False
    assert "promoted" in decision.reason


def test_promotion_decision_benchmark_regression(tmp_path):
    kb = make_kb(tmp_path)
    decision = compute_promotion_decision(
        adapter_id="adapter-20261031-1",
        date="2026-10-31",
        benchmark_score_base=0.85,
        benchmark_score_adapter=0.80,  # worse than base
        heldout_score_base=0.75,
        heldout_score_adapter=0.85,
        promotion_state_path=kb / "reports" / PROMOTION_STATE_FILE,
        first_promotion=False,
    )
    assert decision.promoted is False
    assert decision.benchmark_regression is True
    assert "regression" in decision.reason


def test_promotion_decision_insufficient_margin(tmp_path):
    kb = make_kb(tmp_path)
    decision = compute_promotion_decision(
        adapter_id="adapter-20261031-1",
        date="2026-10-31",
        benchmark_score_base=0.80,
        benchmark_score_adapter=0.82,  # barely better
        heldout_score_base=0.75,
        heldout_score_adapter=0.76,  # margin = (0.76-0.75)/0.75 = 0.013 < 0.05
        promotion_state_path=kb / "reports" / PROMOTION_STATE_FILE,
        first_promotion=False,
    )
    assert decision.promoted is False
    assert "insufficient margin" in decision.reason


def test_promotion_decision_zero_scores_never_wins(tmp_path):
    kb = make_kb(tmp_path)
    decision = compute_promotion_decision(
        adapter_id="adapter-20261031-1",
        date="2026-10-31",
        benchmark_score_base=0.0,
        benchmark_score_adapter=0.0,
        heldout_score_base=0.0,
        heldout_score_adapter=0.0,
        promotion_state_path=kb / "reports" / PROMOTION_STATE_FILE,
        first_promotion=True,
    )
    assert decision.promoted is False
    assert decision.notify is False
    assert "no clear win" in decision.reason


# ---------------------------------------------------------------------------
# Promotion state management
# ---------------------------------------------------------------------------


def test_has_prior_promotion_false_when_no_state(tmp_path):
    kb = make_kb(tmp_path)
    assert has_prior_promotion(kb_root=kb) is False


def test_has_prior_promotion_true_when_state_exists(tmp_path):
    kb = make_kb(tmp_path)
    save_promotion_state({"promotions": [{"adapter_id": "old", "date": "2026-10-30"}]}, kb_root=kb)
    assert has_prior_promotion(kb_root=kb) is True


def test_record_promotion(tmp_path):
    kb = make_kb(tmp_path)
    record_promotion("adapter-20261031-1", kb_root=kb)
    state = load_promotion_state(kb_root=kb)
    assert len(state["promotions"]) == 1
    assert state["promotions"][0]["adapter_id"] == "adapter-20261031-1"


def test_load_save_promotion_state_roundtrip(tmp_path):
    kb = make_kb(tmp_path)
    state = {"promotions": [{"adapter_id": "a1", "date": "2026-10-30"}]}
    save_promotion_state(state, kb_root=kb)
    loaded = load_promotion_state(kb_root=kb)
    assert loaded == state


# ---------------------------------------------------------------------------
# Training job: gates
# ---------------------------------------------------------------------------


def test_skip_when_flag_off(tmp_path):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    report = job(tmp_path, kb, jobs).run()
    assert report.skipped
    assert "flag is off" in report.skipped_reason


def test_skip_when_factory_busy(tmp_path):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    runner = make_runner(pids="4242\n")
    report = job(tmp_path, kb, jobs, flags=flags, runner=runner).run()
    assert report.skipped
    assert "not idle" in report.skipped_reason


def test_skip_when_insufficient_pairs(tmp_path):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    # Only 100 pairs, need MIN_PAIRS (133)
    make_dataset_file(kb, "2026-10-31", [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i}", "fix": f"fix {i}"}
        for i in range(100)
    ])
    report = job(tmp_path, kb, jobs, flags=flags).run()
    assert report.skipped
    assert "only 100 new pairs" in report.skipped_reason


def test_skip_when_no_dataset_file(tmp_path):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    # Create manifest so the "no dataset file" check fires
    (kb / "datasets" / "manifest.json").write_text(json.dumps({
        "new_since_last_training": 500, "total_pairs": 500
    }))
    report = job(tmp_path, kb, jobs, flags=flags).run()
    assert report.skipped
    assert "no dataset file" in report.skipped_reason


def test_skip_when_no_records_to_convert(tmp_path):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    # Create dataset file but with no valid records
    # The job uses date 2026-10-30 (LA timezone from UTC 2026-10-31 01:00)
    datasets_dir = kb / "datasets"
    (datasets_dir / "review-fix-2026-10-30.jsonl").write_text("")
    (datasets_dir / "manifest.json").write_text(json.dumps({
        "new_since_last_training": 500, "total_pairs": 500
    }))
    report = job(tmp_path, kb, jobs, flags=flags).run()
    assert report.skipped
    assert "no records to convert" in report.skipped_reason


# ---------------------------------------------------------------------------
# Training job: full run (mocked training/evaluation)
# ---------------------------------------------------------------------------


def test_full_run_promotes_subsequent_adapter(tmp_path):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    # Simulate prior promotion so this is a subsequent promotion
    save_promotion_state({"promotions": [{"adapter_id": "adapter-20261024-1", "date": "2026-10-24"}]}, kb_root=kb)

    # Create dataset with >= MIN_PAIRS pairs
    records = [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i}", "fix": f"fix {i}"}
        for i in range(350)
    ]
    make_dataset_file(kb, "2026-10-31", records)

    # Create benchmark
    benchmark_records = [
        {"id": f"b{i}", "messages": [{"role": "user", "content": f"benchmark {i}"}]}
        for i in range(20)
    ]
    benchmark_path = kb / "datasets" / "lora-benchmark.jsonl"
    with open(benchmark_path, "w") as f:
        for r in benchmark_records:
            f.write(json.dumps(r) + "\n")

    # Mock evaluation: adapter wins clearly
    def mock_eval(ap, bp, hp):
        if str(ap) == "/dev/null" or ap is None:
            return (0.80, 0.75)
        return (0.85, 0.85)  # benchmark_score, heldout_score

    report = job(
        tmp_path, kb, jobs, flags=flags,
        benchmark_records=benchmark_records,
        evaluate_fn=mock_eval,
    ).run()

    assert not report.skipped
    # 350 records, hold out 50, remaining 300, 80% = 240 train, 60 valid
    assert report.train_pairs == 240
    assert report.valid_pairs == 60
    assert report.heldout_pairs == 50
    assert report.promoted is True
    assert "promoted" in report.details[0].lower()


def test_full_run_first_promotion_notifies(tmp_path):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")

    # Create dataset with >= MIN_PAIRS pairs
    records = [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i}", "fix": f"fix {i}"}
        for i in range(350)
    ]
    make_dataset_file(kb, "2026-10-31", records)

    # Create benchmark
    benchmark_records = [
        {"id": f"b{i}", "messages": [{"role": "user", "content": f"benchmark {i}"}]}
        for i in range(20)
    ]
    benchmark_path = kb / "datasets" / "lora-benchmark.jsonl"
    with open(benchmark_path, "w") as f:
        for r in benchmark_records:
            f.write(json.dumps(r) + "\n")

    # Mock evaluation: adapter wins
    def mock_eval(ap, bp, hp):
        if str(ap) == "/dev/null" or ap is None:
            return (0.80, 0.75)
        return (0.85, 0.85)

    report = job(
        tmp_path, kb, jobs, flags=flags,
        benchmark_records=benchmark_records,
        evaluate_fn=mock_eval,
    ).run()

    assert not report.skipped
    assert report.promoted is False
    assert any("CANDIDATE READY" in d for d in report.details)
    assert any("first promotion" in d for d in report.details)


def test_full_run_no_regression_but_insufficient_margin(tmp_path):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")

    # Create dataset with >= MIN_PAIRS pairs
    records = [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i}", "fix": f"fix {i}"}
        for i in range(350)
    ]
    make_dataset_file(kb, "2026-10-31", records)

    # Create benchmark
    benchmark_records = [
        {"id": f"b{i}", "messages": [{"role": "user", "content": f"benchmark {i}"}]}
        for i in range(20)
    ]
    benchmark_path = kb / "datasets" / "lora-benchmark.jsonl"
    with open(benchmark_path, "w") as f:
        for r in benchmark_records:
            f.write(json.dumps(r) + "\n")

    # Mock evaluation: adapter barely beats base (margin < 5%)
    def mock_eval(ap, bp, hp):
        if str(ap) == "/dev/null" or ap is None:
            return (0.80, 0.75)
        return (0.85, 0.755)  # margin = (0.755-0.75)/0.75 = 0.0067 < 0.05

    report = job(
        tmp_path, kb, jobs, flags=flags,
        benchmark_records=benchmark_records,
        evaluate_fn=mock_eval,
    ).run()

    assert not report.skipped
    assert report.promoted is False
    assert any("insufficient margin" in d for d in report.details)


def test_full_run_benchmark_regression_skips_promotion(tmp_path):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")

    # Create dataset with >= MIN_PAIRS pairs
    records = [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i}", "fix": f"fix {i}"}
        for i in range(350)
    ]
    make_dataset_file(kb, "2026-10-31", records)

    # Create benchmark
    benchmark_records = [
        {"id": f"b{i}", "messages": [{"role": "user", "content": f"benchmark {i}"}]}
        for i in range(20)
    ]
    benchmark_path = kb / "datasets" / "lora-benchmark.jsonl"
    with open(benchmark_path, "w") as f:
        for r in benchmark_records:
            f.write(json.dumps(r) + "\n")

    # Mock evaluation: adapter is worse on benchmark
    def mock_eval(ap, bp, hp):
        if str(ap) == "/dev/null" or ap is None:
            return (0.80, 0.75)
        return (0.72, 0.85)  # benchmark adapter < base

    report = job(
        tmp_path, kb, jobs, flags=flags,
        benchmark_records=benchmark_records,
        evaluate_fn=mock_eval,
    ).run()

    assert not report.skipped
    assert report.promoted is False
    assert any("regression" in d for d in report.details)


def test_full_run_deduplication_works(tmp_path):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")

    # Create dataset with duplicates
    records = [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i % 5}", "fix": f"fix {i % 5}"}  # 5 unique, 350 total
        for i in range(350)
    ]
    make_dataset_file(kb, "2026-10-31", records)

    # Mock evaluation
    def mock_eval(ap, bp, hp):
        if str(ap) == "/dev/null" or ap is None:
            return (0.80, 0.75)
        return (0.85, 0.85)

    report = job(
        tmp_path, kb, jobs, flags=flags,
        benchmark_records=[],
        evaluate_fn=mock_eval,
    ).run()

    assert not report.skipped
    # After dedup: 5 unique records, hold out 5, remaining 0, 0 train, 0 valid
    # But 5 < 50 heldout, so all 5 go to heldout, 0 train, 0 valid
    # Actually: 5 records, hold out 5 (all), remaining 0, 0 train, 0 valid
    assert report.train_pairs == 0
    assert report.valid_pairs == 0
    assert report.heldout_pairs == 5


# ---------------------------------------------------------------------------
# TrainingConfig
# ---------------------------------------------------------------------------


def test_training_config_defaults():
    config = TrainingConfig(adapter_id="test-1", date="2026-10-31")
    assert config.rank == 16
    assert config.learning_rate == 2e-4
    assert config.iters == 100
    # factory-99: sized to fit beside :8000 (was batch 4, 8 layers, implicit 2048).
    assert config.batch_size == 1
    assert config.num_hidden_layers == 4
    assert config.max_seq_length == 768
    assert config.rung == "r0-default"
    assert config.gradient_checkpointing is True
    assert config.base_model == "mlx-community/Qwen3.6-35B-A3B-4bit"
    assert "q_proj" in config.target_modules
    assert config.adapter_dir.name == "test-1"


# ---------------------------------------------------------------------------
# TrainingReport
# ---------------------------------------------------------------------------


def test_training_report_summary_skipped():
    report = TrainingReport(adapter_id="", date="2026-10-31",
                            skipped=True, skipped_reason="flag off")
    summary = report.summary()
    assert "SKIPPED" in summary
    assert "flag off" in summary


def test_training_report_summary_promoted():
    report = TrainingReport(
        adapter_id="adapter-20261031-1", date="2026-10-31",
        train_pairs=240, valid_pairs=60, heldout_pairs=50,
        training_loss=0.5, valid_loss=0.6,
        benchmark_score_base=0.80, benchmark_score_adapter=0.85,
        heldout_score_base=0.75, heldout_score_adapter=0.85,
        promoted=True, promoted_id="adapter-20261031-1",
    )
    summary = report.summary()
    assert "adapter=adapter-20261031-1" in summary
    assert "train=240" in summary
    assert "promoted=adapter-20261031-1" in summary


# ---------------------------------------------------------------------------
# PromotionDecision
# ---------------------------------------------------------------------------


def test_promotion_decision_attributes():
    decision = PromotionDecision(
        adapter_id="adapter-20261031-1",
        date="2026-10-31",
        promoted=False,
        reason="test",
        margin=0.0,
        benchmark_regression=False,
        first_promotion=True,
        notify=True,
    )
    assert decision.adapter_id == "adapter-20261031-1"
    assert decision.first_promotion is True
    assert decision.notify is True


def test_validate_adapter_id():
    assert validate_adapter_id("adapter-20261031-1") is True
    assert validate_adapter_id("adapter-20261031-16") is True
    assert validate_adapter_id("adapter-2026-10-31-r16") is False
    assert validate_adapter_id("nonexistent") is False


def test_build_serve_invocation():
    base_cmd = build_serve_invocation()
    assert base_cmd[:3] == ["rapid-mlx", "serve", "mlx-community/Qwen3.6-35B-A3B-4bit"]
    assert "--port" in base_cmd and "8000" in base_cmd

    # When adapter_id is given, it serves the fused model path
    adapter_cmd = build_serve_invocation("adapter-20261031-1")
    assert adapter_cmd[:3] == ["rapid-mlx", "serve", str(fused_model_dir("adapter-20261031-1"))]
    assert "--port" in adapter_cmd and "8000" in adapter_cmd
    assert "--adapter-path" not in adapter_cmd

    # Explicit fused_model_path overrides adapter_id
    fused_cmd = build_serve_invocation(fused_model_path="/custom/fused/path")
    assert "/custom/fused/path" in fused_cmd


# ---------------------------------------------------------------------------
# Shell scripts (temp HOME / HERMES_HOME, fake hermes CLI)
# ---------------------------------------------------------------------------

OPS = REPO / "ops" / "tuning"

FAKE_HERMES = r"""#!/bin/bash
echo "$*" >> "$HERMES_HOME/hermes-calls.log"
JOBS="$HERMES_HOME/fake-cron-jobs.txt"
case "$1 $2" in
  "cron list") cat "$JOBS" 2>/dev/null; exit 0 ;;
  "cron create")
    [ "${FAKE_CREATE_RC:-0}" = 0 ] || { echo "error: bad args"; exit 1; }
    while [ $# -gt 0 ]; do [ "$1" = --name ] && echo "    Name:      $2" >> "$JOBS"; shift; done
    exit 0 ;;
  "cron remove"|"cron pause") : > "$JOBS"; exit 0 ;;
esac
exit 0
"""

FAKE_PY = """#!/bin/bash
echo "called" >> "$HERMES_HOME/py-calls.log"
echo "LoRA training summary rc=$FAKE_RC"
exit "$FAKE_RC"
"""

FAKE_REPORT = """#!/bin/bash
echo "$*" >> "$HERMES_HOME/acks.log"
"""


@pytest.fixture
def shell_env(tmp_path):
    home = tmp_path / "home"
    hh = home / ".hermes"
    (hh / "bin").mkdir(parents=True)
    hermes = hh / "bin" / "hermes"
    hermes.write_text(FAKE_HERMES)
    hermes.chmod(0o755)
    # Safety: shadow lsof/kill-targets so ops scripts can never stop the REAL
    # Rapid-MLX server on :8000 (the coder model) during tests.
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    for name in ("lsof", "mlx_lm.server", "pkill", "factory-report.sh"):
        f = fakebin / name
        f.write_text("#!/bin/bash\nexit 0\n")
        f.chmod(0o755)
    f_launchctl = fakebin / "launchctl"
    f_launchctl.write_text("""#!/bin/bash
echo "$*" >> "$HERMES_HOME/launchctl-calls.log"
# `print` = "is the service still loaded?"; report it gone after bootout.
[ "$1" = "print" ] && exit 113
exit 0
""")
    f_launchctl.chmod(0o755)
    f_rapid = fakebin / "rapid-mlx"
    f_rapid.write_text("""#!/bin/bash
if [[ "$*" == *"--help"* ]]; then
    echo "rapid-mlx serve --adapter-path PATH --no-spec-decode --context-length N"
fi
exit 0
""")
    f_rapid.chmod(0o755)
    # The LaunchAgent's binary lives in ~/.local/bin (launchd's PATH is minimal).
    (home / ".local" / "bin").mkdir(parents=True)
    shutil.copy(f_rapid, home / ".local" / "bin" / "rapid-mlx")
    # Fake server: /v1/models reflects whatever the plist told it to load.
    f_curl = fakebin / "curl"
    f_curl.write_text("""#!/bin/bash
PL="$HOME/Library/LaunchAgents/com.example.rapidmlx.plist"
if [[ "$*" == *"/v1/models"* ]]; then
    ID="$(grep -o 'fused/adapter-[0-9]*-[0-9]*' "$PL" 2>/dev/null | grep -o 'adapter-[0-9]*-[0-9]*$' | head -1 || true)"
    echo "{\\"data\\": [{\\"id\\": \\"qwen3.6-35b-4bit${ID:+:$ID}\\"}]}"
fi
exit 0
""")
    f_curl.chmod(0o755)
    shim = broken_shim_dir(tmp_path)
    env = {
        # fakebin wins for launchctl/curl; the shim's python3/git exit non-zero
        # ahead of /usr/bin. GARVIS_VENV_PYTHON is the interpreter scripts must use.
        "PATH": f"{fakebin}:{shim}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "HERMES_HOME": str(hh),
        "HERMES_BIN": str(hermes),
        "FACTORY_REPORT": str(fakebin / "factory-report.sh"),
        "GARVIS_VENV_PYTHON": sys.executable,
        "GARVIS_MEMORY_ROOT": str(tmp_path / "kb"),
        "BOOTSTRAP_RETRY_S": "0",
        "SERVER_TIMEOUT_S": "2",
        **lora_test_env(tmp_path),
    }
    return env, hh


def sh(script: str, env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(OPS / script), *args], env=env,
        capture_output=True, text=True, timeout=60,
    )


def test_promote_adapter_first_promotion_notifies(shell_env, tmp_path):
    env, hh = shell_env
    kb = Path(env["GARVIS_MEMORY_ROOT"])
    # Create adapter directory
    adapter_dir = Path(env["HOME"]) / ".cache" / "factory-lora" / "adapters" / "adapter-20261031-1"
    adapter_dir.mkdir(parents=True)
    record_base(adapter_dir)
    (adapter_dir / "adapter-20261031.json").write_text(json.dumps({
        "adapter_id": "adapter-20261031-1", "date": "2026-10-31"
    }))
    _passing_eval(env)
    r = sh("promote-adapter.sh", env, "adapter-20261031-1")
    assert r.returncode == 0
    # First promotion: should notify, not promote
    assert "candidate ready" in r.stdout
    # No promotions recorded yet
    state_file = kb / "reports" / "lora-promotion-state.json"
    assert not state_file.exists() or json.loads(state_file.read_text()).get("promotions") == []


def test_promote_adapter_subsequent_promotes(shell_env, tmp_path):
    env, hh = shell_env
    kb = Path(env["GARVIS_MEMORY_ROOT"])
    # Pre-record a prior promotion
    state_file = kb / "reports" / "lora-promotion-state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({
        "promotions": [{"adapter_id": "old-adapter", "date": "2026-10-30"}]
    }))
    # Create adapter directory
    adapter_dir = Path(env["HOME"]) / ".cache" / "factory-lora" / "adapters" / "adapter-20261031-1"
    adapter_dir.mkdir(parents=True)
    record_base(adapter_dir)
    (adapter_dir / "adapter-20261031.json").write_text(json.dumps({
        "adapter_id": "adapter-20261031-1", "date": "2026-10-31"
    }))
    _make_fused(env)
    r = sh("promote-adapter.sh", env, "adapter-20261031-1")
    assert r.returncode == 0, r.stderr
    assert "promoted" in r.stdout
    # Now there should be 2 promotions
    state = json.loads(state_file.read_text())
    assert len(state["promotions"]) == 2


def test_promote_adapter_nonexistent_fails(shell_env):
    env, hh = shell_env
    r = sh("promote-adapter.sh", env, "nonexistent-adapter")
    assert r.returncode != 0
    assert "not found" in r.stderr


def test_promote_adapter_no_args_fails(shell_env):
    env, hh = shell_env
    r = sh("promote-adapter.sh", env)
    assert r.returncode != 0


def test_rollback_to_base(shell_env, tmp_path):
    env, hh = shell_env
    r = sh("rollback-adapter.sh", env)
    assert r.returncode == 0
    assert "base model" in r.stdout


def test_rollback_to_adapter(shell_env, tmp_path):
    env, hh = shell_env
    adapter_dir = Path(env["HOME"]) / ".cache" / "factory-lora" / "adapters" / "adapter-20261031-1"
    adapter_dir.mkdir(parents=True)
    record_base(adapter_dir)
    (adapter_dir / "adapter-20261031.json").write_text(json.dumps({
        "adapter_id": "adapter-20261031-1", "date": "2026-10-31"
    }))
    # Rollback serves the adapter's fused copy (it never fuses)
    _make_fused(env)
    r = sh("rollback-adapter.sh", env, "adapter-20261031-1")
    assert r.returncode == 0, r.stderr
    assert "adapter-20261031-1" in r.stdout


def test_rollback_nonexistent_adapter_fails(shell_env):
    env, hh = shell_env
    r = sh("rollback-adapter.sh", env, "nonexistent")
    assert r.returncode != 0
    assert "not found" in r.stderr


def test_lora_cron_skips_when_flag_off(shell_env, tmp_path, baseline_flags_off):
    env, hh = shell_env
    # Production qwen_lora is on (2026-11-01); pin the flag-off case to the
    # baseline-off temp flags so it does not depend on the committed value.
    env = {**env, "FLAGS_PATH": str(baseline_flags_off)}
    r = sh("lora-cron.sh", env)
    assert r.returncode == 0
    assert "flag" in r.stdout.lower() or "skipped" in r.stdout.lower()


def test_lora_cron_runs_when_flag_on(shell_env, tmp_path):
    env, hh = shell_env
    # Create flags file with qwen_lora on
    flags = hh / "factory-flags.yaml"
    flags.write_text("qwen_lora: on\nkb_mcp: on\npersonal_memory: readonly\n")
    # Create a dataset with enough pairs
    kb = Path(env["GARVIS_MEMORY_ROOT"])
    datasets_dir = kb / "datasets"
    datasets_dir.mkdir(parents=True)
    records = [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i}", "fix": f"fix {i}"}
        for i in range(350)
    ]
    with open(datasets_dir / "review-fix-2026-10-31.jsonl", "w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")
    (datasets_dir / "manifest.json").write_text(json.dumps({
        "new_since_last_training": 350, "total_pairs": 350
    }))
    # Create a fake Python that simulates a successful run
    py = tmp_path / "fakepy"
    py.write_text(FAKE_PY)
    py.chmod(0o755)
    rep = tmp_path / "fakereport"
    rep.write_text(FAKE_REPORT)
    rep.chmod(0o755)
    cron_env = {**env, "GARVIS_VENV_PYTHON": str(py), "FACTORY_REPORT": str(rep),
                "FAKE_RC": "0", "DREAMING_CLOCK": "01:00"}
    r = sh("lora-cron.sh", cron_env)
    assert r.returncode == 0
    py_log = hh / "py-calls.log"
    assert py_log.exists()
    assert "called" in py_log.read_text()


# ---------------------------------------------------------------------------
# Integration: flag off prevents everything
# ---------------------------------------------------------------------------


def test_integration_flag_off_prevents_training(tmp_path):
    """End-to-end: flag off => skip, no files created."""
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    # Don't set qwen_lora flag
    report = job(tmp_path, kb, jobs).run()
    assert report.skipped
    assert "flag is off" in report.skipped_reason
    # No adapter directory created
    adapter_dir = Path(os.environ.get("FACTORY_LORA_ADAPTERS_DIR", Path(os.environ.get("HOME", "/tmp")) / ".cache" / "factory-lora" / "adapters"))
    assert not adapter_dir.exists() or len(list(adapter_dir.iterdir())) == 0


# ---------------------------------------------------------------------------
# Integration: full pipeline with mocked components
# ---------------------------------------------------------------------------


def test_full_pipeline_flag_on_idle_enough_data_promotes(tmp_path):
    """Full pipeline: flag on, factory idle, enough data, adapter wins => promotes."""
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    # Simulate prior promotion so this subsequent promotion succeeds
    save_promotion_state({"promotions": [{"adapter_id": "adapter-20261024-1", "date": "2026-10-24"}]}, kb_root=kb)

    # Create dataset with >= MIN_PAIRS pairs
    records = [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i}", "fix": f"fix {i}"}
        for i in range(350)
    ]
    make_dataset_file(kb, "2026-10-31", records)

    # Create benchmark
    benchmark_records = [
        {"id": f"b{i}", "messages": [{"role": "user", "content": f"benchmark {i}"}]}
        for i in range(20)
    ]
    benchmark_path = kb / "datasets" / "lora-benchmark.jsonl"
    with open(benchmark_path, "w") as f:
        for r in benchmark_records:
            f.write(json.dumps(r) + "\n")

    # Mock evaluation: adapter wins clearly
    def mock_eval(ap, bp, hp):
        if str(ap) == "/dev/null" or ap is None:
            return (0.80, 0.75)
        return (0.85, 0.85)

    report = job(
        tmp_path, kb, jobs, flags=flags,
        benchmark_records=benchmark_records,
        evaluate_fn=mock_eval,
    ).run()

    assert not report.skipped
    assert report.promoted is True
    assert report.train_pairs == 240
    assert report.valid_pairs == 60
    assert report.heldout_pairs == 50
    # Manifest counter should be reset
    manifest = json.loads((kb / "datasets" / "manifest.json").read_text())
    assert manifest["new_since_last_training"] == 0
    # Report file should exist
    report_file = kb / "reports" / f"lora-2026-10-31.md"
    assert report_file.exists()
    content = report_file.read_text()
    assert "LoRA training" in content
    assert "train=240" in content


def test_full_pipeline_first_promotion_notifies(tmp_path):
    """Full pipeline: first promotion => candidate ready, no promotion."""
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")

    # Create dataset with >= MIN_PAIRS pairs
    records = [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i}", "fix": f"fix {i}"}
        for i in range(350)
    ]
    make_dataset_file(kb, "2026-10-31", records)

    # Create benchmark
    benchmark_records = [
        {"id": f"b{i}", "messages": [{"role": "user", "content": f"benchmark {i}"}]}
        for i in range(20)
    ]
    benchmark_path = kb / "datasets" / "lora-benchmark.jsonl"
    with open(benchmark_path, "w") as f:
        for r in benchmark_records:
            f.write(json.dumps(r) + "\n")

    # Mock evaluation: adapter wins
    def mock_eval(ap, bp, hp):
        if str(ap) == "/dev/null" or ap is None:
            return (0.80, 0.75)
        return (0.85, 0.85)

    report = job(
        tmp_path, kb, jobs, flags=flags,
        benchmark_records=benchmark_records,
        evaluate_fn=mock_eval,
    ).run()

    assert not report.skipped
    assert report.promoted is False
    assert any("CANDIDATE READY" in d for d in report.details)
    assert any("first promotion" in d for d in report.details)
    # No promotions recorded
    state = load_promotion_state(kb_root=kb)
    assert not state.get("promotions")


def test_full_pipeline_regression_skips_promotion(tmp_path):
    """Full pipeline: adapter regresses on benchmark => no promotion."""
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")

    # Create dataset with >= MIN_PAIRS pairs
    records = [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i}", "fix": f"fix {i}"}
        for i in range(350)
    ]
    make_dataset_file(kb, "2026-10-31", records)

    # Create benchmark
    benchmark_records = [
        {"id": f"b{i}", "messages": [{"role": "user", "content": f"benchmark {i}"}]}
        for i in range(20)
    ]
    benchmark_path = kb / "datasets" / "lora-benchmark.jsonl"
    with open(benchmark_path, "w") as f:
        for r in benchmark_records:
            f.write(json.dumps(r) + "\n")

    # Mock evaluation: adapter regresses on benchmark
    def mock_eval(ap, bp, hp):
        if str(ap) == "/dev/null" or ap is None:
            return (0.80, 0.75)
        return (0.72, 0.85)  # benchmark adapter < base

    report = job(
        tmp_path, kb, jobs, flags=flags,
        benchmark_records=benchmark_records,
        evaluate_fn=mock_eval,
    ).run()

    assert not report.skipped
    assert report.promoted is False
    assert any("regression" in d for d in report.details)


def test_full_pipeline_insufficient_margin_skips_promotion(tmp_path):
    """Full pipeline: adapter wins but margin < 5% => no promotion."""
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")

    # Create dataset with >= MIN_PAIRS pairs
    records = [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i}", "fix": f"fix {i}"}
        for i in range(350)
    ]
    make_dataset_file(kb, "2026-10-31", records)

    # Create benchmark
    benchmark_records = [
        {"id": f"b{i}", "messages": [{"role": "user", "content": f"benchmark {i}"}]}
        for i in range(20)
    ]
    benchmark_path = kb / "datasets" / "lora-benchmark.jsonl"
    with open(benchmark_path, "w") as f:
        for r in benchmark_records:
            f.write(json.dumps(r) + "\n")

    # Mock evaluation: adapter barely beats base
    def mock_eval(ap, bp, hp):
        if str(ap) == "/dev/null" or ap is None:
            return (0.80, 0.75)
        return (0.85, 0.755)  # margin < 5%

    report = job(
        tmp_path, kb, jobs, flags=flags,
        benchmark_records=benchmark_records,
        evaluate_fn=mock_eval,
    ).run()

    assert not report.skipped
    assert report.promoted is False
    assert any("insufficient margin" in d for d in report.details)


def test_full_pipeline_factory_busy_skips(tmp_path):
    """Full pipeline: factory busy => skip."""
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")

    # Create dataset with >= MIN_PAIRS pairs
    records = [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i}", "fix": f"fix {i}"}
        for i in range(350)
    ]
    make_dataset_file(kb, "2026-10-31", records)

    # Busy runner
    runner = make_runner(pids="4242\n")
    report = job(tmp_path, kb, jobs, flags=flags, runner=runner).run()
    assert report.skipped
    assert "not idle" in report.skipped_reason


def test_full_pipeline_insufficient_data_skips(tmp_path):
    """Full pipeline: < MIN_PAIRS pairs => skip."""
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")

    # Only 100 pairs
    records = [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i}", "fix": f"fix {i}"}
        for i in range(100)
    ]
    make_dataset_file(kb, "2026-10-31", records)

    report = job(tmp_path, kb, jobs, flags=flags).run()
    assert report.skipped
    assert "only 100 new pairs" in report.skipped_reason


# ---------------------------------------------------------------------------
# Write report test
# ---------------------------------------------------------------------------


def test_write_report_creates_file(tmp_path):
    kb = make_kb(tmp_path)
    report = TrainingReport(
        adapter_id="adapter-20261031-1",
        date="2026-10-31",
        train_pairs=240, valid_pairs=60, heldout_pairs=50,
        training_loss=0.5, valid_loss=0.6,
        benchmark_score_base=0.80, benchmark_score_adapter=0.85,
        heldout_score_base=0.75, heldout_score_adapter=0.85,
        promoted=True, promoted_id="adapter-20261031-1",
    )
    # Write report through the job
    job_obj = LoRATrainingJob(
        kb_root=str(kb),
        flags_path=str(make_flags(tmp_path)),
    )
    job_obj._write_report(report)
    report_file = kb / "reports" / "lora-2026-10-31.md"
    assert report_file.exists()
    content = report_file.read_text()
    assert "LoRA training" in content
    assert "adapter=adapter-20261031-1" in content
    assert "train=240" in content
    assert "promoted=adapter-20261031-1" in content


def test_write_report_skipped(tmp_path):
    kb = make_kb(tmp_path)
    report = TrainingReport(
        adapter_id="", date="2026-10-31",
        skipped=True, skipped_reason="flag off",
    )
    job_obj = LoRATrainingJob(
        kb_root=str(kb),
        flags_path=str(make_flags(tmp_path)),
    )
    job_obj._write_report(report)
    report_file = kb / "reports" / "lora-2026-10-31.md"
    assert report_file.exists()
    content = report_file.read_text()
    assert "SKIPPED" in content
    assert "flag off" in content


# ---------------------------------------------------------------------------
# Training failure & LaunchAgent flags tests
# ---------------------------------------------------------------------------


def test_training_failure_surfaces_error_and_does_not_reset_counter(tmp_path):
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")

    records = [
        {"id": str(i), "card": "factory-38", "round": i,
         "review": f"review {i}", "fix": f"fix {i}"}
        for i in range(350)
    ]
    make_dataset_file(kb, "2026-10-31", records)

    def failing_runner(cmd):
        if len(cmd) > 2 and cmd[1:3] == ["-m", "mlx_lm.lora"]:
            res = _Res(1, "Training out of memory")
            res.stderr = "Training out of memory"
            return res
        if cmd[0] == "pgrep":
            return _Res(1, "")
        if cmd[0] == "ps":
            return _Res(0, "")
        if cmd[:3] == ["hermes", "cron", "list"]:
            return _Res(0, "")
        return _Res(1, "")

    report = job(tmp_path, kb, jobs, flags=flags, runner=failing_runner).run()
    assert report.skipped
    assert "training failed" in report.skipped_reason
    assert report.promoted is False

    # Verify manifest counter was NOT reset
    manifest = json.loads((kb / "datasets" / "manifest.json").read_text())
    assert manifest["new_since_last_training"] == 350


def test_launchagent_plist_rewritten_with_required_flags(shell_env):
    env, hh = shell_env
    home = Path(env["HOME"])
    adapter_dir = home / ".cache" / "factory-lora" / "adapters" / "adapter-20261031-1"
    adapter_dir.mkdir(parents=True)
    record_base(adapter_dir)
    (adapter_dir / "adapter-20261031.json").write_text(json.dumps({
        "adapter_id": "adapter-20261031-1", "date": "2026-10-31"
    }))

    la_dir = home / "Library" / "LaunchAgents"
    la_dir.mkdir(parents=True, exist_ok=True)
    plist_file = la_dir / "com.example.rapidmlx.plist"
    plist_file.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>com.example.rapidmlx</string>
    <key>KeepAlive</key><true/>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/sh</string>
        <string>-c</string>
        <string>exec rapid-mlx serve qwen3.6-35b-4bit --port 8000 &gt;&gt; /tmp/rapidmlx/serve.log 2&gt;&amp;1</string>
    </array>
</dict>
</plist>""")

    # Promote with force
    _make_fused(env)
    r = sh("promote-adapter.sh", env, "--force", "adapter-20261031-1")
    assert r.returncode == 0, r.stderr
    content = plist_file.read_text()
    assert "--no-spec-decode" in content
    assert "--context-length 262144" in content
    # Now serves the fused model directly (no --adapter-path)
    assert "adapter-20261031-1" in content
    assert "--adapter-path" not in content

    # Assert bootout and bootstrap used on reload
    launch_log = (hh / "launchctl-calls.log").read_text()
    assert "bootout" in launch_log
    assert "bootstrap" in launch_log
    assert "kickstart" not in launch_log

    # Rollback to base
    r2 = sh("rollback-adapter.sh", env)
    assert r2.returncode == 0, r2.stderr
    content2 = plist_file.read_text()
    assert "--no-spec-decode" in content2
    assert "--context-length 262144" in content2
    assert "qwen3.6-35b-4bit" in content2
    assert "adapter-20261031-1" not in content2

    # Assert bootout and bootstrap called again on rollback
    launch_log2 = (hh / "launchctl-calls.log").read_text()
    assert launch_log2.count("bootout") >= 2
    assert launch_log2.count("bootstrap") >= 2
    assert "kickstart" not in launch_log2


def test_promote_fails_closed_when_fuse_fails(shell_env, tmp_path):
    """No fused copy and mlx_lm.fuse fails: plist untouched, nothing reloaded."""
    env, hh = shell_env
    _make_adapter(env, fused=False)
    plist = _write_base_plist(env)
    before = plist.read_bytes()
    py_fail = tmp_path / "py_fuse_fails"
    real_py = sys.executable.replace("'", "'\\''")
    # One configured interpreter serves the shell helpers and the fuse command.
    # Helpers run for real; the fuse module fails closed.
    py_fail.write_text(
        "#!/bin/bash\n"
        "echo \"$*\" >> \"$HERMES_HOME/py-calls.log\"\n"
        "if [[ \"$*\" == *\"-m factory.tuning.job fuse\"* ]]; then\n"
        "  exit 1\n"
        "fi\n"
        f"exec '{real_py}' \"$@\"\n"
    )
    py_fail.chmod(0o755)
    r = sh("promote-adapter.sh", {**env, "GARVIS_VENV_PYTHON": str(py_fail)},
           "--force", "adapter-20261031-1")
    assert r.returncode != 0
    assert "fusing the adapter failed" in r.stderr
    assert "-m factory.tuning.job fuse adapter-20261031-1" in (hh / "py-calls.log").read_text()
    assert plist.read_bytes() == before
    assert not (hh / "launchctl-calls.log").exists()


def test_score_predictions_runs_real_generation_runner(tmp_path):
    calls = []
    runner = make_runner(calls=calls)
    records = [{"review": "fix typo", "fix": "fixed typo"}]
    adapter_dir = tmp_path / "adapters" / "adapter-20261031-1"
    adapter_dir.mkdir(parents=True)
    record_base(adapter_dir)
    from factory.tuning.job import _score_predictions

    score_base = _score_predictions(records, None, "mlx-community/Qwen3.6-35B-A3B-4bit", runner=runner)
    score_adapter = _score_predictions(records, adapter_dir, "mlx-community/Qwen3.6-35B-A3B-4bit", runner=runner)

    gen_calls = [c for c in calls if len(c) > 2 and c[1:3] == ["-m", "mlx_lm.generate"]]
    assert len(gen_calls) == 2
    assert "--adapter-path" not in gen_calls[0]
    assert "--adapter-path" in gen_calls[1]
    assert score_adapter >= score_base


def test_eval_fails_closed_when_no_real_benchmark_score(tmp_path):
    kb = make_kb(tmp_path)
    decision = compute_promotion_decision(
        adapter_id="adapter-20261031-1",
        date="2026-10-31",
        benchmark_score_base=0.0,
        benchmark_score_adapter=0.0,
        heldout_score_base=0.75,
        heldout_score_adapter=0.85,
        promotion_state_path=kb / "reports" / PROMOTION_STATE_FILE,
        first_promotion=True,
    )
    assert decision.promoted is False
    assert decision.notify is False
    assert "no real benchmark score exists" in decision.reason


def test_lora_cron_skips_when_mlx_lm_missing(shell_env, tmp_path):
    env, hh = shell_env
    py_no_mlx = tmp_path / "py_no_mlx"
    py_no_mlx.write_text("""#!/bin/bash
if [[ "$*" == *"import mlx_lm"* ]]; then
    exit 1
fi
exit 0
""")
    py_no_mlx.chmod(0o755)
    cron_env = {**env, "GARVIS_VENV_PYTHON": str(py_no_mlx)}
    r = sh("lora-cron.sh", cron_env)
    assert r.returncode == 0
    assert "mlx_lm module not importable" in r.stdout or "Skipped" in r.stdout


# ---------------------------------------------------------------------------
# Round 9: adapter-aware benchmark, scoring, promotion path, serve guards
# ---------------------------------------------------------------------------


def _bench_records(n=10):
    return [
        {"id": f"b{i}", "messages": [
            {"role": "user", "content": f"review bench {i}"},
            {"role": "assistant", "content": f"fix bench {i}"},
        ]}
        for i in range(n)
    ]


def test_canary_dir_benchmark_is_not_adapter_aware(tmp_path, monkeypatch):
    """A canary-card dir can't apply the adapter: no engine runs, score n/a."""
    import bench.s2_canary as canary

    def boom(*a, **k):
        raise AssertionError("canary must not run for the adapter benchmark")

    monkeypatch.setattr(canary, "run_canary", boom)
    cards = tmp_path / "canary-cards"
    cards.mkdir()
    bs, hs = evaluate_adapter(tmp_path / "adapter", cards)
    assert bs is None and hs == 0.0


def test_promotion_refused_when_benchmark_not_adapter_aware(tmp_path):
    kb = make_kb(tmp_path)
    decision = compute_promotion_decision(
        adapter_id="adapter-20261031-1", date="2026-10-31",
        benchmark_score_base=None, benchmark_score_adapter=None,
        heldout_score_base=0.5, heldout_score_adapter=0.9,
        promotion_state_path=kb / "reports" / PROMOTION_STATE_FILE,
        first_promotion=False,
    )
    assert decision.promoted is False and decision.notify is False
    assert "no candidate-vs-base benchmark score" in decision.reason


def _r9_dataset(kb):
    make_dataset_file(kb, "2026-10-31", [
        {"id": str(i), "review": f"review {i}", "fix": f"fix {i}"} for i in range(350)
    ])
    save_promotion_state(
        {"promotions": [{"adapter_id": "adapter-20261024-1", "date": "2026-10-24"}]},
        kb_root=kb,
    )


def test_full_run_canary_benchmark_scores_base_and_candidate(tmp_path, mock_factory_report):
    """Default-style canary-card benchmark is run against :8000 and the candidate."""
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    _r9_dataset(kb)
    cards = tmp_path / "canary-cards"
    cards.mkdir()
    shutil.copy(REPO / "bench" / "canary-cards" / "card-01-add.yaml", cards)
    factory_fn, log = make_clients()
    report = LoRATrainingJob(
        kb_root=str(kb), flags_path=str(flags), jobs_dir=str(jobs), runner=IDLE,
        now=datetime(2026, 10, 31, 8, 0, tzinfo=timezone.utc),
        benchmark_path=str(cards), client_factory=factory_fn,
    ).run()
    # The fake base writes no code: an unparsable reply is no score (eval error), never 0.0.
    assert report.benchmark_score_base is None
    assert report.benchmark_score_adapter == 1.0
    assert "benchmark base" in report.eval_error and "unparsable" in report.eval_error
    assert report.eval_counts["benchmark_base"] == "0/1"
    card_calls = [c for c in log if "# file:" in c[2]]
    assert {c[0] for c in card_calls} == {
        "http://127.0.0.1:8000/v1", "http://127.0.0.1:8001/v1",
    }
    assert report.promoted is False
    assert mock_factory_report == []
    assert not candidate_plist_path().exists()
    content = (kb / "reports" / "lora-2026-10-31.md").read_text()
    assert "eval error: benchmark base" in content


def test_jsonl_benchmark_arm_measures_the_adapter(tmp_path, monkeypatch):
    """The benchmark arm must give base and adapter different scores."""
    kb = make_kb(tmp_path)
    bench = make_benchmark_file(kb, _bench_records())
    adapter_dir = tmp_path / "adapters" / "adapter-20261031-1"
    adapter_dir.mkdir(parents=True, exist_ok=True)
    record_base(adapter_dir)
    calls = []
    runner = make_runner(calls=calls)
    import factory.tuning.job as jmod
    monkeypatch.setattr(jmod.subprocess, "run", lambda cmd, **kw: runner(cmd))
    base_b, _ = evaluate_adapter(Path("/dev/null"), bench)
    adapt_b, _ = evaluate_adapter(adapter_dir, bench)
    assert adapt_b == 1.0
    assert base_b < adapt_b
    gen = [c for c in calls if c[1:3] == ["-m", "mlx_lm.generate"]]
    assert sum("--adapter-path" in c for c in gen) == 10
    assert sum("--adapter-path" not in c for c in gen) == 10


def test_full_run_jsonl_benchmark_promotes_via_promote_adapter(tmp_path, mock_factory_report):
    """Real evaluate_adapter (fake generate) end to end; one promotion path."""
    kb = make_kb(tmp_path)
    jobs = make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    _r9_dataset(kb)
    calls = []
    factory_fn, _ = make_clients()
    report = LoRATrainingJob(
        kb_root=str(kb), flags_path=str(flags), jobs_dir=str(jobs),
        runner=make_runner(calls=calls),
        now=datetime(2026, 10, 31, 8, 0, tzinfo=timezone.utc),
        benchmark_path=str(make_benchmark_file(kb, _bench_records())),
        client_factory=factory_fn,
    ).run()
    assert report.promoted is True
    assert mock_factory_report == [(report.adapter_id, True)]
    # Only the candidate LaunchAgent is touched; :8000's is left to promote-adapter.sh.
    launch = [c for c in calls if c[0] == "launchctl"]
    assert launch and all("rapidmlx.candidate" in " ".join(c) for c in launch)
    assert not [c for c in calls if c[1:3] == ["-m", "mlx_lm.generate"]]


def test_score_ignores_numbers_in_model_output(tmp_path):
    from factory.tuning.job import _score_predictions

    def runner(cmd):
        return _Res(0, gen_output("score: 100"))

    adapter_dir = tmp_path / "a"
    adapter_dir.mkdir()
    record_base(adapter_dir)
    s = _score_predictions([{"review": "r", "fix": "the real fix"}], adapter_dir, "m", runner=runner)
    assert 0.0 <= s < 0.5


def test_strip_generate_output_drops_separators_and_stats():
    from factory.tuning.job import _strip_generate_output

    assert _strip_generate_output(gen_output("fixed code\nline 2")) == "fixed code\nline 2"
    assert _strip_generate_output("plain text\nPeak memory: 3.1 GB") == "plain text"


def _passing_eval(env, aid="adapter-20261031-1", **over):
    """A recorded eval that beats the baseline (promote-adapter.sh requires one)."""
    rec = {"adapter_id": aid, "benchmark_base": 0.5, "benchmark_adapter": 0.6,
           "heldout_base": 0.5, "heldout_adapter": 0.6, "beats_baseline": True,
           "rolled_back": False, "reason": "test"}
    rec.update(over)
    p = Path(env["GARVIS_MEMORY_ROOT"]) / "reports" / "lora-evals" / f"{aid}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rec))
    return p


def _make_adapter(env, aid="adapter-20261031-1", fused=True):
    d = Path(env["HOME"]) / ".cache" / "factory-lora" / "adapters" / aid
    d.mkdir(parents=True, exist_ok=True)
    record_base(d)
    _passing_eval(env, aid)
    if fused:
        _make_fused(env, aid)
    return d


def _make_fused(env, aid="adapter-20261031-1"):
    """A completed fused copy, as fuse_adapter leaves it (with a passing eval)."""
    d = Path(env["HOME"]) / ".cache" / "factory-lora" / "fused" / aid
    d.mkdir(parents=True, exist_ok=True)
    (d / ".fused-ok").write_text("{}")
    _passing_eval(env, aid)
    return d


def _prior_promotion(env):
    state = Path(env["GARVIS_MEMORY_ROOT"]) / "reports" / "lora-promotion-state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"promotions": [{"adapter_id": "adapter-20261024-1"}]}))
    return state


def _write_base_plist(env):
    import plistlib

    la = Path(env["HOME"]) / "Library" / "LaunchAgents"
    la.mkdir(parents=True, exist_ok=True)
    p = la / "com.example.rapidmlx.plist"
    with open(p, "wb") as f:
        plistlib.dump({
            "Label": "com.example.rapidmlx", "KeepAlive": True,
            "ProgramArguments": [
                "/bin/sh", "-c",
                f"exec {env['HOME']}/.local/bin/rapid-mlx serve qwen3.6-35b-4bit --port 8000 "
                "--no-spec-decode --context-length 262144 >> /tmp/rapidmlx/serve.log 2>&1",
            ],
        }, f)
    return p


def _write_fake(env, name, body):
    f = Path(env["PATH"].split(":")[0]) / name
    f.write_text("#!/bin/bash\n" + body)
    f.chmod(0o755)


MODELS_BASE_ONLY = """echo '{"data": [{"id": "qwen3.6-35b-4bit"}]}'\nexit 0\n"""
MODELS_WITH_ADAPTER = """echo '{"data": [{"id": "adapter-20261031-1"}]}'\nexit 0\n"""


def test_promote_fails_closed_when_launchagent_binary_missing(shell_env):
    """rapid-mlx on PATH is not enough: the LaunchAgent's binary must be checked."""
    env, hh = shell_env
    _make_adapter(env)
    _prior_promotion(env)
    plist = _write_base_plist(env)
    before = plist.read_bytes()
    (Path(env["HOME"]) / ".local" / "bin" / "rapid-mlx").unlink()
    r = sh("promote-adapter.sh", env, "adapter-20261031-1")
    assert r.returncode != 0
    assert "rapid-mlx binary not found" in r.stderr
    assert plist.read_bytes() == before
    assert not (hh / "launchctl-calls.log").exists()


def test_promote_restores_plist_when_server_does_not_load_adapter(shell_env):
    """Healthy server that doesn't show the adapter => fail and restore."""
    env, hh = shell_env
    _make_adapter(env)
    state = _prior_promotion(env)
    plist = _write_base_plist(env)
    before = plist.read_bytes()
    _write_fake(env, "curl", MODELS_BASE_ONLY)
    r = sh("promote-adapter.sh", env, "adapter-20261031-1")
    assert r.returncode != 0
    assert "do not show adapter" in r.stderr
    assert plist.read_bytes() == before
    assert len(json.loads(state.read_text())["promotions"]) == 1
    log = (hh / "launchctl-calls.log").read_text()
    assert log.count("bootstrap") == 2  # promote, then restore
    assert not list(plist.parent.glob("*.bak.*"))


def test_promote_restores_plist_when_bootstrap_keeps_failing(shell_env):
    env, hh = shell_env
    _make_adapter(env)
    _prior_promotion(env)
    plist = _write_base_plist(env)
    before = plist.read_bytes()
    _write_fake(env, "launchctl", (
        'echo "$*" >> "$HERMES_HOME/launchctl-calls.log"\n'
        '[ "$1" = print ] && exit 113\n'
        '[ "$1" = bootstrap ] && exit 5\n'
        'exit 0\n'
    ))
    r = sh("promote-adapter.sh", env, "adapter-20261031-1")
    assert r.returncode != 0
    assert "failed 3 times" in r.stderr
    assert plist.read_bytes() == before


def test_promote_waits_for_bootout_teardown(shell_env):
    """bootstrap only after launchctl print reports the old service gone."""
    env, hh = shell_env
    _make_adapter(env)
    _prior_promotion(env)
    _write_base_plist(env)
    _write_fake(env, "launchctl", (
        'L="$HERMES_HOME/launchctl-calls.log"\n'
        'echo "$*" >> "$L"\n'
        'if [ "$1" = print ]; then\n'
        '    [ "$(grep -c "^print" "$L")" -ge 3 ] && exit 113\n'
        '    exit 0\n'
        'fi\n'
        'exit 0\n'
    ))
    r = sh("promote-adapter.sh", env, "adapter-20261031-1")
    assert r.returncode == 0, r.stderr
    verbs = [line.split()[0] for line in (hh / "launchctl-calls.log").read_text().splitlines()]
    assert verbs == ["bootout", "print", "print", "print", "bootstrap"]


def test_rollback_to_base_fails_and_restores_if_adapter_still_served(shell_env):
    env, hh = shell_env
    _make_adapter(env)
    _prior_promotion(env)
    plist = _write_base_plist(env)
    before = plist.read_bytes()
    # Promote first (with force, prior promotion exists)
    r = sh("promote-adapter.sh", env, "--force", "adapter-20261031-1")
    assert r.returncode == 0, r.stderr
    with_adapter = plist.read_bytes()
    # Now rollback to base — the server still shows the adapter
    _write_fake(env, "curl", MODELS_WITH_ADAPTER)
    r = sh("rollback-adapter.sh", env)
    assert r.returncode != 0
    assert "still shows an adapter" in r.stderr
    assert plist.read_bytes() == with_adapter


# ---------------------------------------------------------------------------
# factory-40: fused candidate on a second port, endpoint benchmark
# ---------------------------------------------------------------------------

AID = "adapter-20261031-1"


def _adapter(tmp_path, aid=AID):
    d = tmp_path / "adapters" / aid
    d.mkdir(parents=True, exist_ok=True)
    record_base(d)
    return d


def _hf_base(tmp_path, monkeypatch):
    """A fake HF cache holding the base model; returns its model dir."""
    hub = tmp_path / "hf" / "hub"
    base = hub / "models--mlx-community--Qwen3.6-35B-A3B-4bit"
    base.mkdir(parents=True)
    (base / "weights.safetensors").write_text("base weights")
    monkeypatch.setenv("HF_HUB_CACHE", str(hub))
    return base


def _tree(path):
    return sorted((str(p.relative_to(path)), p.read_bytes() if p.is_file() else b"")
                  for p in path.rglob("*"))


def test_fuse_command_builds_versioned_copy_and_never_targets_base(tmp_path, monkeypatch):
    base = _hf_base(tmp_path, monkeypatch)
    before = _tree(base)
    adapter = _adapter(tmp_path)
    calls = []
    out = fuse_adapter(AID, runner=make_runner(calls=calls))
    fuse = [c for c in calls if c[1:3] == ["-m", "mlx_lm.fuse"]]
    assert len(fuse) == 1
    cmd = fuse[0]
    assert cmd[0] == sys.executable
    assert cmd[cmd.index("--model") + 1] == "mlx-community/Qwen3.6-35B-A3B-4bit"
    assert cmd[cmd.index("--adapter-path") + 1] == str(adapter)
    save = Path(cmd[cmd.index("--save-path") + 1])
    assert save == tmp_path / "fused" / f"{AID}.partial"
    assert out == tmp_path / "fused" / AID == fused_model_dir(AID)
    assert (out / ".fused-ok").is_file() and not save.exists()
    assert base not in out.parents and base not in save.parents
    assert _tree(base) == before


def test_fuse_refuses_a_target_inside_the_base_model(tmp_path, monkeypatch):
    base = _hf_base(tmp_path, monkeypatch)
    _adapter(tmp_path)
    calls = []
    with pytest.raises(RuntimeError, match="overlaps the base model"):
        fuse_adapter(AID, runner=make_runner(calls=calls), fused_root=base)
    assert calls == []


def test_fuse_fails_closed_when_disk_is_short(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_LORA_FUSE_MIN_FREE_GB")  # default: 40 GB
    _adapter(tmp_path)
    calls = []
    with pytest.raises(RuntimeError, match="not enough disk"):
        fuse_adapter(AID, runner=make_runner(calls=calls), free_bytes_fn=lambda p: 1024)
    assert calls == []


def test_fuse_failure_leaves_no_partial_copy(tmp_path):
    _adapter(tmp_path)

    def failing(cmd):
        Path(cmd[cmd.index("--save-path") + 1]).mkdir(parents=True)
        return _Res(1, "out of memory")

    with pytest.raises(RuntimeError, match="mlx_lm.fuse failed"):
        fuse_adapter(AID, runner=failing)
    assert not list((tmp_path / "fused").iterdir())


def test_fuse_reuses_completed_copy_and_rebuilds_unmarked_one(tmp_path):
    _adapter(tmp_path)
    calls = []
    first = fuse_adapter(AID, runner=make_runner(calls=calls))
    fuse_adapter(AID, runner=make_runner(calls=calls))
    assert len(calls) == 1  # completed copy reused
    (first / ".fused-ok").unlink()
    (first / "stale").write_text("x")
    fuse_adapter(AID, runner=make_runner(calls=calls))
    assert len(calls) == 2 and not (first / "stale").exists()


def test_candidate_endpoint_is_registry_route_on_second_port(monkeypatch):
    ep = candidate_endpoint()
    assert ep.name == "lora-candidate"
    assert ep.base_url == "http://127.0.0.1:8001/v1" and ep.local
    monkeypatch.setenv("FACTORY_LORA_CANDIDATE_PORT", "8011")
    assert candidate_endpoint().base_url == "http://127.0.0.1:8011/v1"
    with pytest.raises(CandidateServeError):
        candidate_endpoint(8000)


def test_candidate_plist_honours_la_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("LA_DIR", raising=False)
    monkeypatch.delenv("LAUNCH_AGENTS_DIR", raising=False)
    assert candidate_plist_path() == (
        Path.home() / "Library" / "LaunchAgents" / "com.example.rapidmlx.candidate.plist"
    )
    monkeypatch.setenv("LAUNCH_AGENTS_DIR", str(tmp_path / "b"))
    assert candidate_plist_path().parent == tmp_path / "b"
    monkeypatch.setenv("LA_DIR", str(tmp_path / "a"))
    assert candidate_plist_path().parent == tmp_path / "a"


def test_serve_candidate_invocation_and_port(tmp_path, monkeypatch):
    import plistlib

    _adapter(tmp_path)
    monkeypatch.setenv("FACTORY_LORA_CANDIDATE_PORT", "8011")
    calls = []
    factory_fn, _ = make_clients()
    cand = serve_candidate(AID, runner=make_runner(calls=calls), client_factory=factory_fn,
                           timeout_s=0, sleep=lambda s: None)
    assert cand.endpoint.base_url == "http://127.0.0.1:8011/v1"
    assert cand.fused_dir == fused_model_dir(AID)
    assert cand.model_id == str(fused_model_dir(AID))
    plist = candidate_plist_path()
    assert plist.parent == tmp_path / "LaunchAgents"
    pl = plistlib.loads(plist.read_bytes())
    assert pl["Label"] == "com.example.rapidmlx.candidate"
    assert pl["KeepAlive"] is False
    cmd = pl["ProgramArguments"][2]
    assert f"{os.environ['RAPID_MLX_BIN']} serve {fused_model_dir(AID)} --port 8011 --host 127.0.0.1" in cmd
    assert "--adapter-path" not in cmd and "8000" not in cmd
    launch = [c for c in calls if c[0] == "launchctl"]
    assert launch[0][:2] == ["launchctl", "bootstrap"] and launch[0][-1] == str(plist)
    assert all("com.example.rapidmlx.plist" not in " ".join(c) for c in launch)


def test_serve_candidate_refuses_when_factory_busy(tmp_path):
    _adapter(tmp_path)
    calls = []
    busy = make_runner(crons="  abc [active]\n    Name:      fj-factory-41\n", calls=calls)
    with pytest.raises(CandidateServeError, match="not idle"):
        serve_candidate(AID, runner=busy, client_factory=make_clients()[0])
    assert not [c for c in calls if c[0] == "launchctl" or c[1:3] == ["-m", "mlx_lm.fuse"]]
    assert not candidate_plist_path().exists()


def test_serve_candidate_leaves_a_foreign_server_alone(tmp_path):
    """Something already answers on the candidate port: refuse, don't kill it."""
    _adapter(tmp_path)
    calls = []

    class Busy(FakeClient):
        def models(self):
            return ["someone-elses-model"]

    with pytest.raises(CandidateServeError, match="left alone"):
        serve_candidate(AID, runner=make_runner(calls=calls),
                        client_factory=lambda ep: Busy(ep, []))
    assert not [c for c in calls if c[0] in ("launchctl", "kill", "pkill")]


def test_serve_candidate_fails_closed_if_never_healthy(tmp_path):
    _adapter(tmp_path)
    calls = []

    class Down(FakeClient):
        def models(self):
            raise OSError("connection refused")

    sleeps = []
    with pytest.raises(CandidateServeError, match="not healthy"):
        serve_candidate(AID, runner=make_runner(calls=calls),
                        client_factory=lambda ep: Down(ep, []),
                        timeout_s=0, sleep=sleeps.append)
    verbs = [c[1] for c in calls if c[0] == "launchctl"]
    assert verbs[0] == "bootstrap" and "bootout" in verbs
    assert not candidate_plist_path().exists()


def test_stop_candidate_keeps_plist_when_bootout_fails(tmp_path):
    plist = candidate_plist_path()
    plist.parent.mkdir(parents=True)
    plist.write_text("x")

    def stuck(cmd):
        return _Res(5 if cmd[1] == "bootout" else 0, "state = running")

    assert stop_candidate(runner=stuck) is False
    assert plist.exists()
    assert stop_candidate(runner=make_runner()) is True
    assert not plist.exists()


def test_stop_candidate_ignores_servers_it_did_not_start():
    calls = []
    assert stop_candidate(runner=make_runner(calls=calls)) is True
    assert calls == []


def test_run_benchmark_targets_the_given_endpoint(tmp_path):
    from factory.tuning import base_endpoint

    kb = make_kb(tmp_path)
    bench = make_benchmark_file(kb, _bench_records(4))
    plist = candidate_plist_path()
    plist.parent.mkdir(parents=True)
    plist.write_text("x")  # candidate "up"
    factory_fn, log = make_clients()
    base = run_benchmark(bench, base_endpoint(), "qwen3.6-35b-4bit", factory_fn)
    cand = run_benchmark(bench, candidate_endpoint(), "fused-model", factory_fn)
    assert cand == 1.0 and base < 0.5
    assert [(u, m) for u, m, _ in log[:4]] == [("http://127.0.0.1:8000/v1", "qwen3.6-35b-4bit")] * 4
    assert [(u, m) for u, m, _ in log[4:]] == [("http://127.0.0.1:8001/v1", "fused-model")] * 4
    assert run_benchmark(None, base_endpoint(), "m", factory_fn) is None


def test_canary_cards_scored_by_running_generated_tests(tmp_path):
    cards = tmp_path / "cards"
    cards.mkdir()
    shutil.copy(REPO / "bench" / "canary-cards" / "card-01-add.yaml", cards)
    good = (
        "```python\n# file: math_utils.py\ndef add(a, b):\n    return a + b\n```\n"
        "```python\n# file: test_math_utils.py\nfrom math_utils import add\n\n"
        "def test_add():\n    assert add(2, 3) == 5\n```\n"
    )
    bad = good.replace("return a + b", "return a - b")

    class Coder(FakeClient):
        def __init__(self, ep, text):
            super().__init__(ep, [])
            self.text = text

        def chat(self, messages, model=None, **kw):
            return {"choices": [{"message": {"content": self.text}}]}

    ep = candidate_endpoint()
    assert score_canary_cards(cards, ep, "m", lambda e: Coder(e, good)) == 1.0
    assert score_canary_cards(cards, ep, "m", lambda e: Coder(e, bad)) == 0.0
    assert score_canary_cards(cards, ep, "m", lambda e: Coder(e, "no code")) is None  # unparsable


def test_extract_code_files_rejects_paths():
    text = "```python\n# file: ../evil.py\nx=1\n```\n```\n# file: ok.py\ny=2\n```"
    assert extract_code_files(text) == {"ok.py": "y=2\n"}


def _f40_job(tmp_path, kb, jobs, flags, calls=None, runner=None, **kw):
    factory_fn, log = make_clients(**kw)
    j = LoRATrainingJob(
        kb_root=str(kb), flags_path=str(flags), jobs_dir=str(jobs),
        runner=runner or make_runner(calls=calls),
        now=datetime(2026, 10, 31, 8, 0, tzinfo=timezone.utc),
        benchmark_path=str(make_benchmark_file(kb, _bench_records())),
        client_factory=factory_fn, sleep=lambda s: None,
    )
    return j, log


def test_full_run_promotion_uses_candidate_vs_base_scores(tmp_path, mock_factory_report):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    _r9_dataset(kb)
    calls = []
    j, log = _f40_job(tmp_path, kb, jobs, flags, calls=calls)
    report = j.run()
    assert report.benchmark_score_adapter == 1.0
    assert 0.0 < report.benchmark_score_base < 1.0
    assert report.heldout_score_adapter > report.heldout_score_base > 0.0
    assert report.promoted is True
    assert mock_factory_report == [(report.adapter_id, True)]
    assert {u for u, _, _ in log} == {"http://127.0.0.1:8000/v1", "http://127.0.0.1:8001/v1"}
    # The candidate was stopped after the eval; the promoted fused copy is kept.
    assert [c[1] for c in calls if c[0] == "launchctl"][-1] == "bootout"
    assert not candidate_plist_path().exists()
    assert (fused_model_dir(report.adapter_id) / ".fused-ok").is_file()


def test_full_run_candidate_regression_is_refused_and_fused_copy_removed(tmp_path, mock_factory_report):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    _r9_dataset(kb)
    j, _ = _f40_job(tmp_path, kb, jobs, flags, candidate_answers=False)
    report = j.run()
    assert report.promoted is False and mock_factory_report == []
    assert report.benchmark_score_adapter == report.benchmark_score_base
    assert any("insufficient margin" in d or "no clear win" in d or "no real benchmark" in d
               for d in report.details)
    assert not fused_model_dir(report.adapter_id).exists()
    assert not candidate_plist_path().exists()


def test_full_run_fails_closed_when_candidate_cannot_start(tmp_path, mock_factory_report):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    _r9_dataset(kb)
    base_runner = make_runner()

    def runner(cmd):
        if cmd[:2] == ["launchctl", "bootstrap"]:
            return _Res(5, "")
        return base_runner(cmd)

    j, log = _f40_job(tmp_path, kb, jobs, flags, runner=runner)
    report = j.run()
    assert report.promoted is False and mock_factory_report == []
    assert report.benchmark_score_base is None and report.benchmark_score_adapter is None
    assert any("Candidate not served" in d for d in report.details)
    assert log == []
    assert not candidate_plist_path().exists()
    content = (kb / "reports" / "lora-2026-10-31.md").read_text()
    assert "eval error: candidate not served" in content


def test_full_run_first_promotion_keeps_candidate_and_notifies(tmp_path, monkeypatch):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    flags = make_flags(tmp_path, "qwen_lora: on\n")
    make_dataset_file(kb, "2026-10-31", [
        {"id": str(i), "review": f"review {i}", "fix": f"fix {i}"} for i in range(350)
    ])
    notified = []
    import factory.tuning.job as jmod
    monkeypatch.setattr(jmod.LoRATrainingJob, "_notify_candidate",
                        lambda self, aid, d: notified.append(aid))
    j, _ = _f40_job(tmp_path, kb, jobs, flags)
    report = j.run()
    assert report.promoted is False and notified == [report.adapter_id]
    assert (fused_model_dir(report.adapter_id) / ".fused-ok").is_file()


def test_promotion_margin_is_configurable(tmp_path, monkeypatch):
    kb = make_kb(tmp_path)
    args = dict(
        adapter_id=AID, date="2026-10-31",
        benchmark_score_base=0.5, benchmark_score_adapter=0.5,
        heldout_score_base=0.5, heldout_score_adapter=0.55,
        promotion_state_path=kb / "reports" / PROMOTION_STATE_FILE,
        first_promotion=False,
    )
    assert compute_promotion_decision(**args).promoted is True  # 10% >= 5%
    monkeypatch.setenv("FACTORY_LORA_PROMOTION_MARGIN", "0.2")
    assert compute_promotion_decision(**args).promoted is False
    assert compute_promotion_decision(**args, margin_required=0.01).promoted is True


def test_cli_fuse_subcommand(tmp_path, monkeypatch, capsys):
    import factory.tuning.job as jmod

    _adapter(tmp_path)
    monkeypatch.setattr(jmod.subprocess, "run", lambda cmd, **kw: make_runner()(cmd))
    assert jmod.main(["fuse", AID]) == 0
    assert str(fused_model_dir(AID)) in capsys.readouterr().out
    assert jmod.main(["fuse", "../etc"]) == 1


def _write_candidate_plist(env):
    la = Path(env["HOME"]) / "Library" / "LaunchAgents"
    la.mkdir(parents=True, exist_ok=True)
    p = la / "com.example.rapidmlx.candidate.plist"
    p.write_text("candidate")
    return p


def test_rollback_stops_candidate_and_restores_base(shell_env):
    env, hh = shell_env
    _make_adapter(env)
    _prior_promotion(env)
    plist = _write_base_plist(env)
    r = sh("promote-adapter.sh", env, AID)
    assert r.returncode == 0, r.stderr
    assert "fused/" + AID in plist.read_text()
    state = json.loads((Path(env["GARVIS_MEMORY_ROOT"]) / "reports" / "lora-serving-state.json").read_text())
    assert state["base_model"] == "qwen3.6-35b-4bit"
    assert state["previous_model"] == "qwen3.6-35b-4bit"
    cand = _write_candidate_plist(env)
    r = sh("rollback-adapter.sh", env)
    assert r.returncode == 0, r.stderr
    assert not cand.exists()
    assert "bootout gui/" in (hh / "launchctl-calls.log").read_text()
    assert "com.example.rapidmlx.candidate" in (hh / "launchctl-calls.log").read_text()
    content = plist.read_text()
    assert "serve qwen3.6-35b-4bit" in content and AID not in content
    assert "--no-spec-decode" in content and "--context-length 262144" in content


def test_rollback_previous_restores_the_model_before_last_switch(shell_env):
    env, hh = shell_env
    _make_adapter(env)
    _make_adapter(env, "adapter-20261101-1")
    _prior_promotion(env)
    plist = _write_base_plist(env)
    assert sh("promote-adapter.sh", env, AID).returncode == 0
    assert sh("promote-adapter.sh", env, "adapter-20261101-1").returncode == 0
    assert "adapter-20261101-1" in plist.read_text()
    r = sh("rollback-adapter.sh", env, "--previous")
    assert r.returncode == 0, r.stderr
    assert "fused/" + AID in plist.read_text()


def test_rollback_reports_failure_if_candidate_will_not_stop(shell_env):
    env, hh = shell_env
    _write_base_plist(env)
    cand = _write_candidate_plist(env)
    _write_fake(env, "launchctl", (
        'echo "$*" >> "$HERMES_HOME/launchctl-calls.log"\n'
        'case "$1 $2" in\n'
        '  "bootout gui/"*candidate) exit 5 ;;\n'
        '  "print gui/"*candidate) exit 0 ;;\n'
        'esac\n'
        '[ "$1" = print ] && exit 113\n'
        'exit 0\n'
    ))
    r = sh("rollback-adapter.sh", env)
    assert r.returncode != 0
    assert "Rolled back to base model." in r.stdout  # :8000 still restored
    assert "candidate server is still loaded" in r.stderr
    assert cand.exists()


def test_rollback_to_unfused_adapter_fails_without_touching_plist(shell_env):
    env, hh = shell_env
    _make_adapter(env, fused=False)
    plist = _write_base_plist(env)
    before = plist.read_bytes()
    r = sh("rollback-adapter.sh", env, AID)
    assert r.returncode != 0
    assert "fused model not found" in r.stderr
    assert plist.read_bytes() == before


def test_ops_scripts_no_longer_require_adapter_path():
    for name in ("serve-lib.sh", "promote-adapter.sh", "rollback-adapter.sh"):
        text = (OPS / name).read_text()
        assert "require_adapter_support" not in text
        assert "serve --help" not in text
