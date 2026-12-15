"""A failed, timed-out, empty or unparsable eval is an error, never a 0.0 score.

Fakes only: no model server, no LaunchAgent, no sleeps, no training.  The
candidate port is a fake client that never answers (or answers with reasoning
only); the base arm is the usual fake :8000.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tests.test_qwen_lora import FakeClient, mock_factory_report  # noqa: E402,F401
from tests.test_factory99_lora_fit import (  # noqa: E402,F401
    EID,
    eval_job,
    no_training,
    trained_adapter,
)
from factory.runner import lora_pause  # noqa: E402
from factory.tuning import job as jmod  # noqa: E402
from factory.tuning import lora_config  # noqa: E402
from factory.tuning import promotion_gate as gate  # noqa: E402

SETTINGS = lora_config.EvalSettings(request_timeout_s=30, max_tokens=64, retries=1,
                                    min_ok_share=0.8, warmup=False)
GOOD_CODE = (
    "```python\n# file: math_utils.py\ndef add(a, b):\n    return a + b\n```\n"
    "```python\n# file: test_math_utils.py\nfrom math_utils import add\n\n"
    "def test_add():\n    assert add(2, 3) == 5\n```\n"
)


class Scripted:
    """Client whose chat replies come from a list (an Exception item is raised)."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def chat(self, messages, model=None, **kw):
        self.calls.append(kw)
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, Exception):
            raise r
        if isinstance(r, dict):
            return {"choices": [r]}
        return {"choices": [{"message": {"content": r}}]}


def records(n):
    return [{"messages": [{"role": "user", "content": f"review {i}"},
                          {"role": "assistant", "content": f"fix {i}"}]} for i in range(n)]


# -- reply classification ----------------------------------------------------

def test_reply_reasoning_only_is_a_failure_not_text():
    msg = {"message": {"content": "", "reasoning_content": "let me think"}, "finish_reason": "length"}
    text, why = jmod.chat_reply(Scripted([msg]), "m", "p", SETTINGS)
    assert text == "" and "reasoning-only" in why
    text, why = jmod.chat_reply(Scripted(["<think>still thinking"]), "m", "p", SETTINGS)
    assert text == "" and "reasoning-only" in why
    text, why = jmod.chat_reply(Scripted(["<think>plan</think>\nfix 1"]), "m", "p", SETTINGS)
    assert (text.strip(), why) == ("fix 1", "")


def test_reply_retries_a_failed_request_then_reports_it():
    c = Scripted([TimeoutError("timed out"), "fix 0"])
    assert jmod.chat_reply(c, "m", "p", SETTINGS) == ("fix 0", "")
    c = Scripted([TimeoutError("timed out")])
    text, why = jmod.chat_reply(c, "m", "p", SETTINGS)
    assert text == "" and why == "request failed (TimeoutError)" and len(c.calls) == 2
    assert all(k["max_tokens"] == 64 for k in c.calls)
    assert jmod.chat_reply(Scripted([""]), "m", "p", SETTINGS)[1] == "empty reply"


# -- arm scoring --------------------------------------------------------------

def test_reply_cut_off_at_the_cap_is_truncated_not_text():
    """The observed failure: every candidate reply ran to max_tokens and was scored."""
    msg = {"message": {"content": "filler " * 50}, "finish_reason": "length"}
    assert jmod.chat_reply(Scripted([msg]), "m", "p", SETTINGS) == ("", jmod.TRUNCATED)
    done = {"message": {"content": "fix 1"}, "finish_reason": "stop"}
    assert jmod.chat_reply(Scripted([done]), "m", "p", SETTINGS) == ("fix 1", "")


def test_all_requests_failing_is_an_error_not_zero():
    c = Scripted([TimeoutError("t")])
    arm = jmod.score_records_arm(records(5), None, "m", lambda e: c, SETTINGS)
    assert arm.score is None and (arm.n_ok, arm.n_total) == (0, 5)
    assert "0/5" in arm.error and "request failed (TimeoutError) x3" in arm.error
    assert arm.failures["not sent after 3 unanswered requests in a row"] == 2


def test_hung_server_stops_after_a_few_failures_in_a_row():
    """A server that never answers costs max_consecutive_failures requests, not one per item."""
    c = Scripted([TimeoutError("t")])
    arm = jmod.score_records_arm(records(50), None, "m", lambda e: c, SETTINGS)
    assert len(c.calls) == 3 * (SETTINGS.retries + 1)
    assert (arm.n_ok, arm.n_total, arm.score) == (0, 50, None)
    # An answer in between resets the streak.
    c = Scripted([OSError("x"), OSError("x"), "fix 1", OSError("x"), OSError("x"), "fix 3", "fix 4"])
    arm = jmod.score_records_arm(records(5), None, "m", lambda e: c, SETTINGS)
    assert (arm.n_ok, arm.n_total) == (3, 5) and not any("not sent" in k for k in arm.failures)


