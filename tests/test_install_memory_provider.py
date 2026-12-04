"""Tests for the garvis Hermes MemoryProvider installer (factory-83).

Installer: idempotence, backup + md5 provenance, comment-preserving config edit,
.env managed block (where the gateway actually reads env), safe rollback.
Plugin: registration against the ABC, writes refused outside primary context.

Everything runs under tmp_path (HERMES_HOME, KB root, flags); nothing touches the
operator's ~/.hermes or the live garvis KB. $0.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
INSTALLER = REPO / "ops" / "hermes" / "install-memory-provider.sh"
PLUGIN_DIR = REPO / "ops" / "hermes" / "memory-provider"

ORIG_CONFIG = (
    "# Hermes config — operator comments must survive\n"
    "model: local\n"
    "memory:\n"
    "  memory_enabled: true   # built-in MEMORY.md\n"
    "  user_profile_enabled: true\n"
    "  provider: builtin\n"
    "delegation:\n"
    "  max_iterations: 250\n"
)
ORIG_ENV = "# secrets\nSOME_TOKEN=abc123\nOTHER=1\n"


@pytest.fixture(autouse=True)
def _sandbox_garvis_env(tmp_path, monkeypatch):
    """Never let a plugin built in these tests resolve the live KB or repo flags."""
    kb = tmp_path / "sandbox-kb"
    for t in ("policy", "preference", "fact", "episodic", "trace"):
        (kb / t).mkdir(parents=True)
    flags = tmp_path / "sandbox-flags.yaml"
    flags.write_text("memory_provider: kb\nkb_mcp: on\npersonal_memory: readonly\n")
    hh = tmp_path / "hermes-home"
    hh.mkdir()
    (hh / "config.yaml").write_text("memory:\n  provider: garvis\n")
    monkeypatch.setenv("GARVIS_KB_ROOT", str(kb))
    monkeypatch.setenv("GARVIS_FLAGS_PATH", str(flags))
    monkeypatch.setenv("HERMES_HOME", str(hh))
    return kb, flags


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run(action: str, home: Path, *extra: str, env_extra: dict | None = None) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GARVIS_")}
    env["HERMES_HOME"] = str(home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(env_extra or {})
    return subprocess.run(["bash", str(INSTALLER), action, *extra],
                          capture_output=True, text=True, env=env)


def _home(tmp_path: Path, config: str | None = ORIG_CONFIG, dotenv: str | None = ORIG_ENV) -> Path:
    home = tmp_path / "hermes"
    home.mkdir()
    if config is not None:
        (home / "config.yaml").write_text(config)
    if dotenv is not None:
        (home / ".env").write_text(dotenv)
        (home / ".env").chmod(0o600)
    return home


def _marker(home: Path) -> dict[str, str]:
    out = {}
    for line in (home / "plugins" / "garvis" / ".garvis-installed").read_text().splitlines():
        k, _, v = line.partition("=")
        out[k] = v
    return out


def _md5(p: Path) -> str:
    return hashlib.md5(p.read_bytes()).hexdigest()


def _main_checkout() -> str:
    out = subprocess.run(["git", "-C", str(REPO), "worktree", "list", "--porcelain"],
                         capture_output=True, text=True).stdout
    main = out.splitlines()[0].split(" ", 1)[1] if out.strip() else ""
    # Mirror resolve_factory_root(): the main checkout only when it is visible as
    # a factory checkout from here; otherwise (e.g. sandboxed worktree run where
    # the main checkout is unreadable) the installer falls back to this repo root.
    if main and os.path.isdir(os.path.join(main, "factory")):
        return main
    return str(REPO)


def _load_plugin(tmp_path: Path, monkeypatch) -> types.ModuleType:
    """Load the plugin module against a minimal stub ABC."""
    import abc
    agent_pkg = types.ModuleType("agent")
    agent_pkg.__path__ = []
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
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
    monkeypatch.setitem(sys.modules, "agent.memory_provider", mod)
    spec = importlib.util.spec_from_file_location(
        "garvis_test_plugin", PLUGIN_DIR / "__init__.py",
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    plugin_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "garvis_test_plugin", plugin_mod)
    spec.loader.exec_module(plugin_mod)
    return plugin_mod


# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------


def test_install_copies_plugin_and_writes_marker_last(tmp_path):
    home = _home(tmp_path)
    r = _run("install", home)
    assert r.returncode == 0, r.stderr
    dst = home / "plugins" / "garvis"
    assert (dst / "__init__.py").read_bytes() == (PLUGIN_DIR / "__init__.py").read_bytes()
    assert (dst / "plugin.yaml").exists()
    assert not list(dst.rglob("__pycache__"))
    m = _marker(home)
    assert m["installed_by"] == "install-memory-provider.sh"
    assert len(m["src_hash"]) == 32


def test_install_sets_provider_preserving_comments_and_builtin_memory(tmp_path):
    home = _home(tmp_path)
    assert _run("install", home).returncode == 0
    text = (home / "config.yaml").read_text()
    assert "  provider: garvis\n" in text
    assert "provider: builtin" not in text
    # targeted edit: everything else byte-identical (comments, order, built-in memory on)
    assert text == ORIG_CONFIG.replace("  provider: builtin\n", "  provider: garvis\n")
    import yaml
    cfg = yaml.safe_load(text)
    assert cfg["memory"]["memory_enabled"] is True
    assert cfg["memory"]["user_profile_enabled"] is True


def test_install_inserts_provider_when_absent(tmp_path):
    home = _home(tmp_path, config="memory:\n  memory_enabled: true\nother: 1\n")
    assert _run("install", home).returncode == 0
    assert (home / "config.yaml").read_text() == \
        "memory:\n  provider: garvis\n  memory_enabled: true\nother: 1\n"


def test_install_backup_has_recorded_md5(tmp_path):
    home = _home(tmp_path)
    orig_md5 = _md5(home / "config.yaml")
    assert _run("install", home).returncode == 0
    m = _marker(home)
    backup = Path(m["config_backup"])
    assert backup.parent == home / "plugins" / ".garvis-backup"
    assert backup.read_text() == ORIG_CONFIG
    assert m["config_backup_md5"] == orig_md5 == _md5(backup)
    assert m["config_post_md5"] == _md5(home / "config.yaml")
    assert m["config_prev_provider_line"] == "  provider: builtin"


def test_install_is_idempotent(tmp_path):
    home = _home(tmp_path)
    assert _run("install", home).returncode == 0
    cfg_md5, env_md5 = _md5(home / "config.yaml"), _md5(home / ".env")
    marker = _marker(home)
    r = _run("install", home)
    assert r.returncode == 0, r.stderr
    assert "nothing to do" in r.stdout.lower()
    assert _md5(home / "config.yaml") == cfg_md5
    assert _md5(home / ".env") == env_md5
    assert _marker(home) == marker
    assert len(list((home / "plugins" / ".garvis-backup").glob("config.yaml.*.bak"))) == 1


def test_install_writes_env_block_where_gateway_reads_it(tmp_path):
    home = _home(tmp_path)
    r = _run("install", home)
    assert r.returncode == 0, r.stderr
    env_text = (home / ".env").read_text()
    assert env_text.startswith(ORIG_ENV)                 # existing secrets untouched
    assert env_text.count("GARVIS_FACTORY_ROOT=") == 1
    assert "GARVIS_KB_ROOT=" in env_text and "GARVIS_FLAGS_PATH=" in env_text
    # main checkout, never a disposable worktree
    assert f'GARVIS_FACTORY_ROOT="{_main_checkout()}"' in env_text
    assert stat.S_IMODE((home / ".env").stat().st_mode) == 0o600
    # secrets never echoed
    assert "abc123" not in r.stdout + r.stderr
    # no stray shell file the LaunchAgent would never source
    assert not (home / ".garvis-env.sh").exists()


def test_install_env_respects_explicit_factory_root(tmp_path):
    home = _home(tmp_path)
    r = _run("install", home, env_extra={"GARVIS_FACTORY_ROOT": "/opt/factory",
                                          "GARVIS_KB_ROOT": "/opt/kb"})
    assert r.returncode == 0, r.stderr
    env_text = (home / ".env").read_text()
    assert 'GARVIS_FACTORY_ROOT="/opt/factory"' in env_text
    assert 'GARVIS_KB_ROOT="/opt/kb"' in env_text
    assert 'GARVIS_FLAGS_PATH="/opt/factory/config/factory-flags.yaml"' in env_text


def test_install_env_block_loads_via_dotenv_parser(tmp_path):
    dotenv = pytest.importorskip("dotenv")
    home = _home(tmp_path)
    assert _run("install", home).returncode == 0
    vals = dotenv.dotenv_values(home / ".env")
    assert vals["SOME_TOKEN"] == "abc123"
    assert vals["GARVIS_FACTORY_ROOT"] == _main_checkout()
    assert vals["GARVIS_FLAGS_PATH"].endswith("/config/factory-flags.yaml")


def test_install_dry_run_does_not_write(tmp_path):
    home = _home(tmp_path)
    r = _run("install", home, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "dry-run" in r.stdout.lower()
    assert not (home / "plugins").exists()
    assert (home / "config.yaml").read_text() == ORIG_CONFIG
    assert (home / ".env").read_text() == ORIG_ENV


def test_install_copy_failure_aborts_without_marker(tmp_path):
    home = _home(tmp_path)
    plugins = home / "plugins"
    plugins.mkdir()
    plugins.chmod(0o500)        # cp into plugins/ fails
    try:
        r = _run("install", home)
    finally:
        plugins.chmod(0o700)
    assert r.returncode != 0
    assert not (plugins / "garvis" / ".garvis-installed").exists()
    assert (home / "config.yaml").read_text() == ORIG_CONFIG
    assert (home / ".env").read_text() == ORIG_ENV


def test_marker_without_src_hash_triggers_reinstall(tmp_path):
    home = _home(tmp_path)
    assert _run("install", home).returncode == 0
    mf = home / "plugins" / "garvis" / ".garvis-installed"
    mf.write_text("\n".join(l for l in mf.read_text().splitlines() if not l.startswith("src_hash=")) + "\n")
    r = _run("install", home)
    assert r.returncode == 0, r.stderr
    assert "nothing to do" not in r.stdout.lower()
    assert len(_marker(home)["src_hash"]) == 32


# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------


def test_uninstall_restores_exact_pre_install_config(tmp_path):
    home = _home(tmp_path)
    assert _run("install", home).returncode == 0
    r = _run("uninstall", home)
    assert r.returncode == 0, r.stderr
    assert (home / "config.yaml").read_text() == ORIG_CONFIG     # provider: builtin is back
    assert (home / ".env").read_text() == ORIG_ENV
    assert not (home / "plugins" / "garvis").exists()


def test_uninstall_keeps_operator_edits_made_after_install(tmp_path):
    home = _home(tmp_path)
    assert _run("install", home).returncode == 0
    cfg = home / "config.yaml"
    cfg.write_text(cfg.read_text() + "new_key: added-after-install\n")
    assert _run("uninstall", home).returncode == 0
    text = cfg.read_text()
    assert "new_key: added-after-install" in text            # not clobbered by the backup
    assert "  provider: builtin\n" in text and "garvis" not in text
    assert "# Hermes config — operator comments must survive" in text


def test_uninstall_after_reinstall_still_turns_provider_off(tmp_path):
    """A source-hash reinstall must not make the backup a garvis config."""
    home = _home(tmp_path)
    assert _run("install", home).returncode == 0
    mf = home / "plugins" / "garvis" / ".garvis-installed"
    mf.write_text(mf.read_text().replace("src_hash=", "src_hash=stale"))
    r = _run("install", home)
    assert r.returncode == 0 and "nothing to do" not in r.stdout.lower()
    assert len(list((home / "plugins" / ".garvis-backup").glob("config.yaml.*.bak"))) == 1
    assert _run("uninstall", home).returncode == 0
    assert (home / "config.yaml").read_text() == ORIG_CONFIG


def test_uninstall_refuses_tampered_backup(tmp_path):
    home = _home(tmp_path)
    assert _run("install", home).returncode == 0
    Path(_marker(home)["config_backup"]).write_text("memory:\n  provider: garvis\n")
    assert _run("uninstall", home).returncode == 0
    # md5 mismatch -> targeted revert instead of copying the bad backup
    assert (home / "config.yaml").read_text() == ORIG_CONFIG


def test_uninstall_without_prior_config_or_env(tmp_path):
    home = _home(tmp_path, config=None, dotenv=None)
    assert _run("install", home).returncode == 0
    assert "provider: garvis" in (home / "config.yaml").read_text()
    assert _run("uninstall", home).returncode == 0
    assert "garvis" not in (home / "config.yaml").read_text()
    assert "GARVIS_" not in (home / ".env").read_text()


def test_uninstall_on_noninstalled_is_noop(tmp_path):
    home = _home(tmp_path)
    r = _run("uninstall", home)
    assert r.returncode == 0, r.stderr
    assert "nothing to do" in r.stdout.lower()
    assert (home / "config.yaml").read_text() == ORIG_CONFIG


def test_uninstall_dry_run_does_not_write(tmp_path):
    home = _home(tmp_path)
    assert _run("install", home).returncode == 0
    cfg_md5 = _md5(home / "config.yaml")
    assert _run("uninstall", home, "--dry-run").returncode == 0
    assert _md5(home / "config.yaml") == cfg_md5
    assert (home / "plugins" / "garvis").exists()


# ---------------------------------------------------------------------------
# Plugin registration / safety (stub ABC; real-ABC variants live in
# test_memory_provider_hermes.py)
# ---------------------------------------------------------------------------


def test_plugin_loads_and_registers(tmp_path, monkeypatch):
    plugin_mod = _load_plugin(tmp_path, monkeypatch)
    got = []
    plugin_mod.register(types.SimpleNamespace(register_memory_provider=got.append))
    assert len(got) == 1 and got[0].name == "garvis"


def test_on_memory_write_stays_in_sandbox_kb(tmp_path, monkeypatch, _sandbox_garvis_env):
    kb, flags = _sandbox_garvis_env
    plugin_mod = _load_plugin(tmp_path, monkeypatch)
    p = plugin_mod.GarvisMemoryProvider(kb_root=str(kb), flags_path=str(flags))
    result = p.on_memory_write("add", "memory", "sandboxed test fact", {})
    assert isinstance(result, dict) and "status" in result
    written = [f for f in kb.rglob("*.md") if "sandboxed test fact" in f.read_text()]
    assert written, result


@pytest.mark.parametrize("ctx", ["cron", "subagent", "flush"])
def test_remember_refused_outside_primary_context(tmp_path, monkeypatch, _sandbox_garvis_env, ctx):
    kb, flags = _sandbox_garvis_env
    plugin_mod = _load_plugin(tmp_path, monkeypatch)
    p = plugin_mod.GarvisMemoryProvider(kb_root=str(kb), flags_path=str(flags))
    assert p.is_available()
    p.initialize("s-cron", hermes_home=str(tmp_path), platform="cli", agent_context=ctx)
    before = sorted(kb.rglob("*.md"))
    out = json.loads(p.handle_tool_call("remember", {
        "memory_type": "fact", "filename": "x.md", "content": "nope", "confirmed": True}))
    assert "error" in out
    assert sorted(kb.rglob("*.md")) == before


def test_install_env_sets_extra_site_from_factory_python(tmp_path):
    """The gateway runtime has no PyYAML; the block points at the factory venv's site-packages."""
    home = _home(tmp_path)
    fake_py = tmp_path / "fakepy"
    fake_py.write_text("#!/bin/sh\necho /opt/factory-venv/site-packages\n")
    fake_py.chmod(0o755)
    r = _run("install", home, env_extra={"GARVIS_FACTORY_PYTHON": str(fake_py)})
    assert r.returncode == 0, r.stderr
    assert 'GARVIS_EXTRA_SITE="/opt/factory-venv/site-packages"' in (home / ".env").read_text()


