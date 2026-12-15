"""The LoRA job finishes by itself: chat smoke check after a promotion, auto-rollback when it
fails, report-only mode, one closing check-in, and the LORA PAUSE lifted on every exit."""
from __future__ import annotations

import json
import os
import signal
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tests.test_l4_promotion_gate import AID, _winning_run  # noqa: E402
from tests.test_qwen_lora import (  # noqa: E402
    CHAT_CHECK_ANSWERS, job, make_dataset_file, make_flags, make_jobs, make_kb,
    mock_factory_report,
)
from factory.runner import lora_pause  # noqa: E402
from factory.tuning import job as jmod  # noqa: E402
from factory.tuning import promotion_gate as gate  # noqa: E402
from factory.tuning.job import TrainingReport  # noqa: E402

__all__ = ["mock_factory_report"]


# ---------------------------------------------------------------------------
# chat_check
# ---------------------------------------------------------------------------


class StubClient:
    def __init__(self, reply=None, finish="stop", raises=None):
        self.reply, self.finish, self.raises, self.prompts = reply, finish, raises, []

    def chat(self, messages, model=None, **kw):
        prompt = messages[-1]["content"]
        self.prompts.append(prompt)
        if self.raises:
            raise self.raises
        content = CHAT_CHECK_ANSWERS[prompt] if self.reply is None else self.reply
        return {"choices": [{"message": {"content": content}, "finish_reason": self.finish}]}


def _check(client):
    return jmod.chat_check(object(), "m", client_factory=lambda ep: client)


def test_chat_check_passes_clean_on_topic_answers():
    c = StubClient()
    assert _check(c) == ""
    assert c.prompts == [p for p, _ in jmod.CHAT_CHECK_PROMPTS]
    assert any("hi" in p.lower() for p in c.prompts) and any("python" in p.lower() for p in c.prompts)


@pytest.mark.parametrize("client,why", [
    (StubClient(reply="<think>the user wants hi</think>Hi!"), "think tags"),
    (StubClient(reply="Thinking Process: greet them. Hi"), "leaks reasoning"),
    (StubClient(reply="   "), "no final answer"),
    (StubClient(finish="length"), "stop token"),
    (StubClient(finish=None), "stop token"),
    (StubClient(reply="The weather is sunny today."), "off topic"),
    (StubClient(raises=OSError("connection refused")), "no usable reply"),
])
def test_chat_check_rejects_bad_replies(client, why):
    assert why in _check(client)


# ---------------------------------------------------------------------------
# Decision branches (mocked servers; promote / rollback scripts never run)
# ---------------------------------------------------------------------------


def test_promote_then_chat_check_passes_keeps_adapter(tmp_path, monkeypatch, mock_factory_report):
    kb, j, rollbacks = _winning_run(tmp_path, monkeypatch, standing=True, bench_live=0.85)
    report = j.run()
    assert report.promoted is True and report.outcome == "promoted"
    assert rollbacks == []
    assert any("chat check passed" in d for d in report.details)


def test_failed_chat_check_rolls_back_and_blocks_repromotion(tmp_path, monkeypatch, mock_factory_report):
    kb, j, rollbacks = _winning_run(tmp_path, monkeypatch, standing=True, bench_live=0.85)
    seen = []
    j._chat_check = lambda ep, model: seen.append(model) or "chat check 'Say hi.': reply is off topic"
    report = j.run()
    assert seen, "the chat check ran against :8000"
    assert rollbacks == [kb]
    assert report.promoted is False and report.rolled_back is True
    assert report.outcome == "rolled_back" and "chat check failed" in report.outcome_reason
    assert any(d.startswith(":8000 after rollback: healthy") for d in report.details)
    rec = gate.load_eval_record(kb, AID)
    assert rec["rolled_back"] is True and "chat check failed" in rec["rollback_reason"]
    assert gate.eval_beats_baseline(kb, AID)[0] is False  # never auto-re-promoted


