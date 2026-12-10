"""factory-59 token-ledger proxy.

A fake upstream runs in-process on an ephemeral 127.0.0.1 port (never :8000);
the ledger is written under tmp only.
"""

from __future__ import annotations

import http.client
import http.server
import json
import threading
import time
from typing import Any

import pytest

from factory.metrics.proxy import UsageSniffer, check_loopback_upstream, make_server
from factory.metrics.token_ledger import iter_rows

SECRET = "TOP-SECRET-PROMPT-TEXT"


class FakeUpstream(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list[dict[str, Any]] = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        FakeUpstream.seen.append({"path": self.path, "headers": dict(self.headers), "body": body})
        req = json.loads(body or b"{}")
        if req.get("fail"):
            out = b'{"error":"bad"}'
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if req.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            chunks = [
                b'data: {"model":"qwen-x","choices":[{"delta":{"content":"' + SECRET.encode() + b'"}}]}\n\n',
                b'data: {"choices":[],"usage":{"prompt_tokens":77,"completion_tokens":9}}\n\n',
                b"data: [DONE]\n\n",
            ]
            for c in chunks:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(c), c))
            self.wfile.write(b"0\r\n\r\n")
            return
        out = json.dumps({"model": "qwen-x", "choices": [{"message": {"content": SECRET}}],
                          **({} if req.get("no_usage") else
                             {"usage": {"prompt_tokens": 120, "completion_tokens": 30}})}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Upstream", "yes")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST


def _serve(srv):
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return t


@pytest.fixture
def stack(tmp_path):
    FakeUpstream.seen = []
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
    _serve(up)
    ledger = str(tmp_path / "ledger.jsonl")
    px = make_server("127.0.0.1", 0, f"http://127.0.0.1:{up.server_address[1]}", ledger)
    _serve(px)
    yield px.server_address[1], ledger
    px.shutdown(); px.server_close(); up.shutdown(); up.server_close()


def _rows(ledger, n=1, timeout=3.0):
    """The row is written just after the last byte is relayed; wait for it."""
    deadline = time.monotonic() + timeout
    while True:
        rows = list(iter_rows(ledger))
        if len(rows) >= n or time.monotonic() > deadline:
            return rows
        time.sleep(0.01)


def _call(port, path, body, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    data = json.dumps(body).encode()
    c.request("POST", path, body=data, headers={"Content-Type": "application/json", **(headers or {})})
    r = c.getresponse()
    out = r.read()
    hdrs = dict(r.getheaders())
    c.close()
    return r.status, hdrs, out


def test_header_tags_recorded_and_stripped(stack):
    port, ledger = stack
    st, hdrs, out = _call(port, "/v1/chat/completions", {"messages": [SECRET]},
                          {"X-Factory-Engine": "strands", "X-Factory-Card": "factory-59", "X-Factory-Round": "2"})
    assert st == 200 and hdrs.get("X-Upstream") == "yes"
    assert SECRET in out.decode()  # response relayed unchanged
    fwd = FakeUpstream.seen[-1]
    assert fwd["path"] == "/v1/chat/completions"
    assert json.loads(fwd["body"]) == {"messages": [SECRET]}  # body unchanged
    assert not any(k.lower().startswith("x-factory") for k in fwd["headers"])
    [row] = _rows(ledger)
    assert (row.engine, row.card, row.round) == ("strands", "factory-59", 2)
    assert (row.prompt_tokens, row.completion_tokens, row.tokens_source) == (120, 30, "usage")
    assert row.status == 200 and row.model == "qwen-x" and row.latency_s >= 0


def test_ledger_never_contains_text(stack):
    port, ledger = stack
    _call(port, "/v1/chat/completions", {"messages": [SECRET]}, {"X-Factory-Engine": "chat"})
    _call(port, "/v1/chat/completions", {"stream": True, "messages": [SECRET]}, {"X-Factory-Engine": "chat"})
    assert len(_rows(ledger, 2)) == 2
    with open(ledger, encoding="utf-8") as fh:
        ledger_text = fh.read()
    assert SECRET not in ledger_text


def test_path_prefix_tags(stack):
    port, ledger = stack
    _call(port, "/tag/hermes/factory-60/3/v1/chat/completions?a=1", {"x": 1})
    assert FakeUpstream.seen[-1]["path"] == "/v1/chat/completions?a=1"
    [row] = _rows(ledger)
    assert (row.engine, row.card, row.round, row.path) == ("hermes", "factory-60", 3, "/v1/chat/completions")


def test_untagged_call_recorded_as_unknown_with_null_card(stack):
    port, ledger = stack
    _call(port, "/v1/chat/completions", {"x": 1})
    [row] = _rows(ledger)
    assert row.engine == "unknown" and row.card is None and row.round is None


def test_reviewer_without_card_kept(stack):
    port, ledger = stack
    _call(port, "/tag/reviewer/-/-/v1/chat/completions", {"x": 1})
    [row] = _rows(ledger)
    assert row.engine == "reviewer" and row.card is None and row.round is None


def test_streaming_usage_and_chunks_relayed(stack):
    port, ledger = stack
    st, hdrs, out = _call(port, "/v1/chat/completions", {"stream": True}, {"X-Factory-Engine": "strands"})
    assert st == 200 and b"[DONE]" in out and SECRET.encode() in out
    [row] = _rows(ledger)
    assert row.stream is True and (row.prompt_tokens, row.completion_tokens) == (77, 9)


def test_missing_usage_is_null_not_estimated(stack):
    port, ledger = stack
    _call(port, "/v1/chat/completions", {"no_usage": True}, {"X-Factory-Engine": "agy"})
    [row] = _rows(ledger)
    assert row.prompt_tokens is None and row.tokens_source == "missing"


def test_upstream_error_status_passed_through(stack):
    port, ledger = stack
    st, _, out = _call(port, "/v1/chat/completions", {"fail": True})
    assert st == 400 and out == b'{"error":"bad"}'
    assert _rows(ledger)[0].status == 400


def test_upstream_down_gives_502_and_row(tmp_path):
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); dead = s.getsockname()[1]; s.close()
    ledger = str(tmp_path / "l.jsonl")
    px = make_server("127.0.0.1", 0, f"http://127.0.0.1:{dead}", ledger)
    _serve(px)
    try:
        st, _, _ = _call(px.server_address[1], "/v1/chat/completions", {}, {"X-Factory-Engine": "strands"})
    finally:
        px.shutdown(); px.server_close()
    assert st == 502
    assert _rows(ledger)[0].status == 502


def test_no_ledger_mode_forwards_only(tmp_path):
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
    _serve(up)
    ledger = tmp_path / "l.jsonl"
    px = make_server("127.0.0.1", 0, f"http://127.0.0.1:{up.server_address[1]}", str(ledger), record=False)
    _serve(px)
    try:
        st, _, _ = _call(px.server_address[1], "/v1/chat/completions", {})
        time.sleep(0.2)
    finally:
        px.shutdown(); px.server_close(); up.shutdown(); up.server_close()
    assert st == 200 and not ledger.exists()


@pytest.mark.parametrize("url", ["http://10.0.0.5:8000", "https://api.example.com", "http://0.0.0.0:8000"])
def test_refuses_non_loopback_upstream(url):
    with pytest.raises(ValueError):
        check_loopback_upstream(url)


def test_refuses_non_loopback_bind(tmp_path):
    with pytest.raises(ValueError):
        make_server("0.0.0.0", 0, "http://127.0.0.1:8000", str(tmp_path / "l"))


def test_sniffer_split_sse_lines():
    s = UsageSniffer("text/event-stream")
    s.feed(b'data: {"usage":{"prompt_')
    s.feed(b'tokens":5,"completion_tokens":6}}\n\ndata: [DONE]\n')
    s.finish()
    assert (s.prompt_tokens, s.completion_tokens) == (5, 6)
