"""Managed adapter contract tests 1–7 (factory-47a-s9; ADR-F01 §3).

Every test runs in the normal suite with fakes only: no network (sockets are
blocked), no vendor SDK, no real credentials.  A real adapter must pass the
same tests, with vendor calls faked, before the maintainer is asked to approve it.

1. Shape — adapters satisfy their interface; payloads match the model
   endpoint / ``CellRuntime`` schemas.
2. Default off — the committed config refuses every provider, and the loader
   (the vendor import) is never called.
3. Kill switch wins — refused under any kill trigger even with all flags on;
   runtime teardown is refused too.
4. Class P (or an unknown data class) never uses an adapter.
5. ``cloud_cell`` must be ``approved`` or ``on``.
6. ``paid_paths.managed_adapters`` must be ``on``.
7. One flag selects one provider, and turning it ``off`` revokes a loaded
   adapter on its next call (teardown stays allowed).
"""
from __future__ import annotations

import socket
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from factory.adapters import (
    ADAPTER_FLAGS,
    PROVIDERS,
    AdapterRefusedError,
    ManagedModelAdapter,
    ManagedRuntimeAdapter,
    check_adapter_enabled,
    get_adapter_flag,
    get_managed_adapters_paid_path,
    load_model_adapter,
    load_runtime_adapter,
)
from factory.adapters.fakes import FakeManagedModelAdapter, FakeManagedRuntimeAdapter
from factory.cell.runtime import validate_runtime_result, validate_slot_account

