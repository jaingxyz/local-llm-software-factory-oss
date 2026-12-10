"""Token-ledger proxy in front of Rapid-MLX :8000 (factory-59).

serve.log on :8000 does not say who made a call, so this thin loopback
proxy does it:

* listens on 127.0.0.1:18000 (``--port`` / ``FACTORY_PROXY_PORT``),
* reads engine/card/round from ``X-Factory-*`` headers or a
  ``/tag/<engine>/<card>/<round>`` path prefix (``factory.metrics.tagging``),
* strips those tags and forwards the request otherwise unchanged
  (method, path, query, body, headers) to the upstream (default
  http://127.0.0.1:8000),
* relays upstream status, headers and body back unchanged, streaming SSE
  chunk by chunk,
* appends one ledger row per call: engine, card, round, prompt/completion
  tokens from the response ``usage`` block (``null`` if absent, never
  estimated), latency, status, model, timestamp.  No prompt or completion
  text is ever written.

factory-91 (docs/oom-guard.md): with an admission controller (start_proxy builds it; flag
``memory_admission``) each generation call is checked against memory headroom first: it is sent
when it fits, else it waits (bounded; big requests one at a time, FIFO) and is then refused with
503 ``busy: low memory`` + ``Retry-After``. A model OOM from upstream is recorded; a tagged
factory build call (hermes/strands with a card) has its old tool output compacted and is re-sent
once, any other caller gets a retryable 503.

Both the bind address and the upstream must be loopback; anything else
is refused at start.  To disable: stop the proxy and point clients back at
:8000 (or unset ``FACTORY_TOKEN_PROXY_URL`` for Strands).  ``--no-ledger``
(or ``FACTORY_TOKEN_LEDGER=off``) keeps forwarding but records nothing.

Run: ``python -m factory.metrics.proxy [--port 18000] [--upstream URL]``.
"""

from __future__ import annotations

import argparse
import http.client
import http.server
import json
import os
import re
import select
import socket
import sys
import time
import urllib.parse
from typing import Any

from factory.metrics.tagging import (
    CARD_HEADER,
    ENGINE_HEADER,
    LEGACY_HEADERS,
    ROUND_HEADER,
    TAG_HEADERS,
    normalize_card,
    parse_path_tags,
)
from factory.metrics.token_ledger import LedgerEntry, TokenLedger
from factory.runner import memory_admission as ma

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18000
DEFAULT_UPSTREAM = "http://127.0.0.1:8000"
UPSTREAM_TIMEOUT_S = 900
# Non-stream JSON bodies above this are relayed but not parsed for usage.
MAX_PARSE_BYTES = 16 * 1024 * 1024
_LOOPBACK = ("127.0.0.1", "::1", "localhost")
_HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
}
_TAG_LOWER = {h.lower() for h in TAG_HEADERS}
_URI_CHARS = {i: chr(i) for i in range(0x21, 0x7F)}
_HDR_NAME_CHARS = {
    ord(c): c
    for c in "!#$%&'*+-.^_`|~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
}
_HDR_VAL_CHARS = {i: chr(i) for i in range(0x20, 0x7F)} | {0x09: "\t"}


def _sanitize_upstream_target(base_path: str, fwd_path: str) -> str:
    if not fwd_path or not fwd_path.startswith("/") or fwd_path.startswith("//"):
        raise ValueError("invalid upstream request path")
    if any(ord(c) not in _URI_CHARS for c in fwd_path):
        raise ValueError("invalid character in upstream request path")
    clean_fwd = "".join(_URI_CHARS[ord(c)] for c in fwd_path)
    prefix = "".join(_URI_CHARS[ord(c)] for c in base_path.rstrip("/") if ord(c) in _URI_CHARS)
    return prefix + clean_fwd


def _sanitize_header_pair(name: str, value: str) -> tuple[str, str] | None:
    if not name or "\r" in name or "\n" in name or "\r" in value or "\n" in value:
        return None
    if any(ord(c) not in _HDR_NAME_CHARS for c in name):
        return None
    clean_name = "".join(_HDR_NAME_CHARS[ord(c)] for c in name)
    clean_val = "".join(_HDR_VAL_CHARS.get(ord(c), "") for c in value)
    return clean_name, clean_val


