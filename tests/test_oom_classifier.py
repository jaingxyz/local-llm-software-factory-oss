"""factory-43b: OOM crash classifier, engine_health.json unhealthy + cooldown, breaker OOM matcher.

No network, no real LLM: fixture round logs under tests/fixtures/oom, breaker state in a temp dir.
"""
from __future__ import annotations

import datetime
import json
import subprocess
from pathlib import Path

import pytest

from factory.breaker import breaker as breaker_mod
from factory.breaker.breaker import BreakerState, CircuitBreaker, is_healthy, oom_cooldown_minutes
from factory.breaker.matchers import OOM_PATTERNS, classify_error, matches_oom_error
from factory.breaker.store import EngineHealthStore
from factory.runner import coder_fallback, oom_health

REPO_ROOT = Path(__file__).resolve().parents[1]
FIX = Path(__file__).resolve().parent / "fixtures" / "oom"
JOB_SH = REPO_ROOT / "ops" / "hermes" / "factory-job.sh"

POSITIVE = {
    "mlx_ran_out_of_memory.log": 0,   # index into OOM_PATTERNS that must match
    "metal_gpu_oom.log": 1,
    "eventloop_oom.log": 2,
    "factory25_r3_stall.log": 0,
}
NEGATIVE = ["neg_eventloop_other.log", "neg_normal_round.log", "neg_quota.log",
            "neg_oom_before_engine_start.log", "neg_strands_narrative.log"]
OOM_TEXT = "Session error: APIError('The model ran out of memory during generation.')"


@pytest.fixture(autouse=True)
def _legacy_breaker_path(monkeypatch):
    """43b breaker recording is the memory_degrade: off rollback since factory-91 (with it on an OOM
    is a memory event, breaker=degrade: tests/test_memory_degrade.py)."""
    from factory.runner import memory_degrade
    monkeypatch.setattr(memory_degrade, "enabled", lambda flags_path=None: False)


def _log(name: str) -> str:
    return (FIX / name).read_text()


@pytest.fixture
def cb(tmp_path):
    store = EngineHealthStore(str(tmp_path / "state"))
    return CircuitBreaker(store=store, outbox=_NullOutbox())


class _NullOutbox:
    def __init__(self):
        self.sent = []

    def enqueue_pause(self, *a, **kw):
        self.sent.append(("pause", a))

    def enqueue_resume(self, *a, **kw):
        self.sent.append(("resume", a))


def _flags(tmp_path: Path, mode: str) -> str:
    p = tmp_path / f"flags-{mode}.yaml"
    p.write_text(f"version: 1\ncircuit_breaker: {mode}\n")
    return str(p)


# --- classification ----------------------------------------------------------------

@pytest.mark.parametrize("name,idx", sorted(POSITIVE.items()))
def test_positive_fixtures_classify_oom(name, idx):
    text = _log(name)
    assert OOM_PATTERNS[idx].search(text), f"pattern {idx} must match {name}"
    assert oom_health.classify_round_log(text) == "oom"
    assert classify_error(oom_health.engine_section(text)) == "oom"


def test_each_pattern_has_its_own_fixture():
    """eventloop_oom has no 'ran out of memory' and no Metal code: pattern 3 stands alone."""
    text = _log("eventloop_oom.log")
    assert not OOM_PATTERNS[0].search(text) and not OOM_PATTERNS[1].search(text)
    metal = _log("metal_gpu_oom.log")
    assert not OOM_PATTERNS[0].search(metal) and not OOM_PATTERNS[2].search(metal)


@pytest.mark.parametrize("name", NEGATIVE)
def test_negative_fixtures_are_not_oom(name):
    assert oom_health.classify_round_log(_log(name)) is None


@pytest.mark.parametrize("text", [
    "EventLoopException('Connection refused')",
    "429 passed in 3.1s",
    "we ran out of time",
    "memory usage high but fine",
    "EventLoopException: timeout\nlater: OOM killer stats nominal",  # OOM on another line
    "round 1 (strands) ran out of memory itself, was stall-killed",  # prose (review r2 finding)
    "the model ran out of memory",                                   # bare phrase, no crash shape
    "`EventLoopException` with OOM",                                 # docs wording
    "- `APIError('The model ran out of memory')` from Rapid-MLX",    # backtick-quoted
    "> Session error: EventLoopException('ran out of memory')",      # markdown quote
    "kIOGPUCommandBufferCallbackErrorOutOfMemory is the Metal code",  # no abort context
    "",
])
def test_oom_matcher_negatives(text):
    assert not matches_oom_error(text)


