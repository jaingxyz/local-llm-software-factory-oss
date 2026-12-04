"""factory-91: memory admission control + single-flight in the token proxy.

Offline: probes are fixture text / fake functions, the upstream is an in-process fake server on an
ephemeral loopback port (never :8000), state/events live under the conftest tmp state dir.
"""
from __future__ import annotations

import http.client
import http.server
import json
import threading
import time
from typing import Any

import pytest

from factory.metrics.proxy import make_server
from factory.metrics.token_ledger import iter_rows
from factory.runner import memory_admission as ma

VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               65536.
Pages active:                            900000.
Pages inactive:                          131072.
Pages speculative:                         6553.
Pages throttled:                              0.
Pages wired down:                       1966080.
Pages purgeable:                          10000.
"Translation faults":                 123456789.
Pages copy-on-write:                     1234567.
"""
MEMORY_PRESSURE = "The system has 68719476736 (4194304 pages with a page size of 16384).\n" \
                  "System-wide memory free percentage: 23%\n"
SYSCTL = "vm.swapusage: total = 11264.00M  used = 10240.50M  free = 1023.50M  (encrypted)\n" \
         "iogpu.wired_limit_mb: 0\nhw.memsize: 68719476736\n"


class _CP:
    def __init__(self, out: str):
        self.stdout, self.returncode = out, 0


def fake_runner(argv, **kw):
    return _CP({"vm_stat": VM_STAT, "memory_pressure": MEMORY_PRESSURE, "sysctl": SYSCTL}[argv[0]])


def snap(head: int | None, free_pct: int | None = 30, swap: int | None = 0, limit: int | None = 48000) -> ma.MemorySnapshot:
    if head is None:
        return ma.MemorySnapshot()
    return ma.MemorySnapshot(available_mb=head, free_pct=free_pct, swap_used_mb=swap,
                             wired_mb=limit - head - 1 if limit else None, wired_limit_mb=limit)


def cfg(**kw) -> dict:
    c = dict(ma.DEFAULTS)
    c.update(kv_bytes_per_token=1024 * 1024, margin_mb=100, default_max_tokens=0, big_request_tokens=1000,
             queue_timeout_s=2, poll_interval_s=0.02)
    c.update(kw)
    return c


def body(chars: int, max_tokens: int = 1, **extra) -> dict:
    return {"model": "m", "messages": [{"role": "user", "content": "x" * chars}], "max_tokens": max_tokens, **extra}


# --- probes ------------------------------------------------------------------------------------

def test_parse_vm_stat_uses_page_size_and_counts_reclaimable_pages():
    avail, wired = ma.parse_vm_stat(VM_STAT)
    assert avail == (65536 + 131072 + 6553 + 10000) * 16384 // ma.MiB
    assert wired == 1966080 * 16384 // ma.MiB == 30720
    assert ma.parse_vm_stat("garbage") == (None, None)


def test_probe_reads_pressure_swap_and_metal_ceiling_with_zero_sysctl_meaning_75pct_ram():
    s = ma.probe(runner=fake_runner, now=lambda: 5.0)
    assert s.free_pct == 23 and s.swap_used_mb == 10240
    assert s.wired_limit_mb == int(0.75 * 65536) == 49152
    assert s.metal_headroom_mb == 49152 - 30720
    assert s.headroom_mb == min(s.available_mb, s.metal_headroom_mb)
    assert ma.parse_swapusage("vm.swapusage: total = 2.00G  used = 1.50G  free = 0.50G") == 1536


def test_probe_failure_is_unknown_not_idle():
    s = ma.probe(runner=lambda *a, **k: (_ for _ in ()).throw(OSError("no vm_stat")))
    assert s.headroom_mb is None


# --- estimate / decision -----------------------------------------------------------------------

def test_estimate_chars_over_four_times_kv_bytes_plus_max_tokens():
    c = cfg(kv_bytes_per_token=32768, default_max_tokens=4096, models={"big": {"kv_bytes_per_token": 65536}})
    e = ma.estimate({"model": "m", "messages": [{"role": "user", "content": "x" * 40000}]}, c)
    assert e.prompt_tokens >= 10000 and e.max_tokens == 4096
    assert e.need_mb == -(-(e.prompt_tokens + 4096) * 32768 // ma.MiB)
    e2 = ma.estimate({"model": "big", "messages": [{"role": "user", "content": "x" * 40000}], "max_tokens": 10}, c)
    assert e2.max_tokens == 10 and e2.need_mb == -(-(e2.prompt_tokens + 10) * 65536 // ma.MiB)


@pytest.mark.parametrize("s,reserved,fits,never", [
    (snap(5000), 0, True, False),
    (snap(5000), 4900, False, False),          # in-flight reservations count
    (snap(500), 0, False, False),              # low headroom
    (snap(5000, free_pct=2), 0, False, False),  # memory pressure
    (snap(5000, swap=20000), 0, False, False),  # swap storm
    (snap(None), 0, True, False),              # probe unavailable: fail open
])
def test_fits(s, reserved, fits, never):
    d = ma.fits(ma.Estimate(1000, 0, 1000), s, cfg(max_swap_mb=16384), reserved)
    assert (d.fits, d.never) == (fits, never)


def test_request_larger_than_metal_ceiling_is_refused_at_once():
    d = ma.fits(ma.Estimate(1, 0, 60000), snap(5000, limit=48000), cfg())
    assert not d.fits and d.never


# --- controller ---------------------------------------------------------------------------------

class Probe:
    def __init__(self, *values):
        self.values, self.calls = list(values), 0

    def __call__(self):
        self.calls += 1
        v = self.values[min(self.calls - 1, len(self.values) - 1)]
        return snap(v() if callable(v) else v)


def ctl(probe, mode="on", **kw) -> ma.AdmissionController:
    return ma.AdmissionController(cfg=cfg(**kw), probe_fn=probe, events=ma.EventLog(), mode_fn=lambda: mode)


def test_accept_when_it_fits_without_queueing():
    c = ctl(Probe(10000))
    t = c.admit(ma.estimate(body(400), cfg()))
    assert t.waited_s < 0.5 and c.counters == {"admitted": 1, "queued": 0, "refused": 0, "oom": 0}
    c.release(t)
    st = ma.read_state()
    assert st["in_flight"] == 0 and st["memory"]["headroom_mb"] == 10000
    assert ma.EventLog().read() == []  # an immediate admit is not an event


def test_queue_then_admit_when_headroom_returns():
    level = {"mb": 100}
    c = ctl(Probe(lambda: level["mb"]), queue_timeout_s=5)
    threading.Timer(0.15, lambda: level.update(mb=10000)).start()
    t = c.admit(ma.estimate(body(400), cfg()), {"engine": "chat"})
    assert t.waited_s >= 0.1
    kinds = [e["kind"] for e in ma.EventLog().read()]
    assert kinds == ["queued", "admitted"]


def test_refuse_cleanly_after_bounded_wait():
    c = ctl(Probe(100), queue_timeout_s=0.2)
    with pytest.raises(ma.Refused) as ei:
        c.admit(ma.estimate(body(400), cfg()), {"engine": "hermes", "card": "c", "round": "1"})
    assert "busy: low memory" in str(ei.value) and ei.value.waited_s >= 0.2
    ev = ma.EventLog().read()
    assert [e["kind"] for e in ev] == ["queued", "refused"] and ev[1]["card"] == "c"
    assert c.counters["refused"] == 1 and c.reserved_mb() == 0


def test_caller_that_disconnects_while_queued_is_dropped_and_frees_the_fifo():
    c = ctl(Probe(100000), queue_timeout_s=5)
    big = ma.estimate(body(8000), cfg())
    first = c.admit(big)
    gone = {"v": False}
    threading.Timer(0.1, lambda: gone.update(v=True)).start()
    t0 = time.monotonic()
    with pytest.raises(ma.Refused):
        c.admit(big, alive=lambda: not gone["v"])
    assert time.monotonic() - t0 < 2
    assert [e["kind"] for e in ma.EventLog().read()][-1] == "abandoned"
    c.release(first)
    c.release(c.admit(big))


def test_never_fitting_request_is_refused_without_waiting():
    c = ctl(Probe(10000), queue_timeout_s=30)
    t0 = time.monotonic()
    with pytest.raises(ma.Refused):
        c.admit(ma.Estimate(1, 0, 100000))
    assert time.monotonic() - t0 < 1


def test_single_flight_big_requests_fifo_and_small_requests_pass():
    c = ctl(Probe(100000), queue_timeout_s=5)
    big = ma.estimate(body(8000), cfg())          # 2000 tokens >= big_request_tokens 1000
    small = ma.estimate(body(400), cfg())
    assert big.tokens >= 1000 > small.tokens
    first = c.admit(big, {"card": "A"})
    order: list[str] = []

    def run(name):
        t = c.admit(big, {"card": name})
        order.append(name)
        time.sleep(0.05)
        c.release(t)

    tb = threading.Thread(target=run, args=("B",))
    tb.start()
    time.sleep(0.1)
    tc = threading.Thread(target=run, args=("C",))
    tc.start()
    time.sleep(0.1)
    s = c.admit(small, {"card": "chat"})          # small passes while a big one runs
    c.release(s)
    assert order == []
    c.release(first)
    tb.join(3)
    tc.join(3)
    assert order == ["B", "C"]
    q = [e for e in ma.EventLog().read() if e["kind"] == "queued"]
    assert [e["card"] for e in q] == ["B", "C"] and all("single-flight" in e["reason"] for e in q)


def test_slow_probe_does_not_block_release_or_other_callers():
    """Review r1: probes (subprocesses, seconds) run outside the controller lock."""
    gate, entered = threading.Event(), threading.Event()
    calls = {"n": 0}

    def slow_probe():
        calls["n"] += 1
        if calls["n"] > 1:  # the first probe fills the cache; later ones hang until released
            entered.set()
            gate.wait(5)
        return snap(100000)

    c = ctl(slow_probe, poll_interval_s=0.0)       # every snapshot() wants a fresh probe
    small = ma.estimate(body(400), cfg())
    t = c.admit(small)
    prober = threading.Thread(target=lambda: c.release(c.admit(small)))
    prober.start()
    assert entered.wait(2)                          # a probe is now hanging
    t0 = time.monotonic()
    c.release(t)                                    # does not wait for the probe
    t2 = c.admit(small)                             # uses the cached view instead of queueing behind it
    c.release(t2)
    assert time.monotonic() - t0 < 0.5
    gate.set()
    prober.join(3)
    assert not prober.is_alive()


def test_settled_in_flight_request_is_not_counted_twice():
    """Review r1: after reservation_settle_s the probe already shows a running request's prompt KV,
    so only its output share stays reserved."""
    now = {"t": 0.0}
    c = ma.AdmissionController(cfg=cfg(reservation_settle_s=30), probe_fn=Probe(100000), events=ma.EventLog(),
                               mode_fn=lambda: "on", clock=lambda: now["t"])
    est = ma.estimate(body(4000, max_tokens=250), cfg())   # ~1000 prompt + 250 output tokens, 1 MiB each
    assert est.max_tokens == 250 and est.need_mb == est.tokens
    t = c.admit(est)
    assert c.reserved_mb() == est.need_mb + 100            # full estimate + margin until it settles
    now["t"] = 31.0
    assert c.reserved_mb() == 250                          # then only the tokens still to generate
    c.release(t)
    assert c.reserved_mb() == 0


def test_fits_now_without_reservations_ignores_requests_in_flight():
    c = ctl(Probe(2000))
    est = ma.estimate(body(4000), cfg())                   # ~1101 MB with margin
    t = c.admit(est)
    assert not c.fits_now(est).fits                        # would only wait for the running one
    assert c.fits_now(est, include_reserved=False).fits    # host memory itself can hold it: no trim
    c.release(t)


def test_single_flight_waiter_times_out_and_leaves_the_fifo():
    c = ctl(Probe(100000), queue_timeout_s=0.2)
    big = ma.estimate(body(8000), cfg())
    first = c.admit(big)
    with pytest.raises(ma.Refused):
        c.admit(big)
    c.release(first)
    c.release(c.admit(big))   # FIFO is empty again


def test_shadow_logs_but_never_blocks():
    c = ctl(Probe(10), mode="shadow", queue_timeout_s=30)
    t0 = time.monotonic()
    c.release(c.admit(ma.estimate(body(400), cfg())))
    assert time.monotonic() - t0 < 1
    assert [e["kind"] for e in ma.EventLog().read()] == ["shadow-queue"]


def test_off_never_probes():
    p = Probe(10)
    c = ctl(p, mode="off")
    c.release(c.admit(ma.estimate(body(400), cfg())))
    assert p.calls == 0


def test_flag_and_config_defaults(tmp_path):
    f = tmp_path / "flags.yaml"
    f.write_text("engine: hermes\n")
    assert ma.mode(str(f)) == "on"
    f.write_text("memory_admission: shadow\n")
    assert ma.mode(str(f)) == "shadow"
    f.write_text("memory_admission: bogus\n")
    assert ma.mode(str(f)) == "on"
    c = ma.load_config()
    assert c["queue_timeout_s"] > 0 and c["big_request_tokens"] > 0 and c["kv_bytes_per_token"] > 0
    assert ma.load_config(str(tmp_path / "missing.yaml")) == ma.DEFAULTS


# --- compaction ---------------------------------------------------------------------------------

def test_compact_body_elides_only_old_tool_output():
    msgs = [{"role": "system", "content": "S" * 5000}, {"role": "user", "content": "U" * 5000}]
    msgs += [{"role": "tool", "tool_call_id": str(i), "content": "T" * 10000} for i in range(4)]
    msgs += [{"role": "assistant", "content": "A"}] * 6
    res = ma.compact_body({"model": "m", "messages": msgs}, keep_last=6, keep_chars=100)
    assert res is not None
    new, removed = res
    assert removed > 30000
    assert new["messages"][0] == msgs[0] and new["messages"][1] == msgs[1]
    assert all("elided" in m["content"] and len(m["content"]) < 400 for m in new["messages"][2:6])
    assert new["messages"][-6:] == msgs[-6:]
    assert ma.compact_body({"messages": msgs[-6:]}) is None


# --- proxy integration --------------------------------------------------------------------------

class Upstream(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list[dict[str, Any]] = []
    oom_until = 0  # first N calls answer with a model OOM

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        req = json.loads(self.rfile.read(n) or b"{}")
        Upstream.seen.append(req)
        if len(Upstream.seen) <= Upstream.oom_until:
            if req.get("stream"):
                out = b'data: {"error": {"message": "The model ran out of memory during generation."}}\n\n'
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
            else:
                out = json.dumps({"error": {"message": "The model ran out of memory during generation."}}).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        out = json.dumps({"model": "m", "choices": [{"message": {"content": "ok"}}],
                          "usage": {"prompt_tokens": 5, "completion_tokens": 1}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture
def proxy(tmp_path):
    Upstream.seen, Upstream.oom_until = [], 0
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    level = {"mb": 100000}
    adm = ma.AdmissionController(cfg=cfg(queue_timeout_s=0.3), probe_fn=lambda: snap(level["mb"]),
                                 events=ma.EventLog(), mode_fn=lambda: "on")
    ledger = tmp_path / "ledger.jsonl"
    srv = make_server("127.0.0.1", 0, f"http://127.0.0.1:{up.server_address[1]}", str(ledger), admission=adm)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield {"port": srv.server_address[1], "level": level, "ledger": ledger, "adm": adm}
    srv.shutdown()
    up.shutdown()


def post(port: int, path: str, payload: dict) -> tuple[int, dict, dict]:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    raw = json.dumps(payload).encode()
    c.request("POST", path, body=raw, headers={"Content-Type": "application/json"})
    r = c.getresponse()
    data = r.read()
    c.close()
    try:
        obj = json.loads(data)
    except ValueError:
        obj = {"raw": data.decode()}
    return r.status, dict(r.getheaders()), obj


def test_proxy_forwards_when_memory_fits(proxy):
    st, _, out = post(proxy["port"], "/v1/chat/completions", body(400))
    assert st == 200 and out["choices"][0]["message"]["content"] == "ok"
    assert len(Upstream.seen) == 1


def test_proxy_refuses_with_503_busy_and_never_sends_upstream(proxy):
    proxy["level"]["mb"] = 10
    st, headers, out = post(proxy["port"], "/tag/chat/-/-/v1/chat/completions", body(400))
    assert st == 503 and "busy: low memory" in out["error"]["message"]
    assert out["error"]["code"] == "memory_admission" and int(headers["Retry-After"]) > 0
    assert Upstream.seen == []
    rows = list(iter_rows(str(proxy["ledger"])))
    assert rows[-1].status == 503 and rows[-1].engine == "chat"


def test_proxy_non_generation_calls_bypass_admission(proxy):
    proxy["level"]["mb"] = 10
    c = http.client.HTTPConnection("127.0.0.1", proxy["port"], timeout=10)
    c.request("POST", "/v1/embeddings_other", body=b"{}", headers={"Content-Type": "application/json"})
    assert c.getresponse().status == 200


def test_builder_oom_is_compacted_and_retried_once(proxy):
    Upstream.oom_until = 1
    msgs = [{"role": "user", "content": "task"}]
    msgs += [{"role": "tool", "tool_call_id": str(i), "content": "T" * 6000} for i in range(3)]
    msgs += [{"role": "assistant", "content": "A"}] * 6
    st, _, out = post(proxy["port"], "/tag/hermes/factory-91-x/2/v1/chat/completions",
                      {"model": "m", "messages": msgs, "max_tokens": 1})
    assert st == 200 and len(Upstream.seen) == 2
    assert "elided" in Upstream.seen[1]["messages"][1]["content"]
    assert Upstream.seen[1]["messages"][-6:] == msgs[-6:]
    kinds = [e["kind"] for e in ma.EventLog().read()]
    assert kinds == ["oom", "degrade"]
    deg = ma.EventLog().read()[1]
    assert deg["card"] == "factory-91-x" and deg["new_prompt_tokens"] < deg["prompt_tokens"]


def test_interactive_oom_becomes_retryable_503(proxy):
    Upstream.oom_until = 1
    st, headers, out = post(proxy["port"], "/v1/chat/completions", body(400))
    assert st == 503 and "ran out of memory" in out["error"]["message"] and "Retry-After" in headers
    assert len(Upstream.seen) == 1
    assert [e["kind"] for e in ma.EventLog().read()] == ["oom"]


def test_streamed_oom_error_event_is_recorded(proxy):
    Upstream.oom_until = 1
    st, _, out = post(proxy["port"], "/v1/chat/completions", body(400, stream=True))
    assert st == 200 and "ran out of memory" in out["raw"]
    assert [e["kind"] for e in ma.EventLog().read()] == ["oom"]


def test_builder_request_that_does_not_fit_is_compacted_before_queueing(proxy):
    # need = tokens x 1 MiB + 100 MB margin: the full body does not fit 3000 MB, the compacted one does
    proxy["level"]["mb"] = 3000
    msgs = [{"role": "user", "content": "task"}]
    msgs += [{"role": "tool", "tool_call_id": str(i), "content": "T" * 4000} for i in range(3)]
    msgs += [{"role": "assistant", "content": "A"}] * 6
    st, _, _ = post(proxy["port"], "/tag/strands/factory-91-x/1/v1/chat/completions",
                    {"model": "m", "messages": msgs, "max_tokens": 1})
    assert st == 200 and "elided" in Upstream.seen[0]["messages"][1]["content"]
    assert [e["kind"] for e in ma.EventLog().read()][0] == "degrade"


def test_make_server_default_has_no_admission(tmp_path):
    srv = make_server("127.0.0.1", 0, "http://127.0.0.1:9", str(tmp_path / "l.jsonl"))
    try:
        assert srv.RequestHandlerClass.admission is None
    finally:
        srv.server_close()
