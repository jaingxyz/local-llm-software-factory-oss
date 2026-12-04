"""factory-53b: pair milestones + closed learning loop digest (counts only)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.learn import loop_progress as lp

SECRET_PAIR_TEXT = "PAIR-TEXT-MUST-NOT-LEAK"


@pytest.fixture
def env(tmp_path, monkeypatch):
    kb = tmp_path / "kb"
    (kb / "datasets").mkdir(parents=True)
    (kb / "reports").mkdir()
    # Pair text in the dataset must never surface anywhere.
    (kb / "datasets" / "review-fix-2026-11-24.jsonl").write_text(
        json.dumps({"review": SECRET_PAIR_TEXT, "fix": SECRET_PAIR_TEXT}) + "\n")
    state = tmp_path / "state"
    learn = tmp_path / "learn"
    flags = tmp_path / "flags.yaml"
    flags.write_text("qwen_lora: off\nself_tuning: shadow\n")
    for var in ("FACTORY_DIGEST", "FACTORY_LEARN_STATE_DIR", "FACTORY_REPORT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    calls = []

    def run(new, total=None, last_training_at=None, **kw):
        (kb / "datasets" / "manifest.json").write_text(json.dumps({
            "new_since_last_training": new, "total_pairs": total if total is not None else new,
            "last_training_at": last_training_at, "files": {}}))
        return lp.check_progress(
            kb, state_dir=str(learn), digest_state_dir=str(state), flags_path=str(flags),
            reporter=lambda *a: calls.append(a), **kw)

    return {"kb": kb, "state": state, "learn": learn, "calls": calls, "run": run}


def _digest(env) -> str:
    return (env["state"] / "self-tuning-digest.md").read_text()


def test_train_ready_matches_lora_min_pairs():
    from factory.tuning.job import MIN_PAIRS
    assert lp.TRAIN_READY_PAIRS == MIN_PAIRS == lp.MILESTONES[-1]


def test_below_first_milestone_sends_nothing(env):
    res = env["run"](40)
    assert res.events == [] and env["calls"] == []
    assert res.new_pairs == 40
    assert "40/133 new since last training" in _digest(env)
    assert "next milestone: 50" in _digest(env)


def test_milestones_fire_once_each(env):
    env["run"](51)
    env["run"](60)
    env["run"](85)
    env["run"](85)
    events = [(c[1]) for c in env["calls"]]
    assert events == ["pairs-milestone", "pairs-milestone"]
    assert all(c[0] == "closed-learning-loop" for c in env["calls"])
    assert "milestone 50" in env["calls"][0][2] and "milestone 80" in env["calls"][1][2]
    ledger = json.loads((env["learn"] / "pair-milestones.json").read_text())
    assert ledger["fired"] == [50, 80]


def test_jump_sends_single_highest_event(env):
    res = env["run"](110)
    assert [c[1] for c in env["calls"]] == ["pairs-milestone"]
    assert "milestone 100" in env["calls"][0][2]
    assert res.fired == [50, 80, 100]


def test_train_ready_event_at_min_pairs(env):
    env["run"](100)
    res = env["run"](188, total=420)
    assert res.events == ["lora-train-ready"]
    summary = env["calls"][-1][2]
    assert "188/133" in summary and "total 420" in summary
    assert "qwen_lora=off" in summary and "self_tuning=shadow" in summary
    env["run"](200)
    assert len(env["calls"]) == 2


def test_new_training_cycle_resets_ledger(env):
    env["run"](140)
    env["run"](5, last_training_at="2026-11-28T09:00:00+00:00")
    env["run"](55, last_training_at="2026-11-28T09:00:00+00:00")
    assert [c[1] for c in env["calls"]] == ["lora-train-ready", "pairs-milestone"]


def test_counter_going_backwards_resets(env):
    env["run"](90)
    env["run"](0)
    env["run"](55)
    assert len(env["calls"]) == 2


def test_no_report_leaves_milestones_due(env):
    res = env["run"](60, report=False)
    assert res.events == [] and env["calls"] == []
    assert not (env["learn"] / "pair-milestones.json").exists()
    env["run"](60)
    assert [c[1] for c in env["calls"]] == ["pairs-milestone"]


def test_missing_manifest_is_noop(env):
    res = lp.check_progress(env["kb"], state_dir=str(env["learn"]),
                            digest_state_dir=str(env["state"]),
                            reporter=lambda *a: env["calls"].append(a))
    assert res.new_pairs is None and env["calls"] == []
    assert "manifest missing" in _digest(env)


def test_reporter_failure_never_raises(env):
    def boom(*a):
        raise RuntimeError("x")
    (env["kb"] / "datasets" / "manifest.json").write_text(json.dumps({"new_since_last_training": 200}))
    lp.check_progress(env["kb"], state_dir=str(env["learn"]),
                      digest_state_dir=str(env["state"]), reporter=boom)


def test_digest_section_replaced_in_place(env):
    digest = env["state"] / "factory-digest.md"
    env["state"].mkdir(parents=True)
    digest.write_text("# Factory digest\n\n## Self-tuning recommendations\n\nkeep me\n\n"
                      "## Closed learning loop\n\nold line\n\n## Other\n\nalso keep\n")
    (env["kb"] / "reports" / "dreaming-state.json").write_text(
        json.dumps({"last_success": "2026-11-24T11:00:00+00:00"}))
    (env["kb"] / "reports" / "lora-2026-11-22.md").write_text(
        "# LoRA\n\nLoRA training 2026-11-22: SKIPPED — only 108 new pairs since last "
        "training (need >= 133)\n\n")
    env["run"](40)
    env["run"](45)
    text = digest.read_text()
    assert text.count("## Closed learning loop") == 1
    assert "old line" not in text
    assert "keep me" in text and "also keep" in text and "## Other" in text
    assert "45/133" in text
    assert "Last dreaming: 2026-11-24T11:00:00+00:00" in text
    assert "LoRA cron: skipped: under MIN_PAIRS (2026-11-22); had 108/133" in text
    assert "qwen_lora=off, self_tuning=shadow" in text


def test_lora_labels_never_echo_free_text(env):
    rep = env["kb"] / "reports"
    (rep / "lora-2026-11-20.md").write_text("LoRA training 2026-11-20: SKIPPED — qwen_lora flag is off\n")
    (rep / "lora-2026-11-21.md").write_text(
        f"LoRA training 2026-11-21: SKIPPED — training failed: {SECRET_PAIR_TEXT}\n")
    assert lp.lora_status(env["kb"]) == {"date": "2026-11-21", "label": "failed", "pairs": None}
    (rep / "lora-2026-11-23.md").write_text(
        "LoRA training 2026-11-23: adapter=a train=1 valid=1 heldout=1\n\n- Promoted: a\n")
    assert lp.lora_status(env["kb"])["label"] == "trained (promoted)"
    (rep / "lora-2026-11-24.md").write_text(f"LoRA training 2026-11-24: SKIPPED — {SECRET_PAIR_TEXT}\n")
    assert lp.lora_status(env["kb"])["label"] == "skipped: other"


def test_no_pair_text_anywhere(env):
    (env["kb"] / "reports" / "lora-2026-11-24.md").write_text(
        f"LoRA training 2026-11-24: SKIPPED — training failed: {SECRET_PAIR_TEXT}\n")
    env["run"](310)
    blobs = [_digest(env), (env["learn"] / "pair-milestones.json").read_text()]
    blobs += [" ".join(c) for c in env["calls"]]
    assert all(SECRET_PAIR_TEXT not in b for b in blobs)


def test_default_reporter_uses_factory_report_env(tmp_path, monkeypatch):
    log = tmp_path / "acks.log"
    rep = tmp_path / "rep.sh"
    rep.write_text(f'#!/bin/bash\necho "$*" >> "{log}"\n')
    rep.chmod(0o755)
    monkeypatch.setenv("FACTORY_REPORT", str(rep))
    lp.default_reporter("closed-learning-loop", "pairs-milestone", "pairs milestone 150")
    assert log.read_text().strip() == "closed-learning-loop pairs-milestone pairs milestone 150"


def test_dreaming_main_hooks_progress_only_after_export(monkeypatch):
    from factory.memory.dreaming import job as jobmod
    from factory.memory.dreaming.job import DreamingReport

    seen = []
    monkeypatch.setattr(lp, "check_progress", lambda *a, **k: seen.append(a))
    for report, hooked in [(DreamingReport(date="d"), False),
                           (DreamingReport(date="d", dataset_path="/kb/datasets/x.jsonl"), True),
                           (DreamingReport(date="d", skipped=True, skipped_reason="busy: x",
                                           dataset_path="/x"), False)]:
        seen.clear()
        monkeypatch.setattr(jobmod.DreamingJob, "run", lambda self, r=report: r)
        jobmod.main([])
        assert bool(seen) is hooked