def _sanitize_content_length(length: str | None) -> str:
    if length is None:
        return "0"
    try:
        return str(max(0, int(length.strip())))
    except ValueError:
        return "0"


def _is_loopback_host(host: str | None) -> bool:
    return (host or "").strip("[]").lower() in _LOOPBACK


def check_loopback_upstream(url: str) -> urllib.parse.SplitResult:
    u = urllib.parse.urlsplit(url)
    if u.scheme != "http" or not _is_loopback_host(u.hostname):
        raise ValueError(f"upstream {url!r} is not a loopback http URL; refusing")
    return u


# ---------------------------------------------------------------------------
# Usage extraction (numbers only; text is never retained beyond parsing)
# ---------------------------------------------------------------------------

class UsageSniffer:
    """Incrementally pick ``usage`` and ``model`` out of a JSON or SSE body."""

    def __init__(self, content_type: str) -> None:
        self.sse = "text/event-stream" in (content_type or "").lower()
        self._buf = bytearray()
        self._overflow = False
        self.prompt_tokens: int | None = None
        self.completion_tokens: int | None = None
        self.model: str | None = None

    def feed(self, chunk: bytes) -> None:
        if self.sse:
            self._buf += chunk
            while b"\n" in self._buf:
                line, _, rest = bytes(self._buf).partition(b"\n")
                self._buf = bytearray(rest)
                self._sse_line(line)
        elif not self._overflow:
            if len(self._buf) + len(chunk) > MAX_PARSE_BYTES:
                self._overflow = True
                self._buf = bytearray()
            else:
                self._buf += chunk

    def _sse_line(self, line: bytes) -> None:
        line = line.strip()
        if not line.startswith(b"data:"):
            return
        payload = line[5:].strip()
        if not payload or payload == b"[DONE]" or b'"usage"' not in payload and b'"model"' not in payload:
            return
        try:
            self._take(json.loads(payload))
        except ValueError:
            pass

    def _take(self, obj: Any) -> None:
        if not isinstance(obj, dict):
            return
        if isinstance(obj.get("model"), str) and self.model is None:
            self.model = obj["model"][:128]
        usage = obj.get("usage")
        if isinstance(usage, dict):
            pt = usage.get("prompt_tokens", usage.get("input_tokens"))
            ct = usage.get("completion_tokens", usage.get("output_tokens"))
            if isinstance(pt, int):
                self.prompt_tokens = pt
            if isinstance(ct, int):
                self.completion_tokens = ct

    def finish(self) -> None:
        if self.sse:
            if self._buf:
                self._sse_line(bytes(self._buf))
        elif self._buf and not self._overflow:
            try:
                self._take(json.loads(bytes(self._buf)))
            except ValueError:
                pass
        self._buf = bytearray()


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------

def _resolve_tags(headers: Any, path: str) -> tuple[dict[str, str | None], str]:
    path_tags, fwd_path = parse_path_tags(path)
    tags: dict[str, str | None] = {"engine": None, "card": None, "round": None}
    if path_tags:
        tags.update(path_tags)
    for name, key in ((ENGINE_HEADER, "engine"), (CARD_HEADER, "card"), (ROUND_HEADER, "round")):
        v = headers.get(name)
        if v is None:
            legacy = next((k for k, canon in LEGACY_HEADERS.items() if canon == name), None)
            v = headers.get(legacy) if legacy else None
        if v is not None:
            tags[key] = v
    return tags, fwd_path


_GEN_PATH_RE = re.compile(r"/(chat/completions|completions|responses|messages)$")


def _is_builder(tags: dict[str, str | None]) -> bool:
    """A tagged factory build call (hermes/strands with a card): its old tool output may be compacted."""
    return (tags.get("engine") or "").lower() in ("hermes", "strands") and normalize_card(tags.get("card")) is not None


class TokenLedgerHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "factory-token-proxy/1"
    # Set per server by make_server().
    upstream: urllib.parse.SplitResult
    ledger: TokenLedger | None
    admission: ma.AdmissionController | None = None  # factory-91; None = forward without admission
    _ticket: Any = None

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def _read_body(self) -> bytes | None:
        n = self.headers.get("Content-Length")
        if n:
            return self.rfile.read(int(n))
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = bytearray()
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return bytes(out)
                out += self.rfile.read(size)
                self.rfile.readline()
        return None

    def _record(self, tags: dict[str, str | None], path: str, status: int | None,
                sniff: UsageSniffer | None, latency: float, stream: bool | None) -> None:
        if self.ledger is None:
            return
        try:
            self.ledger.append(LedgerEntry(
                engine=tags.get("engine") or "unknown",
                card=tags.get("card"),
                round=tags.get("round"),
                prompt_tokens=sniff.prompt_tokens if sniff else None,
                completion_tokens=sniff.completion_tokens if sniff else None,
                latency_s=latency,
                status=status,
                model=sniff.model if sniff else None,
                path=path.split("?", 1)[0][:200],
                stream=stream,
            ))
        except Exception as exc:  # ledger trouble must never break the call
            sys.stderr.write(f"token-proxy: ledger write failed: {exc}\n")

    def _send_json(self, status: int, payload: dict, extra: dict[str, str] | None = None) -> None:
        msg = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(msg)))
        self.end_headers()
        self.wfile.write(msg)

    def _upstream(self, fwd_path: str, body: bytes | None,
                  fwd_headers: dict[str, str]) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        up = self.upstream
        if body is not None:
            fwd_headers["Content-Length"] = str(len(body))
        target = _sanitize_upstream_target(up.path, fwd_path)
        conn = http.client.HTTPConnection(up.hostname, up.port or 80, timeout=UPSTREAM_TIMEOUT_S)
        try:
            conn.request(self.command, target, body=body, headers=fwd_headers)
            return conn, conn.getresponse()
        except Exception:
            conn.close()
            raise

    def _client_alive(self) -> bool:
        """False once the caller closed its connection (readable socket with no data)."""
        try:
            r, _, _ = select.select([self.connection], [], [], 0)
            if not r:
                return True
            return bool(self.connection.recv(1, socket.MSG_PEEK))
        except (OSError, ValueError):
            return False

    def _admit(self, tags: dict[str, str | None], fwd_path: str, body: bytes | None
               ) -> tuple[bytes | None, Any, Any, dict | None, bool] | None:
        """factory-91 admission. Returns (body, ticket, estimate, parsed json, compacted) or None
        when the request was refused (503 already sent)."""
        adm = self.admission
        if adm is None or self.command != "POST" or not body or not _GEN_PATH_RE.search(fwd_path.split("?", 1)[0]):
            return body, None, None, None, False
        try:
            req = json.loads(body)
        except ValueError:
            return body, None, None, None, False
        if not isinstance(req, dict):
            return body, None, None, None, False
        est = ma.estimate(req, adm.cfg)
        compacted = False
        # Compact only when host memory itself cannot hold the request. A request that merely waits
        # for one in flight is not trimmed: trimming rewrites earlier messages and defeats MLX
        # prefix caching on every later turn.
        if _is_builder(tags) and not adm.fits_now(est, include_reserved=False).fits:
            body, req, est, compacted = self._compact(tags, req, est, body, "low headroom before send")
        try:
            ticket = adm.admit(est, tags, alive=self._client_alive)
        except ma.Refused as r:
            self._record(tags, fwd_path, 503, None, r.waited_s, None)
            if not self._client_alive():
                self.close_connection = True
                return None
            self._send_json(503, {"error": {
                "message": f"busy: low memory - the local model is not taking this request now ({r.reason}); "
                           f"retry in about {r.retry_after}s",
                "type": "server_busy", "code": "memory_admission"}}, {"Retry-After": str(r.retry_after)})
            return None
        return body, ticket, est, req, compacted

    def _compact(self, tags: dict[str, str | None], req: dict, est: Any, body: bytes | None, why: str
                 ) -> tuple[bytes | None, dict, Any, bool]:
        res = ma.compact_body(req)
        if res is None:
            return body, req, est, False
        new_req, removed = res
        new_est = ma.estimate(new_req, self.admission.cfg)
        if self.admission.events is not None:
            self.admission.events.append("degrade", engine=tags.get("engine"), card=tags.get("card"),
                                         round=tags.get("round"), action="compact", reason=why,
                                         removed_chars=removed, prompt_tokens=est.prompt_tokens,
                                         new_prompt_tokens=new_est.prompt_tokens)
        sys.stderr.write(f"DEGRADE compact engine={tags.get('engine')} card={tags.get('card')} "
                         f"round={tags.get('round')} tokens {est.prompt_tokens}->{new_est.prompt_tokens} ({why})\n")
        return json.dumps(new_req).encode(), new_req, new_est, True

    def _proxy(self) -> None:
        start = time.monotonic()
        tags, fwd_path = _resolve_tags(self.headers, self.path)
        body = self._read_body()
        fwd_headers = {
            k: v for k, v in self.headers.items()
            if k.lower() not in _HOP_BY_HOP and k.lower() not in _TAG_LOWER
        }
        fwd_headers["Host"] = self.upstream.netloc
        admitted = self._admit(tags, fwd_path, body)
        if admitted is None:
            return
        body, self._ticket, est, req, compacted = admitted
        try:
            self._forward(start, tags, fwd_path, body, fwd_headers, est, req, compacted)
        finally:
            if self._ticket is not None:
                self.admission.release(self._ticket)
                self._ticket = None

    def _forward(self, start: float, tags: dict[str, str | None], fwd_path: str, body: bytes | None,
                 fwd_headers: dict[str, str], est: Any, req: dict | None, compacted: bool) -> None:
        """Send upstream and relay. A factory builder call that comes back with a model OOM is
        compacted and re-sent once (after re-admission); self._ticket is the admission held now."""
        adm = self.admission
        while True:
            try:
                conn, resp = self._upstream(fwd_path, body, fwd_headers)
            except Exception as exc:
                self._send_json(502, {"error": {"message": f"token-proxy: upstream unreachable: {type(exc).__name__}"}})
                self._record(tags, fwd_path, 502, None, time.monotonic() - start, None)
                return
            if self._ticket is None or resp.status < 400 or "text/event-stream" in (resp.getheader("Content-Type") or ""):
                break
            # factory-91: an error body is small; read it to see whether the model ran out of memory.
            err = resp.read(MAX_PARSE_BYTES)
            conn.close()
            if not ma.OOM_TEXT_RE.search(err):
                return self._relay_bytes(start, tags, fwd_path, resp, err)
            retry = _is_builder(tags) and not compacted and req is not None and ma.compact_body(req) is not None
            adm.record_oom(est, tags, resp.status, retry)
            if not retry:
                # Interactive callers see a retryable busy status instead of a hard 500.
                return self._relay_bytes(start, tags, fwd_path, resp, err, status=503,
                                         extra={"Retry-After": str(adm.retry_after())})
            adm.release(self._ticket)
            self._ticket = None
            body, req, est, compacted = self._compact(tags, req, est, body, f"upstream OOM status={resp.status}")
            try:
                self._ticket = adm.admit(est, tags, alive=self._client_alive)
            except ma.Refused as r:
                self._record(tags, fwd_path, 503, None, time.monotonic() - start, None)
                self._send_json(503, {"error": {"message": f"busy: low memory after OOM ({r.reason})",
                                                "type": "server_busy", "code": "memory_admission"}},
                                {"Retry-After": str(r.retry_after)})
                return

        ctype = resp.getheader("Content-Type", "")
        sniff = UsageSniffer(ctype)
        length = resp.getheader("Content-Length")
        self.send_response(resp.status, resp.reason)
        for k, v in resp.getheaders():
            if k.lower() not in _HOP_BY_HOP:
                pair = _sanitize_header_pair(k, v)
                if pair is not None:
                    self.send_header(pair[0], pair[1])
        chunked = length is None and self.command != "HEAD" and resp.status not in (204, 304)
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Content-Length", _sanitize_content_length(length))
        self.end_headers()
        oom_seen = False
        try:
            while True:
                chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                if not chunk:
                    break
                sniff.feed(chunk)
                # Only an error event counts (generated text may merely mention OOM).
                if self._ticket is not None and not oom_seen and b'"error"' in chunk and ma.OOM_TEXT_RE.search(chunk):
                    oom_seen = True
                    adm.record_oom(est, tags, resp.status, False)
                if chunked:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                else:
                    self.wfile.write(chunk)
                self.wfile.flush()
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        finally:
            conn.close()
            sniff.finish()
            self._record(tags, fwd_path, resp.status, sniff, time.monotonic() - start, sniff.sse)

    def _relay_bytes(self, start: float, tags: dict[str, str | None], fwd_path: str, resp: Any, data: bytes,
                     status: int | None = None, extra: dict[str, str] | None = None) -> None:
        ctype = resp.getheader("Content-Type", "")
        sniff = UsageSniffer(ctype)
        sniff.feed(data)
        sniff.finish()
        st = status or resp.status
        self.send_response(st, None if status else resp.reason)
        for k, v in resp.getheaders():
            if k.lower() not in _HOP_BY_HOP and k.lower() != "retry-after":
                pair = _sanitize_header_pair(k, v)
                if pair is not None:
                    self.send_header(pair[0], pair[1])
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self._record(tags, fwd_path, st, sniff, time.monotonic() - start, False)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _proxy


