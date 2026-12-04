"""Offline tests for engine-level registry integration (plan v3 step S1).

Verifies:
- Flag off: strands calls http://127.0.0.1:8000/v1 (unchanged) and the Hermes
  path / bench get DIRECT (http://localhost:8000/v1).
- Flag on: strands and the Hermes path resolve from the registry.  The
  registry entry uses a port and model that differ from DIRECT, so a test
  cannot pass by falling back to the default.
- Non-loopback endpoints are refused (kill switch, strands loopback guard,
  class P); registry errors surface instead of falling back.
- No hardcoded :8000 left outside registry/config defaults.
- ops/hermes/model-drift-check.sh exit codes.
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from factory.engine.base import Card
from factory.engine.hermes import HermesEngine, model_env
from factory.model import registry
from factory.model.registry import (
    DIRECT_ENDPOINT,
    NonLocalEndpointError,
    UnknownEndpointError,
)
from factory.s0 import killswitch

_REPO = Path(__file__).resolve().parent.parent
_SESSION = _REPO / "factory" / "engine" / "strands_session.py"
_DRIFT = _REPO / "ops" / "hermes" / "model-drift-check.sh"

REG_URL = "http://127.0.0.1:8123/v1"
REG_MODEL = "registry-test-model"
CLOUD_URL = "https://api.cloud.example.com/v1"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def ss():
    return _load(_SESSION, "strands_session_under_test")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in ("MODEL_ENDPOINT", "MODEL_ENDPOINT_NAME", "MODEL_BASE_URL",
                "MODEL_NAME", "STRANDS_BASE_URL", "STRANDS_MODEL",
                "FACTORY_DATA_CLASS"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def reg(tmp_path, monkeypatch):
    """Point the registry at temp flags/endpoints files; returns a configurer."""

    def configure(flag="on", default="local-alt", kill="off"):
        endpoints = {
            "local-alt": {"base_url": REG_URL, "model": REG_MODEL, "local": True},
            "cloud": {"base_url": CLOUD_URL, "model": "cloud-model", "local": False},
            "lan": {"base_url": "http://192.168.1.50:8000/v1", "model": "lan-model",
                    "local": True},
        }
        cfg = tmp_path / "model-endpoints.yaml"
        cfg.write_text(yaml.safe_dump({"MODEL_ENDPOINT": default, "endpoints": endpoints}))
        flags = tmp_path / "factory-flags.yaml"
        flags.write_text(yaml.safe_dump({"model_registry": flag, "kill_switch": kill}))
        caps = tmp_path / "cost-caps.yaml"
        caps.write_text(yaml.safe_dump({"kill_switch": "off"}))
        monkeypatch.setattr(registry, "CONFIG_PATH", str(cfg))
        monkeypatch.setattr(registry, "FLAGS_PATH", str(flags))
        monkeypatch.setattr(killswitch, "COST_CAPS", str(caps))

    return configure


# ---------------------------------------------------------------------------
# Flag off: unchanged direct endpoint
# ---------------------------------------------------------------------------

def test_flag_off_strands_unchanged(reg, ss):
    reg(flag="off")
    assert ss._model_url() == "http://127.0.0.1:8000/v1"


def test_flag_off_strands_overrides_still_work(reg, ss, monkeypatch):
    reg(flag="off")
    assert ss._model_url("http://127.0.0.1:8000/v1/") == "http://127.0.0.1:8000/v1/"
    monkeypatch.setenv("STRANDS_BASE_URL", "http://other-host:8000/v1")
    with pytest.raises(ValueError, match="127.0.0.1:8000"):
        ss._model_url()
    with pytest.raises(ValueError, match="127.0.0.1:8000"):
        ss._model_url("http://127.0.0.1:9999/v1")


def test_flag_off_hermes_gets_direct(reg):
    reg(flag="off")
    env = model_env()
    assert env["MODEL_BASE_URL"] == "http://localhost:8000/v1"
    assert env["MODEL_NAME"] == DIRECT_ENDPOINT.model
    assert "MODEL_ENDPOINT" not in env


def test_flag_off_bench_gets_direct(reg):
    reg(flag="off")
    bench = _load(_REPO / "bench" / "s0-slots.py", "s0slots_off")
    assert bench.URL == "http://localhost:8000/v1"
    from factory.model.served import default_model
    assert bench.MODEL == default_model()


# ---------------------------------------------------------------------------
# Flag on: resolved from the registry
# ---------------------------------------------------------------------------

def test_flag_on_strands_resolves_from_registry(reg, ss, monkeypatch):
    reg(flag="on")
    url = ss._model_url()
    assert url == REG_URL
    # Model id comes from the registry entry, without a network call.
    monkeypatch.setattr("urllib.request.urlopen",
                        lambda *a, **k: pytest.fail("network call"))
    assert ss._resolve_model_id(url) == REG_MODEL


def test_flag_on_strands_honours_loopback_override(reg, ss, monkeypatch):
    reg(flag="on")
    monkeypatch.setenv("STRANDS_BASE_URL", "http://localhost:9000/v1")
    assert ss._model_url() == "http://localhost:9000/v1"


def test_flag_on_strands_refuses_non_loopback_override(reg, ss, monkeypatch):
    reg(flag="on")
    monkeypatch.setenv("STRANDS_BASE_URL", "http://other-host:8000/v1")
    with pytest.raises(ValueError, match="loopback"):
        ss._model_url()


def test_flag_on_hermes_resolves_from_registry(reg):
    reg(flag="on")
    env = model_env()
    assert env["MODEL_BASE_URL"] == REG_URL
    assert env["MODEL_NAME"] == REG_MODEL
    assert env["MODEL_ENDPOINT"] == "local-alt"


def test_flag_on_hermes_run_exports_env_to_subprocess(reg, tmp_path, monkeypatch):
    reg(flag="on")
    monkeypatch.setenv("MODEL_NAME", "pre-existing")
    seen = {}

    def runner(cmd, workdir, cap):
        seen.update({k: os.environ.get(k) for k in ("MODEL_BASE_URL", "MODEL_NAME")})
        return subprocess.CompletedProcess(cmd, 0, stdout=b"ok", stderr=b"")

    HermesEngine(cmd=["true"], runner=runner).run(
        Card("c1", "T", "S", "/repo", "main"), str(tmp_path))
    assert seen == {"MODEL_BASE_URL": REG_URL, "MODEL_NAME": REG_MODEL}
    # Process env restored after the run.
    assert os.environ["MODEL_NAME"] == "pre-existing"
    assert "MODEL_BASE_URL" not in os.environ


def test_flag_on_bench_resolves_from_registry(reg):
    reg(flag="on")
    bench = _load(_REPO / "bench" / "s0-slots.py", "s0slots_on")
    assert bench.URL == REG_URL
    assert bench.MODEL == REG_MODEL


# ---------------------------------------------------------------------------
# Locality guards and error surfacing
# ---------------------------------------------------------------------------

def test_killswitch_cloud_endpoint_falls_back_to_direct(reg, ss):
    reg(flag="on", default="cloud", kill="on")
    assert ss._model_url() == "http://127.0.0.1:8000/v1"
    assert model_env()["MODEL_BASE_URL"] == DIRECT_ENDPOINT.base_url


def test_strands_refuses_non_loopback_registry_endpoint(reg, ss):
    """Kill switch off: strands still refuses a cloud/LAN registry entry."""
    reg(flag="on", default="cloud", kill="off")
    with pytest.raises(ValueError, match="not loopback"):
        ss._model_url()
    reg(flag="on", default="lan", kill="off")
    with pytest.raises(ValueError, match="not loopback"):
        ss._model_url()


def test_hermes_class_o_may_use_cloud_class_p_may_not(reg, tmp_path):
    reg(flag="on", default="cloud", kill="off")
    assert model_env("O")["MODEL_BASE_URL"] == CLOUD_URL
    with pytest.raises(NonLocalEndpointError, match="Class P"):
        model_env("P")
    runner = lambda cmd, wd, cap: pytest.fail("Hermes must not start")  # noqa: E731
    card = Card("c1", "T", "S", "/repo", "main", data_class="P")
    with pytest.raises(NonLocalEndpointError):
        HermesEngine(cmd=["true"], runner=runner).run(card, str(tmp_path))


def test_strands_class_p_refuses_non_local(reg, ss, monkeypatch):
    reg(flag="on", default="lan", kill="off")
    monkeypatch.setenv("FACTORY_DATA_CLASS", "P")
    with pytest.raises(ValueError, match="Class P"):
        ss._model_url()
    reg(flag="on", default="local-alt", kill="off")
    assert ss._model_url() == REG_URL


def test_registry_errors_surface(reg, ss, monkeypatch):
    reg(flag="on")
    monkeypatch.setenv("MODEL_ENDPOINT", "no-such-endpoint")
    with pytest.raises(UnknownEndpointError):
        ss._model_url()
    with pytest.raises(UnknownEndpointError):
        model_env()


def test_strands_dry_run_reports_registry_error(reg, tmp_path):
    """The CLI path surfaces a bad MODEL_ENDPOINT instead of using :8000."""
    pf = tmp_path / "p.txt"
    pf.write_text("x")
    env = dict(os.environ, MODEL_ENDPOINT="no-such-endpoint")
    # Subprocess reads the repo flags; only meaningful when the flag is on there.
    flags = yaml.safe_load((_REPO / "config" / "factory-flags.yaml").read_text())
    r = subprocess.run([sys.executable, str(_SESSION), str(tmp_path), str(pf), "--dry-run"],
                       capture_output=True, text=True, timeout=30, env=env)
    if str(flags.get("model_registry")).lower() in ("on", "true"):
        assert r.returncode == 1 and "no-such-endpoint" in r.stderr
    else:
        assert r.returncode == 0 and "model:    http://127.0.0.1:8000/v1" in r.stdout


# ---------------------------------------------------------------------------
# No hardcoded :8000 outside registry/config defaults
# ---------------------------------------------------------------------------

def test_no_hardcoded_8000_in_engine_paths():
    """Only factory/model/registry.py (DIRECT defaults) may carry a :8000 URL literal."""
    paths = [
        "factory/engine/strands_session.py",
        "factory/engine/hermes.py",
        "factory/engine/strands_engine.py",
        "factory/model/cli.py",
        "factory/breaker/router.py",
        "bench/s0-slots.py",
    ]
    offenders = []
    for rel in paths:
        for n, line in enumerate((_REPO / rel).read_text().splitlines(), 1):
            if re.search(r"[\"']https?://(127\.0\.0\.1|localhost):8000", line):
                offenders.append(f"{rel}:{n}: {line.strip()}")
    assert not offenders, "hardcoded :8000 outside registry:\n" + "\n".join(offenders)


# ---------------------------------------------------------------------------
# ops/hermes/model-drift-check.sh
# ---------------------------------------------------------------------------

def _drift(tmp_path, hermes_cfg: str | None):
    env = dict(os.environ, FACTORY_PYTHON=sys.executable)
    args = ["bash", str(_DRIFT)]
    if hermes_cfg is not None:
        args.append(hermes_cfg)
    return subprocess.run(args, capture_output=True, text=True, timeout=60,
                          env=env, cwd=str(tmp_path))


def _repo_flag_off() -> bool:
    flags = yaml.safe_load((_REPO / "config" / "factory-flags.yaml").read_text())
    return str(flags.get("model_registry")).lower() in ("off", "false")


@pytest.mark.skipif(not _repo_flag_off(), reason="expects committed default model_registry: off")
def test_drift_check_ok_and_drift(tmp_path):
    ok = tmp_path / "ok.yaml"
    ok.write_text(yaml.safe_dump({"model": {"base_url": "http://127.0.0.1:8000/v1"}}))
    r = _drift(tmp_path, str(ok))
    assert r.returncode == 0, r.stderr
    assert "OK" in r.stdout

    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({"model": {"base_url": "http://127.0.0.1:9999/v1"}}))
    r = _drift(tmp_path, str(bad))
    assert r.returncode == 2
    assert "DRIFT" in r.stderr


def test_drift_check_missing_config_and_python(tmp_path):
    r = _drift(tmp_path, str(tmp_path / "missing.yaml"))
    assert r.returncode == 1
    env = dict(os.environ, FACTORY_PYTHON=str(tmp_path / "no-python"))
    ok = tmp_path / "ok.yaml"
    ok.write_text("model: {base_url: x}\n")
    r = subprocess.run(["bash", str(_DRIFT), str(ok)], capture_output=True, text=True,
                       timeout=30, env=env)
    assert r.returncode == 1
    assert "python" in r.stderr.lower()
