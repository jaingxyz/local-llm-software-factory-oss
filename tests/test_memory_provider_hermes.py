"""Tests for the garvis Hermes MemoryProvider plugin (S6/M4).

The plugin (ops/hermes/memory-provider/__init__.py) subclasses the Hermes ABC
``agent.memory_provider.MemoryProvider``. When the local Hermes checkout
exists (~/.hermes/hermes-agent) its real ``agent/memory_provider.py`` is
loaded (stdlib-only file); otherwise a minimal stub with the same abstract
methods is used. Only tmp_path KB trees are used; $0.
"""
from __future__ import annotations

import abc
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO / "ops" / "hermes" / "memory-provider"
HERMES_ABC = Path.home() / ".hermes" / "hermes-agent" / "agent" / "memory_provider.py"


def _stub_abc_module() -> types.ModuleType:
    mod = types.ModuleType("agent.memory_provider")

    class MemoryProvider(abc.ABC):
        @property
        @abc.abstractmethod
        def name(self): ...

        @abc.abstractmethod
        def is_available(self): ...

        @abc.abstractmethod
        def initialize(self, session_id, **kwargs): ...

        @abc.abstractmethod
        def get_tool_schemas(self): ...

    class RecallStatus:
        def __init__(self, provider_label, count, glyph="🧠"):
            self.provider_label, self.count, self.glyph = provider_label, count, glyph

    mod.MemoryProvider = MemoryProvider
    mod.RecallStatus = RecallStatus
    return mod


def _load_abc_module(real: bool, monkeypatch) -> types.ModuleType:
    if not real:
        mod = _stub_abc_module()
        monkeypatch.setitem(sys.modules, "agent.memory_provider", mod)
        return mod
    spec = importlib.util.spec_from_file_location("agent.memory_provider", HERMES_ABC)
    mod = importlib.util.module_from_spec(spec)
    # registered before exec: @dataclass looks the module up in sys.modules
    monkeypatch.setitem(sys.modules, "agent.memory_provider", mod)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(params=["real", "stub"])
def plugin(request, monkeypatch):
    real = request.param == "real"
    if real and not HERMES_ABC.exists():
        pytest.skip("local Hermes checkout not present")
    agent_pkg = types.ModuleType("agent")
    agent_pkg.__path__ = []
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    abc_mod = _load_abc_module(real, monkeypatch)
    agent_pkg.memory_provider = abc_mod
    spec = importlib.util.spec_from_file_location(
        "garvis_hermes_plugin", PLUGIN_DIR / "__init__.py",
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "garvis_hermes_plugin", mod)
    spec.loader.exec_module(mod)
    mod._abc = abc_mod
    return mod


def _make_kb(tmp_path: Path) -> Path:
    root = tmp_path / "kb"
    for t in ("policy", "preference", "fact", "episodic", "trace"):
        (root / t).mkdir(parents=True)
    (root / "preference" / "theme.md").write_text("dark mode")
    (root / "preference" / "lang.md").write_text("python")
    (root / "fact" / "version.md").write_text("v2.1.0")
    return root


def _flags(tmp_path: Path, mode: str = "kb", kb_mcp: str = "on") -> Path:
    p = tmp_path / "factory-flags.yaml"
    p.write_text(f"memory_provider: {mode}\nkb_mcp: {kb_mcp}\npersonal_memory: readonly\n")
    return p


def _hermes_home(tmp_path: Path, provider: str = "garvis") -> Path:
    if provider is not None:
        (tmp_path / "config.yaml").write_text(f"memory:\n  provider: {provider}\n")
    return tmp_path


def _provider(plugin, tmp_path, **flag_kw):
    root = _make_kb(tmp_path)
    flags = _flags(tmp_path, **flag_kw)
    home = _hermes_home(tmp_path)
    return root, plugin.GarvisMemoryProvider(kb_root=str(root), flags_path=str(flags), hermes_home=str(home))


def _started(plugin, tmp_path, session_id="s1", **kw):
    root, p = _provider(plugin, tmp_path)
    assert p.is_available()
    p.initialize(session_id, platform="cli", **kw)
    return root, p


# -- ABC conformance / registration -------------------------------------------


def test_subclasses_hermes_abc_and_is_concrete(plugin, tmp_path):
    _, p = _provider(plugin, tmp_path)
    assert isinstance(p, plugin._abc.MemoryProvider)
    assert p.name == "garvis"


def test_register_calls_register_memory_provider(plugin):
    got = []
    ctx = types.SimpleNamespace(register_memory_provider=got.append)
    plugin.register(ctx)
    assert len(got) == 1 and isinstance(got[0], plugin.GarvisMemoryProvider)


