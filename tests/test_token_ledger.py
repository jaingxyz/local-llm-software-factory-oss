"""factory-59 token ledger: rows, replay, summary, backfill, 58 API.  Fixtures only."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from factory.metrics import api
from factory.metrics.tagging import (
    infer_card_round,
    normalize_engine,
    parse_path_tags,
    tag_headers,
    tagged_base_url,
)
from factory.metrics.token_ledger import (
    LedgerEntry,
    TokenLedger,
    backfill,
    default_ledger_path,
    iter_rows,
    rebuild_summary,
    summarize_file,
)

FIXTURE = Path(__file__).parent / "fixtures" / "metrics" / "engine-token-ledger.jsonl"
CARD = "factory-59-engine-token-attribution"


@pytest.fixture
def ledger_copy(tmp_path: Path) -> str:
    dst = tmp_path / "ledger.jsonl"
    shutil.copy(FIXTURE, dst)
    return str(dst)


# --- tagging -----------------------------------------------------------------

def test_normalize_engine_keeps_unknown_label_not_invented():
    assert normalize_engine("Strands") == ("strands", None)
    assert normalize_engine("antigravity") == ("agy", None)
    assert normalize_engine(None) == ("unknown", None)
    assert normalize_engine("gpt-x") == ("unknown", "gpt-x")


def test_path_tags_roundtrip():
    url = tagged_base_url("http://127.0.0.1:18000", "hermes", CARD, 3)
    path = url.split("18000", 1)[1] + "/chat/completions?x=1"
    tags, rest = parse_path_tags(path)
    assert tags == {"engine": "hermes", "card": CARD, "round": "3"}
    assert rest == "/v1/chat/completions?x=1"
    tags, rest = parse_path_tags("/tag/chat/-/-/v1/models")
    assert tags["card"] == "-" and rest == "/v1/models"
    assert parse_path_tags("/v1/models") == (None, "/v1/models")


def test_infer_card_round_from_prompt_and_env(monkeypatch):
    assert infer_card_round(f"/jobs/{CARD}.r2.prompt") == (CARD, 2)
    assert infer_card_round("/jobs/random.txt") == (None, None)
    monkeypatch.setenv("FACTORY_CARD", "factory-1")
    monkeypatch.setenv("FACTORY_ROUND", "4")
    assert infer_card_round(f"/jobs/{CARD}.r2.prompt") == ("factory-1", 4)


def test_tag_headers_omit_nulls():
    assert tag_headers("chat") == {"X-Factory-Engine": "chat"}
    assert tag_headers("strands", "c", 1)["X-Factory-Round"] == "1"


# --- rows --------------------------------------------------------------------

def test_entry_has_no_text_fields_and_marks_missing_tokens():
    e = LedgerEntry(engine="reviewer")
    row = json.loads(e.to_json())
    assert row["card"] is None and row["round"] is None
    assert row["prompt_tokens"] is None and row["tokens_source"] == "missing"
    assert not {"prompt", "messages", "content", "completion"} & set(row)
    assert row["id"] and row["ts"].endswith("Z")


def test_entry_rejects_bad_card_and_round_to_null():
    e = LedgerEntry(engine="strands", card="../../etc", round="abc", prompt_tokens=-3)
    assert e.card is None and e.round is None and e.prompt_tokens is None


def test_append_and_default_path_isolated(tmp_path):
    led = TokenLedger()
    assert led.path == default_ledger_path()
    assert str(tmp_path) in led.path  # conftest isolation, never repo state/
    led.append(LedgerEntry(engine="strands", card=CARD, round=1, prompt_tokens=1, completion_tokens=2))
    assert len(list(iter_rows(led.path))) == 1


# --- summary -----------------------------------------------------------------

def test_fixture_summary_by_engine_card_round(ledger_copy):
    s = summarize_file(ledger_copy)
    d = s.to_dict()
    assert d["totals"]["calls"] == 6
    assert s.malformed_rows == 1
    st = d["by_engine"]["strands"]
    assert (st["calls"], st["prompt_tokens"], st["completion_tokens"]) == (3, 3900, 600)
    assert st["latency_s"] == 12.0
    assert d["by_card"][CARD]["total_tokens"] == 4500
    assert "factory-60-stall50-transient-retry" in d["by_card"]
    r1 = [r for r in d["by_engine_card_round"] if r["card"] == CARD and r["round"] == 1][0]
    assert r1["calls"] == 2 and r1["prompt_tokens"] == 3000
    chat = [r for r in d["by_engine_card_round"] if r["engine"] == "chat"][0]
    assert chat["card"] is None and chat["round"] is None


def test_fixture_gaps_are_labelled(ledger_copy):
    gaps = summarize_file(ledger_copy).to_dict()["gaps"]
    kinds = {g["kind"]: g for g in gaps}
    missing = {g["engine"] for g in gaps if g["kind"] == "engine_without_rows"}
    assert missing == {"reviewer", "agy"}  # reported, not invented
    assert kinds["untagged_or_unknown_engine"]["calls"] == 1
    assert kinds["calls_missing_usage"]["calls"] == 1
    assert kinds["calls_without_card"]["calls"] == 2
    assert kinds["malformed_rows"]["rows"] == 1


def test_rebuild_summary_writes_file_api_reads_it(ledger_copy, tmp_path):
    out = tmp_path / "metrics" / "token-summary.json"
    rebuild_summary(ledger_copy, str(out))
    d = json.loads(out.read_text())
    assert d["schema"] == 1 and d["kind"] == "factory.token_summary"


def test_api_contract_from_state_dir(ledger_copy):
    shutil.copy(ledger_copy, default_ledger_path())
    assert api.token_summary() is None  # not built yet
    d = api.token_summary(refresh=True)
    assert d["by_engine"]["hermes"]["prompt_tokens"] == 5000
    assert os.path.exists(api.paths()["token_summary"])
    assert api.engine_totals()["strands"]["calls"] == 3
    assert CARD in api.card_totals()
    assert api.authorship_survival() is None and api.langfuse_check() is None


def test_backfill_dedups_by_id(ledger_copy, tmp_path):
    target = str(tmp_path / "main.jsonl")
    assert backfill([ledger_copy], target) == 6
    assert backfill([ledger_copy, ledger_copy], target) == 0
    TokenLedger(target).append(LedgerEntry(engine="agy", prompt_tokens=5, completion_tokens=1))
    assert summarize_file(target).to_dict()["by_engine"]["agy"]["calls"] == 1


def test_cli_summarize(ledger_copy, tmp_path, capsys):
    from factory.metrics.token_ledger import main
    out = tmp_path / "s.json"
    assert main(["summarize", "--ledger", ledger_copy, "--out", str(out)]) == 0
    assert "calls=6" in capsys.readouterr().out and out.exists()
