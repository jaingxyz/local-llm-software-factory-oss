"""LoRA loop start gates and recorded state: served-model base, :8000 clients, free-memory floor,
OOM recorded as a skip, adapter/base mismatch, lora-serving-state.json and the dashboard lines.

Fakes only: no real training, no network, no :8000 calls, no lsof/ps/vm_stat on the host.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

# Real gate functions, captured before the conftest autouse fixture swaps them.
from factory.tuning.job import available_mem_gb as REAL_AVAILABLE_MEM_GB  # noqa: E402
from factory.tuning.job import port_busy_reason as REAL_PORT_BUSY_REASON  # noqa: E402

from tests.test_factory99_lora_fit import host_runner, make_job, report_text  # noqa: E402
from tests.test_qwen_lora import _Res, mock_factory_report  # noqa: E402,F401
from factory.metrics import lora_view as lv  # noqa: E402
from factory.tuning import gpu_fit, lora_config  # noqa: E402
from factory.tuning import job as jmod  # noqa: E402
from factory.tuning import promotion_gate as gate  # noqa: E402

SERVED = "mlx-community/Inkling-2-Mini-4bit"
SELF = 4242


def state(kb):
    return json.loads((kb / "reports" / "lora-serving-state.json").read_text())


def lsof_out(*rows):
    """-Fpcn records: (pid, command, name)."""
    return "".join(f"p{p}\nc{c}\nf7\nn{n}\n" for p, c, n in rows)


# ---------------------------------------------------------------------------
# 1. Base model follows what :8000 serves; unusable bases are a recorded skip
# ---------------------------------------------------------------------------


def test_base_model_resolves_from_the_serving_endpoint(monkeypatch):
    monkeypatch.delenv(lora_config.BASE_MODEL_ENV, raising=False)
    monkeypatch.setattr(lora_config, "_endpoint_model", lambda: SERVED)
    base = lora_config.resolve_base_model(env={}, cfg=dict(lora_config.DEFAULTS))
    assert base.id == SERVED
    assert "rapid-mlx-local" in base.source


def test_served_model_that_mlx_lm_cannot_train_is_a_recorded_skip(tmp_path, monkeypatch):
    calls = []
    j, kb = make_job(tmp_path, host_runner(calls))
    monkeypatch.setattr(lora_config, "model_type_of", lambda base: "brand_new_arch")
    monkeypatch.setattr(lora_config, "mlx_lm_supports", lambda mt, python=None: False)
    rep = j.run()
    assert rep.skipped and "cannot load" in rep.skipped_reason
    assert not [c for c in calls if isinstance(c, list) and c[1:3] == ["-m", "mlx_lm.lora"]]
    assert "cannot load" in report_text(kb)
    assert state(kb)["last_run"]["result"] == "skipped"
    assert "brand_new_arch" in state(kb)["last_run"]["reason"]


def test_configured_base_not_served_on_8000_is_a_recorded_skip(tmp_path, monkeypatch):
    j, kb = make_job(tmp_path, host_runner([]))
    monkeypatch.setattr(jmod.LoRATrainingJob, "_live_served_ids", lambda self: ["other-org/Other-Model-4bit"])
    rep = j.run()
    assert rep.skipped and "is not what :8000 serves" in rep.skipped_reason
    assert "is not what :8000 serves" in state(kb)["last_run"]["reason"]


# ---------------------------------------------------------------------------
# 2. Idle check -- in-flight signal first, else sockets minus own tree and ancestors; 2 samples
# ---------------------------------------------------------------------------


GATEWAY = 43360  # the launcher (gateway) that starts the job and keeps an idle socket to :8000
# ps -axo pid=,ppid=: gateway -> shell 4100 -> this job (SELF) -> child 4300
PS_TREE = f"{GATEWAY} 1\n4100 {GATEWAY}\n{SELF} 4100\n4300 {SELF}\n900 1\n"
GATEWAY_SOCKET = lsof_out((GATEWAY, "python3.14", "127.0.0.1:50100->127.0.0.1:8000"))


def status_http(*bodies, calls=None):
    """Fake GET /v1/status: one body per sample (dict -> 200 JSON, None -> no signal)."""
    seq = list(bodies)

    def http(url, body=None, timeout=30):
        assert url == "http://127.0.0.1:8000/v1/status", url
        if calls is not None:
            calls.append(url)
        b = seq.pop(0) if len(seq) > 1 else seq[0]
        return (200, json.dumps(b)) if b is not None else (0, "")
    return http


def idle_status(running=0, waiting=0, status="idle"):
    return {"status": status, "num_running": running, "num_waiting": waiting}


def no_signal_host(sockets_8000, ps=PS_TREE, calls=None):
    """lsof answers *sockets_8000* for :8000 and nothing for :18000 on every sample."""
    def run(cmd):
        if calls is not None:
            calls.append(list(cmd))
        if cmd[0] == "lsof":
            out = sockets_8000 if cmd[2] == "-iTCP:8000" else ""
            return _Res(0 if out else 1, out)
        if cmd[0] == "ps":
            return _Res(0, ps)
        raise AssertionError(f"unexpected command {cmd}")
    return run


def probe(run, http, slept=None):
    return REAL_PORT_BUSY_REASON(8000, SELF, run, sleep=(slept.append if slept is not None else lambda s: None),
                                 http=http)


def test_lsof_parser_keeps_only_clients_of_the_port():
    from factory.model import server_restart as sr
    text = lsof_out((100, "rapid-mlx", "127.0.0.1:8000->127.0.0.1:50001"),
                    (200, "curl", "127.0.0.1:50001->127.0.0.1:8000"),
                    (300, "ssh", "127.0.0.1:50002->127.0.0.1:18000"))
    assert sr.parse_lsof_clients(text, 8000) == [(200, "curl")]


def test_signal_idle_with_the_gateway_keep_alive_open_is_idle():
    """Acceptance: launched from the gateway (an ancestor holding a socket), idle server -> idle."""
    calls, gets, slept = [], [], []
    why = probe(no_signal_host(GATEWAY_SOCKET, calls=calls), status_http(idle_status(), calls=gets), slept)
    assert why is None
    assert calls == []  # the in-flight signal answered: no lsof, no ps
    assert len(gets) == 2 and slept == [3.0]  # two samples, 3 s apart


@pytest.mark.parametrize("busy, words", [(idle_status(running=1), "1 request(s) running"),
                                         (idle_status(waiting=1), "1 waiting"),
                                         (idle_status(status="processing"), "status 'processing'")])
def test_signal_running_or_waiting_is_busy(busy, words):
    why = probe(no_signal_host(""), status_http(busy))
    assert why.startswith("factory is not idle: :8000 reports") and words in why


def test_busy_second_sample_after_a_clean_first_is_busy():
    gets = []
    why = probe(no_signal_host(""), status_http(idle_status(), idle_status(running=2), calls=gets))
    assert why and "2 request(s) running" in why and len(gets) == 2


@pytest.mark.parametrize("bad", [None, {"status": "idle"}, {"num_running": "0", "num_waiting": 0}, "not-json"])
def test_missing_or_unparsable_signal_falls_back_to_sockets(bad):
    def http(url, body=None, timeout=30):
        return (200, bad) if isinstance(bad, str) else ((200, json.dumps(bad)) if bad else (404, ""))
    calls = []
    assert probe(no_signal_host("", calls=calls), http) is None
    assert [c[0] for c in calls] == ["lsof", "lsof", "lsof", "lsof"]  # :8000 and :18000, two samples


def test_no_signal_and_only_an_ancestor_socket_is_idle():
    assert probe(no_signal_host(GATEWAY_SOCKET), status_http(None)) is None


def test_no_signal_and_an_unrelated_socket_is_busy_and_named():
    other = lsof_out((900, "node", "127.0.0.1:52000->127.0.0.1:8000"))
    why = probe(no_signal_host(other), status_http(None))
    assert why.startswith("factory is not idle: :8000 has established client connection(s)")
    assert "node (pid 900)" in why


def test_no_signal_and_a_descendant_socket_is_idle():
    child = lsof_out((4300, "python", "127.0.0.1:53000->127.0.0.1:8000"))
    assert probe(no_signal_host(child), status_http(None)) is None


def test_no_signal_and_a_proxy_client_is_busy():
    def run(cmd):
        if cmd[0] == "lsof":
            out = (lsof_out((910, "curl", "127.0.0.1:52100->127.0.0.1:18000"))
                   if cmd[2] == "-iTCP:18000" else "")
            return _Res(0 if out else 1, out)
        return _Res(0, PS_TREE)
    why = probe(run, status_http(None))
    assert why and ":18000" in why and "curl (pid 910)" in why


@pytest.mark.parametrize("sample", [_Res(1, ""), "boom"])
def test_unknown_no_signal_and_lsof_fails_is_busy(sample):
    if isinstance(sample, _Res):
        sample.stderr = "lsof: status error"

        def host(cmd):
            return sample
    else:
        def host(cmd):
            raise FileNotFoundError("lsof")
    why = probe(host, status_http(None))
    assert why.startswith("factory is not idle") and "cannot tell" in why


def test_busy_8000_skips_before_training_and_records_why(tmp_path):
    calls = []
    j, kb = make_job(tmp_path, host_runner(calls))
    j._port_probe = lambda: "factory is not idle: :8000 has established client connection(s) from curl (pid 5)"
    rep = j.run()
    assert rep.skipped and "curl (pid 5)" in rep.skipped_reason
    assert not [c for c in calls if isinstance(c, list) and c[1:3] == ["-m", "mlx_lm.lora"]]
    assert state(kb)["last_run"]["reason"] == rep.skipped_reason
    assert jmod.main.__doc__ and "2 busy" in jmod.main.__doc__  # busy -> retry exit code


# ---------------------------------------------------------------------------
# 3. Free-memory floor (available memory, checked at start only)
# ---------------------------------------------------------------------------


def test_memory_below_floor_is_a_skip_with_measured_and_required(tmp_path):
    calls = []
    j, kb = make_job(tmp_path, host_runner(calls))
    j._mem_probe = lambda: 9.5
    rep = j.run()
    assert rep.skipped
    assert "9.5 GB available" in rep.skipped_reason and "need >= 16 GB" in rep.skipped_reason
    assert not [c for c in calls if isinstance(c, list) and c[1:3] == ["-m", "mlx_lm.lora"]]
    assert "9.5 GB available" in report_text(kb)


def test_unknown_memory_fails_closed(tmp_path):
    j, kb = make_job(tmp_path, host_runner([]))
    j._mem_probe = lambda: None
    rep = j.run()
    assert rep.skipped and "available memory unknown" in rep.skipped_reason


def test_memory_at_floor_trains(tmp_path):
    calls = []
    j, kb = make_job(tmp_path, host_runner(calls))
    j._mem_probe = lambda: 16.0
    j._port_probe = lambda: None
    j.run()
    assert [c for c in calls if isinstance(c, list) and c[1:3] == ["-m", "mlx_lm.lora"]]


def test_available_memory_reads_vm_stat():
    vm = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
          "Pages free:                              262144.\n"
          "Pages inactive:                          524288.\n"
          "Pages speculative:                            0.\n")
    assert REAL_AVAILABLE_MEM_GB(lambda cmd: _Res(0, vm)) == pytest.approx(12.0)
    assert REAL_AVAILABLE_MEM_GB(lambda cmd: _Res(1, "")) is None


@pytest.mark.parametrize("bad", [0, -1, True, "16", 5000])
def test_min_free_mem_gb_validated(bad):
    with pytest.raises(lora_config.LoraConfigError):
        lora_config.min_free_mem_gb({"min_free_mem_gb": bad})
    assert lora_config.min_free_mem_gb({}) == 16.0


def test_repo_config_sets_the_floor_to_16():
    import yaml

    raw = yaml.safe_load((REPO / "config" / "lora.yaml").read_text())
    assert raw["min_free_mem_gb"] == 16


# ---------------------------------------------------------------------------
# 4. OOM recorded as a skipped run
# ---------------------------------------------------------------------------


def test_oom_on_every_rung_is_recorded_as_a_skipped_run(tmp_path):
    j, kb = make_job(tmp_path, host_runner([], lora=["oom"] * len(gpu_fit.LADDER)))
    rep = j.run()
    assert rep.skipped and "Metal OOM" in rep.skipped_reason
    last = state(kb)["last_run"]
    assert last["result"] == "skipped" and "Metal OOM" in last["reason"]
    assert last["adapter_id"] == rep.adapter_id


# ---------------------------------------------------------------------------
# 5. Adapter for one base is never applied to another
# ---------------------------------------------------------------------------


def test_adapter_trained_on_another_base_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(lora_config.BASE_MODEL_ENV, SERVED)
    other = "mlx-community/Qwen3.6-35B-A3B-4bit"
    d = lora_config.adapters_root(jmod.ADAPTERS_DIR, other) / "adapter-20261127-1"
    d.mkdir(parents=True)
    (d / "lora_config.yaml").write_text(json.dumps({"model": other}))
    assert jmod.main(["base-ok", "adapter-20261127-1"]) == 1
    assert f"trained on {other}, but the live base model is {SERVED}" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 6. lora-serving-state.json written at loop start; dashboard lines
# ---------------------------------------------------------------------------


def test_write_state_only_records_base_and_no_adapter(tmp_path, monkeypatch, capsys):
    kb = tmp_path / "kb"
    monkeypatch.setenv("KB_MEMORY_ROOT", str(kb))
    monkeypatch.setattr(jmod, "external_names", type("N", (), {"kb_root_from_env": staticmethod(lambda d: str(kb))}))
    monkeypatch.setenv(lora_config.BASE_MODEL_ENV, SERVED)
    monkeypatch.setattr(jmod.LoRATrainingJob, "_live_served_ids", lambda self: [SERVED])
    assert jmod.main(["--write-state-only"]) == 0
    data = state(kb)
    assert data["base_model_id"] == SERVED
    assert "active_adapter" in data and data["active_adapter"] is None
    assert "serving base recorded" in capsys.readouterr().out


def test_record_serving_base_adds_active_adapter_to_an_old_file(tmp_path):
    kb = tmp_path / "kb"
    (kb / "reports").mkdir(parents=True)
    (kb / "reports" / "lora-serving-state.json").write_text(json.dumps({"base_model_id": SERVED}))
    gate.record_serving_base(kb, SERVED, "test")
    assert state(kb)["active_adapter"] is None


def test_record_last_run_rejects_unknown_result(tmp_path):
    with pytest.raises(ValueError):
        gate.record_last_run(tmp_path, "exploded", "x")


def _view(tmp_path, monkeypatch, serving_state=None):
    kb, hh = tmp_path / "kb", tmp_path / "hh"
    (kb / "reports").mkdir(parents=True)
    hh.mkdir()
    if serving_state is not None:
        (kb / "reports" / "lora-serving-state.json").write_text(json.dumps(serving_state))
    monkeypatch.setenv(lora_config.BASE_MODEL_ENV, SERVED)
    return lv.lora_view(runner=lambda cmd: _Res(1, ""), probe=None, kb=str(kb), hh=str(hh))


def test_dashboard_missing_state_file_shows_the_write_state_hint(tmp_path, monkeypatch):
    view, gaps = _view(tmp_path, monkeypatch)
    msg = next(g["detail"] for g in gaps if g["source"] == "lora_serving_state")
    assert "--write-state-only" in msg
    assert view["base_model"] == SERVED and view["base_model_source"].startswith("config")
    assert view["last_run"] is None


def test_dashboard_shows_base_active_adapter_and_last_run(tmp_path, monkeypatch):
    view, gaps = _view(tmp_path, monkeypatch, {
        "base_model_id": SERVED, "active_adapter": None,
        "last_run": {"at": "2026-12-13T10:00:00+00:00", "result": "skipped",
                     "reason": "not enough free memory: 9.5 GB available, need >= 16 GB", "adapter_id": None}})
    assert not [g for g in gaps if g["source"] == "lora_serving_state"]
    assert view["serving"]["state"]["kind"] == "base"
    assert view["serving"]["state"]["model"] == SERVED
    assert view["base_model"] == SERVED and view["base_model_source"] == "lora-serving-state.json"
    assert view["last_run"]["result"] == "skipped" and "9.5 GB" in view["last_run"]["reason"]
    assert "pairs" in view and "cron" in view and "evals" in view


def test_dashboard_js_renders_base_model_and_last_run():
    js = (REPO / "ops/hermes/plugins/factory-metrics/dashboard/dist/index.js").read_text()
    assert '"Base model: "' in js and "l.last_run" in js


# ---------------------------------------------------------------------------
# 4. Memory short and :8000 serves the base: free it through the guarded stop, always restore
# ---------------------------------------------------------------------------

from types import SimpleNamespace  # noqa: E402
import signal  # noqa: E402

from tests.lora_env import TEST_BASE  # noqa: E402
from tests.test_factory99_lora_fit import lora_calls  # noqa: E402

REFUSED = "2 in-flight request(s) on :8000"


class FakeServer:
    """Stands in for server_restart.guarded_stop / guarded_start; records the order of events."""

    def __init__(self, events, stop="stopped", start="restarted"):
        self.events, self.stop_action, self.start_action = events, stop, start

    def stop(self, reason):
        self.events.append("stop")
        return SimpleNamespace(action=self.stop_action, reason=REFUSED if self.stop_action == "refused" else reason)

    def start(self, reason):
        self.events.append("start")
        return SimpleNamespace(action=self.start_action, reason=reason)


def freeing_job(tmp_path, monkeypatch, mem=(9.5, 40.0), lora=None, **server_kw):
    """A job whose :8000 serves the base and whose memory is short at start (then *mem*[1:])."""
    calls, events = [], []
    host = host_runner(calls, lora=lora)

    def runner(cmd):
        if len(cmd) > 2 and cmd[1:3] == ["-m", "mlx_lm.lora"]:
            events.append("train")
        return host(cmd)
    j, kb = make_job(tmp_path, runner)
    monkeypatch.setattr(jmod.LoRATrainingJob, "_live_served_ids", lambda self: [TEST_BASE])
    seq = list(mem)
    j._mem_probe = lambda: seq.pop(0) if len(seq) > 1 else seq[0]
    j._port_probe = lambda: None
    srv = FakeServer(events, **server_kw)
    j._server_stop, j._server_start = srv.stop, srv.start
    j._evaluate_fn = lambda *a, **k: (events.append("eval"), (0.5, 0.5))[1]
    return j, kb, calls, events


def test_short_memory_stops_trains_restores_then_evaluates(tmp_path, monkeypatch):
    j, kb, calls, events = freeing_job(tmp_path, monkeypatch)
    rep = j.run()
    assert not rep.skipped, rep.skipped_reason
    # restore comes right after training and before any eval: never two models at once
    assert events == ["stop", "train", "start", "eval", "eval"]
    assert any("Stopped :8000 through the guarded stop" in d for d in rep.details)
    assert any("Restored :8000 after training (restarted, verified)" in d for d in rep.details)
    assert "Restored :8000 after training" in report_text(kb)


def test_refused_stop_skips_cleanly_and_leaves_8000_alone(tmp_path, monkeypatch):
    j, kb, calls, events = freeing_job(tmp_path, monkeypatch, stop="refused")
    rep = j.run()
    assert rep.skipped and rep.skipped_reason == f"could not free :8000 ({REFUSED}); :8000 left running"
    assert events == ["stop"] and not lora_calls(calls)
    assert f"Skipped: could not free :8000 ({REFUSED})" in report_text(kb)
    assert state(kb)["last_run"]["result"] == "skipped"


def test_half_done_stop_is_restored_and_skips(tmp_path, monkeypatch):
    j, kb, calls, events = freeing_job(tmp_path, monkeypatch, stop="failed")
    rep = j.run()
    assert rep.skipped and rep.skipped_reason.startswith("could not free :8000")
    assert events == ["stop", "start"] and not lora_calls(calls)


def test_still_short_after_stop_restores_and_skips_with_figures(tmp_path, monkeypatch):
    j, kb, calls, events = freeing_job(tmp_path, monkeypatch, mem=(9.5, 12.0))
    rep = j.run()
    assert rep.skipped and "12.0 GB available" in rep.skipped_reason and "need >= 16 GB" in rep.skipped_reason
    assert events == ["stop", "start"] and not lora_calls(calls)


def test_training_error_still_restores_8000_and_skips_eval(tmp_path, monkeypatch):
    j, kb, calls, events = freeing_job(tmp_path, monkeypatch, lora=["error"])
    rep = j.run()
    assert rep.skipped and "training failed" in rep.skipped_reason
    assert events == ["stop", "train", "start"]
    assert any("Restored :8000 after training" in d for d in rep.details)


def test_sigterm_during_training_still_restores_8000(tmp_path, monkeypatch):
    before = signal.getsignal(signal.SIGTERM)

    def term(cfg):
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)  # what the OS would deliver
        return "ok"
    j, kb, calls, events = freeing_job(tmp_path, monkeypatch, lora=[term])
    with pytest.raises(SystemExit):
        j.run()
    assert events == ["stop", "train", "start"]
    assert signal.getsignal(signal.SIGTERM) == before  # handler put back


def test_failed_restore_says_8000_needs_the_owner_and_skips_eval(tmp_path, monkeypatch):
    j, kb, calls, events = freeing_job(tmp_path, monkeypatch, start="failed")
    rep = j.run()
    assert rep.skipped and "needs the owner" in rep.skipped_reason
    assert events == ["stop", "train", "start"]
    assert "needs the owner" in report_text(kb)


def test_enough_memory_never_stops_8000(tmp_path, monkeypatch):
    j, kb, calls, events = freeing_job(tmp_path, monkeypatch, mem=(40.0,))
    assert not j.run().skipped
    assert "stop" not in events and "start" not in events


def test_short_memory_with_8000_serving_another_base_skips_without_stopping(tmp_path, monkeypatch):
    j, kb, calls, events = freeing_job(tmp_path, monkeypatch)
    monkeypatch.setattr(jmod.LoRATrainingJob, "_live_served_ids", lambda self: [])
    rep = j.run()
    assert rep.skipped and rep.skipped_reason.endswith(":8000 left running") and events == []


def test_eval_only_never_stops_8000(tmp_path, monkeypatch):
    j, kb, calls, events = freeing_job(tmp_path, monkeypatch, mem=(40.0,))
    rep = j.run()
    assert not rep.skipped, rep.skipped_reason
    events.clear()
    j._mem_probe = lambda: 1.0
    j.eval_only(rep.adapter_id)
    assert "stop" not in events and "start" not in events


def test_python_m_tuning_job_has_no_runpy_double_import_warning():
    """`python -m factory.tuning.job` must not warn that the module was already imported by its
    package. runpy's own lookup is checked in a fresh interpreter; the job itself never runs."""
    import subprocess
    code = ("import runpy, sys, warnings\n"
            "warnings.simplefilter('error', RuntimeWarning)\n"
            "runpy._get_module_details('factory.tuning.job')\n"
            "import factory.tuning as t\n"
            "assert t.LoRATrainingJob is sys.modules['factory.tuning.job'].LoRATrainingJob\n")
    r = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-600:]
