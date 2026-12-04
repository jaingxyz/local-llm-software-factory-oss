"""factory-62: safe headless agy coder mode. Mocks only: a fake agy binary records argv;
no real agy, no network."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from factory.runner import agy_probe, agy_safe
from factory.runner.agy_probe import probe as real_probe  # bound before conftest stubs it

ROOT = Path(__file__).resolve().parents[1]
JOB_SH = ROOT / "ops" / "hermes" / "factory-job.sh"
ENGINES = ROOT / "config" / "engines.yaml"
PY = "/venv/bin/python"


# --- static guard: no permission-skip flag on any agy invocation ---------------------------

_AGY_CALL = re.compile(r"(?:^|[\s;&|(`])agy\s+(?:-p|--print|--prompt)\b")


def _agy_lines():
    files = sorted((ROOT / "ops").rglob("*.sh")) + sorted((ROOT / "scripts").rglob("*.sh"))
    for f in files:
        for i, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
            if _AGY_CALL.search(line) and not line.lstrip().startswith("#"):
                yield f"{f.relative_to(ROOT)}:{i}", line


def test_runner_has_agy_invocations_to_check():
    where = [w for w, _ in _agy_lines() if w.startswith("ops/hermes/factory-job.sh")]
    assert len(where) >= 2  # build path and review path


@pytest.mark.parametrize("where,line", list(_agy_lines()))
def test_no_agy_invocation_has_a_permission_skip_flag(where, line):
    for flag in agy_safe.SKIP_FLAGS:
        assert flag not in line, f"{where}: agy invoked with {flag}"


def test_engines_yaml_agy_command_is_safe():
    cmd = yaml.safe_load(ENGINES.read_text())["engines"]["antigravity"]["cmd"]
    assert not agy_safe.has_skip_flag(cmd)
    joined = " ".join(cmd)
    assert "--mode accept-edits" in joined and "--sandbox" in cmd and "--settings" in cmd
    assert not any(f in ENGINES.read_text() for f in agy_safe.SKIP_FLAGS)


def test_has_skip_flag_variants():
    assert agy_safe.has_skip_flag(["--dangerously-skip-permissions"])
    assert agy_safe.has_skip_flag(["--dangerously-skip-permissions=true"])
    assert agy_safe.has_skip_flag(["--yolo"])
    assert not agy_safe.has_skip_flag(["--mode", "accept-edits", "--sandbox"])


# --- settings + argv ---------------------------------------------------------------------

def test_settings_allowlist(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    s = agy_safe.build_settings(str(wt), PY, home="$HOME")
    allow, deny = s["permissions"]["allow"], s["permissions"]["deny"]
    real = os.path.realpath(wt)
    assert f"read_file({real})" in allow and f"write_file({real})" in allow
    assert f"command(PYTHONDONTWRITEBYTECODE=1 {PY} -m pytest -q -p no:cacheprovider tests)" in allow
    for sub in ("status", "diff", "log", "show", "add", "commit"):
        assert f"command(git {sub}:*)" in allow
    # No wildcard grants and nothing outside the worktree.
    assert not any(r in allow for r in ("command(*)", "read_file(*)", "write_file(*)", "read_file(/)"))
    assert [r for r in allow if r.startswith(("read_file", "write_file"))] == [f"read_file({real})", f"write_file({real})"]
    pytest_rules = [r for r in allow if r.startswith("command(") and "pytest" in r]
    assert pytest_rules == [f"command(PYTHONDONTWRITEBYTECODE=1 {PY} -m pytest -q -p no:cacheprovider tests)"]
    for d in ("git push", "git checkout", "git reset", "rm", "curl", "wget", "ssh", "gh"):
        assert f"command({d}:*)" in deny and f"command({d})" in deny
    assert "write_file($HOME/.hermes)" in deny
    assert not set(allow) & set(deny)


def test_build_argv_is_safe():
    argv = agy_safe.build_argv("do --dangerously-skip-permissions things", "/s.json")
    assert argv[:3] == ["agy", "-p", "do --dangerously-skip-permissions things"]
    assert argv[3:] == ["--mode", "accept-edits", "--sandbox", "--settings", "/s.json",
                        "--output-format", "json", "--print-timeout", "40m"]


def test_settings_cli_writes_json(tmp_path):
    out = tmp_path / "j" / "card.r1.agy-settings.json"
    assert agy_safe.main(["settings", "--worktree", str(tmp_path), "--python", PY, "--out", str(out)]) == 0
    assert json.loads(out.read_text())["permissions"]["allow"]


# --- factory-job.sh agy build branch, run against a fake agy -------------------------------

def _agy_branch() -> str:
    sh = JOB_SH.read_text()
    start = sh.index('  if [ "$engine" = agy ]; then')
    end = sh.index('  elif [ -n "$SCOPE_ROOT" ]; then')  # factory-64 scoped claude/strands/hermes branch
    return sh[start:end] + "  fi\n"


def _run_branch(tmp_path, agy_body: str, py_ok: bool = True):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    argv_file = tmp_path / "argv.json"
    stdin_file = tmp_path / "stdin.txt"
    (bindir / "agy").write_text(
        "#!/usr/bin/env python3\nimport json, sys\n"
        f"json.dump(sys.argv[1:], open({str(argv_file)!r}, 'w'))\n"
        f"open({str(stdin_file)!r}, 'w').write(sys.stdin.read())\n"
        f"{agy_body}\n")
    (bindir / "agy").chmod(0o755)
    wt = tmp_path / "wt"
    wt.mkdir()
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    prompt = jobs / "c.r1.prompt"
    prompt.write_text("build the thing")
    import sys as _sys
    py = _sys.executable if py_ok else "/nonexistent/python"
    script = (
        "set -u\n"
        f"PATH={bindir}:$PATH\n"
        f"PY={py!r}; WT={str(wt)!r}; S={str(jobs / 'c.r1')!r}; P={str(prompt)!r}; round=1; engine=agy\n"
        f"rep(){{ echo \"REP $*\" >> {str(tmp_path / 'rep.log')!r}; }}\n"
        + _agy_branch() + 'echo "ERC=$erc"\n')
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
    res = subprocess.run(["bash", "-c", script], cwd=str(ROOT), capture_output=True, text=True,
                         env=env, timeout=60)
    argv = json.loads(argv_file.read_text()) if argv_file.exists() else None
    rep = (tmp_path / "rep.log").read_text() if (tmp_path / "rep.log").exists() else ""
    return res, argv, jobs, rep, stdin_file


def test_job_agy_branch_fake_binary_argv(tmp_path):
    res, argv, jobs, rep, stdin_file = _run_branch(tmp_path, "print('{\"status\": \"ok\"}')")
    assert "ERC=0" in res.stdout, res.stdout + res.stderr
    assert argv is not None
    assert not agy_safe.has_skip_flag(argv)
    settings = str(jobs / "c.r1.agy-settings.json")
    assert argv == ["-p", "build the thing", "--mode", "accept-edits", "--sandbox", "--settings", settings,
                    "--output-format", "json", "--print-timeout", "40m"]
    data = json.loads(Path(settings).read_text())
    assert f"write_file({os.path.realpath(tmp_path / 'wt')})" in data["permissions"]["allow"]
    assert stdin_file.read_text() == ""  # stdin=/dev/null
    assert (jobs / "c.r1.agy.out").exists() and not rep
    # r2: output is tee'd into the round log live, not copied after exit
    assert '{"status": "ok"}' in res.stdout
    assert '{"status": "ok"}' in (jobs / "c.r1.agy.out").read_text()


def test_job_agy_branch_reports_permission_auto_denied(tmp_path):
    body = ("print('a tool required the \"command\" permission that headless mode cannot prompt for, "
            "so it was auto-denied'); sys.exit(1)")
    res, argv, jobs, rep, _ = _run_branch(tmp_path, body)
    assert "ERC=1" in res.stdout
    assert "AGY BUILD: permission auto-denied in headless mode" in res.stdout
    assert "needs-action" in rep and "permission auto-denied" in rep


def test_job_agy_branch_no_settings_no_engine(tmp_path):
    res, argv, _, _, _ = _run_branch(tmp_path, "pass", py_ok=False)
    assert argv is None  # agy never started
    assert "ERC=2" in res.stdout and "AGY SAFE SETTINGS FAILED" in res.stdout


# --- probe ---------------------------------------------------------------------------------

class P:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr = rc, out, ""


SAFE_HELP = ("Usage of agy:\n  --mode  Set the agent execution mode\n  --print  Run a prompt\n"
             "  --print-timeout  limit\n  --sandbox  sandbox\n  --settings  session settings\n")


def _runner(help_out):
    def run(cmd, timeout):
        return P(out=help_out) if cmd[1] == "--help" else P(out="gemini-4\n")
    return run


def test_probe_requires_safe_flags():
    assert real_probe(agy_bin="/fake/agy", runner=_runner(SAFE_HELP)).ok
    for flag in ("--mode", "--sandbox", "--settings"):
        res = real_probe(agy_bin="/fake/agy", runner=_runner(SAFE_HELP.replace(f"  {flag} ", "  ")))
        assert not res.ok and flag in res.reason


def test_probe_no_longer_requires_skip_flag():
    assert "--dangerously-skip-permissions" not in agy_probe.REQUIRED_FLAGS


def test_classify_log_cli(tmp_path, capsys):
    log = tmp_path / "agy.out"
    log.write_text('jetski: a tool required the "read_file" permission that headless mode cannot '
                   "prompt for, so it was auto-denied.\n")
    assert agy_probe.main(["--classify-log", str(log)]) == 0
    assert capsys.readouterr().out.strip() == "permission auto-denied in headless mode"
    log.write_text("all good\n")
    assert agy_probe.main(["--classify-log", str(log)]) == 0
    assert capsys.readouterr().out == ""
    assert agy_probe.main(["--classify-log", str(tmp_path / "missing")]) == 0
