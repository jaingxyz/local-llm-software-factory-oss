"""Post-merge self-install (factory/self_install.py): drift detection, busy retry, rollback on a
failed health check, plists never installed, and the component map covers the install table."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from factory import install_drift
from factory import self_install as si

ROOT = Path(__file__).resolve().parents[1]
GENERIC = "ops/hermes/install-factory-script.sh"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _fake_ps(tmp: Path, busy: bool) -> str:
    d = tmp / ("busybin" if busy else "idlebin")
    d.mkdir(exist_ok=True)
    # ps -axo pid=,ppid=,lstart=,command= (the shared busy guard's format); a user agy never counts.
    out = ("  900     1 Sat Dec  6 09:00:00 2026 /bin/bash /x/scripts/factory-job.sh factory-x 2" if busy
           else "  901     1 Sat Dec  6 09:00:00 2026 /opt/homebrew/bin/agy")
    ps = d / "ps"
    ps.write_text(f"#!/bin/sh\necho '{out}'\n")
    ps.chmod(0o755)
    return f"{d}{os.pathsep}{os.environ.get('PATH', '')}"


def _make_repo(tmp: Path, components) -> Path:
    repo = tmp / "repo"
    (repo / "ops" / "hermes").mkdir(parents=True)
    shutil.copy2(ROOT / GENERIC, repo / GENERIC)
    (repo / "factory").mkdir()  # the installer runs the repo's shared busy guard
    (repo / "factory" / "__init__.py").write_text("")
    shutil.copy2(ROOT / "factory" / "busy_guard.py", repo / "factory" / "busy_guard.py")
    (repo / "ops" / "hermes" / "tool.sh").write_text("#!/bin/bash\necho v2\n")
    (repo / "ops" / "hermes" / "agent.plist").write_text("<plist>v2</plist>\n")
    (repo / si.MAP_REL).write_text(json.dumps({"components": components}))
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "add", "-A")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "init")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


TOOL = {"name": "tool", "src": "ops/hermes/tool.sh", "dest": "bin/tool.sh",
        "installer": [GENERIC, "{src}", "{dest}"]}


@pytest.fixture
def env(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path, [TOOL, {"name": "agent plist", "src": "ops/hermes/agent.plist",
                                        "dest": "LaunchAgents/agent.plist",
                                        "installer": [GENERIC, "{src}", "{dest}"]}])
    hh = tmp_path / "hh"
    (hh / "bin").mkdir(parents=True)
    (hh / "bin" / "tool.sh").write_text("#!/bin/bash\necho v1\n")
    monkeypatch.setenv("FACTORY_PYTHON", sys.executable)
    monkeypatch.setenv("PATH", _fake_ps(tmp_path, busy=False))
    return repo, hh, tmp_path


def _alerts():
    sent = []
    return sent, sent.append


def _log(hh: Path):
    p = hh / "state" / si.LOG_NAME
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def test_drift_detected_and_installed(env):
    repo, hh, _ = env
    assert si.status_line(str(repo), str(hh)) == "Installed vs main: drift: tool."
    sent, alert = _alerts()
    res = si.run(str(repo), str(hh), alert=alert)
    assert [r["outcome"] for r in res["results"]] == ["installed"]
    assert (hh / "bin" / "tool.sh").read_text() == "#!/bin/bash\necho v2\n"
    assert list((hh / "backups").glob("tool.sh.bak-*"))
    rec = _log(hh)[-1]
    assert rec["outcome"] == "installed" and rec["old_md5"] != rec["new_md5"] == rec["installed_md5"]
    assert rec["commit"] == res["commit"] != "unknown"
    assert sent == []
    assert si.status_line(str(repo), str(hh)) == "Installed vs main: in sync."


def test_busy_installer_is_pending_then_retried(env):
    repo, hh, tmp = env
    os.environ["PATH"] = _fake_ps(tmp, busy=True)
    sent, alert = _alerts()
    res = si.run(str(repo), str(hh), alert=alert)
    assert res["pending"] == ["tool"]
    assert (hh / "bin" / "tool.sh").read_text().endswith("v1\n")
    assert "pending (waiting for idle): tool" in si.status_line(str(repo), str(hh))
    assert sent == [] and _log(hh) == []
    os.environ["PATH"] = _fake_ps(tmp, busy=False)
    res = si.run(str(repo), str(hh), alert=alert)
    assert res["pending"] == [] and res["results"][0]["outcome"] == "installed"


def test_busy_names_the_process_and_skips_the_installer(env):
    repo, hh, tmp = env
    os.environ["PATH"] = _fake_ps(tmp, busy=True)
    calls = []
    res = si.run(str(repo), str(hh), alert=lambda m: None, installer=lambda *a: calls.append(a) or (0, ""))
    assert calls == [] and res["pending"] == ["tool"]
    assert "pid 900" in res["results"][0]["busy"] and "factory-job.sh" in res["results"][0]["busy"]


def test_installer_busy_exit_still_pending(env, monkeypatch):
    repo, hh, _ = env
    monkeypatch.setattr(si, "factory_busy", lambda: [])
    res = si.run(str(repo), str(hh), alert=lambda m: None, installer=lambda *a: (3, "refused: factory busy"))
    assert res["pending"] == ["tool"] and res["results"][0]["outcome"] == "pending"


def test_never_passes_force_busy(env):
    repo, _, _ = env
    auto, _ = si.load_map(str(repo))
    assert all("--force-busy" not in si._installer_argv(str(repo), c) for c in auto)


def test_failed_health_check_restores_backup_and_alerts(env):
    repo, hh, _ = env
    sent, alert = _alerts()
    bad = {"syntax": lambda path, **_: (False, "probe failed")}
    res = si.run(str(repo), str(hh), alert=alert, health=bad)
    assert res["results"][0]["outcome"] == "rolled-back"
    assert (hh / "bin" / "tool.sh").read_text().endswith("v1\n")
    assert len(sent) == 1 and "restored" in sent[0] and "factory-" not in sent[0]
    assert _log(hh)[-1]["outcome"] == "rolled-back"
    # The same main content is not retried (no install/rollback loop, no repeated alert).
    res = si.run(str(repo), str(hh), alert=alert, health=bad)
    assert res["results"][0]["outcome"] == "failed-before" and len(sent) == 1
    assert "drift: tool" in si.status_line(str(repo), str(hh))


def test_installer_failure_alerts_without_install(env):
    repo, hh, _ = env
    sent, alert = _alerts()
    res = si.run(str(repo), str(hh), alert=alert, installer=lambda *a: (4, "refused: syntax"))
    assert res["results"][0]["outcome"] == "install-failed" and len(sent) == 1
    assert (hh / "bin" / "tool.sh").read_text().endswith("v1\n")


def test_checkout_not_on_main_is_not_installed(env):
    repo, hh, _ = env
    (repo / "ops" / "hermes" / "tool.sh").write_text("#!/bin/bash\necho local edit\n")
    calls = []
    res = si.run(str(repo), str(hh), alert=lambda m: None, installer=lambda *a: calls.append(a) or (0, ""))
    assert res["results"][0]["outcome"] == "checkout-differs" and calls == []


def test_plist_is_never_installed_and_listed_as_manual(env):
    repo, hh, _ = env
    auto, manual = si.load_map(str(repo))
    assert [c["name"] for c in auto] == ["tool"]
    assert [m["name"] for m in manual] == ["agent plist"]
    si.run(str(repo), str(hh), alert=lambda m: None)
    assert not (hh / "LaunchAgents").exists()
    assert "Needs manual install" not in si.status_line(str(repo), str(hh))
    (repo / "ops" / "hermes" / "agent.plist").write_text("<plist>v3</plist>\n")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qam", "plist")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    si.run(str(repo), str(hh), alert=lambda m: None)
    assert not (hh / "LaunchAgents").exists()
    assert "Needs manual install: agent plist." in si.status_line(str(repo), str(hh))
    assert si.ack(str(repo), str(hh)) == ["agent plist"]
    assert "Needs manual install" not in si.status_line(str(repo), str(hh))


def test_generic_installer_refuses_plist_and_outside_dirs(env):
    repo, hh, _ = env
    for dest in ("LaunchAgents/a.plist", "config.yaml", "../x.sh", "bin/a.plist"):
        p = subprocess.run(["bash", str(repo / GENERIC), "ops/hermes/tool.sh", dest],
                           env=dict(os.environ, HERMES_HOME=str(hh)), capture_output=True, text=True)
        assert p.returncode == 2, (dest, p.stdout, p.stderr)


def test_real_map_covers_install_table_and_keeps_plists_manual():
    auto, manual = si.load_map(str(ROOT))
    table = install_drift.parse_files_table((ROOT / "ops" / "install.sh").read_text())
    mapped = {(c["src"], c["dest"]) for c in auto}
    for src, dest in table:
        src_rel = os.path.normpath(os.path.join("ops/hermes", src))
        dest_rel = dest.replace("$HERMES_DIR/", "").replace("$SCRIPTS_DIR/", "scripts/").replace("$BIN_DIR/", "bin/")
        assert (src_rel, dest_rel) in mapped, (src_rel, dest_rel)
    for c in auto:
        assert (ROOT / c["src"]).is_file() and (ROOT / c["installer"][0]).is_file()
        assert ".plist" not in c["dest"] and "config" not in c["dest"]
    assert any("plist" in m["src"] for m in manual)
    names = [c["name"] for c in auto] + [m["name"] for m in manual]
    assert len(names) == len(set(names))


def test_request_dry_run_health_check(tmp_path):
    ok, why = si.health_request_dry_run(ROOT / "ops" / "hermes" / "factory-requests.py", repo=str(tmp_path))
    assert ok, why
    broken = tmp_path / "factory-requests.py"
    broken.write_text("import sys\nsys.exit(1)\n")
    assert si.health_request_dry_run(broken, repo=str(tmp_path))[0] is False


def test_status_cli(env):
    repo, hh, _ = env
    p = subprocess.run([sys.executable, "-m", "factory.self_install", "status", "--repo", str(repo),
                        "--hermes-home", str(hh)], cwd=ROOT, capture_output=True, text=True)
    assert p.returncode == 0 and p.stdout.strip() == "Installed vs main: drift: tool."