def test_install_env_extra_site_explicit_override(tmp_path):
    home = _home(tmp_path)
    r = _run("install", home, env_extra={"GARVIS_EXTRA_SITE": "/x/site"})
    assert r.returncode == 0, r.stderr
    assert 'GARVIS_EXTRA_SITE="/x/site"' in (home / ".env").read_text()


def test_plugin_appends_extra_site_after_host_paths(tmp_path, monkeypatch):
    plugin_mod = _load_plugin(tmp_path, monkeypatch)
    extra = tmp_path / "extra-site"
    extra.mkdir()
    monkeypatch.setenv("GARVIS_EXTRA_SITE", os.pathsep.join([str(extra), str(tmp_path / "missing")]))
    monkeypatch.setattr(sys, "path", list(sys.path))
    plugin_mod._ensure_factory_importable()
    assert sys.path[-1] == str(extra)                 # appended, host packages win
    assert str(tmp_path / "missing") not in sys.path   # non-existent dirs ignored
    plugin_mod._ensure_factory_importable()
    assert sys.path.count(str(extra)) == 1             # idempotent


# ---------------------------------------------------------------------------
# Skill update (software-factory-ops) — backup first, idempotent
# ---------------------------------------------------------------------------


def test_skill_update_backs_up_first_and_is_idempotent(tmp_path):
    script = REPO / "ops" / "hermes" / "apply-skill-memory-provider.py"
    base = tmp_path / "skills" / "software-factory" / "software-factory-ops"
    (base / "references").mkdir(parents=True)
    (base / "SKILL.md").write_text("# ops\nrules\n")
    (base / "references" / "lessons-learned.md").write_text("- old lesson\n")
    env = dict(os.environ, HERMES_HOME=str(tmp_path))
    r = subprocess.run([sys.executable, str(script), "--dry-run"], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "dry-run" in r.stdout
    assert (base / "SKILL.md").read_text() == "# ops\nrules\n"
    r = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    backups = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert len(backups) == 2 and all("bak-before-factory83-memory-provider" in b for b in backups)
    skill = (base / "SKILL.md").read_text()
    assert skill.startswith("# ops\nrules\n") and "## Hermes garvis MemoryProvider (factory-83)" in skill
    assert "install-memory-provider.sh install" in skill and "install-memory-provider.sh uninstall" in skill
    assert (base / "references" / "lessons-learned.md").read_text().startswith("- old lesson\n- [2026-11-22]")
    r = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True)
    assert "already has" in r.stdout and (base / "SKILL.md").read_text() == skill


