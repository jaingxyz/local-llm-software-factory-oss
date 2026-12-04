"""Tests for the Hermes memory backfill (factory-83b).

tmp_path Hermes homes and KB trees only; never touches ~/.hermes or the real KB. $0.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

from factory.kb.server import KBServer, MEMORY_TYPES
from factory.memory import hermes_backfill as hb
from factory.memory.provider import MemoryProvider

REPO = Path(__file__).resolve().parent.parent
CLI = REPO / "ops" / "hermes" / "memory-backfill.py"
PLUGIN_DIR = REPO / "ops" / "hermes" / "memory-provider"

FAKE_AWS = "AKIA" + "ABCDEFGHIJKLMNOP"  # split so secret scanners stay quiet
FAKE_CARD = "4111 1111 1111 1111"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

def _hermes_home(tmp_path: Path, memory=None, user=None, profiles=None) -> Path:
    home = tmp_path / "hermes"
    mem = home / "memories"
    mem.mkdir(parents=True)
    if memory is not None:
        (mem / "MEMORY.md").write_text(hb.ENTRY_DELIMITER.join(memory))
    if user is not None:
        (mem / "USER.md").write_text(hb.ENTRY_DELIMITER.join(user))
    for name, (pmem, puser) in (profiles or {}).items():
        d = home / "profiles" / name / "memories"
        d.mkdir(parents=True)
        if pmem is not None:
            (d / "MEMORY.md").write_text(hb.ENTRY_DELIMITER.join(pmem))
        if puser is not None:
            (d / "USER.md").write_text(hb.ENTRY_DELIMITER.join(puser))
    return home


def _flags(tmp_path: Path) -> Path:
    p = tmp_path / "flags.yaml"
    p.write_text("kb_mcp: on\nmemory_provider: garvis\n")
    return p


def _kb(tmp_path: Path, git: bool = False) -> Path:
    root = tmp_path / "kb"
    for t in MEMORY_TYPES:
        (root / t).mkdir(parents=True)
    if git:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "init"], cwd=root, check=True)
    return root


def _server(kb: Path, flags: Path) -> KBServer:
    return KBServer(kb_root=str(kb), engine="hermes", flags_path=str(flags))


def _files(kb: Path):
    return sorted(str(p.relative_to(kb)) for p in kb.rglob("*.md"))


# ---------------------------------------------------------------------------
# parse
# ---------------------------------------------------------------------------

def test_parse_entries_matches_hermes_semantics():
    raw = "  first entry \n§\n\n§\nsecond\nline two\n§\nhas a bare § inside\n§\n"
    assert hb.parse_entries(raw) == ["first entry", "second\nline two", "has a bare § inside"]
    assert hb.parse_entries("") == []
    assert hb.parse_entries("a\r\n§\r\nb") == ["a", "b"]


def test_discover_sources_maps_targets_and_profiles(tmp_path):
    home = _hermes_home(tmp_path, memory=["m"], user=["u"], profiles={"work": (["pm"], None)})
    srcs = {s["store"]: s["target"] for s in hb.discover_sources(home)}
    assert srcs == {
        "memories/MEMORY.md": "memory",
        "memories/USER.md": "user",
        "profiles/work/memories/MEMORY.md": "memory",
    }


def test_entry_name_matches_plugin_mirror_name(monkeypatch):
    """Backfill and on_memory_write must name the same entry identically (cross-dedupe)."""
    agent = types.ModuleType("agent")
    agent.__path__ = []
    abc_mod = types.ModuleType("agent.memory_provider")

    class _Base:  # minimal stand-in for the Hermes ABC
        pass

    abc_mod.MemoryProvider = _Base
    agent.memory_provider = abc_mod
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.memory_provider", abc_mod)
    spec = importlib.util.spec_from_file_location("garvis_plugin_83b", PLUGIN_DIR / "__init__.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for target, content in (("memory", "Repo lives at  ~/code/x\n"), ("user", "Prefers terse replies")):
        assert hb.entry_name(target, content) == mod._mirror_name(target, content)


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

def test_export_backs_up_sources_and_leaves_them_untouched(tmp_path):
    home = _hermes_home(tmp_path, memory=["fact one", "fact two"], user=["pref one"])
    before = {p: p.read_bytes() for p in (home / "memories").iterdir()}
    snap_path, snap = hb.export_snapshot(home, tmp_path / "state" / "exports")
    assert {p: p.read_bytes() for p in (home / "memories").iterdir()} == before
    assert snap_path.name.startswith("hermes-memory-") and snap_path.suffix == ".json"
    assert snap_path.stat().st_mode & 0o777 == 0o600
    assert len(snap["entries"]) == 3
    for b in snap["backups"]:
        raw = Path(b["backup"]).read_bytes()
        assert raw == Path(b["source"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == b["sha256"]
    types_ = sorted(e["memory_type"] for e in snap["entries"])
    assert types_ == ["fact", "fact", "preference"]
    assert hb.load_snapshot(snap_path)["export_id"] == snap["export_id"]


# ---------------------------------------------------------------------------
# class P refusal
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("content,reason", [
    (f"aws key {FAKE_AWS} for prod", "aws-key"),
    ("-----BEGIN OPENSSH PRIVATE KEY-----\nabc", "private-key"),
    ("wifi password: hunter2hunter2", "credential"),
    ("SSN 123-45-6789", "ssn"),
    (f"card {FAKE_CARD}", "card-number"),
    ("[BLOCKED: MEMORY.md entry contained threat pattern(s)]", "hermes-blocked"),
])
def test_class_p_reason_detects(content, reason):
    assert hb.class_p_reason(content) == reason


@pytest.mark.parametrize("content", [
    "Class-P repos never route to agy.",
    "Order 1234 5678 shipped",  # not Luhn-length / valid
    "Use password managers; never paste secrets in chat.",
    "Prefers concise answers",
])
def test_class_p_reason_allows_ordinary_memories(content):
    assert hb.class_p_reason(content) is None


def test_class_p_refused_at_export_and_import_and_counted(tmp_path):
    home = _hermes_home(tmp_path, memory=["ok fact", f"key {FAKE_AWS}"], user=["SSN 123-45-6789"])
    kb, flags = _kb(tmp_path), _flags(tmp_path)
    snap_path, snap = hb.export_snapshot(home, tmp_path / "exports")
    text = snap_path.read_text()
    assert FAKE_AWS not in text and "123-45-6789" not in text  # never in the snapshot
    res = hb.import_snapshot(_server(kb, flags), snap)
    assert res["counts"]["refused_class_p"] == 2
    assert res["refused"] == {"class-P:aws-key": 1, "class-P:ssn": 1}
    assert res["counts"]["imported"] == 1
    assert not any(FAKE_AWS in p.read_text() for p in kb.rglob("*.md"))


def test_import_rechecks_class_p_in_hand_edited_snapshot(tmp_path):
    kb, flags = _kb(tmp_path), _flags(tmp_path)
    snap = {"version": 1, "export_id": "x", "entries": [
        {"store": "memories/MEMORY.md", "target": "memory", "memory_type": "fact",
         "content": f"token {FAKE_AWS}", "sha256": "0"},
    ]}
    res = hb.import_snapshot(_server(kb, flags), snap)
    assert res["counts"]["refused_class_p"] == 1 and res["counts"]["imported"] == 0
    assert _files(kb) == []


# ---------------------------------------------------------------------------
# import: provenance, dedupe, idempotency, dry run
# ---------------------------------------------------------------------------

def test_import_writes_through_single_writer_with_provenance(tmp_path):
    home = _hermes_home(tmp_path, memory=["Repo is local-llm-software-factory"], user=["Likes tables"])
    kb, flags = _kb(tmp_path, git=True), _flags(tmp_path)
    _, snap = hb.export_snapshot(home, tmp_path / "exports")
    server = _server(kb, flags)
    res = hb.import_snapshot(server, snap)
    assert res["counts"] == {"exported": 2, "imported": 2, "skipped_duplicate": 0,
                             "refused_class_p": 0, "errors": 0}
    fact = server.recall(memory_type="fact")[0]
    assert fact["filename"] == hb.entry_name("memory", "Repo is local-llm-software-factory")
    prov = fact["provenance"]
    assert prov["source"] == "hermes-backfill" and prov["author"] == "hermes-backfill"
    assert prov["export_id"] == snap["export_id"] and prov["hermes_store"] == "memories/MEMORY.md"
    assert server.recall(memory_type="preference")[0]["content"] == "Likes tables"
    log = subprocess.run(["git", "log", "--oneline"], cwd=kb, capture_output=True, text=True).stdout
    assert log.count("remember") == 2  # one commit per entry (KB single writer)


def test_import_skips_exact_duplicates(tmp_path):
    home = _hermes_home(tmp_path, memory=["dup fact", "dup   fact", "new fact"])
    kb, flags = _kb(tmp_path), _flags(tmp_path)
    server = _server(kb, flags)
    # same content already in the KB under another name (e.g. written by hand)
    server.remember("fact", "manual-note", "new fact", confirm_callback=lambda p: True)
    _, snap = hb.export_snapshot(home, tmp_path / "exports")
    res = hb.import_snapshot(server, snap)
    assert res["counts"]["imported"] == 1
    assert res["counts"]["skipped_duplicate"] == 2


def test_import_skips_entries_already_mirrored_by_on_memory_write(tmp_path):
    home = _hermes_home(tmp_path, user=["Prefers metric units"])
    kb, flags = _kb(tmp_path), _flags(tmp_path)
    server = _server(kb, flags)
    name = hb.entry_name("user", "Prefers metric units")
    server.remember("preference", name, "Prefers metric units",
                    author="hermes-memory-write", source="memory", confirm_callback=lambda p: True)
    server.supersede("preference", name, "Prefers metric units, except cooking",
                     confirm_callback=lambda p: True)
    _, snap = hb.export_snapshot(home, tmp_path / "exports")
    res = hb.import_snapshot(server, snap)
    assert res["counts"]["skipped_duplicate"] == 1 and res["counts"]["imported"] == 0


def test_import_is_idempotent(tmp_path):
    home = _hermes_home(tmp_path, memory=["a", "b"], user=["c"])
    kb, flags = _kb(tmp_path, git=True), _flags(tmp_path)
    _, snap = hb.export_snapshot(home, tmp_path / "exports")
    first = hb.import_snapshot(_server(kb, flags), snap)
    files = _files(kb)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=kb, capture_output=True, text=True).stdout
    _, snap2 = hb.export_snapshot(home, tmp_path / "exports2")
    second = hb.import_snapshot(_server(kb, flags), snap2)
    assert first["counts"]["imported"] == 3
    assert second["counts"]["imported"] == 0 and second["counts"]["skipped_duplicate"] == 3
    assert _files(kb) == files
    assert subprocess.run(["git", "rev-parse", "HEAD"], cwd=kb, capture_output=True,
                          text=True).stdout == head


def test_dry_run_writes_nothing(tmp_path):
    home = _hermes_home(tmp_path, memory=["a", f"k {FAKE_AWS}"], user=["c"])
    kb, flags = _kb(tmp_path), _flags(tmp_path)
    entries, _ = hb.collect_entries(hb.discover_sources(home))
    res = hb.import_snapshot(_server(kb, flags), {"export_id": "dry", "entries": entries}, dry_run=True)
    assert res["counts"] == {"exported": 3, "imported": 2, "skipped_duplicate": 0,
                             "refused_class_p": 1, "errors": 0}
    assert _files(kb) == []


def test_backfill_confirm_only_accepts_backfill_provenance():
    good = {"action": "remember", "memory_type": "fact",
            "provenance": {"author": hb.AUTHOR, "source": hb.SOURCE, "export_id": "x"}}
    assert hb.backfill_confirm(good)
    assert not hb.backfill_confirm({**good, "memory_type": "policy"})
    assert not hb.backfill_confirm({**good, "action": "supersede"})
    assert not hb.backfill_confirm({**good, "provenance": {"author": "user", "source": hb.SOURCE,
                                                           "export_id": "x"}})


# ---------------------------------------------------------------------------
# verify (prefetch recall)
# ---------------------------------------------------------------------------

def test_verify_recall_through_prefetch_path(tmp_path):
    home = _hermes_home(tmp_path, memory=[f"distinct fact number {i}" for i in range(8)],
                        user=["Prefers dark mode"])
    kb, flags = _kb(tmp_path), _flags(tmp_path)
    _, snap = hb.export_snapshot(home, tmp_path / "exports")
    server = _server(kb, flags)
    res = hb.import_snapshot(server, snap)
    core = MemoryProvider(kb_root=str(kb), flags_path=str(flags), engine="hermes")
    out = hb.verify_recall(core.on_turn, server, res["imported"], sample=5)
    assert out == {"sampled": 5, "hits": 5, "missed": [], "ok": True}


def test_verify_recall_reports_misses(tmp_path):
    kb, flags = _kb(tmp_path), _flags(tmp_path)
    server = _server(kb, flags)
    out = hb.verify_recall(lambda **kw: [], server,
                           [{"memory_type": "fact", "filename": "hermes-memory-nope"}])
    assert out["ok"] is False and out["missed"] == ["hermes-memory-nope"]


# ---------------------------------------------------------------------------
# rollback
# ---------------------------------------------------------------------------

def test_rollback_removes_only_backfill_entries(tmp_path):
    home = _hermes_home(tmp_path, memory=["bf one", "bf two"], user=["bf pref"])
    kb, flags = _kb(tmp_path, git=True), _flags(tmp_path)
    server = _server(kb, flags)
    server.remember("fact", "manual-keep", "keep me", confirm_callback=lambda p: True)
    server.remember("preference", hb.entry_name("user", "live"), "live",
                    author="hermes-memory-write", source="memory", confirm_callback=lambda p: True)
    _, snap = hb.export_snapshot(home, tmp_path / "exports")
    hb.import_snapshot(server, snap)
    assert len(_files(kb)) == 5

    dry = hb.rollback(server, dry_run=True)
    assert dry["status"] == "dry-run" and len(dry["removed"]) == 3 and len(_files(kb)) == 5

    res = hb.rollback(server)
    assert res["status"] == "removed" and len(res["removed"]) == 3
    left = _files(kb)
    assert left == sorted(["fact/manual-keep.md", f"preference/{hb.entry_name('user', 'live')}.md"])
    status = subprocess.run(["git", "status", "--porcelain"], cwd=kb, capture_output=True, text=True).stdout
    assert ".md" not in status  # removal committed
    assert hb.rollback(server)["status"] == "nothing"  # rerun is a no-op

    # import again after rollback works (idempotent round trip)
    again = hb.import_snapshot(server, snap)
    assert again["counts"]["imported"] == 3


def test_remove_by_source_refuses_default_sources(tmp_path):
    server = _server(_kb(tmp_path), _flags(tmp_path))
    for bad in ("", "manual", "user", "a\nb"):
        with pytest.raises(ValueError):
            server.remove_by_source(bad)


def test_remove_by_source_restores_files_when_commit_fails(tmp_path, monkeypatch):
    kb, flags = _kb(tmp_path, git=True), _flags(tmp_path)
    server = _server(kb, flags)
    home = _hermes_home(tmp_path, memory=["x1"])
    _, snap = hb.export_snapshot(home, tmp_path / "exports")
    hb.import_snapshot(server, snap)
    before = {p: p.read_bytes() for p in kb.rglob("*.md")}
    real_run = subprocess.run

    def fake_run(cmd, *a, **kw):
        if cmd[:2] == ["git", "commit"]:
            raise subprocess.CalledProcessError(1, cmd)
        return real_run(cmd, *a, **kw)

    import factory.kb.server as srv
    monkeypatch.setattr(srv.subprocess, "run", fake_run)
    with pytest.raises(subprocess.CalledProcessError):
        server.remove_by_source(hb.SOURCE)
    monkeypatch.setattr(srv.subprocess, "run", real_run)
    assert {p: p.read_bytes() for p in kb.rglob("*.md")} == before


# ---------------------------------------------------------------------------
# CLI end to end
# ---------------------------------------------------------------------------

def _cli(tmp_path, home, kb, flags, *args):
    return subprocess.run(
        [sys.executable, str(CLI), "--hermes-home", str(home), "--kb-root", str(kb),
         "--flags-path", str(flags), "--state-dir", str(tmp_path / "state"), *args],
        capture_output=True, text=True,
    )


def test_cli_dry_run_run_report_and_rollback(tmp_path):
    home = _hermes_home(tmp_path, memory=["cli fact A", f"k {FAKE_AWS}"], user=["cli pref B"])
    kb, flags = _kb(tmp_path, git=True), _flags(tmp_path)
    src_before = {p.name: p.read_bytes() for p in (home / "memories").iterdir()}

    dry = _cli(tmp_path, home, kb, flags, "run", "--dry-run")
    assert dry.returncode == 0, dry.stderr
    out = json.loads(dry.stdout)
    assert out["counts"]["imported"] == 2 and out["counts"]["refused_class_p"] == 1
    assert "cli fact A" not in dry.stdout  # counts only
    assert _files(kb) == [] and not (tmp_path / "state").exists()

    run = _cli(tmp_path, home, kb, flags, "run")
    assert run.returncode == 0, run.stderr + run.stdout
    report = json.loads((tmp_path / "state" / "backfill-report.json").read_text())
    assert report["counts"] == {"exported": 3, "imported": 2, "skipped_duplicate": 0,
                                "refused_class_p": 1, "errors": 0}
    assert report["recall"]["ok"] and report["recall"]["sampled"] == 2
    assert report["builtin_stores_untouched"] is True
    assert "cli fact A" not in json.dumps(report)  # no content in the report
    assert list((tmp_path / "state" / "exports").glob("hermes-memory-*.json"))
    assert {p.name: p.read_bytes() for p in (home / "memories").iterdir()} == src_before

    rerun = _cli(tmp_path, home, kb, flags, "run")
    assert rerun.returncode == 0
    assert json.loads(rerun.stdout)["counts"]["skipped_duplicate"] == 2

    rb = _cli(tmp_path, home, kb, flags, "rollback")
    assert rb.returncode == 0 and json.loads(rb.stdout)["count"] == 2
    assert _files(kb) == []


def test_same_second_exports_do_not_overwrite(tmp_path):
    from datetime import datetime, timezone
    home = _hermes_home(tmp_path, memory=["a"])
    now = datetime(2026, 11, 22, 8, 0, 0, tzinfo=timezone.utc)
    p1, s1 = hb.export_snapshot(home, tmp_path / "exports", now=now)
    p2, s2 = hb.export_snapshot(home, tmp_path / "exports", now=now)
    assert p1 != p2 and p1.exists() and p2.exists()
    assert s1["export_id"] != s2["export_id"]