def test_quota_still_classified_quota():
    assert classify_error(_log("neg_quota.log")) == "quota"
    assert classify_error("rate limit exceeded") == "quota"
    assert classify_error("", http_status=429) == "quota"


def test_oom_wins_over_quota_in_same_text():
    assert classify_error("429 Too Many Requests\n" + OOM_TEXT) == "oom"


def test_engine_section_ignores_text_before_engine_start():
    text = _log("neg_oom_before_engine_start.log")
    assert matches_oom_error(text)  # whole log has it ...
    assert not matches_oom_error(oom_health.engine_section(text))  # ... engine output does not


@pytest.mark.parametrize("line", [
    OOM_TEXT,
    "openai.InternalServerError: Error code: 500 - {'error': 'the model ran out of memory'}",
    "Rapid-MLX :8000 500 Internal Server Error: the model ran out of memory",
    "[METAL] Command buffer execution failed: (kIOGPUCommandBufferCallbackErrorOutOfMemory)",
    "Session error: EventLoopException('OOM while allocating KV cache')",
])
def test_crash_shaped_lines_match(line):
    assert matches_oom_error(line)


def test_oom_must_be_in_the_crash_window():
    """An OOM line echoed early (tool output) followed by more work and another failure is not a crash."""
    text = _log("neg_strands_narrative.log")
    assert matches_oom_error(oom_health.engine_section(text))  # the echoed line is in the section ...
    assert oom_health.classify_round_log(text) is None         # ... but not in the last lines


def test_coder_fallback_reason_marks_oom():
    assert coder_fallback.classify_failure("aborted stalled", _log("factory25_r3_stall.log")) == "stalled (oom)"
    assert coder_fallback.classify_failure("aborted rc=1", _log("neg_quota.log")) == "failed rc=1 (quota)"
    assert coder_fallback.classify_failure("aborted rc=1", "boom") == "failed rc=1"


# --- breaker + engine_health.json --------------------------------------------------

def test_breaker_trips_on_first_oom_and_writes_health(cb):
    res = cb.record_failure("qwen_local", "card-a", error_text=OOM_TEXT)
    assert res["to_state"] == BreakerState.OPEN
    rec = cb.get_record("qwen_local")
    assert rec["state"] == "open" and rec["reason"] == "oom"
    assert rec["healthy"] is False and rec["failure_class"] == "oom"
    assert rec["cooldown_minutes"] == 30
    assert rec["cooldown_until"] == rec["next_probe_at"]
    assert rec["unhealthy_at"]
    assert not is_healthy(rec)
    # persisted to engine_health.json
    on_disk = json.loads(Path(cb.get_store().state_dir, "engine_health.json").read_text())
    assert on_disk["qwen_local"]["healthy"] is False


def test_breaker_still_trips_on_quota(cb):
    res = cb.record_failure("claude", "card-a", error_text="Claude AI usage limit reached")
    assert res["to_state"] == BreakerState.OPEN
    rec = cb.get_record("claude")
    assert rec["reason"] == "quota" and rec["failure_class"] == "quota" and rec["healthy"] is False


def test_plain_infra_failure_does_not_trip_or_mark_unhealthy(cb):
    cb.record_failure("qwen_local", "card-a", error_text="EventLoopException('Connection refused')")
    rec = cb.get_record("qwen_local")
    assert rec["state"] == "closed" and "healthy" not in rec