def make_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                upstream: str = DEFAULT_UPSTREAM, ledger_path: str | None = None,
                record: bool = True,
                admission: ma.AdmissionController | None = None) -> http.server.ThreadingHTTPServer:
    """Build (not start) the proxy server.  Refuses non-loopback bind/upstream.

    *admission* (factory-91): memory admission + single-flight in front of the upstream; None
    forwards every request at once (start_proxy builds the live controller)."""
    if not _is_loopback_host(host):
        raise ValueError(f"bind host {host!r} is not loopback; refusing")
    up = check_loopback_upstream(upstream)
    handler = type("BoundTokenLedgerHandler", (TokenLedgerHandler,), {
        "upstream": up,
        "ledger": TokenLedger(ledger_path) if record else None,
        "admission": admission,
    })
    srv = http.server.ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def live_admission() -> ma.AdmissionController:
    """The production controller: config/memory-admission.yaml, real probes, flag read per request
    (cached 10 s) from the installed checkout, events/state under the factory state dir."""
    cache: dict[str, Any] = {"at": -1e9, "mode": "on"}

    def mode_fn() -> str:
        now = time.monotonic()
        if now - cache["at"] > 10:
            cache["mode"], cache["at"] = ma.mode(), now
        return cache["mode"]

    return ma.AdmissionController(cfg=ma.load_config(), events=ma.EventLog(), mode_fn=mode_fn)