def test_answered_but_unscorable_replies_do_not_stop_the_arm():
    """Only unanswered requests count toward the hung-server limit; empty or
    truncated replies came back, so every item is still sent."""
    cut = {"message": {"content": "filler"}, "finish_reason": "length"}
    c = Scripted(["", "", cut, cut, ""] + [f"fix {i}" for i in range(5, 50)])
    arm = jmod.score_records_arm(records(50), None, "m", lambda e: c, SETTINGS)
    assert len(c.calls) == 50
    assert (arm.n_ok, arm.n_total) == (45, 50) and arm.score == 1.0
    assert not any("not sent" in k for k in arm.failures)


def test_skip_reason_sends_nothing_and_counts_every_item(tmp_path):
    def boom(ep):
        raise AssertionError("no client may be made")

    arm = jmod.score_records_arm(records(4), None, "m", boom, SETTINGS, skip="not sent: warm-up x")
    assert (arm.score, arm.n_ok, arm.n_total) == (None, 0, 4)
    assert arm.failures == {"not sent: warm-up x": 4}
    cards = tmp_path / "cards"
    cards.mkdir()
    shutil.copy(REPO / "bench" / "canary-cards" / "card-01-add.yaml", cards)
    arm = jmod.benchmark_arm(cards, None, "m", boom, None, SETTINGS, "not sent: warm-up x")
    assert (arm.score, arm.n_total) == (None, 1)


def test_partial_failures_below_min_share_error_at_or_above_score_valid_only():
    below = Scripted(["fix 0", "fix 1", "fix 2", OSError("x"), OSError("x"), OSError("x"),
                      OSError("x"), OSError("x")])  # item 4 fails twice (retry) as well
    arm = jmod.score_records_arm(records(5), None, "m", lambda e: below, SETTINGS)
    assert arm.score is None and (arm.n_ok, arm.n_total) == (3, 5)
    at = Scripted(["fix 0", "fix 1", "fix 2", "fix 3", OSError("x")])
    arm = jmod.score_records_arm(records(5), None, "m", lambda e: at, SETTINGS)
    assert (arm.n_ok, arm.n_total) == (4, 5) and arm.score == 1.0 and arm.error == ""
    assert arm.failures == {"request failed (OSError)": 1}


def test_canary_unparsable_and_runner_failures_are_not_scores(tmp_path):
    cards = tmp_path / "cards"
    cards.mkdir()
    shutil.copy(REPO / "bench" / "canary-cards" / "card-01-add.yaml", cards)
    ep = jmod.candidate_endpoint()
    arm = jmod.score_canary_arm(cards, ep, "m", lambda e: Scripted(["no code"]), settings=SETTINGS)
    assert arm.score is None and "unparsable" in arm.error
    assert jmod.score_canary_cards(cards, ep, "m", lambda e: Scripted(["no code"])) is None

    def hung(cmd, cwd, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)

    arm = jmod.score_canary_arm(cards, ep, "m", lambda e: Scripted([GOOD_CODE]), hung, SETTINGS)
    assert arm.score is None and "test runner failed" in arm.error
    arm = jmod.score_canary_arm(cards, ep, "m", lambda e: Scripted([GOOD_CODE]), settings=SETTINGS)
    assert (arm.score, arm.n_ok, arm.n_total) == (1.0, 1, 1)


def test_both_arms_use_the_same_scorer_and_settings(tmp_path, monkeypatch, no_training):
    trained_adapter(tmp_path)
    j, kb, _ = eval_job(tmp_path, jmod_runner())
    seen = []
    monkeypatch.setattr(lora_config, "eval_settings", lambda cfg=None: SETTINGS)

    class Watch(FakeClient):
        def chat(self, messages, model=None, **kw):
            seen.append((self.is_candidate, kw.get("max_tokens"), kw.get("temperature")))
            return super().chat(messages, model=model, **kw)

    j._client_factory = lambda ep: Watch(ep, [])
    rep = j.eval_only(EID)
    assert {s[1:] for s in seen} == {(64, 0.0)}
    assert sum(1 for s in seen if s[0]) == sum(1 for s in seen if not s[0])
    assert rep.eval_counts == {"benchmark_base": "10/10", "benchmark_adapter": "10/10",
                               "heldout_base": "5/5", "heldout_adapter": "5/5"}


# -- end to end: the observed 1.0 vs 0.0 pattern --------------------------------

