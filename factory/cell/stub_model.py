"""Tiny OpenAI-compatible stub model server (factory-46c-s8).

A deterministic, dependency-free (stdlib only) HTTP server that speaks the
subset of the OpenAI Chat Completions API the factory model contract uses
(``tests/contract/test_model_contract.py``):

* ``GET  /v1/models``            -> one model, id ``STUB_MODEL_ID``.
* ``POST /v1/chat/completions``  -> a fixed short reply; SSE when
  ``"stream": true``; a tool call when ``tools`` is set and ``tool_choice``
  forces one (``"required"`` or a named function).
* ``GET  /healthz``              -> ``ok`` (Kubernetes probes).

It never loads weights, never calls the network, and never logs request
bodies (prompts may carry card text).  It is used:

1. In-process by pytest (no Docker needed) to prove the contract shape.
2. As the ``factory-stub-model`` image: a native sidecar of the worker Job
   pod, listening on ``127.0.0.1:8000`` so the Strands harness reaches it
   over loopback (the harness refuses non-loopback model URLs).

Run: ``python -m factory.cell.stub_model --host 127.0.0.1 --port 8000``
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple

STUB_MODEL_ID = os.environ.get("STUB_MODEL_ID", "stub-model")
STUB_REPLY = "pong"
MAX_BODY_BYTES = 1 << 20  # 1 MiB; contract requests are tiny.


def _forced_tool(body: Dict[str, Any]) -> Optional[str]:
    """Return the tool name a request forces, or None."""
    tools = body.get("tools")
    if not isinstance(tools, list) or not tools:
        return None
    choice = body.get("tool_choice")
    names = [
        (t.get("function") or {}).get("name")
        for t in tools
        if isinstance(t, dict)
    ]
    names = [n for n in names if n]
    if not names:
        return None
    if choice == "required":
        return names[0]
    if isinstance(choice, dict):
        name = (choice.get("function") or {}).get("name")
        return name if name in names else None
    return None


def _tool_call(name: str) -> Dict[str, Any]:
    return {
        "id": "call_stub_0",
        "type": "function",
        "function": {"name": name, "arguments": "{}"},
    }


def completion(body: Dict[str, Any], now: Optional[int] = None) -> Dict[str, Any]:
    """Build a non-streaming chat completion for *body*."""
    created = int(now if now is not None else time.time())
    tool = _forced_tool(body)
    if tool:
        message: Dict[str, Any] = {
            "role": "assistant",
            "content": None,
            "tool_calls": [_tool_call(tool)],
        }
        finish = "tool_calls"
    else:
        message = {"role": "assistant", "content": STUB_REPLY}
        finish = "stop"
    return {
        "id": "chatcmpl-stub",
        "object": "chat.completion",
        "created": created,
        "model": body.get("model") or STUB_MODEL_ID,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def stream_chunks(body: Dict[str, Any], now: Optional[int] = None):
    """Yield streaming chunk dicts for *body* (no ``[DONE]`` sentinel)."""
    created = int(now if now is not None else time.time())
    model = body.get("model") or STUB_MODEL_ID
    base = {"id": "chatcmpl-stub", "object": "chat.completion.chunk",
            "created": created, "model": model}
    tool = _forced_tool(body)
    if tool:
        call = _tool_call(tool)
        call["index"] = 0
        deltas = [({"role": "assistant", "tool_calls": [call]}, None),
                  ({}, "tool_calls")]
    else:
        deltas = [({"role": "assistant", "content": STUB_REPLY}, None),
                  ({}, "stop")]
    for delta, finish in deltas:
        chunk = dict(base)
        chunk["choices"] = [{"index": 0, "delta": delta, "finish_reason": finish}]
        yield chunk


def models() -> Dict[str, Any]:
    return {
        "object": "list",
        "data": [{"id": STUB_MODEL_ID, "object": "model", "owned_by": "factory-stub"}],
    }


class StubModelHandler(BaseHTTPRequestHandler):
    server_version = "factory-stub-model/1"

    # Never log request lines or bodies (prompts can carry card text).
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _error(self, code: int, msg: str) -> None:
        self._send_json(code, {"error": {"message": msg, "type": "invalid_request_error"}})

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/healthz":
            data = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif path == "/v1/models":
            self._send_json(200, models())
        else:
            self._error(404, "not found")

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/")
        if path != "/v1/chat/completions":
            self._error(404, "not found")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._error(400, "bad Content-Length")
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            self._error(400 if length <= 0 else 413, "body missing or too large")
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._error(400, "body is not JSON")
            return
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            self._error(400, "messages must be a list")
            return
        if not body.get("stream"):
            self._send_json(200, completion(body))
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        for chunk in stream_chunks(body):
            self.wfile.write(b"data: " + json.dumps(chunk).encode("utf-8") + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True


def make_server(host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    """Create (but do not start) a stub server; ``port=0`` picks a free port."""
    return ThreadingHTTPServer((host, port), StubModelHandler)


def serve_in_thread(host: str = "127.0.0.1", port: int = 0) -> Tuple[ThreadingHTTPServer, str]:
    """Start a stub server on a daemon thread; return ``(server, base_url)``.

    Call ``server.shutdown(); server.server_close()`` when done.
    """
    srv = make_server(host, port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    h, p = srv.server_address[:2]
    return srv, f"http://{h}:{p}/v1"


def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(description="Factory stub model (OpenAI-compatible, no weights).")
    p.add_argument("--host", default=os.environ.get("STUB_MODEL_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("STUB_MODEL_PORT", "8000")))
    a = p.parse_args(argv)
    srv = make_server(a.host, a.port)
    print(f"factory-stub-model listening on {a.host}:{srv.server_address[1]} "
          f"model={STUB_MODEL_ID}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
