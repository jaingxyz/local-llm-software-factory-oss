"""factory-52: S5 decider d3 model layer (config-driven, shadow only).

Covers: config-only model switching, headroom fallback d3-flash -> d3-mini ->
heuristic without crashing, shadow logging with routing unchanged (real
factory-job.sh hook against a stub System One server), and decider: on refused.
No model is downloaded or served: every endpoint is a stub.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from factory.decider import model as dm
from factory.decider.decider import Decision, decide
from factory.runner import run_decider_shadow, run_decider_shadow_from_probes
from factory.runner.preflight_headroom import headroom_from_probes

REPO = Path(__file__).resolve().parents[1]
JOB_SH = REPO / "ops" / "hermes" / "factory-job.sh"
CARD_O = {"id": "card-o", "data_class": "O"}
GB = 1024


class StubEndpoint:
    """Injectable transport: records calls, serves a model list and probabilities."""

    def __init__(self, served=("vllm-sr/d3-flash",), probs=None, fail_models=(), unreachable=False):
        self.served = list(served)
        self.probs = probs or {"hermes": 0.7, "strands": 0.2, "claude": 0.1}
        self.fail_models = set(fail_models)
        self.unreachable = unreachable
        self.calls = []

    def __call__(self, method, url, body, timeout):
        self.calls.append((method, url, body))
        if self.unreachable:
            raise ConnectionRefusedError("down")
        if url.endswith("/v1/models"):
            return {"data": [{"id": m} for m in self.served]}
        if body["model"] in self.fail_models:
            raise TimeoutError("model not loaded")
        if url.endswith("/v1/chat/completions"):
            return {"choices": [{"message": {"content": json.dumps({"probabilities": self.probs})}}]}
        return {"probabilities": self.probs}

    def posts(self):
        return [(u, b) for m, u, b in self.calls if m == "POST"]


def _write(tmp_path: Path, flags: str, decider_cfg=None) -> str:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "factory-flags.yaml").write_text(flags)
    if decider_cfg is not None:
        (cfg_dir / "decider.yaml").write_text(yaml.safe_dump({"decider": decider_cfg}))
    return str(cfg_dir / "factory-flags.yaml")


def _rows(tmp_path: Path):
    p = tmp_path / "state" / "shadow-decisions.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []


def _shadow(tmp_path, stub, monkeypatch, decider_cfg=None, wired_mb=10 * GB, limit=48 * GB,
            card=CARD_O, flags="decider: shadow\nengine: strands\n"):
    monkeypatch.setattr(dm, "_http_json", stub)
    fp = _write(tmp_path, flags, decider_cfg)
    d = run_decider_shadow_from_probes(card, "strands", flags_path=fp, wired_mb=wired_mb,
                                       wired_limit_mb=limit, context_length=131072, prompt_tokens=100)
    rows = _rows(tmp_path)
    return d, rows[-1] if rows else None


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def test_defaults_and_committed_config():
    c = dm.DeciderModelConfig()
    assert (c.model, c.backend, c.fallback_model) == ("vllm-sr/d3-flash", "vllm-metal", "vllm-sr/d3-mini")
    assert dm._endpoint_port(c.endpoint) != 8000 and c.is_loopback
    committed = dm.load_decider_config(str(REPO / "config" / "decider.yaml"))
    assert committed.error == ""
    assert committed.model == "vllm-sr/d3-flash" and committed.backend == "vllm-metal"
    assert committed.fallback_model == "vllm-sr/d3-mini"
    assert dm._endpoint_port(committed.endpoint) not in (8000,)
    assert committed.size_mb("vllm-sr/d3-flash") == 16800
    # the factory loads config next to the flags file it reads
    assert dm.config_path_for(str(REPO / "config" / "factory-flags.yaml")) == str(REPO / "config" / "decider.yaml")


def test_missing_config_file_means_defaults(tmp_path):
    assert dm.load_decider_config(str(tmp_path / "nope.yaml")) == dm.DeciderModelConfig()


@pytest.mark.parametrize("cfg,why", [
    ({"endpoint": "http://127.0.0.1:8000"}, "reserved port 8000"),
    ({"endpoint": "http://localhost:8000/v1"}, "reserved port 8000"),
    ({"backend": "transformers"}, "unknown decider.backend"),
    ({"endpoint": "not a url"}, "not an http(s) URL"),
])
def test_invalid_config_is_heuristic_only(tmp_path, monkeypatch, cfg, why):
    stub = StubEndpoint()
    d, row = _shadow(tmp_path, stub, monkeypatch, cfg)
    assert why in dm.parse_decider_config(cfg).error
    assert stub.calls == []  # never touches the endpoint (or :8000)
    assert row["decider_source"] == "heuristic" and d.engine == row["heuristic_engine"] == "strands"


def test_unparsable_config_is_heuristic_only(tmp_path, monkeypatch):
    fp = _write(tmp_path, "decider: shadow\n")
    (tmp_path / "config" / "decider.yaml").write_text("decider: [unclosed\n")
    stub = StubEndpoint()
    monkeypatch.setattr(dm, "_http_json", stub)
    d = run_decider_shadow_from_probes(CARD_O, "strands", flags_path=fp, wired_mb=1, wired_limit_mb=48 * GB)
    assert d is not None and stub.calls == []
    assert _rows(tmp_path)[-1]["decider_source"] == "heuristic"


# ---------------------------------------------------------------------------
# Config-only switching (no code change)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cfg,model,url", [
    (None, "vllm-sr/d3-flash", "http://127.0.0.1:8020/v1/systemone"),
    ({"model": "vllm-sr/d3-mini"}, "vllm-sr/d3-mini", "http://127.0.0.1:8020/v1/systemone"),
    ({"model": "vllm-sr/d3", "fallback_model": "vllm-sr/d3-flash"}, "vllm-sr/d3",
     "http://127.0.0.1:8020/v1/systemone"),
    ({"backend": "systemone", "endpoint": "http://127.0.0.1:9123", "model": "vllm-sr/d3-flash"},
     "vllm-sr/d3-flash", "http://127.0.0.1:9123/v1/systemone"),
    ({"backend": "openai_compatible", "endpoint": "http://127.0.0.1:8030/v1", "model": "my-router"},
     "my-router", "http://127.0.0.1:8030/v1/chat/completions"),
    ({"backend": "systemone", "endpoint": "https://router.example.internal", "model": "custom-d3"},
     "custom-d3", "https://router.example.internal/v1/systemone"),
])
def test_config_only_model_switch(tmp_path, monkeypatch, cfg, model, url):
    stub = StubEndpoint(served=[model])
    d, row = _shadow(tmp_path, stub, monkeypatch, cfg)
    assert [u for u, _ in stub.posts()] == [url]
    assert stub.posts()[0][1]["model"] == model
    assert row["decider_source"] == "model" and row["decider_model"] == model
    assert row["shadow_engine"] == d.engine == "hermes"  # argmax of stub probabilities
    assert row["applied_engine"] == "strands" and row["heuristic_engine"] == "strands"
    assert abs(sum(row["decider_probabilities"].values()) - 1.0) < 1e-6


def test_model_only_chooses_among_eligible_options(tmp_path, monkeypatch):
    # agy is not eligible (antigravity off); its mass is dropped and renormalized.
    stub = StubEndpoint(probs={"agy": 0.9, "antigravity": 0.9, "strands": 0.06, "hermes": 0.04})
    d, row = _shadow(tmp_path, stub, monkeypatch)
    assert d.engine == "strands"
    assert set(row["decider_probabilities"]) <= {"strands", "hermes"}
    assert stub.posts()[0][1]["options"] == ["strands", "hermes"]


def test_hard_rules_never_ask_the_model(tmp_path, monkeypatch):
    stub = StubEndpoint()
    d, row = _shadow(tmp_path, stub, monkeypatch, card={"id": "p-card", "data_class": "P"})
    assert d.engine == "hermes" and stub.calls == []
    assert row["decider_source"] == "heuristic"
    stub2 = StubEndpoint()
    d2, _ = _shadow(tmp_path / "ks", stub2, monkeypatch, flags="decider: shadow\nkill_switch: on\n")
    assert d2.engine == "hermes" and stub2.calls == []


def test_backend_heuristic_never_calls_a_model(tmp_path, monkeypatch):
    stub = StubEndpoint()
    d, row = _shadow(tmp_path, stub, monkeypatch, {"backend": "heuristic"})
    assert stub.calls == [] and row["decider_source"] == "heuristic" and d.engine == "strands"


# ---------------------------------------------------------------------------
# Headroom fallback: d3-flash -> d3-mini -> heuristic, never crash
# ---------------------------------------------------------------------------

def test_low_headroom_falls_back_to_d3_mini(tmp_path, monkeypatch):
    # 48 GB limit, 38 GB wired (Qwen3.6-35B): 10 GB free < 16.8 + 2 GB for flash, enough for mini.
    stub = StubEndpoint(served=[])
    d, row = _shadow(tmp_path, stub, monkeypatch, wired_mb=38 * GB)
    assert [b["model"] for _, b in stub.posts()] == ["vllm-sr/d3-mini"]
    assert row["decider_model"] == "vllm-sr/d3-mini" and row["decider_source"] == "model"
    assert any("vllm-sr/d3-flash: headroom" in n for n in row["decider_notes"])


def test_no_headroom_falls_back_to_heuristic(tmp_path, monkeypatch):
    # 8 GB free: enough for the local coders (83% < 85%), not for mini + 4 GB margin.
    stub = StubEndpoint(served=[])
    d, row = _shadow(tmp_path, stub, monkeypatch, {"headroom_margin_mb": 4096}, wired_mb=40 * GB)
    assert stub.posts() == []
    assert row["decider_source"] == "heuristic" and d.engine == row["heuristic_engine"] == "strands"
    assert any("no candidate model usable" in n for n in row["decider_notes"])


def test_served_model_skips_memory_gate(tmp_path, monkeypatch):
    # d3-flash already resident on the endpoint: its memory is already in wired_mb.
    stub = StubEndpoint(served=["vllm-sr/d3-flash"])
    _, row = _shadow(tmp_path, stub, monkeypatch, {"headroom_margin_mb": 4096}, wired_mb=40 * GB)
    assert row["decider_model"] == "vllm-sr/d3-flash"
    assert "vllm-sr/d3-flash: already served" in row["decider_notes"]


def test_low_headroom_for_local_coders_leaves_one_option(tmp_path, monkeypatch):
    # 47/48 GB wired: rule 7 drops hermes/strands, claude is the only option => model not asked.
    stub = StubEndpoint()
    d, row = _shadow(tmp_path, stub, monkeypatch, wired_mb=47 * GB)
    assert d.engine == "claude" and stub.calls == [] and row["decider_source"] == "heuristic"


def test_model_failure_falls_back_to_mini_then_heuristic(tmp_path, monkeypatch):
    stub = StubEndpoint(served=[], fail_models={"vllm-sr/d3-flash"})
    _, row = _shadow(tmp_path, stub, monkeypatch)
    assert [b["model"] for _, b in stub.posts()] == ["vllm-sr/d3-flash", "vllm-sr/d3-mini"]
    assert row["decider_model"] == "vllm-sr/d3-mini"
    stub2 = StubEndpoint(served=[], fail_models={"vllm-sr/d3-flash", "vllm-sr/d3-mini"})
    d2, row2 = _shadow(tmp_path / "b", stub2, monkeypatch)
    assert row2["decider_source"] == "heuristic" and d2.engine == "strands"


@pytest.mark.parametrize("probs", [{}, {"hermes": "x"}, {"hermes": -1}, {"nope": 1.0}, {"hermes": 0}])
def test_garbage_probabilities_fall_back(tmp_path, monkeypatch, probs):
    stub = StubEndpoint()
    stub.probs = probs
    d, row = _shadow(tmp_path, stub, monkeypatch, {"fallback_model": None})
    assert row["decider_source"] == "heuristic" and d.engine == "strands"


def test_unreachable_endpoint_and_unknown_headroom(tmp_path, monkeypatch):
    stub = StubEndpoint(unreachable=True)
    d, row = _shadow(tmp_path, stub, monkeypatch)
    assert row["decider_source"] == "heuristic" and d.engine == "strands"
    assert len(stub.calls) == 1  # only the /v1/models probe
    # vm_stat unreadable => headroom unknown => no local load
    cfg = dm.DeciderModelConfig()
    hr = headroom_from_probes(wired_mb=None, wired_limit_mb=48 * GB, context_length=0,
                              prompt_tokens=0, port_8001_busy=False)
    assert dm.plan_models(cfg, hr, served=[])[0] == []


def test_model_layer_exception_never_crashes(tmp_path, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("kaboom")
    monkeypatch.setattr(dm, "load_decider_config", boom)
    fp = _write(tmp_path, "decider: shadow\n")
    d = run_decider_shadow_from_probes(CARD_O, "strands", flags_path=fp, wired_mb=1, wired_limit_mb=48 * GB)
    assert d.engine == "strands"
    assert _rows(tmp_path)[-1]["decider_source"] == "heuristic"
    # model_shadow itself swallows errors from a hostile transport
    h = decide(CARD_O, flags={"engine": "strands"})
    ms = dm.model_shadow(dm.DeciderModelConfig(), h, headroom={"wired_mb": 1, "wired_limit_mb": 48 * GB},
                         transport=lambda *a: (_ for _ in ()).throw(MemoryError("oom")))
    assert ms.decision == h and ms.source == "heuristic"


def test_off_mode_never_touches_the_model(tmp_path, monkeypatch):
    stub = StubEndpoint()
    d, row = _shadow(tmp_path, stub, monkeypatch, flags="decider: off\n")
    assert d is None and row is None and stub.calls == []


def test_on_is_still_refused_with_model_config(tmp_path, monkeypatch):
    stub = StubEndpoint()
    monkeypatch.setattr(dm, "_http_json", stub)
    fp = _write(tmp_path, "decider: on\n", {"model": "vllm-sr/d3-mini"})
    with pytest.raises(ValueError, match="refused"):
        run_decider_shadow(CARD_O, "strands", flags_path=fp)
    with pytest.raises(ValueError, match="refused"):
        run_decider_shadow_from_probes(CARD_O, "strands", flags_path=fp, wired_mb=1, wired_limit_mb=48 * GB)
    assert stub.calls == [] and _rows(tmp_path) == []


def test_committed_flag_is_shadow_never_on():
    flags = yaml.safe_load((REPO / "config" / "factory-flags.yaml").read_text())
    assert str(flags["decider"]).lower() == "shadow"


# ---------------------------------------------------------------------------
# Serving helpers (no server is started)
# ---------------------------------------------------------------------------

def test_serve_command_vllm_metal_trust_remote_code_and_revision():
    cfg = dm.parse_decider_config({"decider": {"revision": "abc123"}})
    env, argv = dm.serve_command(cfg)
    assert env == {"VLLM_METAL_BACKEND": "mlx"}
    assert argv[:3] == ["vllm", "serve", "vllm-sr/d3-flash"]
    assert "--trust-remote-code" in argv and argv[argv.index("--revision") + 1] == "abc123"
    assert argv[argv.index("--port") + 1] == "8020" and "vllm-sr" not in argv[0]
    assert dm.hf_load_kwargs(cfg) == {"trust_remote_code": True, "revision": "abc123"}
    assert dm.hf_load_kwargs(dm.DeciderModelConfig(), "some/other") == {}
    with pytest.raises(ValueError):
        dm.serve_command(dm.parse_decider_config({"backend": "systemone"}))


def test_serve_cmd_cli_applies_headroom_chain(tmp_path, capsys):
    cfgp = tmp_path / "decider.yaml"
    cfgp.write_text(yaml.safe_dump({"decider": {"model": "vllm-sr/d3-flash"}}))

    def hr(wired):
        return lambda: headroom_from_probes(wired_mb=wired, wired_limit_mb=48 * GB, context_length=0,
                                            prompt_tokens=0, port_8001_busy=False)
    assert dm.main(["serve-cmd", "--config", str(cfgp)], headroom_probe=hr(10 * GB)) == 0
    assert "vllm serve vllm-sr/d3-flash" in capsys.readouterr().out
    assert dm.main(["serve-cmd", "--config", str(cfgp)], headroom_probe=hr(38 * GB)) == 0
    assert "vllm serve vllm-sr/d3-mini" in capsys.readouterr().out
    assert dm.main(["serve-cmd", "--config", str(cfgp)], headroom_probe=hr(47 * GB)) == dm.EXIT_NO_HEADROOM
    out = capsys.readouterr()
    assert out.out == "" and "heuristic" in out.err
    assert dm.main(["show", "--config", str(cfgp)]) == 0


# ---------------------------------------------------------------------------
# Real factory-job.sh hook against a stub System One server: routing unchanged
# ---------------------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    posts: list = []

    def log_message(self, *a):
        pass

    def _send(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send({"data": [{"id": "vllm-sr/d3-mini"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).posts.append((self.path, body))
        self._send({"options": [{"option": "hermes", "probability": 0.8},
                                {"option": "strands", "probability": 0.2}]})


_SHIM = """
import runpy, sys
from factory.runner import preflight_headroom as ph
def fake_headroom(card="", engine="", prompt_text="", **kw):
    return ph.headroom_from_probes(wired_mb=38 * 1024, wired_limit_mb=48 * 1024,
        context_length=131072, prompt_tokens=ph._estimate_prompt_tokens(prompt_text), port_8001_busy=False)
