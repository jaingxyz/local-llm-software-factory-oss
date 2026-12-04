"""Regression tests for the Claude review findings on ee1fc23 (S1b)."""
import datetime
import json
import multiprocessing as mp
import os
import sys
import textwrap

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from factory.breaker.store import EngineHealthStore
from factory.breaker.breaker import CircuitBreaker, BreakerState
from factory.breaker.router import Router
from factory.breaker.notifications import NotificationOutbox
from factory.breaker.review import ReviewQueue
from factory.breaker.matchers import matches_quota_error, parse_reset_time, parse_iso


def _past(minutes=1):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes)).isoformat()


@pytest.fixture
def env(tmp_path):
    store = EngineHealthStore(state_dir=str(tmp_path))
    outbox = NotificationOutbox(outbox_path=str(tmp_path / "notify-outbox.jsonl"))
    b = CircuitBreaker(store=store, outbox=outbox)
    return store, outbox, b, Router(breaker=b), tmp_path


@pytest.fixture
def grok_on(monkeypatch):
    from factory.breaker import router as router_mod
    real = router_mod.get_flag
    monkeypatch.setattr(router_mod, "get_flag",
                        lambda n: "on" if n == "grok_interim_review" else real(n))


class TestRecoveryInRoutingPath:
    def test_open_to_half_open_via_router_then_close(self, env):
        store, outbox, b, r, _ = env
        b.record_failure("claude", "c1", "usage limit reached", 429)
        assert r.route("x", "", mode="on")["engine"] is None        # before backoff: waits
        store.update_engine("claude", "open", next_probe_at=_past())
        res = r.route("x", "", mode="on")
        assert res["engine"] == "claude" and res["probe"] is True
        assert b.get_state("claude") == BreakerState.HALF_OPEN
        # a second caller does not get a second probe
        assert r.route("y", "", mode="on")["engine"] is None
        b.record_success("claude", "x")
        assert b.get_state("claude") == BreakerState.CLOSED
        assert outbox.pause_count() == 1 and outbox.resume_count() == 1
        rec = store.get_record("claude")
        assert "known_reset_at" not in rec and "next_probe_at" not in rec and "opened_at" not in rec

    def test_shadow_does_not_take_probe(self, env):
        store, _, b, r, _ = env
        b.record_failure("claude", "c1", "usage limit reached", 429)
        store.update_engine("claude", "open", next_probe_at=_past())
        assert r.route("x", "", mode="shadow")["engine"] == "claude"
        assert b.get_state("claude") == BreakerState.OPEN

    def test_hung_probe_times_out_and_reopens_doubled(self, env):
        store, outbox, b, r, _ = env
        b.record_failure("claude", "c1", "usage limit reached", 429)
        store.update_engine("claude", "open", next_probe_at=_past())
        assert b.try_acquire_probe("claude") is True
        assert b.try_acquire_probe("claude") is False
        store.update_engine("claude", "half_open", probe_deadline=_past())
        assert b.refresh("claude") == BreakerState.OPEN
        rec = store.get_record("claude")
        assert rec["backoff_minutes"] == 60 and rec["reason"] == "probe_timeout"
        assert outbox.pause_count() == 1          # failed probe: no new pause

    def test_card_failure_during_probe_settles_it(self, env):
        store, _, b, _, _ = env
        b.record_failure("claude", "c1", "usage limit reached", 429)
        store.update_engine("claude", "open", next_probe_at=_past())
        assert b.try_acquire_probe("claude")
        b.record_failure("claude", "c2", "tests failed", kind="card")
        assert b.get_state("claude") == BreakerState.CLOSED


class TestInfraOnlyClassification:
    def test_card_failure_with_quota_words_never_trips(self, env):
        _, _, b, _, _ = env
        for i in range(5):
            b.record_failure("claude", f"c{i}", "rate limit: Too Many Requests 429", 429, kind="card")
        assert b.get_state("claude") == BreakerState.CLOSED

    @pytest.mark.parametrize("text", ["line 429: assert x", "429 passed in 3.1s", "see PR #429"])
    def test_bare_429_is_not_quota(self, text):
        assert matches_quota_error(text) is False

    def test_cli_record_reads_stderr_file_only(self, env, monkeypatch, tmp_path):
        from factory.breaker import cli
        store, _, b, _, _ = env
        monkeypatch.setattr(cli, "get_circuit_breaker_mode", lambda: "on")
        monkeypatch.setattr(cli, "CircuitBreaker", lambda shadow=False: b)
        err = tmp_path / "err.txt"
        err.write_text("API Error: 429 rate_limit_error\n")
        cli.main(["record", "claude", "failure", "c1", "", "0", "--stderr-file", str(err), "--exit-code", "1"])
        assert b.get_state("claude") == BreakerState.OPEN

    def test_patch_never_feeds_review_text(self):
        p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "docs", "s1b-pipeline-integration.patch")
        added = [l for l in open(p) if l.startswith("+") and "record claude" in l]
        assert added and all('"$TMP"' not in l and "$TMP.json" not in l for l in added)


class TestGrokInterimFlag:
    def test_flag_off_card_waits(self, env, monkeypatch):
        from factory.breaker import router as router_mod
        monkeypatch.setattr(router_mod, "get_flag", lambda n: "off")
        _, _, b, r, _ = env
        b.record_failure("claude", "c1", "usage limit reached", 429)
        res = r.route("x", "", mode="on")
        assert res["engine"] is None and res["wait"] and "grok_interim_review" in res["reason"]

    def test_flag_on_routes_grok(self, env, grok_on):
        _, _, b, r, _ = env
        b.record_failure("claude", "c1", "usage limit reached", 429)
        assert r.route("x", "", mode="on")["engine"] == "grok"

    def test_class_p_never_grok_even_with_flag(self, env, grok_on):
        _, _, b, r, _ = env
        b.record_failure("claude", "c1", "usage limit reached", 429)
        res = r.route("x", "class-P", mode="on")
        assert res["engine"] is None and res["wait"] is True