def test_plugin_yaml_name_matches_provider_name(plugin):
    text = (PLUGIN_DIR / "plugin.yaml").read_text()
    assert "name: garvis" in text


def test_config_patch_targets_hermes_memory_provider_key():
    import yaml
    cfg = yaml.safe_load((PLUGIN_DIR / "config_patch.yaml").read_text())
    assert cfg == {"memory": {"provider": "garvis"}}


def test_tool_schemas_expose_card_tools(plugin, tmp_path):
    _, p = _provider(plugin, tmp_path)
    names = [s["name"] for s in p.get_tool_schemas()]
    assert names == ["get_preferences", "recall", "remember", "supersede"]
    for s in p.get_tool_schemas():
        assert s["parameters"]["type"] == "object"


# -- availability ---------------------------------------------------------------


def test_builtin_flag_leaves_plugin_available(plugin, tmp_path):
    """A `memory_provider: builtin` factory flag leaves the plugin available."""
    _, p = _provider(plugin, tmp_path, mode="builtin")
    assert p.is_available() is True


@pytest.mark.parametrize("legacy", ["garvis", "kb", None])
def test_legacy_flag_or_missing_flags_file_leaves_plugin_available(plugin, tmp_path, legacy):
    """Legacy garvis/kb flags and a missing flags file leave the plugin available."""
    root = _make_kb(tmp_path)
    if legacy is None:
        flags = tmp_path / "factory-flags.yaml"  # absent
        assert not flags.exists()
    else:
        flags = _flags(tmp_path, mode=legacy)
    home = _hermes_home(tmp_path)
    p = plugin.GarvisMemoryProvider(kb_root=str(root), flags_path=str(flags), hermes_home=str(home))
    assert p.is_available() is True


def test_unavailable_when_kb_root_missing(plugin, tmp_path):
    flags = _flags(tmp_path)
    home = _hermes_home(tmp_path)
    p = plugin.GarvisMemoryProvider(kb_root=str(tmp_path / "nope"), flags_path=str(flags), hermes_home=str(home))
    assert p.is_available() is False
    assert "does not exist" in p.unavailable_reason()


def test_unavailable_when_hermes_provider_not_garvis(plugin, tmp_path):
    flags = _flags(tmp_path)
    home = _hermes_home(tmp_path, provider="builtin")
    p = plugin.GarvisMemoryProvider(kb_root=str(_make_kb(tmp_path)), flags_path=str(flags), hermes_home=str(home))
    assert p.is_available() is False
    assert "not garvis" in p.unavailable_reason()


def test_unavailable_when_hermes_provider_unset(plugin, tmp_path):
    flags = _flags(tmp_path)
    home = _hermes_home(tmp_path, provider=None)
    p = plugin.GarvisMemoryProvider(kb_root=str(_make_kb(tmp_path)), flags_path=str(flags), hermes_home=str(home))
    assert p.is_available() is False
    assert "unset" in p.unavailable_reason()


def test_off_switch_disables_plugin(plugin, tmp_path, monkeypatch):
    monkeypatch.setenv("GARVIS_MEMORY_DISABLED", "1")
    _, p = _provider(plugin, tmp_path)
    assert p.is_available() is False
    assert "GARVIS_MEMORY_DISABLED" in p.unavailable_reason()


def test_off_switch_unset_changes_nothing(plugin, tmp_path, monkeypatch):
    monkeypatch.delenv("GARVIS_MEMORY_DISABLED", raising=False)
    _, p = _provider(plugin, tmp_path)
    assert p.is_available() is True
    assert p.unavailable_reason() == ""


def test_unavailable_when_factory_import_fails(plugin, tmp_path, monkeypatch):
    root = _make_kb(tmp_path)
    flags = _flags(tmp_path)
    home = _hermes_home(tmp_path)
    monkeypatch.setitem(sys.modules, "factory", None)
    monkeypatch.setitem(sys.modules, "factory.memory", None)
    monkeypatch.setitem(sys.modules, "factory.memory.provider", None)
    p = plugin.GarvisMemoryProvider(kb_root=str(root), flags_path=str(flags), hermes_home=str(home))
    assert p.is_available() is False
    assert "factory unavailable" in p.unavailable_reason()


# -- preferences: new / resumed / forked sessions --------------------------------


def test_new_session_preferences_in_system_prompt(plugin, tmp_path):
    _, p = _started(plugin, tmp_path)
    block = p.system_prompt_block()
    assert "## User Preferences" in block
    assert "dark mode" in block and "python" in block