ph.headroom = fake_headroom
mod = sys.argv[2]
sys.argv = [mod] + sys.argv[3:]
runpy.run_module(mod, run_name="__main__", alter_sys=True)
"""


def _hook_line() -> str:
    lines = [l.strip() for l in JOB_SH.read_text().splitlines()
             if l.strip().startswith("$PY -m factory.runner.decider_shadow")]
    assert len(lines) == 1
    return lines[0]


def test_job_hook_model_pick_never_changes_engine(tmp_path):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    _Handler.posts = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        started = {}
        for mode in ("off", "shadow"):
            wt = tmp_path / mode
            (wt / "config").mkdir(parents=True)
            (wt / "config" / "factory-flags.yaml").write_text(f"decider: {mode}\nengine: strands\n")
            (wt / "config" / "decider.yaml").write_text(yaml.safe_dump({"decider": {
                "endpoint": f"http://127.0.0.1:{srv.server_address[1]}", "timeout_sec": 5}}))
            tasks = tmp_path / "tasks"
            tasks.mkdir(exist_ok=True)
            (tasks / "card-o.md").write_text("# card-o\nData class: O (code-only).\n")
            shim = tmp_path / "shim.py"
            shim.write_text(_SHIM)
            prompt = tmp_path / "p.prompt"
            prompt.write_text("x " * 100)
            py = tmp_path / "py.sh"
            py.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I -c "import sys; sys.path.insert(0, \'{REPO}\'); '
                          f'exec(open(\'{shim}\').read())" "$@"\n')
            py.chmod(0o755)
            script = (f'PY="{py}"; card=card-o; engine=strands; WT="{wt}"; T="{tasks}"; P="{prompt}"; '
                      f'R="{tmp_path}"\n' + _hook_line() + '\necho "ENGINE START engine=$engine"\n')
            res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                                 env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)})
            assert res.returncode == 0, res.stderr
            started[mode] = [l for l in res.stdout.splitlines() if l.startswith("ENGINE START")]
            rows = [json.loads(l) for l in (wt / "state" / "shadow-decisions.jsonl").read_text().splitlines()] \
                if (wt / "state" / "shadow-decisions.jsonl").exists() else []
            if mode == "off":
                assert rows == []
            else:
                (row,) = rows
                # flash does not fit next to Qwen (10 GB free), mini is served: the model picks hermes
                assert row["decider_source"] == "model" and row["decider_model"] == "vllm-sr/d3-mini"
                assert row["shadow_engine"] == "hermes" and row["applied_engine"] == "strands"
                assert "DECIDER SHADOW applied=strands shadow=hermes" in res.stdout
        assert started["off"] == started["shadow"] == ["ENGINE START engine=strands"]
        assert [p for p, _ in _Handler.posts] == ["/v1/systemone"]
    finally:
        srv.shutdown()