def start_proxy(host: str | None = None, port: int | None = None, upstream: str | None = None,
                ledger_path: str | None = None, record: bool | None = None,
                admission: bool = True) -> None:
    """Start the proxy and serve until interrupted (blocking)."""
    host = host or os.environ.get("FACTORY_PROXY_HOST", DEFAULT_HOST)
    port = port if port is not None else int(os.environ.get("FACTORY_PROXY_PORT", DEFAULT_PORT))
    upstream = upstream or os.environ.get("FACTORY_PROXY_UPSTREAM", DEFAULT_UPSTREAM)
    if record is None:
        record = os.environ.get("FACTORY_TOKEN_LEDGER", "on").lower() != "off"
    adm = live_admission() if admission else None
    srv = make_server(host, port, upstream, ledger_path, record, admission=adm)
    sys.stderr.write(f"token-proxy {host}:{port} -> {upstream} ledger={'on' if record else 'off'} "
                     f"admission={adm.mode_fn() if adm else 'disabled'}\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def run_cli(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m factory.metrics.proxy",
                                description="Token-ledger proxy for Rapid-MLX :8000 (loopback only)")
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--upstream", default=None)
    p.add_argument("--ledger-path", default=None)
    p.add_argument("--no-ledger", action="store_true", help="forward only; record nothing")
    p.add_argument("--no-admission", action="store_true",
                   help="factory-91: forward without memory admission (flag memory_admission: off does the same live)")
    a = p.parse_args(argv)
    start_proxy(a.host, a.port, a.upstream, a.ledger_path, False if a.no_ledger else None,
                admission=not a.no_admission)
    return 0


if __name__ == "__main__":
    sys.exit(run_cli())