def test_preferences_pushed_once_per_session(plugin, tmp_path, monkeypatch):
    _, p = _started(plugin, tmp_path)
    core = p._core
    calls = []
    real = core.get_preferences
    monkeypatch.setattr(core, "get_preferences", lambda: calls.append(1) or real())
    for i in range(5):
        p.system_prompt_block()
        p.prefetch(f"dark {i}")
    assert calls == []


def test_system_prompt_block_byte_stable_within_session(plugin, tmp_path):
    root, p = _started(plugin, tmp_path)
    first = p.system_prompt_block()
    (root / "preference" / "theme.md").write_text("light mode")
    (root / "preference" / "new.md").write_text("tabs not spaces")
    for _ in range(5):
        p.prefetch("anything")
        assert p.system_prompt_block().encode() == first.encode()


@pytest.mark.parametrize("kind", ["resume", "fork", "new"])
def test_session_switch_repushes_preferences(plugin, tmp_path, kind):
    root, p = _started(plugin, tmp_path, session_id="s1")
    assert "dark mode" in p.system_prompt_block()
    (root / "preference" / "theme.md").write_text("light mode")
    kw = {"parent_session_id": "s1"} if kind == "fork" else {}
    p.on_session_switch("s2", reset=(kind == "new"), **kw)
    block = p.system_prompt_block()
    assert "light mode" in block and "dark mode" not in block
    # and frozen again for the new session
    (root / "preference" / "theme.md").write_text("solarized")
    assert p.system_prompt_block() == block


def test_rewound_same_session_keeps_prefix(plugin, tmp_path):
    root, p = _started(plugin, tmp_path, session_id="s1")
    before = p.system_prompt_block()
    (root / "preference" / "theme.md").write_text("light mode")
    p.on_session_switch("s1", rewound=True)
    assert p.system_prompt_block() == before


def test_fresh_process_resume_sees_preferences(plugin, tmp_path):
    """A resumed session in a new process goes through initialize() again."""
    root, p1 = _started(plugin, tmp_path, session_id="s1")
    (root / "preference" / "theme.md").write_text("light mode")
    p2 = plugin.GarvisMemoryProvider(kb_root=str(root), flags_path=str(tmp_path / "factory-flags.yaml"), hermes_home=str(tmp_path))
    assert p2.is_available()
    p2.initialize("s1", hermes_home=str(tmp_path), platform="cli", parent_session_id="s0")
    assert "light mode" in p2.system_prompt_block()


# -- recall per turn --------------------------------------------------------------


def test_prefetch_recalls_each_turn(plugin, tmp_path, monkeypatch):
    root, p = _started(plugin, tmp_path)
    queries = []
    real = p._core.on_turn
    monkeypatch.setattr(p._core, "on_turn", lambda **kw: queries.append(kw["query"]) or real(**kw))
    t1 = p.prefetch("dark")
    t2 = p.prefetch("v2.1")
    t3 = p.prefetch("no-such-thing")
    assert queries == ["dark", "v2.1", "no-such-thing"]
    assert "[preference/theme] dark mode" in t1
    assert "[fact/version] v2.1.0" in t2 and "dark mode" not in t2
    assert t3 == ""
    assert p.recall_status() is None


def test_prefetch_status_and_new_entries(plugin, tmp_path):
    root, p = _started(plugin, tmp_path)
    (root / "fact" / "cluster.md").write_text("kubernetes 1.30")
    out = p.prefetch("kubernetes")
    assert "[fact/cluster] kubernetes 1.30" in out
    status = p.recall_status()
    assert status.count == 1 and status.provider_label == "garvis"


def test_prefetch_empty_query_skips(plugin, tmp_path):
    _, p = _started(plugin, tmp_path)
    assert p.prefetch("   ") == ""


# -- tools ------------------------------------------------------------------------


def test_tool_get_preferences_and_recall(plugin, tmp_path):
    _, p = _started(plugin, tmp_path)
    prefs = json.loads(p.handle_tool_call("get_preferences", {}))["preferences"]
    assert sorted(x["filename"] for x in prefs) == ["lang", "theme"]
    hits = json.loads(p.handle_tool_call("recall", {"query": "dark"}))["entries"]
    assert [h["filename"] for h in hits] == ["theme"]
    facts = json.loads(p.handle_tool_call("recall", {"memory_type": "fact"}))["entries"]
    assert [h["filename"] for h in facts] == ["version"]


