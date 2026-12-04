"""factory-117: headless Hermes setup (docs/SETUP.md sections 3, 4.1, 4.2) and the ops/install.sh WARN
when LaunchAgents cannot be loaded (no GUI/Aqua login: launchctl bootstrap rc=125).

All install.sh runs use an isolated HOME under tmp_path and a fake launchctl, so nothing touches the real
launchd domain or ~/.hermes.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SETUP_MD = REPO_ROOT / "docs" / "SETUP.md"
INSTALL_SH = REPO_ROOT / "ops" / "install.sh"
GUIDE = SETUP_MD.read_text()


def _section(title: str) -> str:
    """Text of the `### <title>` / `## <title>` section up to the next heading of the same or higher level."""
    for prefix in ("### ", "## "):
        start = GUIDE.find(f"\n{prefix}{title}")
        if start >= 0:
            end = GUIDE.find(f"\n{prefix}", start + 1)
            if prefix == "### ":
                h2 = GUIDE.find("\n## ", start + 1)
                end = min(e for e in (end, h2) if e >= 0) if max(end, h2) >= 0 else -1
            return GUIDE[start:end if end >= 0 else None]
    raise AssertionError(f"section {title!r} not found in SETUP.md")


# ---------- docs ----------

def test_64k_floor_and_serve_minimum_in_section_3():
    s3 = _section("3. ")
    assert "64 000" in s3 and "MINIMUM_CONTEXT_LENGTH" in s3
    assert "65 536" in s3 or "65536" in s3


def test_non_interactive_config_block():
    s41 = _section("4.1 Install Hermes Agent")
    for key, val in (("model.provider", "custom"), ("model.default", "qwen3.6-35b-4bit"),
                     ("model.base_url", "http://127.0.0.1:8000/v1"), ("model.api_key", "not-needed"),
                     ("model.max_tokens", "")):
        assert f'"$HERMES_BIN" config set {key} {val}'.rstrip() in s41, key
    # f5: the configured context length matches the served window in section 3 (131072), not a different value.
    assert '"$HERMES_BIN" config set model.context_length 131072' in s41
    assert "--context-length 131072" in _section("3. ")
    assert "HERMES_MODEL_API_KEY" in s41


def test_api_key_value_never_printed():
    s41 = _section("4.1 Install Hermes Agent")
    for bad in ("cat ~/.hermes/.env", "cat $HOME/.hermes/.env", 'cat "$HOME/.hermes/.env"',
                "echo $HERMES_MODEL_API_KEY", "config get model.api_key"):
        assert bad not in s41


def test_verify_step():
    s41 = _section("4.1 Install Hermes Agent")
    assert "\"$HERMES_BIN\" -z 'Reply with exactly: OK'" in s41
    assert "zero-token" not in s41.lower()  # f6: it sends a real prompt
    assert "service_manager_unavailable" in s41


def test_headless_gateway_section():
    s42 = _section("4.2 The gateway LaunchAgent")
    assert "Headless mode (no GUI login)" in s42
    assert "gateway run" in s42 and "nohup" in s42 and "< /dev/null" in s42
    assert "pgrep -fl 'hermes gateway run'" in s42
    assert "does not run at boot" in s42 and "factory-boot-recover" in s42
    assert "ops/install.sh" in s42 and "WARN: LaunchAgent bootstrap failed" in s42
    # r1-f3: no unverified claims about `gateway ensure`, and no promise that rounds work headless.
    assert "gateway ensure" not in s42
    assert "works normally" not in s42


# ---------- ops/install.sh ----------

FAKE_HERMES = """#!/bin/sh
[ "$1" = "--version" ] && { echo "Hermes Agent v0.23.5"; exit 0; }
exit 0
"""

# launchctl: nothing is ever loaded; bootstrap fails like a domain without an Aqua session.
FAKE_LAUNCHCTL_125 = """#!/bin/sh
echo "$*" >> "$LC_LOG"
case "$1" in
  print) exit 113 ;;
  bootstrap) echo "Bootstrap failed: 125: Domain does not support specified action" >&2; exit 125 ;;
  *) exit 0 ;;
