"""factory-113: ops/setup/verify-install.sh against a fake HOME and fake binaries (no real host state).

Every fixture lives under tmp_path. PATH is fake_bin + /usr/bin:/bin only, so the real brew/gh/hermes are never
run. curl/wget/nc are stubs that record any call in a marker file, which lets the tests prove no network call is
made without --online.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ops" / "setup" / "verify-install.sh"

CRONS = ["factory-kanban-orchestrator", "factory-status-reaper", "factory-requests", "factory-retro"]
HERMES_FILES = [
    "lib/toolchain.sh", "scripts/factory-job.sh", "scripts/factory-status-reaper.sh", "scripts/new-round.sh",
    "bin/new-round.sh", "bin/factory-merge-pr.sh", "bin/factory-review-merge-gate.sh", "bin/factory-report.sh",
    "bin/factory-boot-recover.sh", "bin/factory-wait-for-idle-then.sh", "bin/factory-detach.sh",
    "bin/factory-run-round.sh", "bin/factory-memgate.sh", "bin/factory-runtime-cap.py",
]
ENDPOINTS_YAML = """MODEL_ENDPOINT: rapid-mlx-local
endpoints:
  rapid-mlx-local:
    base_url: http://127.0.0.1:8000/v1
    model: qwen3.6-35b-4bit
  lora-candidate:
    base_url: http://127.0.0.1:8001/v1