def test_tool_remember_requires_confirmation(plugin, tmp_path):
    root, p = _started(plugin, tmp_path)
    args = {"memory_type": "fact", "filename": "editor", "content": "uses vim"}
    out = json.loads(p.handle_tool_call("remember", args))
    assert out["status"] == "confirmation_required"
    assert out["proposal"]["filename"] == "editor"
    assert not (root / "fact" / "editor.md").exists()
    out = json.loads(p.handle_tool_call("remember", {**args, "confirmed": True}))
    assert "error" not in out, out
    assert (root / "fact" / "editor.md").exists()
    assert "uses vim" in (root / "fact" / "editor.md").read_text()


def test_tool_supersede_requires_confirmation(plugin, tmp_path):
    root, p = _started(plugin, tmp_path)
    args = {"memory_type": "preference", "filename": "theme", "content": "light mode"}
    assert json.loads(p.handle_tool_call("supersede", args))["status"] == "confirmation_required"
    out = json.loads(p.handle_tool_call("supersede", {**args, "confirmed": True}))
    assert "error" not in out, out
    hits = json.loads(p.handle_tool_call("recall", {"memory_type": "preference", "query": "light"}))
    assert [h["content"].strip() for h in hits["entries"]] == ["light mode"]
    assert not json.loads(p.handle_tool_call("recall", {"memory_type": "preference", "query": "dark"}))["entries"]
    # frozen session prefix is unchanged by the write
    assert "dark mode" in p.system_prompt_block()


@pytest.mark.parametrize("ctx", ["cron", "subagent", "flush"])
def test_tool_writes_refused_in_non_primary_context(plugin, tmp_path, ctx):
    root, p = _started(plugin, tmp_path, agent_context=ctx)
    out = json.loads(p.handle_tool_call(
        "remember", {"memory_type": "fact", "filename": "x", "content": "y", "confirmed": True}))
    assert "non-primary" in out["error"]
    assert not (root / "fact" / "x.md").exists()


def test_tool_errors_are_json(plugin, tmp_path):
    _, p = _started(plugin, tmp_path)
    out = json.loads(p.handle_tool_call(
        "remember", {"memory_type": "bogus", "filename": "x", "content": "y", "confirmed": True}))
    assert "error" in out
    out = json.loads(p.handle_tool_call("unknown_tool", {}))
    assert "NotImplementedError" in out["error"]


# -- ABC conformance: overrides keep the ABC signatures ------------------------

def test_overrides_match_abc_signatures(plugin, tmp_path):
    """Every hook the plugin overrides must keep the ABC's parameter names/kinds,
    so Hermes's memory_manager can call it the same way it calls the base."""
    import inspect
    base = plugin._abc.MemoryProvider
    cls = plugin.GarvisMemoryProvider
    checked = 0
    for name, member in vars(cls).items():
        if name.startswith("_") or not callable(member) or not hasattr(base, name):
            continue
        want = [(p.name, p.kind) for p in inspect.signature(getattr(base, name)).parameters.values()]
        got = [(p.name, p.kind) for p in inspect.signature(member).parameters.values()]
        assert got == want, f"{name}: {got} != ABC {want}"
        checked += 1
    assert checked >= 1


def test_abc_default_hooks_are_inherited_not_overridden(plugin):
    """Non-abstract ABC hooks (sync_turn, shutdown, ...) are inherited, not stubbed."""
    if not hasattr(plugin._abc.MemoryProvider, "sync_turn"):
        pytest.skip("stub ABC has no default hooks")
    for name in ("sync_turn", "queue_prefetch", "shutdown", "on_session_end"):
        if hasattr(plugin._abc.MemoryProvider, name):
            assert name not in vars(plugin.GarvisMemoryProvider), name


# -- on_memory_write returns the mirror result (Hermes ignores it) --------------

def test_on_memory_write_returns_dict(plugin, tmp_path):
    """on_memory_write returns a dict (the mirror result) so callers can inspect it."""
    root, p = _started(plugin, tmp_path)
    result = p.on_memory_write("add", "memory", "test content", {"write_origin": "test"})
    assert isinstance(result, dict)
    assert "status" in result


def test_on_memory_write_ignores_errors(plugin, tmp_path):
    """A failing mirror must not break Hermes's own write."""
    root, p = _started(plugin, tmp_path)
    # Force the core to be unavailable by pointing to a bad flags path
    bad_flags = tmp_path / "bad-flags.yaml"
    bad_flags.write_text("memory_provider: builtin\n")
    p._flags_path = str(bad_flags)
    # This should not raise; returns a dict with status: error
    result = p.on_memory_write("add", "memory", "test content", {})
    assert isinstance(result, dict)
    assert result.get("status") == "error"