def _fail_worker(state_dir, card):
    b = CircuitBreaker(store=EngineHealthStore(state_dir=state_dir))
    b.record_failure("grok", card, "connection reset")


def _enqueue_worker(path, i):
    ReviewQueue(queue_path=path).enqueue(f"PR-{i}", f"m{i}", f"card-{i}", "qwen_local")


def _probe_worker(state_dir, q):
    q.put(CircuitBreaker(store=EngineHealthStore(state_dir=state_dir)).try_acquire_probe("claude"))


class TestLocking:
    def test_concurrent_failures_counted(self, env):
        store, outbox, _, _, tmp = env
        ctx = mp.get_context("spawn")
        ps = [ctx.Process(target=_fail_worker, args=(str(tmp), f"c{i}")) for i in range(2)]
        [p.start() for p in ps]; [p.join() for p in ps]
        assert store.get_record("grok")["consecutive_failures"] == 2
        ps = [ctx.Process(target=_fail_worker, args=(str(tmp), f"d{i}")) for i in range(4)]
        [p.start() for p in ps]; [p.join() for p in ps]
        assert store.get_record("grok")["state"] == "open"
        assert outbox.pause_count() == 1

    def test_concurrent_enqueue(self, tmp_path):
        path = str(tmp_path / "q.jsonl")
        ReviewQueue(queue_path=path)
        ctx = mp.get_context("spawn")
        ps = [ctx.Process(target=_enqueue_worker, args=(path, i)) for i in range(12)]
        [p.start() for p in ps]; [p.join() for p in ps]
        assert ReviewQueue(queue_path=path).count_pending() == 12

    def test_single_probe_across_processes(self, env):
        store, _, b, _, tmp = env
        b.record_failure("claude", "c1", "usage limit reached", 429)
        store.update_engine("claude", "open", next_probe_at=_past())
        ctx = mp.get_context("spawn")
        q = ctx.Queue()
        ps = [ctx.Process(target=_probe_worker, args=(str(tmp), q)) for i in range(6)]
        [p.start() for p in ps]; [p.join() for p in ps]
        assert sorted(q.get() for _ in ps).count(True) == 1


class TestDrainCli:
    def test_drain_uses_last_verdict_and_dry_run(self, tmp_path, capsys):
        from factory.breaker.cli import cmd_drain
        q = ReviewQueue(queue_path=str(tmp_path / "q.jsonl"))
        q.enqueue("PR-1", "m1", "card-1", "qwen_local")
        q.enqueue("PR-2", "m2", "card-2", "qwen_local")
        cmd_drain(dry_run=True, queue=q)
        assert "would drain 2" in capsys.readouterr().out and q.count_pending() == 2
        script = tmp_path / "rev.py"
        script.write_text(textwrap.dedent('''
            import json, sys
            e = json.load(sys.stdin)
            print("quoted example: VERDICT: PASS is what we want")
            print("VERDICT: CHANGES REQUESTED" if e["pr"] == "PR-2" else "VERDICT: APPROVE")
        '''))
        out = cmd_drain(max_items=None, review_cmd=f"{sys.executable} {script}", queue=q)
        st = {e["pr"]: e["status"] for e in q.read_all()}
        assert st == {"PR-1": "passed", "PR-2": "changes_requested"} and len(out) == 2


class TestMisc:
    def test_small_ratelimit_reset_is_seconds(self):
        r = parse_reset_time("", {"x-ratelimit-reset": "120"})
        assert parse_iso(r) > datetime.datetime.now(datetime.timezone.utc)

    def test_latest_anthropic_reset_wins(self):
        r = parse_reset_time("", {"anthropic-ratelimit-requests-reset": "2026-10-24T12:00:00Z",
                                  "anthropic-ratelimit-tokens-reset": "2026-10-24T13:00:00Z"})
        assert r == "2026-10-24T13:00:00Z"

    def test_shadow_outbox_marked_shadow(self, tmp_path):
        store = EngineHealthStore(state_dir=str(tmp_path))
        ob = NotificationOutbox(outbox_path=str(tmp_path / "o.jsonl"))
        CircuitBreaker(store=store, outbox=ob, shadow=True).record_failure("claude", "c", "usage limit", 429)
        assert ob.pause_count() == 0 and ob.read_all()[0]["status"] == "shadow"


def test_claude_code_epoch_reset():
    r = parse_reset_time("Claude AI usage limit reached|1761350400")
    assert r == "2025-10-25T00:00:00Z"


def test_bench_abort_during_prefill():
    """Emergency stop closes a socket still blocked in prompt processing (stub server)."""
    import importlib.util, threading, time, http.server
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bench", "s0-slots.py")
    spec = importlib.util.spec_from_file_location("s0slots", p)
    b = importlib.util.module_from_spec(spec); spec.loader.exec_module(b)

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            time.sleep(10)
        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        b.URL = f"http://127.0.0.1:{srv.server_address[1]}/v1"
        stop = threading.Event(); stop.first_tokens = set(); out = {}; conns = []
        t = threading.Thread(target=b.agent, args=(0, "hi", 5, out, stop, conns))
        t0 = time.time(); t.start(); time.sleep(0.5)
        stop.set(); b._kill_conns(conns); t.join(5)
        assert not t.is_alive() and time.time() - t0 < 5
        assert out[0]["aborted"] is True and out[0]["ok"] is False
    finally:
        srv.shutdown()