ROOT = Path(__file__).resolve().parents[2]
KINDS = ("model", "runtime")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("managed adapter contract test opened a network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


class Cfg:
    """Temp flags/caps/kill files; defaults are 'everything on' for one provider."""

    def __init__(self, tmp_path: Path, provider: str = "bedrock") -> None:
        self.flags_path = tmp_path / "factory-flags.yaml"
        self.caps_path = tmp_path / "cost-caps.yaml"
        self.kill_file = tmp_path / "KILL"
        self.flags = {"version": 1, "kill_switch": "off", "cloud_cell": "approved",
                      f"adapter_{provider}": "on"}
        self.caps = {"version": 1, "kill_switch": "off",
                     "paid_paths": {"cloud_cell": "off", "managed_adapters": "on"}}
        self.write()

    def write(self) -> "Cfg":
        self.flags_path.write_text(yaml.safe_dump(self.flags))
        self.caps_path.write_text(yaml.safe_dump(self.caps))
        return self

    def kw(self) -> dict:
        return {"flags_path": str(self.flags_path), "caps_path": str(self.caps_path),
                "kill_file": str(self.kill_file)}


class Loader:
    def __init__(self, kind: str, provider: str) -> None:
        self.kind, self.provider, self.called = kind, provider, 0

    def __call__(self):
        self.called += 1
        if self.kind == "model":
            return FakeManagedModelAdapter(self.provider)
        return FakeManagedRuntimeAdapter(self.provider)


def _load(kind, provider, loader, data_class="O", **kw):
    fn = load_model_adapter if kind == "model" else load_runtime_adapter
    return fn(provider, loader, data_class, **kw)


def _assert_refused_load(kind, provider, cfg, data_class="O", match=None):
    loader = Loader(kind, provider)
    with pytest.raises(AdapterRefusedError, match=match):
        _load(kind, provider, loader, data_class=data_class, **cfg.kw())
    assert loader.called == 0, "loader (vendor import) ran while refused"


def _use(kind, adapter):
    """Exercise the gated, cost-bearing entry points of a loaded adapter."""
    if kind == "model":
        return adapter.chat([{"role": "user", "content": "ping"}])
    return adapter.start()


def _is_refused(kind, adapter) -> bool:
    if kind == "model":
        try:
            _use(kind, adapter)
        except AdapterRefusedError:
            return True
        return False
    res = adapter.start()
    return res.success is False and res.status == "refused"


# 1 — shape -----------------------------------------------------------------

@pytest.mark.parametrize("provider", PROVIDERS)
def test_1_model_adapter_shape(tmp_path, provider):
    cfg = Cfg(tmp_path, provider)
    raw = FakeManagedModelAdapter(provider)
    assert isinstance(raw, ManagedModelAdapter)
    adapter = _load("model", provider, Loader("model", provider), **cfg.kw())

    ep = adapter.endpoint()
    assert ep.local is False and ep.base_url and ep.model
    assert ep.model in adapter.models()
    resp = adapter.chat([{"role": "user", "content": "ping"}], max_tokens=16)
    assert resp["choices"][0]["message"]["content"].strip()
    chunks = list(adapter.chat_stream([{"role": "user", "content": "ping"}]))
    assert chunks and all("delta" in c["choices"][0] for c in chunks)
    assert "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks).strip()


@pytest.mark.parametrize("provider", PROVIDERS)
def test_1_runtime_adapter_shape(tmp_path, provider):
    cfg = Cfg(tmp_path, provider)
    assert isinstance(FakeManagedRuntimeAdapter(provider), ManagedRuntimeAdapter)
    rt = _load("runtime", provider, Loader("runtime", provider), **cfg.kw())
    for res in (rt.start(), rt.scale_to(2), rt.scale_to(99), rt.scale_to_zero(), rt.stop()):
        assert validate_runtime_result(res) == []
    assert validate_slot_account(rt.get_slot_account()) == []
    assert rt.scale_to(0).status == "refused"


def test_1_gate_rejects_local_endpoint(tmp_path):
    class LocalLying(FakeManagedModelAdapter):
        def endpoint(self):
            ep = super().endpoint()
            return type(ep)(**{**ep.__dict__, "local": True})

    cfg = Cfg(tmp_path, "bedrock")
    adapter = load_model_adapter("bedrock", lambda: LocalLying("bedrock"), "O", **cfg.kw())
    with pytest.raises(AdapterRefusedError, match="local=False"):
        adapter.endpoint()


def test_1_loader_must_return_interface(tmp_path):
    cfg = Cfg(tmp_path, "bedrock")
    with pytest.raises(TypeError):
        load_model_adapter("bedrock", lambda: object(), "O", **cfg.kw())
    with pytest.raises(ValueError):
        load_runtime_adapter("bedrock", lambda: FakeManagedRuntimeAdapter("vertex"), "O",
                             **cfg.kw())


# 2 — default off -------------------------------------------------------------

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("provider", PROVIDERS)
def test_2_committed_config_refuses(tmp_path, kind, provider):
    flags = ROOT / "config" / "factory-flags.yaml"
    caps = ROOT / "config" / "cost-caps.yaml"
    loader = Loader(kind, provider)
    with pytest.raises(AdapterRefusedError):
        _load(kind, provider, loader, flags_path=str(flags), caps_path=str(caps),
              kill_file=str(tmp_path / "no-kill"))
    assert loader.called == 0
    assert get_adapter_flag(provider, str(flags)) == "off"
    assert get_managed_adapters_paid_path(str(caps)) == "off"


def test_2_adapter_flags_are_placeholders_not_keys():
    """The flags must stay comments until 47b: no key, so they read off."""
    data = yaml.safe_load((ROOT / "config" / "factory-flags.yaml").read_text())
    for flag in ADAPTER_FLAGS:
        assert flag not in data
    text = (ROOT / "config" / "factory-flags.yaml").read_text()
    for flag in ADAPTER_FLAGS:
        assert f"# {flag}: off" in text


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("value", ["off", "yes", "ON!", "", "approved", True, False, None])
def test_2_only_explicit_on_enables(tmp_path, kind, value):
    cfg = Cfg(tmp_path, "vertex")
    cfg.flags["adapter_vertex"] = value
    cfg.write()
    # YAML True normalises to "on"; that is the one allowed spelling besides "on".
    if value is True:
        assert check_adapter_enabled("vertex", "O", **cfg.kw())[0]
    else:
        _assert_refused_load(kind, "vertex", cfg, match="adapter_vertex=off")


@pytest.mark.parametrize("kind", KINDS)
def test_2_missing_or_corrupt_config_refuses(tmp_path, kind):
    cfg = Cfg(tmp_path, "azure")
    cfg.flags_path.unlink()
    _assert_refused_load(kind, "azure", cfg)
    cfg.write()
    cfg.caps_path.write_text("::: not yaml [")
    _assert_refused_load(kind, "azure", cfg)


def test_2_unknown_provider_refused(tmp_path):
    cfg = Cfg(tmp_path, "bedrock")
    assert check_adapter_enabled("openai", "O", **cfg.kw()) == (False, "unknown provider 'openai'")


# 3 — kill switch wins ------------------------------------------------------

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("trigger", ["file", "flags", "caps"])
def test_3_kill_switch_refuses_load(tmp_path, kind, trigger):
    cfg = Cfg(tmp_path, "bedrock")
    if trigger == "file":
        cfg.kill_file.write_text("")
    elif trigger == "flags":
        cfg.flags["kill_switch"] = "on"
    else:
        cfg.caps["kill_switch"] = "on"
    cfg.write()
    _assert_refused_load(kind, "bedrock", cfg, match="kill_switch")


@pytest.mark.parametrize("kind", KINDS)
def test_3_kill_switch_refuses_loaded_adapter(tmp_path, kind):
    cfg = Cfg(tmp_path, "bedrock")
    adapter = _load(kind, "bedrock", Loader(kind, "bedrock"), **cfg.kw())
    cfg.kill_file.write_text("")
    assert _is_refused(kind, adapter)
    if kind == "runtime":
        for res in (adapter.stop(), adapter.scale_to_zero(), adapter.scale_to(1)):
            assert res.status == "refused" and "kill_switch" in res.reason
        assert adapter._delegate.calls == []
    else:
        for call in (adapter.models, adapter.endpoint,
                     lambda: adapter.chat_stream([{"role": "user", "content": "x"}])):
            with pytest.raises(AdapterRefusedError):
                call()
        assert adapter._delegate.calls == []


# 4 — class P ---------------------------------------------------------------

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("data_class", ["P", "p", "class-P", "class_p"])
def test_4_class_p_refused(tmp_path, kind, data_class):
    cfg = Cfg(tmp_path, "azure")
    _assert_refused_load(kind, "azure", cfg, data_class=data_class, match="class P")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("data_class", [None, "", "  "])
def test_4_unknown_data_class_refused(tmp_path, kind, data_class):
    cfg = Cfg(tmp_path, "azure")
    _assert_refused_load(kind, "azure", cfg, data_class=data_class, match="data_class")


# 5 — cloud_cell ------------------------------------------------------------

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("value", ["off", None, "maybe"])
def test_5_cloud_cell_must_be_approved(tmp_path, kind, value):
    cfg = Cfg(tmp_path, "vertex")
    cfg.flags["cloud_cell"] = value
    cfg.write()
    _assert_refused_load(kind, "vertex", cfg, match="cloud_cell")


@pytest.mark.parametrize("value", ["approved", "on"])
def test_5_cloud_cell_approved_or_on_passes_this_gate(tmp_path, value):
    cfg = Cfg(tmp_path, "vertex")
    cfg.flags["cloud_cell"] = value
    cfg.write()
    assert check_adapter_enabled("vertex", "O", **cfg.kw()) == (True, "")


# 6 — paid_paths.managed_adapters -------------------------------------------

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("paid", [{"managed_adapters": "off"}, {}, None, "on"])
def test_6_managed_adapters_paid_path_must_be_on(tmp_path, kind, paid):
    cfg = Cfg(tmp_path, "bedrock")
    cfg.caps["paid_paths"] = paid
    cfg.write()
    _assert_refused_load(kind, "bedrock", cfg, match="managed_adapters")


# 7 — one flag, one provider; live revocation -------------------------------

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("enabled", PROVIDERS)
def test_7_flag_selects_only_its_provider(tmp_path, kind, enabled):
    cfg = Cfg(tmp_path, enabled)
    for provider in PROVIDERS:
        if provider == enabled:
            assert _load(kind, provider, Loader(kind, provider), **cfg.kw())
        else:
            _assert_refused_load(kind, provider, cfg, match=f"adapter_{provider}=off")


@pytest.mark.parametrize("kind", KINDS)
def test_7_flag_off_revokes_loaded_adapter_but_not_teardown(tmp_path, kind):
    cfg = Cfg(tmp_path, "azure")
    adapter = _load(kind, "azure", Loader(kind, "azure"), **cfg.kw())
    assert not _is_refused(kind, adapter)
    cfg.flags["adapter_azure"] = "off"
    cfg.write()
    assert _is_refused(kind, adapter)
    if kind == "runtime":
        assert adapter.scale_to(1).status == "refused"
        assert adapter.scale_to_zero().success is True
        assert adapter.stop().success is True


# Harness invariants ----------------------------------------------------------

def test_importing_adapters_loads_no_vendor_sdk():
    code = (
        "import sys, factory.adapters, factory.adapters.fakes\n"
        "bad = [m for m in sys.modules if m.split('.')[0] in "
        "('boto3','botocore','google','azure','vertexai','anthropic','openai')]\n"
        "print(','.join(bad))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True,
                         text=True, check=True)
    assert out.stdout.strip() == ""


def test_adapter_docs_link_adr_f01():
    doc = (ROOT / "docs" / "design" / "managed-adapters.md").read_text()
    assert "ADR-F01-portable-first-cloud.md" in doc
    for flag in ADAPTER_FLAGS:
        assert f"`{flag}`" in doc