def jmod_runner():
    from tests.test_qwen_lora import make_runner
    return make_runner()


class SilentCandidate(FakeClient):
    """Base answers like a perfect model; the candidate's /v1/models is up but every chat fails."""

    def chat(self, messages, model=None, **kw):
        if self.is_candidate:
            raise TimeoutError("timed out")
        prompt = messages[-1]["content"]
        return {"choices": [{"message": {"content": prompt.replace("review", "fix")}}]}


class Thinker(SilentCandidate):
    def chat(self, messages, model=None, **kw):
        if self.is_candidate:
            return {"choices": [{"message": {"content": None, "reasoning_content": "hmm"},
                                 "finish_reason": "length"}]}
        return super().chat(messages, model=model, **kw)


class Runaway(SilentCandidate):
    """The 2026-12-14 run: every candidate reply is 200 OK but never stops (cut off at the cap)."""

    def chat(self, messages, model=None, **kw):
        if self.is_candidate:
            return {"choices": [{"message": {"content": "and then " * 200},
                                 "finish_reason": "length"}]}
        return super().chat(messages, model=model, **kw)


@pytest.mark.parametrize("cls", [SilentCandidate, Thinker, Runaway])
def test_candidate_that_never_answers_is_eval_error_not_zero(
        tmp_path, monkeypatch, mock_factory_report, no_training, cls):  # noqa: F811
    monkeypatch.setenv(gate.STANDING_APPROVAL_ENV, "1")
    trained_adapter(tmp_path)
    j, kb, _ = eval_job(tmp_path, jmod_runner(), prior=True)
    j._client_factory = lambda ep: cls(ep, [])
    rep = j.eval_only(EID)

    assert rep.benchmark_score_base == 1.0
    assert rep.benchmark_score_adapter is None and rep.benchmark_score_adapter != 0.0
    assert rep.eval_error and "candidate" in rep.eval_error
    assert rep.eval_counts["benchmark_adapter"] == "0/10" and rep.eval_counts["benchmark_base"] == "10/10"
    assert rep.promoted is False and mock_factory_report == []
    rec = gate.load_eval_record(kb, EID)
    assert rec["beats_baseline"] is False and rec["eval"] == "error"
    assert rec["benchmark_adapter"] is None and rec["eval_error"] == rep.eval_error
    assert rec["counts"]["benchmark_adapter"] == "0/10"
    assert gate.eval_beats_baseline(kb, EID)[0] is False
    status = gate.l4_gate_status(kb)
    assert status["l4_gate"]["eval"] == "error" and "eval error" in status["reason"]
    reports = list((tmp_path / "hermes" / "handoffs" / "reports").glob("*-qwen-lora-eval-only.md"))
    text = reports[0].read_text()
    assert "eval error: " in text and "0.0000" not in text.split("## Serving")[0]
    assert "regression" not in text.split("## Serving")[0]
    kb_report = next((kb / "reports").glob("lora-*.md")).read_text()
    assert "eval error: " in kb_report
    assert lora_pause.TrainingPause().held() is None
    assert not jmod.candidate_plist_path().exists()


def test_eval_error_exits_non_zero(monkeypatch):
    rep = jmod.TrainingReport(adapter_id=EID, date="2026-12-14", eval_error="candidate: 0/4 scorable")
    monkeypatch.setattr(jmod.LoRATrainingJob, "eval_only", lambda self, aid: rep)
    assert jmod.main(["--eval-only", EID]) == 1
    assert "eval error" in rep.summary()


def test_decision_with_eval_error_never_promotes(tmp_path):
    d = jmod.compute_promotion_decision(
        EID, "2026-12-14", 1.0, None, 0.0070, None, tmp_path / "s.json",
        first_promotion=False, eval_error="benchmark candidate: only 0/4 items scorable",
    )
    assert not d.promoted and not d.notify and not d.benchmark_regression
    assert d.reason.startswith("eval error: ")


def test_eval_only_re_fuses_a_removed_copy_and_never_trains(
        tmp_path, monkeypatch, mock_factory_report, no_training):  # noqa: F811
    """Eval-only re-fuses a removed fused copy and scores through the same path."""
    trained_adapter(tmp_path)
    calls = []
    from tests.test_qwen_lora import make_runner
    j, kb, _ = eval_job(tmp_path, make_runner(calls=calls))
    assert not jmod.fused_model_dir(EID).exists()
    rep = j.eval_only(EID)
    assert not rep.skipped and rep.eval_error == ""
    assert [c for c in calls if c[1:3] == ["-m", "mlx_lm.fuse"]]
    assert rep.eval_counts["benchmark_adapter"] == "10/10"


