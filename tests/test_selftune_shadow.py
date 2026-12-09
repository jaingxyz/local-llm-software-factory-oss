"""Tests for factory-43h4: self_tuning flag, shadow row, digest section, job wiring.

conftest sets HERMES_HOME=<tmp>/hermes; telemetry is seeded there, so
read_rows() really sees it and the learned-cap path runs.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from factory.flags import self_tuning_mode
from factory.selftune import digest as dg
from factory.selftune import shadow
from factory.selftune.digest import (
    build_section,
    digest_target,
    engine_rates,
    engine_static_caps,
    replace_section,
    write_digest_section,
)
from factory.selftune.paths import digest_path, shadow_path, telemetry_path
from factory.selftune.shadow import compare, main, record_shadow_row, run_selftune_shadow
from factory.selftune.tuner import EngineRecommendation

REPO = Path(__file__).resolve().parents[1]
JOB_SH = REPO / "ops" / "hermes" / "factory-job.sh"


# ==============================================================================
# Helpers
# ==============================================================================


def _flags(tmp_path: Path, mode: str, name: str = "wt", extra: str = "") -> str:
    cfg = tmp_path / name / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    p = cfg / "factory-flags.yaml"
    p.write_text(f"self_tuning: {mode}\n{extra}")
    return str(p)


def _rows():
    """6 approved strands rows (learned cap), 1 strands OOM, 2 hermes rows."""
    rows = [{"v": 1, "card": "c", "round": i, "engine": "strands",
             "prompt_tokens_peak": 10000 + i * 1000, "status": "done",
             "verdict": "APPROVE", "duration_s": 30.0} for i in range(6)]
    rows.append({"v": 1, "card": "c", "round": 7, "engine": "strands",
                 "prompt_tokens_peak": 40000, "status": "failed engine=strands rc=137",
                 "verdict": "NONE", "crash_class": "oom"})
    rows.append({"v": 1, "card": "c", "round": 8, "engine": "hermes",
                 "status": "done", "verdict": "APPROVE"})
    rows.append({"v": 1, "card": "c", "round": 9, "engine": "hermes",
                 "status": "done", "verdict": "CHANGES REQUESTED"})
    return rows


def _seed_telemetry(rows=None) -> Path:
    p = telemetry_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in (rows or _rows())))
    return p


def _shadow_rows():
    p = shadow_path()
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []


# ==============================================================================
# self_tuning_mode()
# ==============================================================================


@pytest.mark.parametrize("value,expected", [
    ("off", "off"), ("shadow", "shadow"), ("on", "on"), ("bogus", "off"),
])
def test_self_tuning_mode(tmp_path, value, expected):
    assert self_tuning_mode(path=_flags(tmp_path, value)) == expected


def test_missing_flag_or_file_is_off(tmp_path):
    p = tmp_path / "f.yaml"
    p.write_text("decider: off\n")
    assert self_tuning_mode(path=str(p)) == "off"
    assert self_tuning_mode(path=str(tmp_path / "missing.yaml")) == "off"


def test_committed_flag_ships_shadow():
    p = REPO / "config" / "factory-flags.yaml"
    assert "self_tuning" in yaml.safe_load(p.read_text())
    assert self_tuning_mode(path=str(p)) == "shadow"


# ==============================================================================
# Off: tuner never called (on is covered by tests/test_selftune_apply.py)
# ==============================================================================


@pytest.mark.parametrize("mode", ["off", "bogus"])
def test_off_never_calls_tuner(tmp_path, monkeypatch, mode):
    _seed_telemetry()

    def boom(*a, **k):
        raise AssertionError("must not be called when self_tuning is off")

    monkeypatch.setattr(shadow, "read_rows", boom)
    monkeypatch.setattr(shadow, "learn", boom)
    monkeypatch.setattr(dg, "write_digest_section", boom)
    assert run_selftune_shadow("c", "strands", flags_path=_flags(tmp_path, mode)) == []
    assert main(["--card", "c", "--engine", "strands", "--flags-path", _flags(tmp_path, mode)]) == 0
    assert not shadow_path().exists() and not digest_path().exists()


# ==============================================================================
# Shadow: row + digest with learned caps, in $HERMES_HOME (never the worktree)
# ==============================================================================


def test_shadow_writes_row_and_digest_in_hermes_home(tmp_path):
    _seed_telemetry()
    flags = _flags(tmp_path, "shadow")
    recs = run_selftune_shadow("card-x", "hermes", flags_path=flags)

    by = {r.engine: r for r in recs}
    assert by["strands"].cap_source == "learned"  # telemetry was really read
    assert by["hermes"].cap_source == "none"      # no hermes prompt cap configured
    assert not (tmp_path / "wt" / "state").exists()  # nothing written next to the flags

    (row,) = _shadow_rows()
    assert row["card"] == "card-x" and row["applied_engine"] == "hermes" and row["mode"] == "shadow"
    assert row["recommended_engine"] == "strands" and row["engine_matches"] is False
    s = {r["engine"]: r for r in row["recommendations"]}["strands"]
    assert s["approve_rate"] == round(6 / 7, 3) and s["oom_rate"] == round(1 / 7, 3)
    assert s["total"] == 7 and s["n"] == 6
    assert s["applied_cap"] == 65536 and s["cap_delta"] == s["cap"] - 65536
    assert s["would_change"] is True
    h = {r["engine"]: r for r in row["recommendations"]}["hermes"]
    assert h["approve_rate"] == 0.5 and h["oom_rate"] == 0.0 and h["applied_cap"] is None

    text = digest_path().read_text()
    assert "## Self-tuning recommendations" in text
    assert "**Engine preference**: strands" in text
    assert "| strands |" in text and "86% (6/7)" in text and "14% (1/7)" in text
    assert "50% (1/2)" in text  # hermes approve rate


def test_shadow_twice_appends_row_replaces_section(tmp_path):
    _seed_telemetry()
    flags = _flags(tmp_path, "shadow")
    run_selftune_shadow("c1", "strands", flags_path=flags)
    run_selftune_shadow("c2", "strands", flags_path=flags)
    assert [r["card"] for r in _shadow_rows()] == ["c1", "c2"]
    assert digest_path().read_text().count("## Self-tuning recommendations") == 1


def test_shadow_no_telemetry_still_writes(tmp_path):
    recs = run_selftune_shadow("c", "strands", flags_path=_flags(tmp_path, "shadow"))
    assert [r.engine for r in recs] == ["strands"] and recs[0].cap_source == "static"
    (row,) = _shadow_rows()
    assert row["recommended_engine"] is None and row["engine_matches"] is None


def test_state_dir_override(tmp_path):
    _seed_telemetry()
    sd = tmp_path / "custom"
    run_selftune_shadow("c", "strands", flags_path=_flags(tmp_path, "shadow"), state_dir=str(sd))
    assert (sd / "self-tuning-shadow.jsonl").exists() and (sd / "self-tuning-digest.md").exists()
    assert not shadow_path().exists()


def test_record_shadow_row_write_error_is_swallowed(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert record_shadow_row("c", "e", [], state_dir=str(blocker / "sub")) is None


def test_cli_exception_never_fails(tmp_path, monkeypatch, capfd):
    def boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(shadow, "learn", boom)
    rc = main(["--card", "c", "--engine", "strands", "--flags-path", _flags(tmp_path, "shadow")])
    assert rc == 0
    assert "SELFTUNE SHADOW error" in capfd.readouterr().err


def test_cli_missing_args(tmp_path, capfd):
    assert main(["--flags-path", _flags(tmp_path, "shadow")]) == 1
    assert "--card and --engine are required" in capfd.readouterr().err


# ==============================================================================
# compare / rates / caps
# ==============================================================================


def test_compare_fields():
    recs = [EngineRecommendation("strands", 20000, "w", 6, "learned"),
            EngineRecommendation("agy", None, "no cap", 0, "none")]
    c = compare(recs, "strands", [], applied_caps={"strands": 20000})
    assert c["recommended_engine"] == "strands" and c["engine_matches"] is True
    s, a = c["recommendations"]
    assert s["cap_delta"] == 0 and s["would_change"] is False
    assert a["applied_cap"] is None and a["cap_delta"] is None and a["would_change"] is False
    assert a["approve_rate"] is None and a["total"] == 0


def test_engine_rates_window():
    rows = [{"engine": "x", "verdict": "APPROVE"}] * 5 + [{"engine": "x", "crash_class": "oom"}] * 5
    assert engine_rates(rows, window=5)["x"] == {
        "total": 5, "approved": 0, "oom": 5, "approve_rate": 0.0, "oom_rate": 1.0}


def test_static_caps_track_strands_session(monkeypatch):
    assert engine_static_caps() == {"strands": 65536}
    monkeypatch.setenv("STRANDS_TOKEN_CAP", "32000")
    assert engine_static_caps() == {"strands": 32000}
    monkeypatch.setenv("STRANDS_TOKEN_CAP", "0")  # <= 0 disables the cap
    assert engine_static_caps() == {}
    monkeypatch.setenv("STRANDS_TOKEN_CAP", "junk")
    assert engine_static_caps() == {"strands": 65536}
    # Same default/env parsing as the engine itself.
    src = (REPO / "factory" / "engine" / "strands_session.py").read_text()
    assert 'os.environ.get("STRANDS_TOKEN_CAP", "65536")' in src


# ==============================================================================
# Digest section
# ==============================================================================


def test_build_section_empty():
    assert "No recommendations" in build_section([], [], applied_caps={})


def test_replace_section_keeps_following_sections():
    old = "# Factory digest\n\n## A\na\n\n## Self-tuning recommendations\nold\n\n## B\nb\n"
    new = replace_section(old, "## Self-tuning recommendations\nnew\n")
    assert new.startswith("# Factory digest\n\n## A\na\n\n## Self-tuning recommendations\nnew\n")
    assert new.endswith("## B\nb\n") and "old" not in new


def test_replace_section_appends_when_absent():
    assert replace_section("# D\n\n## A\na\n", "## Self-tuning recommendations\nx\n") == \
        "# D\n\n## A\na\n\n## Self-tuning recommendations\nx\n"


def test_existing_factory_digest_is_used(tmp_path):
    fd = Path(os.environ["HERMES_HOME"]) / "state" / "factory-digest.md"
    fd.parent.mkdir(parents=True, exist_ok=True)
    fd.write_text("# Factory digest\n\n## Rounds\n3 done\n")
    assert digest_target() == fd
    write_digest_section([EngineRecommendation("strands", 1, "w", 1, "static")], [])
    text = fd.read_text()
    assert text.startswith("# Factory digest\n\n## Rounds\n3 done\n")
    assert "## Self-tuning recommendations" in text
    assert not digest_path().exists()


def test_factory_digest_env(tmp_path, monkeypatch):
    fd = tmp_path / "elsewhere.md"
    fd.write_text("# D\n")
    monkeypatch.setenv("FACTORY_DIGEST", str(fd))
    assert digest_target() == fd
    monkeypatch.setenv("FACTORY_DIGEST", str(tmp_path / "missing.md"))
    assert digest_target() == digest_path()


def test_cli_digest_ignores_flag(tmp_path, capfd):
    _seed_telemetry()
    assert main(["digest"]) == 0
    assert "| strands |" in digest_path().read_text()
    assert str(digest_path()) in capfd.readouterr().out


def test_python_dash_m_entrypoint(tmp_path):
    env = {**os.environ, "HERMES_HOME": os.environ["HERMES_HOME"], "PYTHONDONTWRITEBYTECODE": "1"}
    _seed_telemetry()
    r = subprocess.run([sys.executable, "-m", "factory.selftune", "digest"], cwd=REPO,
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert digest_path().exists()


# ==============================================================================
# factory-job.sh: the real hook lines; routing identical off vs shadow
# ==============================================================================

_SHIM = """
import runpy, sys
from factory.runner import preflight_headroom as ph
def fake_headroom(card="", engine="", prompt_text="", **kw):
    return ph.headroom_from_probes(wired_mb=500, wired_limit_mb=2048, context_length=131072,
        prompt_tokens=ph._estimate_prompt_tokens(prompt_text), port_8001_busy=False)
