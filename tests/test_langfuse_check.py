"""factory-59 self-hosted Langfuse check.  Fake fetcher only; no network."""

from __future__ import annotations

import json

import pytest

from factory.metrics import api
from factory.metrics.langfuse_check import (
    check_and_report,
    check_langfuse,
    inspect_postflight,
    inspect_telemetry,
)

EVENTS_ONLY = json.dumps({"message": "This endpoint is not available on deployments running in Langfuse v4 events_only mode."}).encode()
URL = "http://127.0.0.1:3000"


def fake(routes: dict[str, tuple[int, bytes]], calls: list[str] | None = None):
    def fetch(url, headers):
        if calls is not None:
            calls.append(url)
        for frag, resp in routes.items():
            if frag in url:
                return resp
        raise ConnectionError("no route")
    return fetch


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")


def _check(fetch, tmp_path, **kw):
    return check_langfuse(URL, fetch=fetch, compose_dirs=(str(tmp_path / "none"),), **kw)


def test_unreachable(tmp_path):
    r = _check(fake({}), tmp_path)
    assert not r.running and "not reachable" in r.finding and "JSONL" in r.finding


def test_http_500(tmp_path):
    r = _check(fake({"/health": (500, b"")}), tmp_path)
    assert not r.running and "HTTP 500" in r.finding


def test_refuses_cloud_without_any_request(tmp_path):
    calls: list[str] = []
    r = check_langfuse("https://cloud.langfuse.com", fetch=fake({"": (200, b"{}")}, calls),
                       compose_dirs=())
    assert calls == [] and not r.self_hosted_loopback and "Refused" in r.finding


def test_events_only_empty_matches_live_finding(tmp_path):
    """Mirrors the 21 Nov 2026 live check: up, events_only, no observations."""
    r = _check(fake({
        "/health": (200, b'{"status":"OK"}'),
        "/v2/observations": (200, b'{"data":[],"meta":{}}'),
        "/observations": (404, EVENTS_ONLY),
        "/traces": (404, EVENTS_ONLY),
    }), tmp_path)
    assert r.running and r.events_only_mode and not r.has_traces
    assert not r.is_usable_as_token_ledger
    assert "events_only" in r.finding and "JSONL ledger is the source of truth" in r.finding
    assert r.emit_called_in_postflight is True and r.emit_tokens_hardcoded_zero is True
    assert "not a token ledger" in r.finding


def test_scores_only_traces_not_a_token_ledger(tmp_path):
    body = json.dumps({"data": [{"name": "factory-46", "metadata": {"card_id": "factory-46"},
                                 "scores": [{"name": "tokens", "value": 0}]}]}).encode()
    r = _check(fake({"/health": (200, b"{}"), "/v2/observations": (200, b'{"data":[]}'),
                     "/observations": (200, b'{"data":[]}'), "/traces": (200, body)}), tmp_path)
    assert r.has_traces and not r.has_token_counts and not r.is_usable_as_token_ledger


def test_usable_when_tokens_and_tags(tmp_path):
    obs = {"data": [{"usageDetails": {"input": 100, "output": 20},
                     "metadata": {"engine": "strands", "card": "factory-59", "round": 1}}]}
    r = _check(fake({"/health": (200, b"{}"), "/v2/observations": (200, json.dumps(obs).encode()),
                     "/observations": (404, EVENTS_ONLY), "/traces": (404, EVENTS_ONLY)}), tmp_path)
    assert r.is_usable_as_token_ledger and r.to_dict()["source_of_truth"] == "langfuse+jsonl"


def test_tokens_without_tags_not_usable(tmp_path):
    obs = {"data": [{"usage": {"input": 100}, "metadata": {}}]}
    r = _check(fake({"/health": (200, b"{}"), "/v2/observations": (200, json.dumps(obs).encode())}), tmp_path)
    assert r.has_token_counts and not r.has_engine_card_round
    assert "engine/card/round metadata" in r.finding


def test_basic_auth_sent_and_never_in_report(tmp_path):
    seen: list[dict] = []

    def fetch(url, headers):
        seen.append(headers)
        return (200, b'{"data":[]}')
    out = tmp_path / "lf.json"
    r = check_and_report(str(out), url=URL, fetch=fetch, compose_dirs=())
    assert any(h.get("Authorization", "").startswith("Basic ") for h in seen)
    text = out.read_text()
    assert "sk-test" not in text and "pk-test" not in text and r.running


def test_telemetry_inspection(tmp_path):
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    for d in (a, b, c):
        d.mkdir()
    (a / ".env").write_text("NEXTAUTH_URL=http://localhost:3000\nTELEMETRY_ENABLED=false\n")
    (b / ".env").write_text("SALT=x\n")
    t = inspect_telemetry((str(a), str(b), str(c)))
    assert t == {str(a): "false", str(b): None}
    r = check_langfuse(URL, fetch=fake({"/health": (200, b"{}")}), compose_dirs=(str(a), str(b)))
    assert "WARNING telemetry" in r.finding and str(b) in r.finding


def test_report_readable_via_api(tmp_path):
    check_and_report(url=URL, fetch=fake({}), compose_dirs=())
    d = api.langfuse_check()
    assert d["running"] is False and d["source_of_truth"] == "jsonl"


def test_inspect_postflight_on_repo():
    called, zero = inspect_postflight()
    assert called is True and zero is True