def test_failed_rollback_is_reported(tmp_path, monkeypatch, mock_factory_report):
    kb, j, _ = _winning_run(tmp_path, monkeypatch, standing=True, bench_live=0.85)
    monkeypatch.setattr(gate, "run_rollback", lambda k: (False, "reload failed"))
    j._chat_check = lambda ep, model: "no final answer"
    report = j.run()
    assert report.outcome == "rollback_failed" and report.rolled_back is False and report.promoted is False


def test_report_only_never_promotes_a_winner(tmp_path, monkeypatch, mock_factory_report):
    kb, j, rollbacks = _winning_run(tmp_path, monkeypatch, standing=True)
    monkeypatch.setenv(gate.STANDING_APPROVAL_ENV, "0")
    (kb / "reports" / "lora-promotion-state.json").write_text(
        json.dumps({"promotions": [{"adapter_id": "adapter-20261024-1"}]}))  # not the first
    report = j.run()
    assert mock_factory_report == []  # promote-adapter.sh never called
    assert report.promoted is False and report.outcome == "report_only"
    assert gate.load_eval_record(kb, AID)["beats_baseline"] is True  # recorded for a manual promote


@pytest.mark.parametrize("raw,expected", [(None, False), ("", False), ("1", False), ("on", False),
                                          ("0", True), ("off", True), ("no", True)])