def test_cooldown_configurable_by_argument_and_env(cb, monkeypatch):
    assert oom_cooldown_minutes() == 30
    monkeypatch.setenv("FACTORY_OOM_COOLDOWN_MIN", "7")
    assert oom_cooldown_minutes() == 7
    monkeypatch.setenv("FACTORY_OOM_COOLDOWN_MIN", "junk")
    assert oom_cooldown_minutes() == 30
    assert oom_cooldown_minutes(0) == 1
    cb.record_failure("qwen_local", "c", error_text=_log("metal_gpu_oom.log"),
                      cooldown_minutes=12)
    rec = cb.get_record("qwen_local")
    assert rec["cooldown_minutes"] == 12
    opened = datetime.datetime.fromisoformat(rec["unhealthy_at"])
    until = datetime.datetime.fromisoformat(rec["cooldown_until"])
    assert abs((until - opened).total_seconds() - 12 * 60) < 5


def test_cooldown_expiry_then_probe_and_recover(cb, monkeypatch):
    cb.record_failure("qwen_local", "c", error_text=OOM_TEXT, cooldown_minutes=10)
    rec = cb.get_record("qwen_local")
    later = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=11)
    assert not is_healthy(rec)
    assert is_healthy(rec, now=later)
    assert not cb.try_acquire_probe("qwen_local")  # still cooling down
    monkeypatch.setattr(breaker_mod, "_now", lambda: later)
    assert cb.try_acquire_probe("qwen_local")       # cooldown expired -> half-open probe
    cb.record_success("qwen_local", "c")
    rec = cb.get_record("qwen_local")
    assert rec["state"] == "closed" and rec["healthy"] is True
    for k in ("unhealthy_at", "failure_class", "cooldown_minutes", "cooldown_until"):
        assert k not in rec


def test_oom_during_probe_reopens_with_at_least_the_cooldown(cb, monkeypatch):
    cb.record_failure("qwen_local", "c", error_text=OOM_TEXT, cooldown_minutes=5)
    later = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=6)
    monkeypatch.setattr(breaker_mod, "_now", lambda: later)
    assert cb.try_acquire_probe("qwen_local")
    cb.record_failure("qwen_local", "c2", error_text=OOM_TEXT, cooldown_minutes=45)
    rec = cb.get_record("qwen_local")
    assert rec["state"] == "open" and rec["failure_class"] == "oom"
    assert rec["cooldown_minutes"] >= 45


def test_is_healthy_defaults():
    assert is_healthy(None)
    assert is_healthy({"state": "closed"})
    assert not is_healthy({"healthy": False})  # no cooldown_until: unhealthy until closed


# --- oom_health runner / CLI -------------------------------------------------------

def test_record_oom_strands_writes_qwen_local(tmp_path):
    sd = tmp_path / "state"
    res = oom_health.record("card-a", "strands", _log("factory25_r3_stall.log"),
                            cooldown_minutes=20, flags_path=_flags(tmp_path, "on"), state_dir=str(sd))
    assert res == {"class": "oom", "engine": "qwen_local", "breaker": "recorded", "to_state": "open"}
    health = json.loads((sd / "engine_health.json").read_text())
    assert health["qwen_local"]["healthy"] is False
    assert health["qwen_local"]["cooldown_minutes"] == 20


@pytest.mark.parametrize("engine,log", [("claude", "neg_claude_narrative.log"), ("claude", "eventloop_oom.log"),
                                        ("agy", "metal_gpu_oom.log")])
def test_record_non_local_engine_is_never_classified(tmp_path, engine, log):
    """claude/agy cannot run out of local memory: their output only quotes an OOM."""
    sd = tmp_path / "state"
    res = oom_health.record("card-a", engine, _log(log), flags_path=_flags(tmp_path, "on"), state_dir=str(sd))
    assert res == {"class": "none", "engine": engine, "breaker": "skip"}
    assert not (sd / "engine_health.json").exists()


def test_breaker_oom_on_remote_engine_is_plain_infra(cb):
    cb.record_failure("claude", "card-a", error_text=OOM_TEXT)
    rec = cb.get_record("claude")
    assert rec["state"] == "closed" and "healthy" not in rec


def test_settle_rescans_until_late_oom_line(tmp_path, monkeypatch):
    """Stall path: the orphaned engine writes its OOM line after the watchdog kill."""
    log = tmp_path / "r.log"
    stall = _log("factory25_r3_stall.log").splitlines(keepends=True)
    log.write_text("".join(stall[:-1]))
    reads = []

    def fake_sleep(_):
        reads.append(1)
        if len(reads) == 2:
            log.write_text("".join(stall))
    monkeypatch.setattr(oom_health.time, "sleep", fake_sleep)
    assert oom_health.classify_round_log(oom_health.read_settled(str(log), settle=0)) is None
    assert oom_health.classify_round_log(oom_health.read_settled(str(log), settle=60)) == "oom"
    assert len(reads) == 2


