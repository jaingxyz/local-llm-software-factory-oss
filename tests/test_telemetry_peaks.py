"""Tests for the factory-43h2 telemetry peaks.

  - wired sampler: vm_stat parsing, peak tracking, CLI with a fake vm_stat on PATH
  - prompt_tokens_peak: per-call max from PromptPeakHook, emitted on `Session complete:`,
    parsed (last line wins) from a fixture log
  - round-telemetry row: peaks filled; sampler failure / other engines => null peaks
  - bash: start_wired_sampler + fin() write a row with wired_peak_gib
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from factory.selftune import telemetry, wired_sampler as ws

REPO_ROOT = Path(__file__).resolve().parents[1]
JOB_SH = REPO_ROOT / "ops" / "hermes" / "factory-job.sh"
GIB = 1024 ** 3

VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               12345.
Pages active:                            200000.
Pages wired down:                        {wired}.
Pages occupied by compressor:              1000.
"""


def _fake_vm_stat_bin(tmp_path: Path, wired: int) -> Path:
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    f = d / "vm_stat"
    f.write_text("#!/bin/sh\ncat <<'EOF'\n" + VM_STAT.format(wired=wired) + "EOF\n")
    f.chmod(0o755)
    return d


# ── sampler ───────────────────────────────────────────────────────────

def test_parse_vm_stat_wired_pages():
    assert ws.parse_vm_stat(VM_STAT.format(wired=65536)) == (16384, 65536)
    assert ws.parse_vm_stat("garbage") == (0, 0)


def test_run_tracks_peak_and_stops_when_pid_gone(tmp_path):
    out = tmp_path / "c.r1.wired.json"
    seq = iter([1 * GIB, None, 3 * GIB, 2 * GIB])  # None = a failed vm_stat read
    alive = iter([True, True, True, True, False])
    peak = ws.run(123, str(out), interval=0, sample=lambda: next(seq),
                  alive=lambda pid: next(alive), sleep=lambda s: None)
    assert peak == 3 * GIB
    d = json.loads(out.read_text())
    assert d["wired_peak_bytes"] == 3 * GIB and d["wired_peak_gib"] == 3.0
    assert not list(tmp_path.glob("*.tmp.*"))  # atomic write leaves no temp file


def test_run_writes_nothing_when_every_sample_fails(tmp_path):
    out = tmp_path / "w.json"
    alive = iter([True, True, False])
    assert ws.run(1, str(out), 0, sample=lambda: None, alive=lambda p: next(alive),
                  sleep=lambda s: None) is None
    assert not out.exists()


def test_cli_with_fake_vm_stat_exits_when_job_pid_gone(tmp_path):
    bindir = _fake_vm_stat_bin(tmp_path, wired=131072)  # 131072 * 16 KiB = 2 GiB
    job = subprocess.Popen(["sleep", "2"])
    out = tmp_path / "c.r1.wired.json"
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "PYTHONPATH": str(REPO_ROOT)}
    p = subprocess.Popen([sys.executable, "-m", "factory.selftune.wired_sampler", "--pid", str(job.pid),
                          "--out", str(out), "--interval", "0.2"],
                         env=env, stderr=subprocess.PIPE, text=True)
    job.wait()  # reap the "job" so it is really gone (not a zombie)
    _, err = p.communicate(timeout=30)
    assert p.returncode == 0, err
    assert json.loads(out.read_text())["wired_peak_gib"] == 2.0


# ── prompt_tokens_peak (strands) ──────────────────────────────────────

def _after_call(n):
    msg = {"role": "assistant", "content": [], "metadata": {"usage": {"inputTokens": n, "outputTokens": 1}}}
    return SimpleNamespace(stop_response=SimpleNamespace(message=msg, stop_reason="end_turn"))


def test_prompt_peak_hook_keeps_per_call_max():
    from factory.engine import strands_session as ss
    ss._PEAK["prompt_tokens"] = None
    h = ss.PromptPeakHook()
    for ev in (_after_call(1200), _after_call(9000), _after_call(4000),
               SimpleNamespace(stop_response=None), SimpleNamespace()):  # failed calls are ignored
        h.on_after_model_call(ev)
    assert ss._PEAK["prompt_tokens"] == 9000


def test_session_complete_line_carries_prompt_tokens_peak(tmp_path, capsys):
    from factory.engine import strands_session as ss
    h = ss.PromptPeakHook()

    def agent(p):
        for n in (500, 7000, 3000):  # three model calls in one turn
            h.on_after_model_call(_after_call(n))
        ss.write_file("out.txt", "ok")
        return SimpleNamespace(message={"role": "assistant", "content": [{"text": "done"}]},
                               metrics=SimpleNamespace(accumulated_usage={"inputTokens": 10500,
                                                                          "outputTokens": 3}))

    pf = tmp_path / "prompt.txt"
    pf.write_text("task")
    assert ss._strands_session(str(tmp_path), str(pf), agent_factory=lambda: agent) == 0
    out = capsys.readouterr().out
    assert telemetry.parse_prompt_tokens_peak(out) == 7000


