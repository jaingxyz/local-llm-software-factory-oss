"""factory-124: ops/install.sh installs the factory-builder Hermes profile, and the unscoped
builder launch survives a headless `gateway ensure` (exit 7, state=inaccessible).

Fixtures only: fake hermes binaries, isolated HOME under tmp_path, no live gateway or :8000
(FACTORY_MODEL_ID pins the served model so `hermes_builder install` never fetches).
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

from factory.runner import hermes_builder as hb

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL_SH = os.path.join(REPO_ROOT, "ops", "install.sh")
INACCESSIBLE = '{"state":"inaccessible","reason_code":"service_manager_unavailable"}'


def _install_env(tmp_path, with_hermes=True):
    home = tmp_path / "home"
    home.mkdir()
    if with_hermes:
        h = home / ".local" / "bin" / "hermes"
        h.parent.mkdir(parents=True)
        h.write_text("#!/bin/sh\n[ \"$1\" = --version ] && echo 'Hermes Agent v0.23.5'\nexit 0\n")
        h.chmod(0o755)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "brew").write_text("#!/bin/sh\nexit 0\n")
    (fake_bin / "brew").chmod(0o755)
    env = dict(os.environ)
    env.pop("HERMES_BIN", None)
    env.pop("FACTORY_MODEL_CONTEXT", None)
    env.update(HOME=str(home), FACTORY_PYTHON=sys.executable, FACTORY_MODEL_ID="qwen3.5-4b-4bit",
               # keep a real hermes on the host PATH out of the "absent" case
               PATH=f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin")
    return home, env


def _run(args, env):
    return subprocess.run(["bash", INSTALL_SH, *args], env=env, capture_output=True, text=True,
                          timeout=300)


def test_dry_run_lists_the_builder_profile_step_and_writes_nothing(tmp_path):
    home, env = _install_env(tmp_path)
    r = _run(["--dry-run"], env)
    assert r.returncode == 0, r.stderr
    assert "factory-builder profile: [DRY RUN] python -m factory.runner.hermes_builder install --dry-run" in r.stdout
    assert f"write {home}/.hermes/profiles/factory-builder/config.yaml" in r.stdout
    assert not (home / ".hermes").exists()


def test_install_creates_the_profile_and_is_idempotent(tmp_path):
    home, env = _install_env(tmp_path)
    r = _run([], env)
    assert r.returncode == 0, r.stdout + r.stderr
    cfg = home / ".hermes" / "profiles" / "factory-builder" / "config.yaml"
    assert cfg.is_file()
    assert hb.installed(str(home))
    assert "qwen3.5-4b-4bit" in cfg.read_text()
    assert (cfg.stat().st_mode & 0o777) == 0o600
    before = cfg.read_text()
    r2 = _run([], env)
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "factory-builder profile up to date" in r2.stdout
    assert cfg.read_text() == before
    assert not (home / ".hermes" / "backups").exists()
    # the maintainer's interactive config is never created or touched by the profile step
    assert not (home / ".hermes" / "config.yaml").exists()


def test_install_without_hermes_writes_no_profile(tmp_path):
    home, env = _install_env(tmp_path, with_hermes=False)
    r = _run([], env)
    assert r.returncode == 1
    assert "Hermes CLI not found" in r.stderr
    assert not (home / ".hermes" / "profiles").exists()


def test_profile_step_skips_cleanly_when_hermes_bin_is_missing(tmp_path):
    """The function itself guards on $HERMES_BIN (defence in depth behind the factory-116 check)."""
    home, env = _install_env(tmp_path)
    script = ("set -euo pipefail; src=$(sed -n '/^install_builder_profile() {/,/^}/p' \"$1\"); "
              "eval \"$src\"; HERMES_BIN=/nonexistent/hermes; install_builder_profile")
    r = subprocess.run(["bash", "-c", script, "x", INSTALL_SH], env=env, capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "factory-builder profile: skipped (hermes not found at /nonexistent/hermes)"
    assert not (home / ".hermes").exists()


# --- headless fallback: `gateway ensure` exits 7 -------------------------------------------

def _inaccessible(cmd, **kw):
    assert cmd[-4:-2] == ["gateway", "ensure"]
    return subprocess.CompletedProcess(cmd, 7, INACCESSIBLE, "")


def test_headless_ensure_starts_the_unmanaged_gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = {}

    class _Proc:
        def poll(self):
            return None

    def popen(cmd, **kw):
        seen.update(cmd=cmd, kw=kw)
        return _Proc()

    def ready(path):
        seen["sock"] = path
        return "cmd" in seen

    ok, detail = hb.ensure_gateway(env={"HERMES_LAUNCHD_LABEL": "ai.hermes.gateway"},
                                   runner=_inaccessible, popen=popen, ready=ready)
    assert ok, detail
    assert "ensure-rc=7 state=inaccessible headless (no launchd user domain)" in detail
    assert detail.endswith("ensure-rc=0 state=ready")
    assert seen["cmd"] == ["hermes", "-p", "factory-builder", "gateway", "run", "--quiet", "--idle-exit"]
    prof = os.path.realpath(hb.profile_home())
    assert seen["sock"] == os.path.join(prof, "gateway.sock")
    assert seen["kw"]["start_new_session"] is True
    assert seen["kw"]["env"]["HERMES_GATEWAY_DETACHED"] == "1"
    assert "HERMES_LAUNCHD_LABEL" not in seen["kw"]["env"]


def test_headless_ensure_with_a_live_socket_does_not_spawn(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    boom = lambda *a, **k: (_ for _ in ()).throw(AssertionError("popen"))  # noqa: E731
    ok, detail = hb.ensure_gateway(env={}, runner=_inaccessible, popen=boom, ready=lambda p: True)
    assert ok and detail.endswith("ensure-rc=0 state=ready")


def test_headless_ensure_other_failures_are_not_rerouted(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    boom = lambda *a, **k: (_ for _ in ()).throw(AssertionError("popen"))  # noqa: E731
    ok, detail = hb.ensure_gateway(
        env={}, popen=boom,
        runner=lambda c, **k: subprocess.CompletedProcess(c, 5, '{"state":"failed"}', ""))
    assert not ok and detail == "ensure-rc=5 state=failed"


def test_headless_fallback_with_a_fake_hermes_binary_never_hangs(tmp_path, monkeypatch):
    """Real subprocesses: a fake `hermes` whose `gateway ensure` exits 7 and whose `gateway run`
    dies at once. The launcher reports state=exited promptly instead of waiting or hanging."""
    home = tmp_path / "h"
    home.mkdir()
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    calls = tmp_path / "calls.log"
    hermes = fake_bin / "hermes"
    hermes.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> '{calls}'\n"
        "case \"$*\" in\n"
        f"  *'gateway ensure'*) echo '{INACCESSIBLE}'; exit 7 ;;\n"
        "  *'gateway run'*) echo 'Gateway inaccessible: service_manager_unavailable' >&2; exit 1 ;;\n"
        "esac\nexit 0\n")
    hermes.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    env = {"PATH": f"{fake_bin}:/usr/bin:/bin", "HOME": str(home)}
    t0 = time.monotonic()
    ok, detail = hb.ensure_gateway(env=env, timeout=20)
    assert time.monotonic() - t0 < 15
    assert not ok
    assert detail.startswith("ensure-rc=7 state=inaccessible headless (no launchd user domain)")
    assert detail.endswith("ensure-rc=1 state=exited")
    assert calls.read_text().splitlines() == [
        "-p factory-builder gateway ensure --timeout 20",
        "-p factory-builder gateway run --quiet --idle-exit"]
    log = home / ".hermes" / "profiles" / "factory-builder" / "logs" / "gateway-stdio.log"
    assert "service_manager_unavailable" in log.read_text()
