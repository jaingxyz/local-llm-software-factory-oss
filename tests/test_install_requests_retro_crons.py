"""factory-104: ops/install.sh creates the factory-requests (no-agent, 5m) and factory-retro (agent, 120m) crons.

Fixtures only: a fake HOME under tmp_path with a fake hermes CLI that logs its argv (one NUL-terminated record
per call) and answers `cron list` from a fixture file. Never touches the live host.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO / "ops" / "install.sh"
WRAPPER = REPO / "ops" / "hermes" / "factory-requests.sh"
PROMPT = REPO / "ops" / "hermes" / "factory-retro.prompt.md"
PROCESSOR = REPO / "ops" / "hermes" / "factory-requests.py"


def _exe(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


def _env(tmp_path: Path, cron_list: str = ""):
    home = tmp_path / "home"
    _exe(home / ".hermes" / "hermes-agent" / "venv" / "bin" / "hermes",
         "#!/bin/bash\n"
         '[ "$1" = "--version" ] && { echo "hermes CLI v0.23.5"; exit 0; }\n'
         f'for a in "$@"; do printf "%s\\x1f" "$a"; done >> "{tmp_path}/argv.log"; printf "\\0" >> "{tmp_path}/argv.log"\n'
         f'[ "$1 $2" = "cron list" ] && cat "{tmp_path}/cron.txt"\nexit 0\n')
    (tmp_path / "cron.txt").write_text(cron_list)
    _exe(tmp_path / "bin" / "brew", "#!/bin/sh\nexit 0\n")
    lc = _exe(tmp_path / "launchctl", "#!/bin/bash\n[ \"$1\" = print ] && exit 113\nexit 0\n")
    eps = tmp_path / "model-endpoints.yaml"
    eps.write_text("endpoints:\n  chotu-local:\n    base_url: http://127.0.0.1:8001/v1\n    model: qwen3-small-4bit\n")
    env = dict(os.environ, HOME=str(home), PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}", LAUNCHCTL=str(lc),
               MODEL_ENDPOINTS=str(eps), PY=sys.executable, FACTORY_PYTHON=sys.executable)
    env.pop("HERMES_BIN", None)
    return home, env


def _run(env, *args) -> str:
    r = subprocess.run(["bash", str(INSTALL_SH), *args], env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stderr
    return r.stdout


def _calls(tmp_path: Path) -> list[list[str]]:
    log = tmp_path / "argv.log"
    if not log.exists():
        return []
    return [rec.split("\x1f")[:-1] for rec in log.read_text().split("\0") if rec]


def _creates(tmp_path: Path, name: str) -> list[list[str]]:
    return [c for c in _calls(tmp_path) if c[:2] == ["cron", "create"] and name in c
            and c[c.index("--name") + 1] == name]


EXISTING = ("aaa [active]\n  Name:      factory-requests\n"
            "bbb [paused]\n  Name:      factory-retro\n")


def test_repo_files_are_sane():
    text = WRAPPER.read_text()
    assert text.startswith("#!/bin/bash\n")
    assert subprocess.run(["bash", "-n", str(WRAPPER)]).returncode == 0
    assert 'PY="${FACTORY_PYTHON:-$HOME/.venvs/factory/bin/python}"; [ -x "$PY" ] || PY=python3' in text
    assert 'exec "$PY" "$HOME/.hermes/bin/factory-requests.py" "$@" >/dev/null 2>>"$ERR/requests.err"' in text
    assert "export PATH=" in text
    prompt = PROMPT.read_text()
    assert "factory-retro" in prompt and "proposed" in prompt
    # sanitized: no personal paths, emails or token-looking strings
    assert not re.search(r"/Users/\w+|@[\w-]+\.(com|org)|gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}", prompt)


def test_wrapper_uses_factory_venv_and_is_quiet(tmp_path):
    home = tmp_path / "home"
    log = tmp_path / "py.log"
    _exe(home / ".venvs" / "factory" / "bin" / "python",
         f'#!/bin/bash\necho "venv $*" >> "{log}"\necho noisy-stdout\necho oops >&2\n')
    (home / ".hermes" / "bin").mkdir(parents=True)
    env = dict(os.environ, HOME=str(home))
    env.pop("FACTORY_PYTHON", None)
    r = subprocess.run(["bash", str(WRAPPER), "--x"], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0
    assert r.stdout == "" and r.stderr == ""
    assert log.read_text() == f"venv {home}/.hermes/bin/factory-requests.py --x\n"
    err = home / ".hermes" / "handoffs" / "requests" / "state" / "requests.err"
    assert err.read_text() == "oops\n"


def test_dry_run_creates_nothing(tmp_path):
    home, env = _env(tmp_path)
    out = _run(env, "--dry-run")
    assert "Requests cron: would write" in out
    assert "cron create 5m --name factory-requests --no-agent --script factory-requests.sh --deliver local" in out
    assert "Retro cron: would run:" in out and "cron create 120m" in out and "--name factory-retro" in out
    assert not any(c[:2] == ["cron", "create"] for c in _calls(tmp_path))
    assert not (home / ".hermes" / "scripts").exists()
    assert not (home / ".hermes" / "bin").exists()


def test_dry_run_on_existing_host_reports_exists_skipped(tmp_path):
    _, env = _env(tmp_path, EXISTING)
    out = _run(env, "--dry-run")
    assert "Requests cron: factory-requests exists, skipped" in out
    assert "Retro cron: factory-retro exists, skipped" in out
    assert not any(c[:2] == ["cron", "create"] for c in _calls(tmp_path))


def test_fresh_install_creates_both(tmp_path):
    home, env = _env(tmp_path)
    out = _run(env)
    assert "Requests cron: created factory-requests every 5m" in out
    assert "Retro cron: created factory-retro every 120m (agent job)" in out

    req = _creates(tmp_path, "factory-requests")
    assert req == [["cron", "create", "5m", "--name", "factory-requests", "--no-agent",
                    "--script", "factory-requests.sh", "--deliver", "local"]]
    retro = _creates(tmp_path, "factory-retro")
    assert len(retro) == 1
    assert retro[0][:3] == ["cron", "create", "120m"]
    assert "--no-agent" not in retro[0] and "--script" not in retro[0]
    assert retro[0][3] == PROMPT.read_text().rstrip("\n")

    h = home / ".hermes"
    assert (h / "scripts" / "factory-requests.sh").read_bytes() == WRAPPER.read_bytes()
    assert os.access(h / "scripts" / "factory-requests.sh", os.X_OK)
    assert (h / "bin" / "factory-requests.py").read_bytes() == PROCESSOR.read_bytes()


def test_existing_names_are_skipped(tmp_path):
    home, env = _env(tmp_path, EXISTING)
    host_wrapper = home / ".hermes" / "scripts" / "factory-requests.sh"
    host_wrapper.parent.mkdir(parents=True, exist_ok=True)
    host_wrapper.write_text("#!/bin/bash\nFACTORY_AUTO_CAP_RAISE=0 exec python3 host-copy\n")
    out = _run(env)
    assert "Requests cron: factory-requests exists, skipped" in out
    assert "Retro cron: factory-retro exists, skipped" in out
    assert _creates(tmp_path, "factory-requests") == [] and _creates(tmp_path, "factory-retro") == []
    assert "host-copy" in host_wrapper.read_text()          # host wrapper left alone
    assert not (home / ".hermes" / "bin" / "factory-requests.py").exists()


def test_existing_processor_is_not_overwritten(tmp_path):
    home, env = _env(tmp_path)
    proc = home / ".hermes" / "bin" / "factory-requests.py"
    proc.parent.mkdir(parents=True, exist_ok=True)
    proc.write_text("print('host')\n")
    _run(env)
    assert proc.read_text() == "print('host')\n"
    assert len(_creates(tmp_path, "factory-requests")) == 1