def test_parse_prompt_tokens_peak_from_fixture_log():
    log = "\n".join([
        "ENGINE START engine=strands",
        'Session complete: {"kind": "session", "tool_calls": 2, "prompt_tokens_peak": 4096}',
        "Final assistant text:\n{not json}",
        'Session complete: {"kind": "session", "tool_calls": 5, "prompt_tokens_peak": 12000} trailing}',
        "ENGINE EXIT 0",
    ])
    # Last line wins; the trailing `}` makes it malformed => None, not the earlier 4096.
    assert telemetry.parse_prompt_tokens_peak(log) is None
    log = log.replace(" trailing}", "")
    assert telemetry.parse_prompt_tokens_peak(log) == 12000
    assert telemetry.parse_prompt_tokens_peak('Session complete: {"prompt_tokens_peak": null}') is None
    assert telemetry.parse_prompt_tokens_peak("no summary here") is None


# ── round-telemetry hook ──────────────────────────────────────────────

def _hook(tmp_path, engine, log_text, wired=None):
    from factory.runner import hooks
    log = tmp_path / "c1.r2.log"
    log.write_text(log_text)
    if wired is not None:
        (tmp_path / "c1.r2.wired.json").write_text(wired)
    assert hooks.main(["round-telemetry", "--card", "c1", "--engine", engine, "--round", "2",
                       "--tasks-dir", str(tmp_path), "--log", str(log), "--status", "done"]) == 0
    (row,) = telemetry.read_rows()
    return row


STRANDS_LOG = 'ENGINE START\nSession complete: {"kind": "session", "prompt_tokens_peak": 8192}\nENGINE EXIT 0\n'


def test_hook_fills_both_peaks(tmp_path):
    r = _hook(tmp_path, "strands", STRANDS_LOG, wired=json.dumps({"wired_peak_gib": 41.5}))
    assert (r["prompt_tokens_peak"], r["wired_peak_gib"]) == (8192, 41.5)


def test_hook_sampler_failure_still_writes_row_with_null_peaks(tmp_path):
    # No sampler file (never started / crashed) and no Session complete line.
    r = _hook(tmp_path, "strands", "ENGINE START\nSession error: boom\n")
    assert r["card"] == "c1" and r["prompt_tokens_peak"] is None and r["wired_peak_gib"] is None


def test_hook_corrupt_sampler_file_gives_null_wired_peak(tmp_path):
    r = _hook(tmp_path, "strands", STRANDS_LOG, wired="{half")
    assert r["prompt_tokens_peak"] == 8192 and r["wired_peak_gib"] is None


def test_hook_other_engines_prompt_peak_null(tmp_path):
    r = _hook(tmp_path, "claude", STRANDS_LOG, wired=json.dumps({"wired_peak_gib": 30.0}))
    assert r["prompt_tokens_peak"] is None and r["wired_peak_gib"] == 30.0


# ── bash: shipped start_wired_sampler + fin() ────────────────────────

def test_bash_sampler_started_and_stopped_row_has_wired_peak(tmp_path):
    lines = JOB_SH.read_text().splitlines()
    pick = lambda p: next(i for i, l in enumerate(lines) if l.startswith(p))
    f, t, s = pick("fin(){"), pick("telemetry_write(){"), pick("start_wired_sampler(){")
    funcs = "\n".join(lines[f:f + 2] + [lines[t], lines[s - 1], lines[s]])
    home = tmp_path / "home"
    jobs = home / ".hermes" / "handoffs" / "jobs"
    jobs.mkdir(parents=True)
    S = jobs / "c.r1"
    pre = (f'card=c engine=strands round=1 mode=build WD="" ME=$$ PY="{sys.executable}"\n'
           f'T="{tmp_path}" J="{jobs}" S="{S}" log="{S}.log" WT="{REPO_ROOT}" R="{REPO_ROOT}"\n'
           'rep(){ :; }; oom_check(){ :; }; coder_fallback(){ :; }\n')
    body = ('start_wired_sampler; echo "WS=$WS" > "$S.ws"\n'
            'for i in $(seq 100); do [ -f "$S.wired.json" ] && break; sleep 0.1; done\n'
            'erc=0; trc=0; v=APPROVE; echo "done engine=strands tests=0" > "$S.status"\nexit 0\n')
    env = {**os.environ, "HOME": str(home), "HERMES_HOME": str(home / ".hermes"),
           "PYTHONPATH": str(REPO_ROOT), "PATH": f"{_fake_vm_stat_bin(tmp_path, 196608)}:{os.environ['PATH']}"}
    script = pre + funcs + "\ntrap 'rc=$?; trap - EXIT; fin $rc exit' EXIT\n" + body
    p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60, env=env)
    assert p.returncode == 0, p.stderr
    rows = [json.loads(l) for l in (home / ".hermes" / "state" / "round-telemetry.jsonl").read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["wired_peak_gib"] == 3.0  # 196608 * 16 KiB
    pid = int((jobs / "c.r1.ws").read_text().split("=")[1])
    for _ in range(50):  # fin() killed the sampler
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        raise AssertionError("sampler still running after fin()")
