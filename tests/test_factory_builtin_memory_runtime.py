"""Factory build/ship path works without the external KB tree (factory-56a/56b).

Live flags: personal_memory=off, kb_sweep=off, memory_provider=builtin.
These tests check that the helpers the factory-job path uses (flags load,
MemoryProvider builtin, KBClient/KBServer, hooks preflight) work when the KB
root ($KB_MEMORY_ROOT) does not exist.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from factory import flags as factory_flags

REPO_ROOT = Path(__file__).resolve().parent.parent
FACTORY_FLAGS = REPO_ROOT / "config" / "factory-flags.yaml"


def _write_flags(tmp_path: Path, body: str) -> str:
    p = tmp_path / "flags.yaml"
    p.write_text(textwrap.dedent(body))
    return str(p)


# ---------------------------------------------------------------------------
# 1. The three approved flag flips, read through the repo's own loader
# ---------------------------------------------------------------------------

class TestFlagsLoad:
    def test_personal_memory_is_off(self):
        assert factory_flags.get_flag("personal_memory", default="?", path=str(FACTORY_FLAGS)) == "off"

    def test_kb_sweep_is_off(self):
        assert factory_flags.get_flag("kb_sweep", default="?", path=str(FACTORY_FLAGS)) == "off"

    def test_memory_provider_is_builtin(self):
        assert factory_flags.get_flag(
            "memory_provider", default="kb", path=str(FACTORY_FLAGS)
        ) == "builtin"


# ---------------------------------------------------------------------------
# 2. MemoryProvider builtin: constructs, reads, refuses writes, never
#    imports PersonalMemory (checked in a fresh interpreter so nothing else in
#    the test session has pre-loaded the module).
# ---------------------------------------------------------------------------

_PROVIDER_PROBE = r"""
import json, sys
from factory.memory.provider import MemoryProvider, MemoryProviderError
p = MemoryProvider(flags_path=sys.argv[1], engine="strands")
out = {
    "mode": p.mode,
    "kb_root": None if p.kb_root is None else str(p.kb_root),
    "recall": p.recall(query="anything"),
    "prefs": p.get_preferences(),
    "prefix": p.get_prompt_prefix(),
}
try:
    p.remember(memory_type="fact", filename="probe", content="x")
    out["remember"] = "no-error"
except MemoryProviderError as e:
    out["remember"] = "MemoryProviderError"
out["personal_memory_loaded"] = "factory.memory.personal_memory" in sys.modules
out["kb_server_loaded"] = "factory.kb.server" in sys.modules
print(json.dumps(out))
"""


class TestBuiltinProvider:
    def test_builtin_provider_read_write_no_garvis(self, tmp_path):
        flags_path = _write_flags(tmp_path, """\
            memory_provider: builtin
            personal_memory: off
            kb_sweep: off
            kb_mcp: on
            worker_kb: on
        """)
        home = tmp_path / "home"  # no ~/code/garvis-memory under this HOME
        home.mkdir()
        env = dict(os.environ, HOME=str(home),
                   KB_MEMORY_ROOT=str(tmp_path / "missing-garvis-memory"),
                   PYTHONDONTWRITEBYTECODE="1")
        env.pop("FACTORY_DATA_ROOT", None)
        r = subprocess.run(
            [sys.executable, "-c", _PROVIDER_PROBE, flags_path],
            cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
            timeout=60,
        )
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout.strip().splitlines()[-1])
        assert out["mode"] == "builtin"
        assert out["kb_root"] is None
        assert out["recall"] == []
        assert out["prefs"] == []
        assert out["remember"] == "MemoryProviderError"
        assert out["personal_memory_loaded"] is False
        assert out["kb_server_loaded"] is False
        assert not (tmp_path / "missing-garvis-memory").exists()


# ---------------------------------------------------------------------------
# 3. KBClient / KBServer with a missing KB root: soft skip, no stray tree
# ---------------------------------------------------------------------------

class TestKBNoGarvisRoot:
    def test_kbclient_missing_root_reads_empty(self, tmp_path):
        from factory.kb.client import KBClient

        flags_path = _write_flags(tmp_path, "kb_mcp: on\nworker_kb: on\n")
        missing = tmp_path / "garvis-memory"
        client = KBClient(kb_root=str(missing), flags_path=flags_path, engine="strands")
        assert client._root_exists is False
        assert client.get_preferences() == []
        assert client.recall() == []
        assert client.recall(memory_type="fact", query="x") == []
        assert not missing.exists()

    def test_kbserver_missing_root_refuses_write(self, tmp_path):
        from factory.kb.server import KBServer

        flags_path = _write_flags(tmp_path, "kb_mcp: on\nworker_kb: on\n")
        missing = tmp_path / "garvis-memory"
        server = KBServer(kb_root=str(missing), engine="strands", flags_path=flags_path)
        with pytest.raises(RuntimeError, match="does not exist"):
            server.remember(
                memory_type="policy",
                filename="test_entry",
                content="# test",
                confirm_callback=lambda _p: True,
            )
        assert not missing.exists()

    def test_kbserver_missing_root_refuses_delete_and_rollback(self, tmp_path):
        from factory.kb.server import KBServer

        flags_path = _write_flags(tmp_path, "kb_mcp: on\nworker_kb: on\n")
        missing = tmp_path / "garvis-memory"
        server = KBServer(kb_root=str(missing), engine="strands", flags_path=flags_path)
        with pytest.raises(RuntimeError, match="does not exist"):
            server.request_delete(
                memory_type="policy", filename="test_entry", reason="cleanup",
            )
        with pytest.raises(RuntimeError, match="does not exist"):
            server.remove_by_source("hermes-backfill")
        assert not missing.exists()


# ---------------------------------------------------------------------------
# 4. hooks preflight: cloud engine, class-O worktree, missing KB root => 0
# ---------------------------------------------------------------------------

class TestHooksPreflight:
    def test_preflight_cloud_engine_missing_kb_root(self, tmp_path, monkeypatch, capsys):
        from factory.runner import hooks

        worktree = tmp_path / "wt"
        (worktree / "skills").mkdir(parents=True)
        (worktree / "skills" / "build.md").write_text("# Build skill\nRun the tests.\n")
        flags_path = _write_flags(tmp_path, "worker_kb: on\nkb_mcp: on\n")
        missing = tmp_path / "missing-garvis-memory"
        monkeypatch.setenv("KB_MEMORY_ROOT", str(missing))
        monkeypatch.setattr(hooks.killswitch, "is_killed", lambda *a, **k: False)
        # Prove the scan really ran (not skipped by an early crash).
        from factory.kb import skill_scan
        calls = []
        real_scan = skill_scan.scan_and_refuse_if_class_p

        def _spy(**kw):
            calls.append(kw)
            return real_scan(**kw)

        monkeypatch.setattr(skill_scan, "scan_and_refuse_if_class_p", _spy)

        ns = argparse.Namespace(
            card="factory-56a-probe",
            task_file=str(tmp_path / "no-such-task.md"),
            worktree=str(worktree),
            engine="claude",
            flags_path=flags_path,
        )
        rc = hooks._preflight(ns)
        err = capsys.readouterr().err
        assert rc == 0, err
        assert "Traceback" not in err
        assert "refuse" not in err
        assert len(calls) == 1
        assert calls[0]["kb_root"] == str(missing.resolve())
        assert calls[0]["skills_dir"] == str(worktree.resolve() / "skills")
        assert not missing.exists()