esac
"""

FAKE_LAUNCHCTL_OK = """#!/bin/sh
echo "$*" >> "$LC_LOG"
[ "$1" = print ] && exit 113
exit 0
"""


def _run_install(tmp_path, launchctl: str, extra_env: dict | None = None):
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    hb = home / ".local" / "bin"
    hb.mkdir(parents=True)
    (hb / "hermes").write_text(FAKE_HERMES)
    (hb / "hermes").chmod(0o755)
    fbin = tmp_path / "bin"
    fbin.mkdir()
    (fbin / "brew").write_text("#!/bin/sh\nexit 0\n")
    (fbin / "brew").chmod(0o755)
    lc = tmp_path / "launchctl"
    lc.write_text(launchctl)
    lc.chmod(0o755)
    env = dict(os.environ, HOME=str(home), PATH=f"{fbin}:{os.environ['PATH']}", LAUNCHCTL=str(lc),
               LC_LOG=str(tmp_path / "lc.log"), PY=sys.executable, TMPDIR=str(tmp_path),
               FACTORY_PYTHON=sys.executable)  # factory-130 model-choice lookup imports factory.model
    for k in ("LAUNCH_AGENTS_DIR", "SERVE_PY", "HERMES_BIN", "MODEL_ENDPOINTS", "FACTORY_MODEL_CHOICE"):
        env.pop(k, None)
    env.update(extra_env or {})
    return subprocess.run(["bash", str(INSTALL_SH)], env=env, capture_output=True, text=True, timeout=180)


def test_install_warns_when_bootstrap_fails_125(tmp_path):
    res = _run_install(tmp_path, FAKE_LAUNCHCTL_125)
    assert res.returncode == 0, res.stderr
    out = res.stdout
    # launchagents.sh output is still shown (streamed through tee)
    assert "com.example.factory-boot-recover: bootstrap failed rc=125" in out
    warn = [l for l in out.splitlines() if l.startswith("WARN: LaunchAgent bootstrap failed for:")]
    assert len(warn) == 1, out
    assert "com.example.factory-boot-recover" in warn[0] and "docs/SETUP.md section 4.2" in warn[0]
    # the final summary does not report "complete" silently
    lines = out.splitlines()
    done = lines.index("=== Factory Ops Installation Complete ===")
    assert any(l.startswith("WARNING: not all LaunchAgents are loaded") for l in lines[:done])
    assert "bootstrap gui/" in (tmp_path / "lc.log").read_text()
    assert not list(tmp_path.glob("factory-launchagents.*")), "temp log must be removed"


def test_install_no_warn_when_bootstrap_succeeds(tmp_path):
    res = _run_install(tmp_path, FAKE_LAUNCHCTL_OK)
    assert res.returncode == 0, res.stderr
    assert "com.example.factory-boot-recover: loaded" in res.stdout
    assert "WARN: LaunchAgent" not in res.stdout
    assert "WARNING: not all LaunchAgents" not in res.stdout


def test_install_warns_and_continues_when_launchagents_sh_fails(tmp_path):
    """r1-f4: a failing launchagents.sh must not abort install.sh (set -e) and must print a WARN with its rc."""
    failing_py = tmp_path / "failing-py"
    failing_py.write_text("#!/bin/sh\necho 'boom' >&2\nexit 3\n")
    failing_py.chmod(0o755)
    res = _run_install(tmp_path, FAKE_LAUNCHCTL_OK, {"PY": str(failing_py)})
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WARN: LaunchAgents setup failed (rc=3)" in res.stdout
    assert "boom" in res.stdout  # stderr of launchagents.sh is shown too
    assert "=== Factory Ops Installation Complete ===" in res.stdout
    assert "WARNING: not all LaunchAgents are loaded" in res.stdout
