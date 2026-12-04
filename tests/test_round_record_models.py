"""factory-128: coder/reviewer model + version and runtime version on every round record."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from factory.metrics.cloud_usage import agy_entry
from factory.metrics.token_ledger import LedgerEntry, TokenLedger
from factory.model import round_record, served
from factory.runner import postflight
from factory.s0 import langfuse_scores

ROOT = Path(__file__).resolve().parents[1]
INKLING = "mlx-community/Inkling-2-Mini-4bit"
MODELS_JSON = {"data": [{"id": INKLING, "object": "model", "revision": "abc123",
                         "context_length": 131072, "status": "loaded"}]}


def _fetch_inkling(url):
    return served.parse_models(MODELS_JSON)


def _fetch_down(url):
    return []


def _ledger(tmp_path, *entries):
    path = str(tmp_path / "ledger.jsonl")
    TokenLedger(path).append_many(entries)
    return path


def _resolve(tmp_path, engine, reviewer, fetch=_fetch_inkling, env=None, ledger=None, runtime="rapid-mlx-1.1.3"):
    return round_record.resolve("c1", 2, engine, reviewer, env=env or {}, fetch=fetch,
                                runtime=lambda: runtime,
                                ledger_path=ledger or str(tmp_path / "none.jsonl"))


# ---------------------------------------------------------------- resolution

def test_local_served_model_and_runtime(tmp_path):
    m = _resolve(tmp_path, "hermes", "local-advisory")
    assert m == {"coder_model": INKLING, "coder_model_version": "abc123",
                 "reviewer_model": INKLING, "reviewer_model_version": "abc123",
                 "runtime_version": "rapid-mlx-1.1.3"}


def test_cloud_claude_coder_and_reviewer_from_ledger(tmp_path):
    ledger = _ledger(tmp_path,
                     LedgerEntry(engine="claude", card="c1", round=2, role="builder", model="claude-opus-5-5"),
                     LedgerEntry(engine="claude", card="c1", round=2, role="reviewer", model="claude-sonnet-5-5"),
                     LedgerEntry(engine="claude", card="other", round=2, role="reviewer", model="claude-haiku-5-5"))
    m = _resolve(tmp_path, "claude", "claude", fetch=lambda u: pytest.fail("no local fetch for cloud"), ledger=ledger)
    assert m == {"coder_model": "claude-opus-5-5", "coder_model_version": "unknown",
                 "reviewer_model": "claude-sonnet-5-5", "reviewer_model_version": "unknown",
                 "runtime_version": "none"}


def test_cloud_configured_env_model_when_ledger_empty(tmp_path):
    m = _resolve(tmp_path, "claude", "claude", env={"ANTHROPIC_MODEL": "claude-opus-5-5"})
    assert m["coder_model"] == m["reviewer_model"] == "claude-opus-5-5"
    m = _resolve(tmp_path, "agy", "none")
    assert m["coder_model"] == "unknown" and m["reviewer_model"] == "none"


def test_hermes_coder_with_claude_reviewer(tmp_path):
    ledger = _ledger(tmp_path, LedgerEntry(engine="claude", card="c1", round=2, role="reviewer",
                                           model="claude-opus-5-5"))
    m = _resolve(tmp_path, "hermes", "claude", ledger=ledger)
    assert m["coder_model"] == INKLING and m["coder_model_version"] == "abc123"
    assert m["reviewer_model"] == "claude-opus-5-5" and m["reviewer_model_version"] == "unknown"
    assert m["runtime_version"] == "rapid-mlx-1.1.3"


def test_server_unreachable_records_unknown_not_a_default_id(tmp_path):
    m = _resolve(tmp_path, "hermes", "claude", fetch=_fetch_down, runtime="unknown")
    assert m["coder_model"] == "unknown" and m["coder_model_version"] == "unknown"
    assert m["runtime_version"] == "unknown"
    assert not any("qwen" in v.lower() or "inkling" in v.lower() for v in m.values())


def test_bad_env_override_does_not_raise(tmp_path):
    m = _resolve(tmp_path, "hermes", "none", env={"FACTORY_MODEL_ID": "bad id with spaces"})
    assert m["coder_model"] == "unknown" and m["reviewer_model"] == "none"


def test_strands_model_override(tmp_path):
    m = _resolve(tmp_path, "strands", "none", env={"STRANDS_MODEL": "my/model-1"})
    assert m["coder_model"] == "my/model-1"


def test_values_are_status_safe():
    assert round_record.clean("a b'c\"\n") == "a_b_c_"
    assert round_record.clean("") == "unknown"


# ---------------------------------------------------------------- runtime version

def test_runtime_version_from_listener_cmdline():
    cmd = "$HOME/.rapid-mlx-1.1.3/bin/python -m rapid_mlx serve mlx-community/Inkling-2-Mini-4bit --port 8000"
    assert served.runtime_version(env={}, cmdline=lambda port: cmd) == "rapid-mlx-1.1.3"


def test_runtime_version_env_bin_and_unknown():
    assert served.runtime_version(env={"FACTORY_RUNTIME_VERSION": "rapid-mlx-2.0"}) == "rapid-mlx-2.0"
    assert served.runtime_version(env={"RAPID_MLX_BIN": "/h/.rapid-mlx-1.1.3/bin/rapid-mlx"},
                                  cmdline=lambda port: "") == "rapid-mlx-1.1.3"

    def boom(port):
        raise OSError("lsof missing")
    assert served.runtime_version(env={}, cmdline=boom) == "unknown"
    assert served.runtime_version("http://example.com/v1", env={}, cmdline=boom) == "unknown"


def test_parse_models_keeps_version_optional():
    assert served.parse_models({"data": [{"id": "m"}]})[0].version is None
    assert served.parse_models(MODELS_JSON)[0].version == "abc123"


# ---------------------------------------------------------------- status line

def _status(models):
    return ("done engine=hermes tests=0 guest=skip review_route=hermes-cron-claude-native "
            + round_record.status_tokens(models) + " verdict=CHANGES REQUESTED")


def test_status_line_tokens_keep_existing_parsers(tmp_path):
    from factory.metrics.collector import parse_status
    line = _status(_resolve(tmp_path, "hermes", "local-advisory"))
    assert re.search(r"engine=(\w+)", line).group(1) == "hermes"
    assert re.search(r"(?<!\w)verdict=([A-Z _-]+)", line).group(1).strip() == "CHANGES REQUESTED"
    assert parse_status(line)["verdict"] == "CHANGES REQUESTED"
    parsed = round_record.parse_tokens(line)
    assert parsed["coder_model"] == INKLING and parsed["runtime_version"] == "rapid-mlx-1.1.3"


def test_cli_prints_one_token_line(tmp_path):
    env = dict(os.environ, FACTORY_MODEL_ID="mlx-community/Inkling-2-Mini-4bit",
               FACTORY_MODEL_CONTEXT="131072", FACTORY_RUNTIME_VERSION="rapid-mlx-1.1.3",
               PYTHONPATH=str(ROOT))
    out = subprocess.run([sys.executable, "-m", "factory.model.round_record", "status", "--card", "c1",
                          "--round", "1", "--engine", "hermes", "--reviewer", "claude",
                          "--ledger", str(tmp_path / "l.jsonl")],
                         capture_output=True, text=True, env=env, cwd=str(tmp_path), timeout=60).stdout
    assert out.strip() == ("coder_model=mlx-community/Inkling-2-Mini-4bit coder_model_version=unknown "
                           "reviewer_model=unknown reviewer_model_version=unknown runtime_version=rapid-mlx-1.1.3")


def test_job_script_writes_tokens_before_review_route():
    text = (ROOT / "ops/hermes/factory-job.sh").read_text()
    assert 'guest=$guest review_route=$route ${RMOD:+$RMOD }verdict=' in text
    assert '${RMOD:+--round-models "$RMOD"}' in text


# ---------------------------------------------------------------- Langfuse + breaker

def _flags(tmp_path, body):
    p = tmp_path / "flags.yaml"
    p.write_text(body)
    return str(p)


def test_langfuse_trace_metadata_and_breaker_event(tmp_path, capsys):
    from factory.breaker.store import EngineHealthStore
    models = _resolve(tmp_path, "hermes", "claude",
                      ledger=_ledger(tmp_path, LedgerEntry(engine="claude", card="c1", round=2,
                                                          role="reviewer", model="claude-opus-5-5")))
    seen = []
    store = EngineHealthStore(state_dir=str(tmp_path / "state"))
    rc = postflight.run_postflight(card="c1", engine="hermes", round=2, tests_rc=0, verdict="APPROVE",
                                   wall_s=1.0, flags_path=_flags(tmp_path, "langfuse_scores: off\ncircuit_breaker: shadow\n"),
                                   emit=lambda r, flags_path=None: seen.append(r) or "sent",
                                   router=lambda card, engine, outcome: None,
                                   models=models, events_store=store)
    assert rc == 0
    meta = langfuse_scores.trace_metadata(seen[0])
    assert meta["card_id"] == "c1" and meta["round"] == 2
    assert meta["coder_model"] == INKLING and meta["reviewer_model"] == "claude-opus-5-5"
    assert meta["runtime_version"] == "rapid-mlx-1.1.3"
    assert all(s["metadata"]["coder_model"] == INKLING for s in langfuse_scores.build_scores(seen[0]))
    ev = [e for e in store.read_events() if e["event_type"] == "round_outcome"]
    assert len(ev) == 1 and ev[0]["from_state"] == ev[0]["to_state"] == "closed"
    assert ev[0]["coder_model"] == INKLING and ev[0]["reviewer_model"] == "claude-opus-5-5"
    assert ev[0]["round"] == 2 and ev[0]["reason"] == "success"
    assert store.get_engine_state("hermes") is None  # a record, not a transition


def test_no_models_keeps_old_metadata_and_no_event(tmp_path):
    r = langfuse_scores.CardResult("c1", "card-c1", "pass", "APPROVE", 1, 1.0, 0, 0.0, "hermes")
    assert langfuse_scores.trace_metadata(r) == {"card_id": "c1"}
    assert "metadata" not in langfuse_scores.build_scores(r)[0]


def test_create_trace_sends_model_metadata(monkeypatch):
    sent = {}

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=0):
        sent.update(json.loads(req.data))
        return Resp()
    monkeypatch.setattr(langfuse_scores.urllib.request, "urlopen", fake_urlopen)
    r = langfuse_scores.CardResult("c1", "card-c1", "pass", "APPROVE", 2, 1.0, 0, 0.0, "claude",
                                   models={"coder_model": "claude-opus-5-5", "runtime_version": "none"})
    import inspect  # conftest stubs the module attribute; emit's default is the real function
    create_trace = inspect.signature(langfuse_scores.emit).parameters["trace_poster"].default
    assert create_trace("http://localhost:3000", r, "Basic x")
    meta = sent["batch"][0]["body"]["metadata"]
    assert meta["coder_model"] == "claude-opus-5-5" and meta["engine"] == "claude"


def test_postflight_cli_parses_round_models(monkeypatch):
    got = {}
    monkeypatch.setattr(postflight, "run_postflight", lambda **kw: got.update(kw) or 0)
    postflight.main(["--card", "c1", "--round-models", "coder_model=a/b-1.2 runtime_version=rapid-mlx-1.1.3"])
    assert got["models"] == {"coder_model": "a/b-1.2", "runtime_version": "rapid-mlx-1.1.3"}


def test_agy_ledger_row_records_reported_model():
    raw = json.dumps({"usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 4},
                      "modelVersion": "gemini-3-pro"})
    assert agy_entry(raw, "c1", 1, "builder").model == "gemini-3-pro"
    assert agy_entry("plain text", "c1", 1, "builder").model is None


# ---------------------------------------------------------------- backfill

def _load_backfill():
    import importlib.util
    spec = importlib.util.spec_from_file_location("backfill_round_models", ROOT / "scripts/backfill_round_models.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_backfill_splits_at_cutover(tmp_path):
    bf = _load_backfill()
    c = bf.CUTOVER
    assert c.astimezone(dt.timezone.utc) == dt.datetime(2026, 12, 1, 5, 7, tzinfo=dt.timezone.utc)
    m = dt.timedelta(minutes=1)
    assert bf.classify(c - 10 * m, c - m) == bf.BEFORE_MODEL
    assert bf.classify(c, c + m) == bf.AFTER_MODEL
    assert bf.classify(c - m, c + m) == "ambiguous"

    jobs = tmp_path / "jobs"
    jobs.mkdir()
    rows = {"a.r1.status": "done engine=hermes tests=0 guest=skip review_route=x verdict=APPROVE",
            "b.r1.status": "done engine=hermes tests=0 guest=skip review_route=x verdict=APPROVE",
            "c.r1.status": "done engine=claude tests=0 guest=skip review_route=x verdict=APPROVE",
            "d.r1.status": "done engine=hermes tests=0 guest=skip coder_model=x review_route=x verdict=APPROVE"}
    for name, line in rows.items():
        (jobs / name).write_text(line + "\n")
    before = (c - 60 * m).timestamp()
    after = (c + 60 * m).timestamp()
    os.utime(jobs / "a.r1.status", (before, before))
    os.utime(jobs / "b.r1.status", (after, after))
    out = {r["card"]: r for r in bf.scan(str(jobs))}
    assert set(out) == {"a", "b"}
    assert out["a"]["coder_model"] == bf.BEFORE_MODEL
    assert out["b"]["coder_model"] == bf.AFTER_MODEL
    # read-only: status files untouched; refuses to write into the jobs dir
    assert (jobs / "a.r1.status").read_text().startswith("done engine=hermes tests=0 guest=skip review_route")
    assert bf.main(["--jobs-dir", str(jobs), "--out", str(jobs / "x.jsonl")]) == 2
    assert bf.main(["--jobs-dir", str(jobs), "--out", str(tmp_path / "tags.jsonl")]) == 0
    assert len((tmp_path / "tags.jsonl").read_text().splitlines()) == 2