ph.headroom = fake_headroom
from factory.decider import model as dm
def _no_net(*a, **kw):
    raise ConnectionRefusedError("stub")
dm._http_json = _no_net  # factory-52: never reach a real d3 endpoint
assert sys.argv[1] == "-m"
mod = sys.argv[2]
sys.argv = [mod] + sys.argv[3:]
runpy.run_module(mod, run_name="__main__", alter_sys=True)
"""


def _job_line(prefix: str) -> str:
    lines = [l.strip() for l in JOB_SH.read_text().splitlines() if l.strip().startswith(prefix)]
    assert len(lines) == 1, prefix
    return lines[0]


def _run_job_hooks(tmp_path: Path, mode: str):
    root = tmp_path / mode
    wt, hh, tasks = root / "wt", root / "hermes", root / "tasks"
    factory = root / "factory"  # the factory checkout ($R), separate from the card worktree ($WT)
    (factory / "config").mkdir(parents=True)
    (factory / "config" / "factory-flags.yaml").write_text(f"decider: shadow\nself_tuning: {mode}\n")
    tasks.mkdir()
    (tasks / "card-o.md").write_text("# card-o\nData class: O (code-only).\n")
    (hh / "state").mkdir(parents=True)
    (hh / "state" / "round-telemetry.jsonl").write_text("".join(json.dumps(r) + "\n" for r in _rows()))
    shim = root / "shim.py"
    shim.write_text(_SHIM)
    prompt = root / "card-o.r1.prompt"
    prompt.write_text("do the thing " * 200)
    py = root / "py.sh"
    py.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I -c "import sys; sys.path.insert(0, \'{REPO}\'); '
                  f'exec(open(\'{shim}\').read())" "$@"\n')
    py.chmod(0o755)
    script = (f'PY="{py}"; card=card-o; engine=strands; R="{factory}"; WT="{wt}"; T="{tasks}"; P="{prompt}"\n'
              + _job_line("$PY -m factory.runner.decider_shadow") + "\n"
              + _job_line("$PY -m factory.selftune ") + "\n"
              + _job_line("stc=$($PY -m factory.selftune caps") + "\n"
              + 'echo "ENGINE START engine=$engine"\n'
              + 'echo "CAP=${STRANDS_TOKEN_CAP:-unset}"\n')
    res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                         env={"PATH": os.environ.get("PATH", ""), "HOME": str(root),
                              "HERMES_HOME": str(hh), "PYTHONDONTWRITEBYTECODE": "1"})
    return res, wt, hh


def test_job_shadow_decision_identical_to_off(tmp_path):
    """The 43f decider row and the engine started are identical off vs shadow;
    only shadow writes the self-tuning row + digest, both under $HERMES_HOME."""
    out = {}
    for mode in ("off", "shadow"):
        res, wt, hh = _run_job_hooks(tmp_path, mode)
        assert res.returncode == 0, res.stderr
        assert "SELFTUNE SHADOW rc=" not in res.stdout
        dec = [json.loads(l) for l in (wt / "state" / "shadow-decisions.jsonl").read_text().splitlines()]
        assert len(dec) == 1
        out[mode] = {
            "engine_start": [l for l in res.stdout.splitlines() if l.startswith("ENGINE START")],
            "decision": {k: dec[0][k] for k in ("applied_engine", "shadow_engine", "shadow_reason",
                                                 "headroom_ok", "headroom_prompt_tokens")},
        }
        st = hh / "state"
        assert not list(wt.glob("state/self-tuning*"))  # never into the worktree
        if mode == "off":
            assert not (st / "self-tuning-shadow.jsonl").exists()
            assert not (st / "self-tuning-digest.md").exists()
        else:
            (row,) = [json.loads(l) for l in (st / "self-tuning-shadow.jsonl").read_text().splitlines()]
            assert row["card"] == "card-o" and row["applied_engine"] == "strands"
            assert "## Self-tuning recommendations" in (st / "self-tuning-digest.md").read_text()
            assert "SELFTUNE SHADOW card=card-o engine=strands" in res.stdout
        assert "CAP=unset" in res.stdout  # shadow never exports a tuned cap
        assert "SELFTUNE APPLY" not in res.stdout
        assert not (st / "self-tuning-applied.json").exists()
        assert not (st / "self-tuning-apply-audit.jsonl").exists()
    assert out["off"] == out["shadow"]
    assert out["off"]["engine_start"] == ["ENGINE START engine=strands"]


def test_job_hook_placement():
    """Right after the 43f decider line, before the 43e headroom preflight and ENGINE
    START; never assigns $engine; never-fail `||` like the decider line."""
    sh = JOB_SH.read_text()
    line = _job_line("$PY -m factory.selftune ")
    i = sh.index(line)
    assert sh.index(_job_line("$PY -m factory.runner.decider_shadow")) < i
    assert i < sh.index("$PY -m factory.runner.preflight_headroom") < sh.index("ENGINE START engine=$engine")
    assert '|| echo "SELFTUNE SHADOW rc=$?' in line
    assert "engine=" not in line.replace("--engine", "")