def test_report_only_flag(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(gate.STANDING_APPROVAL_ENV, raising=False)
    else:
        monkeypatch.setenv(gate.STANDING_APPROVAL_ENV, raw)
    assert gate.report_only() is expected


def test_losing_eval_keeps_base(tmp_path, monkeypatch, mock_factory_report):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    make_dataset_file(kb, "2026-10-31", [{"id": str(i), "review": f"r {i}", "fix": f"f {i}"}
                                         for i in range(350)])
    monkeypatch.setenv(gate.STANDING_APPROVAL_ENV, "1")
    report = job(tmp_path, kb, jobs, flags=make_flags(tmp_path, "qwen_lora: on\n"),
                 benchmark_records=[{"id": "b", "messages": [{"role": "user", "content": "b"}]}],
                 evaluate_fn=lambda ap, bp, hp: (0.80, 0.75) if str(ap) == "/dev/null" else (0.70, 0.90),
                 ).run()
    assert mock_factory_report == [] and report.outcome == "kept_base"
    msg = jmod.result_message(report, "healthy, serving base")
    assert "benchmark base 0.80 vs adapter 0.70" in msg and "held-out base 0.75 vs adapter 0.90" in msg
    assert "kept the base model" in msg and ":8000 healthy" in msg


# ---------------------------------------------------------------------------
# main(): exactly one check-in, result in the LoRA report, pause lifted
# ---------------------------------------------------------------------------


@pytest.fixture
def cli(tmp_path, monkeypatch, mock_factory_report):
    kb = make_kb(tmp_path)
    monkeypatch.setenv("KB_MEMORY_ROOT", str(kb))
    monkeypatch.setenv("GARVIS_MEMORY_ROOT", str(kb))
    pings = []
    monkeypatch.setattr(jmod, "post_checkin", lambda msg, status=jmod.CHECKIN_STATUS: pings.append(msg) or True)
    monkeypatch.setattr(jmod.LoRATrainingJob, "health_8000", lambda self, timeout_s=60.0: "healthy, serving base")
    monkeypatch.setattr(jmod, "_record_base", lambda j, k: "serving base recorded")
    monkeypatch.setattr(jmod.LoRATrainingJob, "_guard",
                        lambda self, health_only: gate.GuardResult(reason="nothing to guard"))
    return kb, pings


def _scored(**kw):
    rep = TrainingReport(adapter_id=AID, date="2026-10-31", benchmark_score_base=0.8,
                         benchmark_score_adapter=0.85, heldout_score_base=0.75, heldout_score_adapter=0.85)
    for k, v in kw.items():
        setattr(rep, k, v)
    return rep


def test_weekly_main_sends_one_checkin_and_writes_result(cli, monkeypatch):
    kb, pings = cli
    monkeypatch.setattr(jmod.LoRATrainingJob, "run",
                        lambda self: _scored(promoted=True, promoted_id=AID, outcome="promoted"))
    assert jmod.main([]) == 0
    assert len(pings) == 1
    assert "benchmark base 0.80 vs adapter 0.85" in pings[0] and "promoted the adapter" in pings[0]
    assert ":8000 healthy" in pings[0]
    assert pings[0] in (kb / "reports" / "lora-2026-10-31.md").read_text()


def test_eval_only_main_rolled_back_checkin(cli, monkeypatch):
    kb, pings = cli
    monkeypatch.setattr(jmod.LoRATrainingJob, "eval_only", lambda self, aid: _scored(
        rolled_back=True, outcome="rolled_back", outcome_reason="chat check failed: off topic"))
    assert jmod.main(["--eval-only", AID]) == 0
    assert len(pings) == 1 and "LoRA eval-only run" in pings[0]
    assert "rolled back to the last good model" in pings[0] and "chat check failed" in pings[0]


def test_skip_still_sends_one_checkin(cli, monkeypatch):
    _, pings = cli
    rep = TrainingReport(adapter_id="", date="2026-10-31", skipped=True,
                         skipped_reason="only 3 new pairs since last training (need >= 133)")
    monkeypatch.setattr(jmod.LoRATrainingJob, "run", lambda self: rep)
    assert jmod.main([]) == 0
    assert len(pings) == 1 and "skipped (only 3 new pairs" in pings[0] and "No serving change" in pings[0]


def test_crash_sends_one_checkin_and_lifts_pause(cli, monkeypatch):
    _, pings = cli
    pause = lora_pause.TrainingPause()
    pause.acquire("weekly LoRA training", AID, pid=2 ** 22 + 12345)  # an owner that is gone

    def boom(self):
        raise RuntimeError("disk full")

    monkeypatch.setattr(jmod.LoRATrainingJob, "run", boom)
    assert jmod.main([]) == 1
    assert len(pings) == 1 and "stopped with an error (RuntimeError: disk full)" in pings[0]
    assert pause.load()["active"] is False


def test_sigterm_runs_finally_and_sends_one_checkin(cli, monkeypatch):
    _, pings = cli
    pause = lora_pause.TrainingPause()

    def killed(self):
        def body():
            os.kill(os.getpid(), signal.SIGTERM)
        return self._run_paused("weekly LoRA training", AID, [], body)

    monkeypatch.setattr(jmod.LoRATrainingJob, "run", killed)
    monkeypatch.setattr(jmod.LoRATrainingJob, "_idle", lambda self: True)
    monkeypatch.setattr(jmod.LoRATrainingJob, "_wait_for_collector", lambda self, timeout_s=60.0: None)
    before = signal.getsignal(signal.SIGTERM)
    assert jmod.main([]) == 1
    assert pause.load()["active"] is False  # released by _run_paused's finally
    assert len(pings) == 1 and "SystemExit" in pings[0]
    assert signal.getsignal(signal.SIGTERM) is before  # handler restored


def test_release_stale_keeps_a_live_pause(tmp_path):
    p = lora_pause.TrainingPause(path=tmp_path / "pause.json")
    p.acquire("training", AID)  # this process: alive
    assert p.release_stale(requeue=lambda i: True) is False
    assert p.held() is not None
    dead = lora_pause.TrainingPause(path=tmp_path / "pause.json", pid_alive=lambda pid: False)
    assert dead.release_stale(requeue=lambda i: True) is True
    assert p.load()["active"] is False
    assert lora_pause.main(["bogus"]) == 1