"""


def _exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)


class Fixture:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.bin = tmp_path / "bin"
        self.net_log = tmp_path / "network-calls.log"
        self.home.mkdir()
        self.bin.mkdir()
        self.repo = self.home / "code" / "local-llm-software-factory"
        self.hermes = self.home / ".hermes" / "hermes-agent" / "venv" / "bin" / "hermes"
        self.py = self.home / ".venvs" / "factory" / "bin" / "python"
        self.clt = tmp_path / "CommandLineTools"
        self.frontier = "none configured (optional)"
        self.frontier_extra: list[str] = []
        self.gateway_text = "Gateway service is loaded and running"
        self.launchctl_state = ""  # "" = launchctl prints nothing (job not found)
        self.brew_log = tmp_path / "brew-calls.log"
        self.formulae = ["colima", "docker", "gh", "python@3.14"]
        self.path_tail = "/usr/bin:/bin"

    def build(self, *, hermes=True, crons=tuple(CRONS), scripts=True, endpoints=True, model_up=False):
        b = self.bin
        self.clt.mkdir(exist_ok=True)
        _exe(b / "xcode-select", f'[ "$1" = "-p" ] && echo "{self.clt}"\n')
        formula_lines = "".join(f'echo "{f}"; ' for f in self.formulae)
        _exe(b / "brew", f'echo "brew $* NO_API=${{HOMEBREW_NO_INSTALL_FROM_API:-}}" >> "{self.brew_log}"\n'
                         '[ "$1" = "--version" ] && echo "Homebrew 4.3.0" && exit 0\n'
                         f'[ "$1" = "list" ] && [ "$2" = "--formula" ] && {{ {formula_lines}exit 0; }}\n'
                         '[ "$1" = "list" ] && [ "$2" = "--cask" ] && exit 0\n'
                         '[ "$1" = "bundle" ] && exit 0\nexit 0\n')
        _exe(b / "launchctl", f'[ -n "{self.launchctl_state}" ] && echo "	state = {self.launchctl_state}"\n'
                              'exit 0\n')
        _exe(b / "gh", 'echo "gh version 2.50.0"\n')
        _exe(b / "python3.14", 'echo "Python 3.14.0"\n')
        _exe(b / "git", 'echo "git version 2.45.0"\nexit 0\n')
        for tool in ("wget", "nc", "ssh"):
            _exe(b / tool, f'echo "{tool} $*" >> "{self.net_log}"\nexit 7\n')
        if model_up:
            _exe(b / "curl", f'echo "curl $*" >> "{self.net_log}"\necho \'{{"data":[{{"id":"m"}}]}}\'\n')
        else:
            _exe(b / "curl", f'echo "curl $*" >> "{self.net_log}"\nexit 7\n')

        (self.repo / "ops").mkdir(parents=True)
        (self.repo / "ops" / "Brewfile").write_text(
            '# deps\nbrew "colima"\nbrew "docker"\nbrew "gh"\nbrew "python@3.14"\n')
        (self.repo / ".git").mkdir()
        (self.repo / "factory").mkdir()
        (self.repo / "config").mkdir()
        if endpoints:
            (self.repo / "config" / "model-endpoints.yaml").write_text(ENDPOINTS_YAML)

        extra = "".join(f'echo "{x}"; ' for x in self.frontier_extra)
        _exe(self.py, '[ "$1" = "-c" ] && exit 0\n'
                      f'[ "$1" = "-m" ] && [ "$2" = "factory.runner.frontier_cli" ] && '
                      f'{{ echo "frontier CLI: {self.frontier}"; {extra}exit 0; }}\nexit 1\n')

        if hermes:
            cron_lines = "".join(f'  echo "  Name:      {c}"\n' for c in crons)
            _exe(self.hermes,
                 'case "$1" in\n'
                 '  --version) echo "Hermes Agent v0.23.3" ;;\n'
                 f'  gateway) echo "{self.gateway_text}" ;;\n'
                 f'  cron)\n{cron_lines}  ;;\n'
                 'esac\n')
        if scripts:
            for f in HERMES_FILES:
                p = self.home / ".hermes" / f
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("#!/bin/bash\n")
        return self

    def hide_system_tool(self, prefix: str, sources=("/usr/bin", "/bin")) -> None:
        """Make a tool the host happens to ship in /usr/bin or /bin invisible (a CI runner may have
        its own python3.14): PATH's tail becomes a directory of links to everything else.

        On usr-merged Linux, /bin is /usr/bin, so the same name is seen twice. Path.exists() is
        false for a dangling symlink, so a second pass would raise FileExistsError; skip any
        name that is already present, including dangling links.
        """
        shadow = self.tmp / "sysbin"
        shadow.mkdir(exist_ok=True)
        for d in sources:
            root = Path(d)
            for entry in root.iterdir() if root.is_dir() else ():
                dest = shadow / entry.name
                if dest.exists() or dest.is_symlink():
                    continue
                if entry.name.startswith(prefix):
                    continue
                dest.symlink_to(entry)
        self.path_tail = str(shadow)

    def run(self, *args: str) -> subprocess.CompletedProcess:
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:{self.path_tail}",
            "LANG": "en_US.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        return subprocess.run(["/bin/bash", str(SCRIPT), *args], capture_output=True, text=True,
                              env=env, timeout=60)


def sections(out: str) -> dict[str, str]:
    res = {}
    for line in out.splitlines():
        m = re.match(r"^(§[0-9.]+) .*?: (PASS|FAIL|SKIP) — ", line)
        if m:
            res[m.group(1)] = m.group(2)
    return res


@pytest.fixture
def fx(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path)


def test_all_present_passes(fx):
    r = fx.build().run()
    s = sections(r.stdout)
    assert r.returncode == 0, r.stdout + r.stderr
    for sec in ("§1", "§2", "§4", "§5"):
        assert s[sec] == "PASS", r.stdout
    assert s["§3"] == "SKIP"
    assert s["§6.2"] == "SKIP"
    assert "Result: all required sections passed." in r.stdout
    assert "End-to-end card: not possible here yet" in r.stdout


def test_one_line_per_section(fx):
    r = fx.build().run()
    assert list(sections(r.stdout)) == ["§1", "§2", "§3", "§4", "§5", "§6.2"]


def test_missing_hermes_fails_section_4(fx):
    r = fx.build(hermes=False).run()
    s = sections(r.stdout)
    assert r.returncode == 1
    assert s["§4"] == "FAIL"
    assert s["§1"] == s["§2"] == s["§5"] == "PASS"
    assert "hermes-agent/venv/bin/hermes not found" in r.stdout


def test_missing_cron_fails_section_4(fx):
    r = fx.build(crons=CRONS[:3]).run()
    assert r.returncode == 1
    assert sections(r.stdout)["§4"] == "FAIL"
    assert "missing: factory-retro" in r.stdout


def test_missing_factory_script_fails_section_5(fx):
    fx.build()
    (fx.home / ".hermes" / "bin" / "factory-detach.sh").unlink()
    r = fx.run()
    assert r.returncode == 1
    assert sections(r.stdout)["§5"] == "FAIL"
    assert "bin/factory-detach.sh" in r.stdout


def test_missing_prereq_fails_section_1(fx):
    fx.build()
    (fx.bin / "python3.14").unlink()
    fx.hide_system_tool("python3.14")
    r = fx.run()
    assert r.returncode == 1
    assert sections(r.stdout)["§1"] == "FAIL"


def test_hide_system_tool_tolerates_duplicate_dangling_names(tmp_path):
    """usr-merged Linux lists /bin and /usr/bin as the same files; a dangling symlink
    makes Path.exists() false, so the second pass must not try to link the name again."""
    fx = Fixture(tmp_path)
    a = tmp_path / "usrbin"
    b = tmp_path / "bindir"
    a.mkdir()
    b.mkdir()
    (a / "ok").write_text("x")
    (a / "dangling").symlink_to(tmp_path / "missing-target")
    (b / "ok").write_text("x")
    (b / "dangling").symlink_to(tmp_path / "missing-target")
    (b / "python3.14").write_text("hide me")
    fx.hide_system_tool("python3.14", sources=(a, b))
    shadow = tmp_path / "sysbin"
    assert (shadow / "ok").is_symlink()
    assert (shadow / "dangling").is_symlink()
    assert not (shadow / "python3.14").exists()
    assert not (shadow / "python3.14").is_symlink()


def test_no_model_is_skip_not_fail_offline(fx):
    r = fx.build().run()
    assert sections(r.stdout)["§3"] == "SKIP"
    assert r.returncode == 0


def test_no_model_is_skip_not_fail_online(fx):
    r = fx.build(model_up=False).run("--online")
    assert sections(r.stdout)["§3"] == "SKIP"
    assert "expected on a small machine" in r.stdout
    assert r.returncode == 0


def test_model_not_configured_is_skip(fx):
    r = fx.build(endpoints=False).run("--online")
    assert sections(r.stdout)["§3"] == "SKIP"
    assert "not configured" in r.stdout
    assert r.returncode == 0


def test_online_reachable_model_passes(fx):
    r = fx.build(model_up=True).run("--online")
    assert sections(r.stdout)["§3"] == "PASS"
    assert "End-to-end card: an engine is available" in r.stdout
    assert "curl -sf -m 5 http://127.0.0.1:8000/v1/models" in fx.net_log.read_text()


def test_require_model_fails_when_unreachable(fx):
    r = fx.build(model_up=False).run("--online", "--require-model")
    assert sections(r.stdout)["§3"] == "FAIL"
    assert r.returncode == 1


def test_no_network_without_online(fx):
    fx.build(model_up=True)
    r = fx.run()
    assert r.returncode == 0
    assert not fx.net_log.exists(), fx.net_log.read_text()


def test_brew_never_bundle_or_no_api(fx):
    """Finding r2-f1: no `brew bundle` (may resolve formulae over the network) and no HOMEBREW_NO_INSTALL_FROM_API
    (would clone homebrew/core); the Brewfile is checked against `brew list` only."""
    r = fx.build().run()
    assert r.returncode == 0, r.stdout
    calls = fx.brew_log.read_text().splitlines()
    assert calls, "brew stub was never called"
    assert not any(c.startswith("brew bundle") for c in calls), calls
    assert all(c.endswith("NO_API=") for c in calls), calls
    assert any(c.startswith("brew list --formula") for c in calls), calls
    assert "HOMEBREW_NO_INSTALL_FROM_API=" not in SCRIPT.read_text()
    assert "brew bundle check" not in SCRIPT.read_text().replace("`brew bundle check` is NOT used", "")


def test_brewfile_entry_missing_fails_section_2(fx):
    fx.formulae = ["colima", "gh", "python@3.14"]
    r = fx.build().run()
    assert r.returncode == 1
    assert sections(r.stdout)["§2"] == "FAIL"
    assert "not installed: docker" in r.stdout


def test_gateway_detail_names_matched_pattern(fx):
    r = fx.build().run()
    assert "[matched 'loaded']" in r.stdout


def test_gateway_negative_pattern_fails(fx):
    fx.gateway_text = "Gateway is not running"
    r = fx.build().run()
    assert sections(r.stdout)["§4"] == "FAIL"
    assert "negative pattern 'not running'" in r.stdout


def test_gateway_unloaded_matches_negative(fx):
    """Finding r3-f2: 'unloaded' must be caught by the negative pattern, not match 'loaded'."""
    fx.gateway_text = "Gateway service is unloaded"
    r = fx.build().run()
    assert sections(r.stdout)["§4"] == "FAIL"
    assert "unloaded" in r.stdout


def test_gateway_not_active_matches_negative(fx):
    """Finding r3-f2: 'not active' must be caught by the negative pattern."""
    fx.gateway_text = "Gateway is not active"
    r = fx.build().run()
    assert sections(r.stdout)["§4"] == "FAIL"
    assert "not active" in r.stdout


def test_gateway_unrecognised_text_uses_launchd_state(fx):
    fx.gateway_text = "pid 4242 on :8644"
    fx.launchctl_state = "running"
    r = fx.build().run()
    assert sections(r.stdout)["§4"] == "PASS", r.stdout
    assert "state = running" in r.stdout


def test_gateway_unrecognised_text_and_no_launchd_job_fails(fx):
    fx.gateway_text = "pid 4242 on :8644"
    r = fx.build().run()
    assert sections(r.stdout)["§4"] == "FAIL"
    assert "status not recognised" in r.stdout


def test_frontier_cli_opted_in_passes(fx):
    fx.frontier = "coding: claude; review: claude"
    fx.frontier_extra = ["frontier CLI claude: binary found; sign-in is checked on first use"]
    r = fx.build().run()
    assert sections(r.stdout)["§6.2"] == "PASS"
    assert "End-to-end card: an engine is available" in r.stdout


def test_frontier_cli_binary_missing_is_not_pass(fx):
    """Finding r2-f2: a chosen CLI whose binary is missing must not PASS §6.2 or claim an engine."""
    fx.frontier = "coding: claude; review: claude"
    fx.frontier_extra = ["frontier CLI claude: binary not found; sign-in is checked on first use",
                         "merge-authorizing reviewer: claude (factory-71; other reviews are advisory)"]
    r = fx.build().run()
    assert sections(r.stdout)["§6.2"] == "FAIL"
    assert "End-to-end card: not possible here yet" in r.stdout
    assert r.returncode == 0  # §6.2 is optional


def test_frontier_cli_one_of_two_found_passes(fx):
    fx.frontier = "coding: agy,claude; review: claude"
    fx.frontier_extra = ["frontier CLI agy: binary not found; x", "frontier CLI claude: binary found; x"]
    r = fx.build().run()
    assert sections(r.stdout)["§6.2"] == "PASS"
    assert "End-to-end card: an engine is available" in r.stdout


def test_help_and_unknown_option(fx):
    fx.build()
    h = fx.run("--help")
    assert h.returncode == 0 and "Usage:" in h.stdout
    assert fx.run("--bogus").returncode == 2


def test_bash_syntax():
    assert subprocess.run(["/bin/bash", "-n", str(SCRIPT)]).returncode == 0
    assert SCRIPT.read_text().startswith("#!/bin/bash\n")