def test_warm_up_failure_skips_the_arm_without_sending_items(
        tmp_path, monkeypatch, no_training):  # noqa: F811
    trained_adapter(tmp_path)
    j, kb, _ = eval_job(tmp_path, jmod_runner())
    monkeypatch.setattr(lora_config, "eval_settings",
                        lambda cfg=None: lora_config.EvalSettings(30, 64, 0, 0.8, True, 3))
    sent = []

    class Count(SilentCandidate):
        def chat(self, messages, model=None, **kw):
            if self.is_candidate:
                sent.append(messages[-1]["content"])
            return super().chat(messages, model=model, **kw)

    j._client_factory = lambda ep: Count(ep, [])
    rep = j.eval_only(EID)
    assert sent == ["Reply with: OK"]  # only the warm-up
    assert rep.eval_error and "warm-up" in rep.eval_error
    assert rep.eval_counts["benchmark_adapter"] == "0/10" and rep.eval_counts["heldout_adapter"] == "0/5"
    assert rep.benchmark_score_base == 1.0


def _base_snapshot(tmp_path, monkeypatch):
    hub = tmp_path / "hf" / "hub"
    snap = hub / "models--mlx-community--Qwen3.6-35B-A3B-4bit" / "snapshots" / "abc"
    snap.mkdir(parents=True)
    (snap / "config.json").write_text(json.dumps({"eos_token_id": [200002, 200006]}))
    (snap / "generation_config.json").write_text(json.dumps({"eos_token_id": [200002, 200006]}))
    (snap / "tokenizer_config.json").write_text(json.dumps({"eos_token": "<|im_end|>"}))
    (snap / "chat_template.jinja").write_text("base template")
    monkeypatch.setenv("HF_HUB_CACHE", str(hub))
    return snap


def test_fused_copy_gets_the_base_stop_tokens(tmp_path, monkeypatch):
    """Root cause: the fused copy's stop token differed from the base, so it never stopped."""
    snap = _base_snapshot(tmp_path, monkeypatch)
    fused = tmp_path / "fused"
    fused.mkdir()
    (fused / "config.json").write_text(json.dumps({"eos_token_id": 200006, "quantization": {"bits": 4}}))
    (fused / "generation_config.json").write_text(json.dumps({"eos_token_id": 200006}))
    (fused / "tokenizer_config.json").write_text(json.dumps({"eos_token": "<|end_sampling|>"}))
    changed = jmod.restore_base_stop_config(fused, "mlx-community/Qwen3.6-35B-A3B-4bit")
    assert set(changed) == {"generation_config.json", "tokenizer_config.json",
                            "chat_template.jinja", "config.json eos_token_id"}
    for name in ("generation_config.json", "tokenizer_config.json", "chat_template.jinja"):
        assert (fused / name).read_bytes() == (snap / name).read_bytes()
    cfg = json.loads((fused / "config.json").read_text())
    assert cfg == {"eos_token_id": [200002, 200006], "quantization": {"bits": 4}}
    assert jmod.restore_base_stop_config(fused, "mlx-community/Qwen3.6-35B-A3B-4bit") == []
    # No base files found: nothing changes.
    assert jmod.restore_base_stop_config(fused, "org/unknown-model") == []


def test_fuse_and_reuse_restore_base_stop_tokens(tmp_path, monkeypatch, no_training):  # noqa: F811
    snap = _base_snapshot(tmp_path, monkeypatch)
    trained_adapter(tmp_path)
    j, kb, _ = eval_job(tmp_path, jmod_runner())
    out = jmod.fuse_adapter(EID, base_model="mlx-community/Qwen3.6-35B-A3B-4bit",
                            runner=jmod_runner())
    assert (out / "generation_config.json").read_bytes() == (snap / "generation_config.json").read_bytes()
    (out / "generation_config.json").write_text(json.dumps({"eos_token_id": 200006}))  # an old copy
    jmod.fuse_adapter(EID, base_model="mlx-community/Qwen3.6-35B-A3B-4bit", runner=jmod_runner())
    assert (out / "generation_config.json").read_bytes() == (snap / "generation_config.json").read_bytes()


def test_eval_settings_validated(tmp_path):
    p = tmp_path / "lora.yaml"
    p.write_text("eval_min_ok_share: 1.5\n")
    with pytest.raises(lora_config.LoraConfigError, match="eval_min_ok_share"):
        lora_config.eval_settings(lora_config.load_config(p))
    p.write_text("eval_max_tokens: 2048\neval_retries: 0\n")
    s = lora_config.eval_settings(lora_config.load_config(p))
    assert (s.max_tokens, s.retries) == (2048, 0)
    assert json.dumps(lora_config.DEFAULTS["eval_warmup"]) == "true"
