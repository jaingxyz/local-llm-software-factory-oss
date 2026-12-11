"""factory-93: garvis-memory dashboard page (read-only) and the provider activity journal.

Fixture KB and fixture journal only (tmp_path); never the real ~/code/garvis-memory or
~/.hermes. The plugin API is loaded with a fake ``fastapi`` (same as test_factory_58).
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_memory_provider_hermes import _started, plugin  # noqa: E402,F401  (fixture reuse)

REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "ops" / "hermes" / "plugins" / "garvis-memory-dashboard"  # installs as garvis-memory
INSTALL = REPO / "ops" / "hermes" / "install-garvis-memory-plugin.sh"
HOST_ICONS = {"Activity", "BarChart3", "Clock", "Cpu", "FileText", "FolderOpen", "KeyRound", "MessageSquare",
              "Package", "Settings", "Puzzle", "Sparkles", "Terminal", "Globe", "Database", "Shield", "Users",
              "Wrench", "Zap", "Heart", "Star", "Code", "Eye"}


# --------------------------------------------------------------------------- loaders / fixtures


def _load_api(monkeypatch):
    fake = types.ModuleType("fastapi")

    class APIRouter:
        def __init__(self):
            self.routes = {}

        def _reg(self, method, path):
            def deco(fn):
                self.routes[(method, path)] = fn
                return fn
            return deco

        def get(self, path):
            return self._reg("GET", path)

        def post(self, path):
            return self._reg("POST", path)

    fake.APIRouter = APIRouter
    monkeypatch.setitem(sys.modules, "fastapi", fake)
    spec = importlib.util.spec_from_file_location("gm_plugin_api_test", PLUGIN / "dashboard" / "plugin_api.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _entry(root: Path, rel: str, author: str, ts: str, body: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"---\n- author: {author}\n- timestamp: {ts}\n- source: fixture\n- entry_id: x\n---\n{body}")
    return p


@pytest.fixture
def world(tmp_path: Path, monkeypatch):
    """Fixture KB + hermes home + flags + journal, wired through the plugin config file."""
    kb = tmp_path / "kb"
    _entry(kb, "fact/hermes-memory-aaa.md", "hermes-memory-write", "2026-11-22T10:00:00Z", "Prefers tea over coffee.")
    _entry(kb, "fact/build-cache.md", "dreaming", "2026-11-20T08:00:00Z", "Clear the build cache when tests flake.")
    _entry(kb, "preference/theme.md", "hermes-backfill", "2026-11-21T09:00:00Z", "dark mode")
    _entry(kb, "preference/theme_v2.md", "hermes-memory-write", "2026-11-23T15:30:00Z", "light mode, Zebra")
    _entry(kb, "policy/review-tests.md", "dreaming", "2026-06-01T19:00:00Z", "Always run the zebra suite.")
    (kb / "notes.md").write_text("loose note")  # kind "other"; no timestamp header -> mtime
    os.utime(kb / "notes.md", (2_000_000_000, 2_000_000_000))  # newest file, but not a memory
    (kb / ".git").mkdir()
    (kb / ".git" / "secret.md").write_text("never served")
    (tmp_path / "outside.md").write_text("outside the KB")
    (kb / "fact" / "escape.md").symlink_to(tmp_path / "outside.md")

    hh = tmp_path / "hh"
    (hh / "plugins" / "garvis").mkdir(parents=True)
    (hh / "plugins" / "garvis" / "__init__.py").write_text("")
    (hh / "config.yaml").write_text("model:\n  provider: x\nmemory:\n  memory_enabled: true\n  provider: garvis\n")
    flags = tmp_path / "flags.yaml"
    flags.write_text("memory_provider: garvis  # on\nkb_mcp: on\npersonal_memory: readonly\n")
    journal = hh / "garvis-memory" / "activity.jsonl"
    journal.parent.mkdir()
    rows = [
        {"ts": "2026-11-23T15:00:00Z", "event": "recall", "via": "session_start", "session_id": "s1",
         "agent_context": "primary", "count": 1, "refs": [{"memory_type": "preference", "filename": "theme_v2"}]},
        {"ts": "2026-11-23T15:01:00Z", "event": "recall", "via": "prefetch", "session_id": "s1",
         "agent_context": "primary", "count": 2, "refs": [{"memory_type": "fact", "filename": "build-cache"},
                                                          {"memory_type": "preference", "filename": "theme_v2"}]},
        {"ts": "2026-11-23T15:02:00Z", "event": "write", "action": "remember", "source": "tool",
         "memory_type": "fact", "filename": "editor", "confirmed": False, "status": "confirmation_required",
         "session_id": "s1"},
        {"ts": "2026-11-23T15:03:00Z", "event": "write", "action": "remember", "source": "tool",
         "memory_type": "fact", "filename": "editor", "confirmed": True, "status": "saved", "session_id": "s1"},
        {"ts": "2026-11-23T15:04:00Z", "event": "write", "action": "mirror-replace", "source": "mirror",
         "memory_type": "preference", "filename": "theme_v2", "confirmed": False, "status": "superseded",
         "write_origin": "background_review", "session_id": "s2"},
        {"ts": "2026-11-23T15:05:00Z", "event": "refusal", "action": "remember", "source": "tool",
         "agent_context": "cron", "memory_type": "fact", "filename": "x", "confirmed": True,
         "reason": "writes disabled in non-primary agent context (cron)", "session_id": "cron-1"},
        {"ts": "2026-11-23T15:06:00Z", "event": "recall", "via": "prefetch", "session_id": "s2",
         "agent_context": "primary", "count": 1, "refs": [{"memory_type": "fact", "filename": "hermes-memory-aaa"}]},
    ]
    journal.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    old = {"ts": "2026-11-22T01:00:00Z", "event": "refusal", "action": "supersede", "source": "tool",
           "agent_context": "primary", "memory_type": "policy", "filename": "p",
           "reason": "PermissionError: KBServer refuses engine 'agy'"}
    (journal.parent / "activity.jsonl.1").write_text(json.dumps(old) + "\n")

    cfg_file = tmp_path / "garvis-memory.json"
    cfg_file.write_text(json.dumps({"kb_root": str(kb), "flags_path": str(flags), "activity_log": str(journal),
                                    "hermes_home": str(hh), "shared_authors": ["dreaming"]}))
    api = _load_api(monkeypatch)
    monkeypatch.setattr(api, "CONFIG_FILE", cfg_file)
    for v in ("GARVIS_KB_ROOT", "GARVIS_FLAGS_PATH", "GARVIS_ACTIVITY_LOG", "HERMES_HOME"):
        monkeypatch.delenv(v, raising=False)
    return types.SimpleNamespace(api=api, kb=kb, hh=hh, flags=flags, journal=journal, cfg_file=cfg_file,
                                 tmp=tmp_path)


# --------------------------------------------------------------------------- manifest / bundle / api shape


def test_manifest_matches_hermes_contract():
    m = json.loads((PLUGIN / "dashboard" / "manifest.json").read_text())
    assert m["name"] == "garvis-memory"
    # the host only reads a dict tab (web_server_dashboard._dashboard_plugin_entry)
    assert m["tab"] == {"path": "/garvis-memory", "position": "after:factory-metrics"}
    assert m["icon"] in HOST_ICONS
    for key in ("entry", "css", "api"):
        assert (PLUGIN / "dashboard" / m[key]).is_file()
    assert "name: garvis-memory" in (PLUGIN / "plugin.yaml").read_text()


def test_factory_metrics_manifest_untouched():
    m = json.loads((REPO / "ops/hermes/plugins/factory-metrics/dashboard/manifest.json").read_text())
    assert m["tab"] == {"path": "/factory-metrics", "position": "after:kanban"}
    assert not (REPO / "factory" / "metrics" / "plugin_api.py").exists()


def test_bundle_registers_read_only_sdk_fetches():
    js = (PLUGIN / "dashboard" / "dist" / "index.js").read_text()
    assert 'window.__HERMES_PLUGINS__.register("garvis-memory", GarvisMemoryPage)' in js
    assert 'const API = "/api/plugins/garvis-memory"' in js
    for route in ("overview", "search", "file"):
        assert f"SDK.fetchJSON(`${{API}}/{route}" in js
    assert not re.search(r"(?<![.\w])fetch\(", js)  # no raw fetch
    assert not re.search(r"method:\s*\"(POST|PUT|DELETE|PATCH)\"", js)  # read-only page
    assert "__HERMES_SESSION_TOKEN__" not in js
    assert "America/Los_Angeles" in js


def test_plugin_api_is_self_contained_and_get_only(monkeypatch):
    src = (PLUGIN / "dashboard" / "plugin_api.py").read_text()
    assert not re.search(r"^\s*(from|import)\s+factory\b", src, re.M)
    assert "PUBLIC_API_PATHS" not in src
    api = _load_api(monkeypatch)
    routes = api.router.routes
    assert set(routes) == {("GET", "/overview"), ("GET", "/search"), ("GET", "/file"), ("GET", "/health")}
    import inspect
    for fn in routes.values():  # no route accepts a filesystem root from the request
        assert not {"kb_root", "root", "activity_log", "hermes_home"} & set(inspect.signature(fn).parameters)


# --------------------------------------------------------------------------- time


def test_pt_time_labels_pst_and_pdt(monkeypatch):
    api = _load_api(monkeypatch)
    assert api.pt_time("2026-11-23T15:30:00Z") == {"iso": "2026-11-23T15:30:00Z", "pt": "2026-11-23 07:30 PST"}
    assert api.pt_time("2026-06-01T19:00:00+00:00")["pt"] == "2026-06-01 12:00 PDT"
    assert api.pt_time(0)["iso"] == "1970-01-01T00:00:00Z"
    assert api.pt_time("") is None and api.pt_time("garbage") is None


# --------------------------------------------------------------------------- overview


def test_overview_counts_status_and_last_write(world):
    d = world.api.overview_route()
    assert d["status"] == "ok" and d["timezone"] == "America/Los_Angeles"
    c = d["counts"]
    assert c["total"] == 5  # escape.md symlink and .git/ are excluded
    assert c["other_markdown_files"] == 1  # notes.md: KB Markdown outside the memory types
    assert c["by_kind"] == {"policy": 1, "preference": 2, "fact": 2, "episodic": 0, "trace": 0}
    assert c["by_trust"] == {"shared": 2, "class_p": 3}
    assert c["by_source"] == {"hermes-memory-write": 2, "dreaming": 2, "hermes-backfill": 1}
    assert c["superseded_versions"] == 1 and c["current"] == 4
    lw = d["last_write"]
    assert lw["path"] == "preference/theme_v2.md" and lw["time"]["pt"] == "2026-11-23 07:30 PST"
    assert lw["abs_path"] == str(world.kb.resolve() / "preference" / "theme_v2.md")
    assert lw["file_url"].startswith("file://") and lw["trust"] == "class_p"
    assert [e["path"] for e in d["recent_kb_changes"]][:2] == ["preference/theme_v2.md", "fact/hermes-memory-aaa.md"]
    p = d["provider"]
    assert p["available"] is True and p["reasons"] == []
    assert p["hermes_memory_provider"] == "garvis" and p["plugin_installed"] and p["kb_is_git"]
    assert p["flags"] == {"memory_provider": "garvis", "kb_mcp": "on", "personal_memory": "readonly"}
    assert p["activity_log_exists"] is True


def test_provider_unavailable_reasons(world):
    (world.hh / "config.yaml").write_text("memory:\n  provider: builtin\n")
    (world.hh / "plugins" / "garvis" / "__init__.py").unlink()
    world.flags.write_text("memory_provider: builtin\n")
    p = world.api.overview()["provider"]
    assert p["available"] is False
    assert any("not installed" in r for r in p["reasons"])
    assert any("memory.provider is builtin" in r for r in p["reasons"])
    assert any("memory_provider=builtin" in r for r in p["reasons"])


def test_missing_kb_and_journal_degrade(world, monkeypatch):
    monkeypatch.setenv("GARVIS_KB_ROOT", str(world.tmp / "nope"))
    monkeypatch.setenv("GARVIS_ACTIVITY_LOG", str(world.tmp / "nope.jsonl"))
    d = world.api.overview()
    assert d["counts"]["total"] == 0 and d["last_write"] is None and d["recent_kb_changes"] == []
    assert "KB root missing" in d["provider"]["reasons"]
    assert d["activity"]["writes"] == [] and d["activity"]["recalls"] == []
    assert world.api.search("x")["status"] == "error"
    assert world.api.file_route("fact/build-cache.md")["message"] == "KB root missing"


# --------------------------------------------------------------------------- activity


def test_recent_writes_carry_confirmed_flag_newest_first(world):
    a = world.api.overview()["activity"]
    w = a["writes"]
    assert [(x["action"], x["confirmed"], x["status"]) for x in w] == [
        ("mirror-replace", False, "superseded"), ("remember", True, "saved"),
        ("remember", False, "confirmation_required")]
    assert w[0]["write_origin"] == "background_review" and w[0]["time"]["pt"] == "2026-11-23 07:04 PST"
    assert a["last_journal_write"]["action"] == "mirror-replace"
    assert a["totals"] == {"writes": 3, "refusals": 2, "recall_events": 3, "sessions": 2}


def test_recalls_grouped_per_session_with_injected_memories(world):
    rec = world.api.overview()["activity"]["recalls"]
    assert [s["session_id"] for s in rec] == ["s2", "s1"]
    s1 = rec[1]
    assert s1["events"] == 2 and s1["injected"] == 3 and s1["agent_context"] == "primary"
    assert s1["first"]["pt"] == "2026-11-23 07:00 PST" and s1["last"]["pt"] == "2026-11-23 07:01 PST"
    mems = {m["memory"]: m for m in s1["memories"]}
    assert mems["preference/theme_v2"]["times"] == 2
    assert mems["preference/theme_v2"]["via"] == ["session_start", "prefetch"]
    assert mems["fact/build-cache"]["via"] == ["prefetch"]


def test_refusals_include_context_reason_and_rotated_file(world):
    ref = world.api.overview()["activity"]["refusals"]
    assert ref[0]["agent_context"] == "cron" and "non-primary agent context (cron)" in ref[0]["reason"]
    assert ref[1]["reason"].startswith("PermissionError") and ref[1]["action"] == "supersede"  # from .1


def test_limit_is_clamped(world):
    d = world.api.overview_route(limit=1)
    assert len(d["activity"]["writes"]) == 1 and len(d["recent_kb_changes"]) == 1
    assert len(world.api.overview(limit=10_000)["recent_kb_changes"]) == 5


# --------------------------------------------------------------------------- search


def test_search_title_first_then_body_case_insensitive(world):
    d = world.api.search_route(q="ZEBRA")
    assert d["status"] == "ok" and d["total"] == 2
    paths = [r["path"] for r in d["results"]]
    assert set(paths) == {"preference/theme_v2.md", "policy/review-tests.md"}
    assert all(r["match"] == "body" for r in d["results"])
    assert "zebra suite" in [r for r in d["results"] if r["path"] == "policy/review-tests.md"][0]["snippet"]
    d = world.api.search_route(q="theme")
    assert [r["match"] for r in d["results"]] == ["title", "title"]
    assert d["results"][0]["path"] == "preference/theme_v2.md"  # newest first within a rank
    r = d["results"][0]
    assert r["abs_path"].endswith("preference/theme_v2.md") and r["file_url"].startswith("file://")
    assert r["time"]["pt"].endswith("PST")


def test_search_never_reads_outside_kb(world):
    assert world.api.search_route(q="outside the KB")["total"] == 0  # symlink target
    assert world.api.search_route(q="never served")["total"] == 0  # .git
    assert world.api.search_route(q="")["results"] == []
    assert world.api.search_route(q="x" * 201)["status"] == "error"
    assert len(world.api.search_route(q="e", limit=2)["results"]) == 2


# --------------------------------------------------------------------------- file viewer


def test_file_route_serves_kb_markdown(world):
    f = world.api.file_route("fact/build-cache.md")
    assert f["status"] == "ok" and f["content"] == "Clear the build cache when tests flake."
    assert f["provenance"]["author"] == "dreaming" and f["time"]["pt"] == "2026-11-20 00:00 PST"


@pytest.mark.parametrize("bad", ["../outside.md", "/etc/passwd", "~/x.md", "fact/escape.md", ".git/secret.md",
                                 "fact/../../outside.md", "fact/build-cache.txt", "", "fact/\x00.md"])
def test_file_route_refuses_paths_outside_kb(world, bad):
    f = world.api.file_route(bad)
    assert f["status"] == "error" and f["message"] == "invalid path", bad


def test_file_route_not_found(world):
    assert world.api.file_route("fact/missing.md") == {"status": "error", "message": "not found"}


# --------------------------------------------------------------------------- provider journal (end to end)


def _journal_rows(path: Path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_provider_journals_recall_write_and_refusal(plugin, tmp_path, monkeypatch):  # noqa: F811
    journal = tmp_path / "hermes" / "garvis-memory" / "activity.jsonl"
    root, p = _started(plugin, tmp_path, session_id="sess-a")
    assert p.prefetch("dark", session_id="sess-a")
    args = {"memory_type": "fact", "filename": "editor", "content": "SECRET-BODY uses vim"}
    json.loads(p.handle_tool_call("remember", args))
    out = json.loads(p.handle_tool_call("remember", {**args, "confirmed": True}))
    assert "error" not in out
    out = json.loads(p.handle_tool_call("remember", {**args, "confirmed": True}))  # exists -> refusal
    assert "error" in out

    # _started passes hermes_home=tmp_path, so the journal lands under it
    journal = tmp_path / "garvis-memory" / "activity.jsonl"
    rows = _journal_rows(journal)
    raw = journal.read_text()
    assert "SECRET-BODY" not in raw and '"dark"' not in raw  # no content, no query
    assert oct(journal.stat().st_mode & 0o777) == "0o600"
    events = [(r["event"], r.get("via") or r.get("status") or r.get("reason", "")[:15]) for r in rows]
    assert events[0] == ("recall", "session_start") and rows[0]["count"] == 2
    assert {"memory_type": "preference", "filename": "theme"} in rows[0]["refs"]
    assert events[1] == ("recall", "prefetch") and rows[1]["refs"] == [{"memory_type": "preference", "filename": "theme"}]
    assert rows[1]["session_id"] == "sess-a" and rows[1]["agent_context"] == "primary"
    assert (rows[2]["event"], rows[2]["status"], rows[2]["confirmed"]) == ("write", "confirmation_required", False)
    assert (rows[3]["event"], rows[3]["status"], rows[3]["confirmed"]) == ("write", "saved", True)
    assert rows[4]["event"] == "refusal" and rows[4]["confirmed"] is True and rows[4]["reason"]


@pytest.mark.parametrize("ctx", ["cron", "subagent", "flush"])
def test_provider_journals_non_primary_refusal(plugin, tmp_path, ctx):  # noqa: F811
    root, p = _started(plugin, tmp_path, agent_context=ctx)
    p.handle_tool_call("supersede", {"memory_type": "fact", "filename": "x", "content": "y", "confirmed": True})
    rows = _journal_rows(tmp_path / "garvis-memory" / "activity.jsonl")
    ref = [r for r in rows if r["event"] == "refusal"]
    assert len(ref) == 1 and ref[0]["agent_context"] == ctx and ref[0]["action"] == "supersede"
    assert ref[0]["reason"] == f"writes disabled in non-primary agent context ({ctx})"


def test_provider_journals_mirror_write_and_failure(plugin, tmp_path, monkeypatch):  # noqa: F811
    root, p = _started(plugin, tmp_path)
    meta = {"write_origin": "assistant_tool", "session_id": "s9", "model": "qwen"}
    res = p.on_memory_write("add", "memory", "likes green tea", meta)
    assert res["status"] == "saved"
    monkeypatch.setattr(plugin, "mirror_memory_write", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert p.on_memory_write("add", "user", "x", meta)["status"] == "error"
    rows = _journal_rows(tmp_path / "garvis-memory" / "activity.jsonl")
    w = [r for r in rows if r["event"] == "write"][0]
    assert (w["action"], w["source"], w["memory_type"], w["status"], w["write_origin"], w["session_id"]) == \
        ("mirror-add", "mirror", "fact", "saved", "assistant_tool", "s9")
    assert w["filename"].startswith("hermes-memory-") and w["confirmed"] is False
    r = [r for r in rows if r["event"] == "refusal"][0]
    assert r["action"] == "mirror-add" and "boom" in r["reason"] and r["memory_type"] == "preference"
    assert "green tea" not in (tmp_path / "garvis-memory" / "activity.jsonl").read_text()


def test_journal_env_override_rotation_and_failure_is_silent(plugin, tmp_path, monkeypatch):  # noqa: F811
    log = tmp_path / "j" / "a.jsonl"
    monkeypatch.setenv("GARVIS_ACTIVITY_LOG", str(log))
    assert plugin.activity_log_path("/ignored") == str(log)
    log.parent.mkdir()
    log.write_text("x" * (plugin.ACTIVITY_MAX_BYTES + 1))
    plugin.record_activity(str(log), "write", status="saved", content="DROPPED", refs=None)
    assert (tmp_path / "j" / "a.jsonl.1").exists()
    row = json.loads(log.read_text())
    assert row["status"] == "saved" and "content" not in row
    blocker = tmp_path / "file"
    blocker.write_text("")
    plugin.record_activity(str(blocker / "x.jsonl"), "write")  # cannot mkdir under a file: no raise


def test_provider_journal_feeds_dashboard(plugin, world, monkeypatch):  # noqa: F811
    """The journal the provider writes is what the page reads."""
    world.journal.unlink()
    (world.journal.parent / "activity.jsonl.1").unlink()
    root, p = _started(plugin, world.tmp / "prov", session_id="live-1", agent_context="cron")
    p.handle_tool_call("remember", {"memory_type": "fact", "filename": "a", "content": "b", "confirmed": True})
    src = world.tmp / "prov" / "garvis-memory" / "activity.jsonl"
    world.journal.write_text(src.read_text())
    a = world.api.overview()["activity"]
    assert a["recalls"][0]["session_id"] == "live-1" and a["recalls"][0]["agent_context"] == "cron"
    assert a["refusals"][0]["agent_context"] == "cron" and a["writes"] == []


# --------------------------------------------------------------------------- Plugins page schema


def test_config_schema_is_read_only_status(plugin, tmp_path):  # noqa: F811
    root, p = _started(plugin, tmp_path)
    fields = {f["key"]: f for f in p.get_config_schema()}
    assert set(fields) == {"status", "kb_root", "flag_mode", "activity_log", "dashboard"}
    assert not any(f.get("required") or f.get("secret") or f.get("env_var") for f in fields.values())
    assert fields["status"]["default"] == "available"
    assert fields["kb_root"]["default"] == str(root)
    assert fields["flag_mode"]["default"] == "memory_provider=kb kb_mcp=on"
    assert fields["activity_log"]["default"] == str(tmp_path / "garvis-memory" / "activity.jsonl")
    assert fields["dashboard"]["url"] == plugin.dashboard_url("/garvis-memory") == "http://127.0.0.1:9120/garvis-memory"
    before = sorted(str(x) for x in tmp_path.rglob("*"))
    assert p.save_config({"kb_root": "/elsewhere"}, str(tmp_path)) is None
    assert sorted(str(x) for x in tmp_path.rglob("*")) == before  # writes nothing


def test_config_schema_reports_unavailable_reason(plugin, tmp_path):  # noqa: F811
    from test_memory_provider_hermes import _make_kb, _flags
    hh = tmp_path / "hh"
    hh.mkdir()
    (hh / "config.yaml").write_text("memory:\n  provider: builtin\n")
    root = _make_kb(tmp_path)
    flags = _flags(tmp_path)
    p = plugin.GarvisMemoryProvider(kb_root=str(root), flags_path=str(flags), hermes_home=str(hh))
    assert p.is_available() is False
    status = {f["key"]: f["default"] for f in p.get_config_schema()}["status"]
    assert "not garvis" in status


# --------------------------------------------------------------------------- installer


def _run_install(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home"),
           "HERMES_HOME": str(tmp_path / "hh"), "HERMES_BIN": "/nonexistent-hermes",
           "GARVIS_FACTORY_ROOT": str(tmp_path / "factory")}
    return subprocess.run(["bash", str(INSTALL), *args], capture_output=True, text=True, env=env, timeout=60)


def test_install_backup_and_uninstall_into_tmp_hermes_home(tmp_path: Path):
    r = _run_install(tmp_path, "install", "--no-enable")
    assert r.returncode == 0, r.stderr
    dest = tmp_path / "hh" / "plugins" / "garvis-memory"
    for rel in ("dashboard/manifest.json", "dashboard/plugin_api.py", "dashboard/dist/index.js",
                "dashboard/dist/style.css", "plugin.yaml", "__init__.py"):
        assert (dest / rel).is_file(), rel
    cfg = json.loads((dest / "garvis-memory.json").read_text())
    assert cfg == {"kb_root": str(tmp_path / "home" / "code" / "garvis-memory"),
                   "flags_path": str(tmp_path / "factory" / "config" / "factory-flags.yaml"),
                   "activity_log": str(tmp_path / "hh" / "garvis-memory" / "activity.jsonl"),
                   "hermes_home": str(tmp_path / "hh"), "shared_authors": ["dreaming"]}
    assert oct((dest / "garvis-memory.json").stat().st_mode & 0o777) == "0o600"
    assert "/garvis-memory" in r.stdout and "com.example.hermes-dashboard" in r.stdout
    assert not (tmp_path / "hh" / "config.yaml").exists()  # never touches Hermes config

    r = _run_install(tmp_path, "install", "--no-enable")  # idempotent, backs up the previous copy
    assert r.returncode == 0, r.stderr
    backups = list((tmp_path / "hh" / "backups").glob("garvis-memory-plugin-*"))
    assert len(backups) == 1 and (backups[0] / "dashboard" / "manifest.json").is_file()

    r = _run_install(tmp_path, "uninstall", "--no-disable")
    assert r.returncode == 0 and not dest.exists() and backups[0].exists()


def test_install_refuses_foreign_plugin_dir(tmp_path: Path):
    foreign = tmp_path / "hh" / "plugins" / "garvis-memory"
    foreign.mkdir(parents=True)
    (foreign / "keep.txt").write_text("x")
    r = _run_install(tmp_path, "install", "--no-enable")
    assert r.returncode != 0 and "refusing" in r.stderr
    r = _run_install(tmp_path, "uninstall", "--no-disable")
    assert r.returncode != 0 and (foreign / "keep.txt").exists()


# --------------------------------------------------------------------------- docs


def test_operator_doc_exists_and_is_linked():
    # factory-56b: the operator doc lives under a neutral name and points at
    # the Hermes-owned punch-list for the plugin paths.
    doc = (REPO / "docs" / "memory-dashboard.md").read_text()
    for needle in ("factory-wait-for-idle-then.sh", "HERMES-OWNED.md",
                   "com.example.hermes-dashboard", "activity.jsonl", "401",
                   "install-memory-provider.sh", "uninstall", "read-only", "class P"):
        assert needle in doc, needle
    assert "memory-dashboard.md" in (REPO / "docs" / "ops.md").read_text()
    assert "Activity journal" in (REPO / "ops" / "hermes" / "memory-provider" / "README.md").read_text()


def test_apply_skill_backs_up_then_appends_once(tmp_path: Path):
    script = REPO / "ops" / "hermes" / "apply-skill-garvis-dashboard.py"
    base = tmp_path / "skills" / "software-factory" / "software-factory-ops"
    (base / "references").mkdir(parents=True)
    (base / "SKILL.md").write_text("# ops\nrules\n")
    (base / "references" / "lessons-learned.md").write_text("- old lesson\n")
    env = dict(os.environ, HERMES_HOME=str(tmp_path))
    r = subprocess.run([sys.executable, str(script), "--dry-run"], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "dry-run" in r.stdout and (base / "SKILL.md").read_text() == "# ops\nrules\n"
    r = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    backups = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert len(backups) == 2 and all("bak-before-factory93-garvis-dashboard" in b for b in backups)
    skill = (base / "SKILL.md").read_text()
    assert skill.startswith("# ops\nrules\n") and "## Garvis memory dashboard page (factory-93)" in skill
    assert "install-garvis-memory-plugin.sh install" in skill and "com.example.hermes-dashboard" in skill
    assert (base / "references" / "lessons-learned.md").read_text().startswith("- old lesson\n- [2026-11-23]")
    r = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True)
    assert "already has" in r.stdout and (base / "SKILL.md").read_text() == skill


def test_plugin_source_is_tracked_not_gitignored():
    """.gitignore refuses any garvis-memory/ dir (the KB); the repo source must still be committed."""
    r = subprocess.run(["git", "check-ignore", "-q", str(PLUGIN / "dashboard" / "plugin_api.py")], cwd=REPO)
    assert r.returncode == 1  # 1 = not ignored


def test_dashboard_url_helper_defaults_and_env(plugin, monkeypatch):  # noqa: F811
    monkeypatch.delenv("HERMES_DASHBOARD_PORT", raising=False)
    assert plugin.dashboard_port() == "9120"
    assert plugin.dashboard_url("/factory-metrics") == "http://127.0.0.1:9120/factory-metrics"
    monkeypatch.setenv("HERMES_DASHBOARD_PORT", "9121")
    assert plugin.dashboard_url("garvis-memory") == "http://127.0.0.1:9121/garvis-memory"


def test_installers_use_dashboard_port_env():
    for path in (REPO / "ops/hermes/install-factory-metrics-plugin.sh",
                 REPO / "ops/hermes/install-garvis-memory-plugin.sh"):
        text = path.read_text()
        assert 'DASHBOARD_PORT="${HERMES_DASHBOARD_PORT:-9120}"' in text
        assert "127.0.0.1:9119" not in text