# ---------------------------------------------------------------------------
# Before/after recall check (scope 4) — writes a report, uses a fake hermes
# ---------------------------------------------------------------------------


def test_recall_check_writes_report_with_latency(tmp_path):
    script = REPO / "ops" / "hermes" / "memory-provider-recall-check.sh"
    fake = tmp_path / "hermes"
    fake.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = memory ]; then echo '  Provider:  garvis'; echo '  Status:    available'; exit 0; fi\n"
        "echo \"answer to: $4\"\n"
    )
    fake.chmod(0o755)
    home = tmp_path / "h"
    env = dict(os.environ, HERMES_HOME=str(home), HERMES_BIN=str(fake))
    r = subprocess.run(["bash", str(script), "after"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    reports = list((home / "handoffs" / "reports").glob("factory-83-memory-recall-after-*.md"))
    assert len(reports) == 1
    text = reports[0].read_text()
    assert "Provider:  garvis" in text and "errors: 0" in text
    assert text.count("## Prompt ") == 4 and "answer to: " in text
    assert "remember" not in text.lower().replace("from memory only", "")


def test_recall_check_rejects_bad_label(tmp_path):
    script = REPO / "ops" / "hermes" / "memory-provider-recall-check.sh"
    r = subprocess.run(["bash", str(script), "sideways"], capture_output=True, text=True,
                       env=dict(os.environ, HERMES_HOME=str(tmp_path)))
    assert r.returncode == 2