@pytest.mark.parametrize("name", NEGATIVE)
def test_record_negative_writes_nothing(tmp_path, name):
    sd = tmp_path / "state"
    res = oom_health.record("card-a", "strands", _log(name), flags_path=_flags(tmp_path, "on"),
                            state_dir=str(sd))
    assert res["class"] == "none" and res["breaker"] == "noop"
    assert not (sd / "engine_health.json").exists()


def test_record_flag_off_classifies_only(tmp_path):
    sd = tmp_path / "state"
    res = oom_health.record("card-a", "strands", _log("metal_gpu_oom.log"),
                            flags_path=_flags(tmp_path, "off"), state_dir=str(sd))
    assert res["class"] == "oom" and res["breaker"] == "off"
    assert not (sd / "engine_health.json").exists()


def test_record_shadow_still_writes_health(tmp_path):
    sd = tmp_path / "state"
    res = oom_health.record("card-a", "hermes", _log("metal_gpu_oom.log"),
                            flags_path=_flags(tmp_path, "shadow"), state_dir=str(sd))
    assert res["breaker"] == "recorded"
    assert json.loads((sd / "engine_health.json").read_text())["qwen_local"]["healthy"] is False


def test_cli_prints_result_and_exits_zero(tmp_path, capsys):
    sd = tmp_path / "state"
    rc = oom_health.main(["--card", "c", "--engine", "strands", "--log", str(FIX / "eventloop_oom.log"),
                          "--cooldown-min", "9", "--flags-path", _flags(tmp_path, "on"),
                          "--state-dir", str(sd)])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "oom_health class=oom engine=qwen_local breaker=recorded"
    assert json.loads((sd / "engine_health.json").read_text())["qwen_local"]["cooldown_minutes"] == 9
    rc = oom_health.main(["--card", "c", "--engine", "strands", "--log", str(tmp_path / "missing.log"),
                          "--flags-path", _flags(tmp_path, "on"), "--state-dir", str(sd)])
    assert rc == 0 and "class=none" in capsys.readouterr().out


# --- factory-job.sh wiring ---------------------------------------------------------

def _oom_check_def() -> str:
    lines = JOB_SH.read_text().splitlines()
    i = next(i for i, l in enumerate(lines) if l.startswith('OOM_DONE=""; oom_check(){'))
    return "\n".join(lines[i:i + 2])


def test_job_calls_oom_check_after_failed_engine_and_in_fin():
    sh = JOB_SH.read_text()
    i = sh.index('mark_engine_exit "$erc"\n')
    assert sh[i:].splitlines()[1].strip() == '[ $erc -ne 0 ] && oom_check'
    assert 'aborted*|failed*) oom_check --settle "${OOM_SETTLE_SECS:-8}"; coder_fallback;;' in sh
    assert sh.index("oom_check(){") < sh.index("fin(){")


def test_oom_check_runs_once_build_only_and_never_fails(tmp_path):
    calls = tmp_path / "calls"
    stub = tmp_path / "py"
    stub.write_text(f'#!/bin/bash\necho "$@" >> "{calls}"\nexit 3\n')
    stub.chmod(0o755)
    pre = (f'PY="{stub}" card=c engine=strands mode=build log=/x.log WT="{tmp_path}" R="{tmp_path}"\n')
    r = subprocess.run(["bash", "-c", pre + _oom_check_def() + '\noom_check; echo rc=$?; oom_check'],
                       capture_output=True, text=True, timeout=30)
    assert "rc=0" in r.stdout, r.stderr
    lines = calls.read_text().splitlines()
    assert lines == [f"-m factory.runner.oom_health --card c --engine strands --log /x.log --flags-path {tmp_path}/config/factory-flags.yaml"]
    calls.unlink()
    r = subprocess.run(["bash", "-c", pre.replace("mode=build", "mode=review-only") + _oom_check_def()
                        + "\noom_check"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and not calls.exists()
