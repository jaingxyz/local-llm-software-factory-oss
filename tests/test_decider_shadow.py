"""Tests for factory/runner/decider_shadow.py (factory-43f).

Verifies:
  - shadow mode records a decision, routing identical to off
  - 'on' is refused (ValueError)
  - off mode returns None (no decider used)
  - headroom_from_probes variant works correctly
  - shadow decision is logged to state/shadow-decisions.jsonl
  - decider flag 'shadow' is allowed, 'on' is refused
  - headroom() is called by run_decider_shadow
  - headroom result is passed to the decider
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.decider.decider import Decision, decide, is_decider_shadow, should_use_decider
from factory.runner import (
    run_decider_shadow,
    run_decider_shadow_from_probes,
)
from factory.runner.preflight_headroom import HeadroomResult


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_flags(tmp_path: Path) -> str:
    """Flags file with decider=shadow."""
    p = tmp_path / "flags.yaml"
    p.write_text("decider: shadow\n")
    return str(p)


@pytest.fixture
def tmp_flags_off(tmp_path: Path) -> str:
    """Flags file with decider=off."""
    p = tmp_path / "flags.yaml"
    p.write_text("decider: off\n")
    return str(p)


@pytest.fixture
def tmp_flags_on(tmp_path: Path) -> str:
    """Flags file with decider=on (should be refused)."""
    p = tmp_path / "flags.yaml"
    p.write_text("decider: on\n")
    return str(p)


@pytest.fixture
def tmp_state(tmp_path: Path) -> str:
    """State dir for shadow-decisions.jsonl."""
    d = tmp_path / "state"
    d.mkdir()
    return str(d)


@pytest.fixture
def card_dict():
    """A simple class-O card dict."""
    return {"id": "test-card-43f", "data_class": "O"}


@pytest.fixture
def card_class_p():
    """A class-P card dict."""
    return {"id": "test-card-p", "data_class": "P"}


# ---------------------------------------------------------------------------
# is_decider_shadow() — flag parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "flags,expected",
    [
        (None, False),
        ({}, False),
        ({"decider": "off"}, False),
        ({"decider": "shadow"}, True),
        ({"decider": "SHADOW"}, True),
        ({"decider": " shadow "}, True),
        ({"decider": "on"}, False),  # on is not shadow
        ({"decider": True}, False),  # bool True maps to "on" -> not shadow
        ({"decider": False}, False),
        ({"decider": ""}, False),
    ],
)
def test_is_decider_shadow(flags, expected):
    assert is_decider_shadow(flags) is expected


# ---------------------------------------------------------------------------
# Shadow mode: records decision, routing identical to off
# ---------------------------------------------------------------------------


def test_shadow_records_decision(card_dict, tmp_flags, tmp_state):
    """Shadow mode: a decision is recorded and returned."""
    decision = run_decider_shadow_from_probes(
        card_dict,
        engine="strands",
        flags_path=tmp_flags,
        state_dir=tmp_state,
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
    )
    assert decision is not None
    assert isinstance(decision, Decision)
    # Routing is identical to off: default engine is strands
    assert decision.engine == "strands"


def test_shadow_decision_logged_to_file(card_dict, tmp_flags, tmp_state):
    """Shadow mode: a shadow-decisions.jsonl entry is created."""
    run_decider_shadow_from_probes(
        card_dict,
        engine="strands",
        flags_path=tmp_flags,
        state_dir=tmp_state,
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
    )
    shadow_file = os.path.join(tmp_state, "shadow-decisions.jsonl")
    assert os.path.exists(shadow_file)
    with open(shadow_file) as f:
        lines = [l.strip() for l in f if l.strip()]
    assert len(lines) >= 1
    row = json.loads(lines[-1])
    assert row["mode"] == "shadow"
    assert row["applied_engine"] == "strands"
    assert row["shadow_engine"] == "strands"
    assert "shadow_reason" in row
    assert "headroom_ok" in row


def test_shadow_routing_identical_to_off(tmp_path):
    """Runs the real factory-job.sh hook line under off and shadow (healthy and low
    headroom): the engine the job then starts is identical; only shadow writes rows."""
    started = {}
    for mode, ok in (("off", True), ("shadow", True), ("shadow", False)):
        wt = tmp_path / f"wt-{mode}-{ok}"
        res = _run_job_hook(tmp_path, wt, f"decider: {mode}\n", headroom_ok=ok)
        assert res.returncode == 0, res.stderr
        started[(mode, ok)] = [l for l in res.stdout.splitlines() if l.startswith("ENGINE START")]
        rows = _rows(wt)
        if mode == "off":
            assert rows == [] and "DECIDER SHADOW" not in res.stdout
        else:
            assert len(rows) == 1 and rows[0]["applied_engine"] == "strands"
            assert rows[0]["card"] == "card-o" and rows[0]["headroom_ok"] is ok
            assert rows[0]["shadow_engine"] == ("strands" if ok else "claude")
            assert rows[0]["headroom_prompt_tokens"] > 0  # --prompt-file reached headroom()
    assert started[("off", True)] == started[("shadow", True)] == started[("shadow", False)] \
        == ["ENGINE START engine=strands"]


def test_shadow_class_p_routes_to_hermes(card_class_p, tmp_flags, tmp_state):
    """Shadow mode: class-P cards still route to hermes (hard rule)."""
    decision = run_decider_shadow_from_probes(
        card_class_p,
        engine="strands",
        flags_path=tmp_flags,
        state_dir=tmp_state,
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
    )
    assert decision.engine == "hermes"
    assert "class-P" in decision.reason


# ---------------------------------------------------------------------------
# 'on' is refused
# ---------------------------------------------------------------------------


def test_on_refused_value_error(card_dict, tmp_flags_on, tmp_state):
    """decider=on raises ValueError."""
    with pytest.raises(ValueError, match="decider flag 'on' is refused"):
        run_decider_shadow_from_probes(
            card_dict,
            engine="strands",
            flags_path=tmp_flags_on,
            state_dir=tmp_state,
            wired_mb=500,
            wired_limit_mb=2048,
            context_length=131072,
            prompt_tokens=100,
            port_8001_busy=False,
        )


def test_on_refused_with_run_decider_shadow(card_dict, tmp_flags_on):
    """run_decider_shadow also refuses 'on'."""
    with patch("factory.runner.preflight_headroom.headroom") as mock_headroom:
        mock_headroom.return_value = HeadroomResult(
            ok=True, wired_mb=500, wired_limit_mb=2048, context_length=131072
        )
        with pytest.raises(ValueError, match="decider flag 'on' is refused"):
            run_decider_shadow(
                card_dict,
                engine="strands",
                flags_path=tmp_flags_on,
            )


# ---------------------------------------------------------------------------
# Off mode: returns None (no decider used)
# ---------------------------------------------------------------------------


def test_off_returns_none(card_dict, tmp_flags_off, tmp_state):
    """decider=off returns None (no decider, no logging)."""
    result = run_decider_shadow_from_probes(
        card_dict,
        engine="strands",
        flags_path=tmp_flags_off,
        state_dir=tmp_state,
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
    )
    assert result is None
    # No shadow-decisions.jsonl should be created
    shadow_file = os.path.join(tmp_state, "shadow-decisions.jsonl")
    assert not os.path.exists(shadow_file)


def test_no_flags_returns_none(card_dict, tmp_state):
    """No flags file -> decider off -> returns None."""
    result = run_decider_shadow_from_probes(
        card_dict,
        engine="strands",
        flags_path=None,
        state_dir=tmp_state,
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
    )
    assert result is None


# ---------------------------------------------------------------------------
# run_decider_shadow (with headroom() probes)
# ---------------------------------------------------------------------------


def test_run_decider_shadow_calls_headroom(card_dict, tmp_flags, tmp_state):
    """run_decider_shadow calls headroom() and logs the decision."""
    with patch("factory.runner.preflight_headroom.headroom") as mock_headroom:
        mock_headroom.return_value = HeadroomResult(
            ok=True, wired_mb=500, wired_limit_mb=2048, context_length=131072
        )
        decision = run_decider_shadow(
            card_dict,
            engine="strands",
            flags_path=tmp_flags,
            state_dir=tmp_state,
        )
        assert decision is not None
        assert decision.engine == "strands"
        mock_headroom.assert_called_once()


def test_run_decider_shadow_headroom_failure(card_dict, tmp_flags, tmp_state):
    """When headroom() fails, a minimal HeadroomResult is used."""
    with patch("factory.runner.preflight_headroom.headroom", side_effect=Exception("probe failed")):
        decision = run_decider_shadow(
            card_dict,
            engine="strands",
            flags_path=tmp_flags,
            state_dir=tmp_state,
        )
        assert decision is not None
        # Decision should still be produced (with headroom_ok=False)


# ---------------------------------------------------------------------------
# Integration: shadow decision with headroom input
# ---------------------------------------------------------------------------


def test_shadow_with_insufficient_headroom(card_dict, tmp_flags, tmp_state):
    """Headroom is a decider input: ok=False moves the shadow pick off the local
    coders (strands -> claude) while the applied engine in the row stays strands."""
    probes = dict(wired_limit_mb=2048, context_length=131072, prompt_tokens=100, port_8001_busy=False)
    ok = run_decider_shadow_from_probes(card_dict, engine="strands", flags_path=tmp_flags,
                                        state_dir=tmp_state, wired_mb=500, **probes)
    low = run_decider_shadow_from_probes(card_dict, engine="strands", flags_path=tmp_flags,
                                         state_dir=tmp_state, wired_mb=1900, **probes)
    assert ok.engine == "strands"
    assert low.engine == "claude"
    assert "local headroom insufficient" in low.reason
    with open(os.path.join(tmp_state, "shadow-decisions.jsonl")) as f:
        rows = [json.loads(l) for l in f if l.strip()]
    assert [r["headroom_ok"] for r in rows] == [True, False]
    assert [r["shadow_engine"] for r in rows] == ["strands", "claude"]
    assert [r["applied_engine"] for r in rows] == ["strands", "strands"]


def test_decide_headroom_input_rules():
    """decide(): headroom=None / ok=True is a no-op; ok=False excludes hermes+strands;
    class-P and kill switch still route to hermes."""
    o = {"data_class": "O"}
    low = HeadroomResult(ok=False, reason="wired 93% >= 85%")
    assert decide(o, flags={}).engine == "strands"
    assert decide(o, flags={}, headroom=HeadroomResult(ok=True)).engine == "strands"
    assert decide(o, flags={}, headroom={"ok": None}).engine == "strands"
    d = decide(o, flags={"engine": "hermes"}, headroom=low)
    assert d.engine == "claude" and "hermes" not in d.alternatives and "strands" not in d.alternatives
    assert decide(o, flags={}, headroom={"ok": False}).engine == "claude"
    assert decide({"data_class": "P"}, flags={}, headroom=low).engine == "hermes"
    assert decide(o, flags={"kill_switch": "on"}, headroom=low).engine == "hermes"
    # claude breaker open as well: agy if enabled
    d = decide(o, flags={"antigravity": "on"}, breaker_states={"claude": "open"}, headroom=low)
    assert d.engine == "antigravity"


def test_string_card_reads_data_class_from_task_file(tmp_flags, tmp_state, tmp_path):
    """A string card ID (what factory-job.sh passes) gets its data class from the task file."""
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "card-o.md").write_text("# card-o\nRepo: x. Data class: O (code-only).\n")
    (tasks / "card-p.md").write_text("# card-p\nData class: P\n")
    probes = dict(wired_mb=500, wired_limit_mb=2048, context_length=131072, prompt_tokens=100)
    d_o = run_decider_shadow_from_probes("card-o", engine="strands", flags_path=tmp_flags,
                                         state_dir=tmp_state, tasks_dir=str(tasks), **probes)
    d_p = run_decider_shadow_from_probes("card-p", engine="strands", flags_path=tmp_flags,
                                         state_dir=tmp_state, tasks_dir=str(tasks), **probes)
    d_missing = run_decider_shadow_from_probes("nope", engine="strands", flags_path=tmp_flags,
                                               state_dir=tmp_state, tasks_dir=str(tasks), **probes)
    assert d_o.engine == "strands"
    assert d_p.engine == "hermes" and "class-P" in d_p.reason
    assert d_missing.engine == "hermes"  # fail-closed


def test_run_decider_shadow_off_runs_no_probes(card_dict, tmp_flags_off, tmp_state):
    """decider=off: headroom() is never called."""
    with patch("factory.runner.preflight_headroom.headroom") as mock_headroom:
        assert run_decider_shadow(card_dict, engine="strands", flags_path=tmp_flags_off,
                                  state_dir=tmp_state) is None
    mock_headroom.assert_not_called()


def test_broken_flags_file_warns_on_stderr(card_dict, tmp_path, tmp_state, capsys):
    bad = tmp_path / "flags.yaml"
    bad.write_text("decider: [unclosed\n")
    assert run_decider_shadow_from_probes(card_dict, engine="strands", flags_path=str(bad),
                                          state_dir=tmp_state, wired_mb=500) is None
    assert "cannot load flags" in capsys.readouterr().err


def test_shadow_with_breaker_states(card_dict, tmp_flags, tmp_state):
    """Shadow mode: breaker states are passed through to the decider."""
    decision = run_decider_shadow_from_probes(
        card_dict,
        engine="strands",
        flags_path=tmp_flags,
        state_dir=tmp_state,
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
        breaker_states={"strands": "half_open"},
    )
    assert decision is not None
    assert decision.confidence == 0.5  # half_open -> 0.5


def test_shadow_with_history(card_dict, tmp_flags, tmp_state):
    """Shadow mode: history is passed through to the decider."""
    history = [
        {"engine": "strands", "tests_rc": 0, "claude_verdict": "APPROVE"},
        {"engine": "strands", "tests_rc": 1, "claude_verdict": "CHANGES_REQUESTED"},
    ]
    decision = run_decider_shadow_from_probes(
        card_dict,
        engine="strands",
        flags_path=tmp_flags,
        state_dir=tmp_state,
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
        history=history,
    )
    assert decision is not None
    assert decision.confidence == 0.5  # 1 success out of 2


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------


def test_shadow_determinism(card_dict, tmp_flags, tmp_state):
    """Repeated shadow calls produce identical decisions."""
    decisions = []
    for _ in range(5):
        d = run_decider_shadow_from_probes(
            card_dict,
            engine="strands",
            flags_path=tmp_flags,
            state_dir=tmp_state,
            wired_mb=500,
            wired_limit_mb=2048,
            context_length=131072,
            prompt_tokens=100,
            port_8001_busy=False,
        )
        decisions.append(d)
    # All decisions should be identical
    for d in decisions[1:]:
        assert d.engine == decisions[0].engine
        assert d.reason == decisions[0].reason
        assert d.confidence == decisions[0].confidence
        assert d.alternatives == decisions[0].alternatives


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_shadow_with_card_object(card_dict, tmp_flags, tmp_state):
    """Shadow mode works with a Card-like object."""
    class FakeCard:
        id = "fake-card"
        data_class = "O"
    decision = run_decider_shadow_from_probes(
        FakeCard(),
        engine="strands",
        flags_path=tmp_flags,
        state_dir=tmp_state,
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
    )
    assert decision is not None
    assert decision.engine == "strands"


def test_shadow_with_string_card(card_dict, tmp_flags, tmp_state):
    """Shadow mode works with a string card ID (treated as class-P -> hermes)."""
    decision = run_decider_shadow_from_probes(
        "test-card-string",
        engine="strands",
        flags_path=tmp_flags,
        state_dir=tmp_state,
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
    )
    assert decision is not None
    # A bare string card is treated as class-P (fail-closed) -> hermes
    assert decision.engine == "hermes"
    assert "class-P" in decision.reason


def test_shadow_with_all_breakers_open(card_dict, tmp_flags, tmp_state):
    """Shadow mode: all breakers open -> falls back to hermes."""
    decision = run_decider_shadow_from_probes(
        card_dict,
        engine="strands",
        flags_path=tmp_flags,
        state_dir=tmp_state,
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
        breaker_states={"hermes": "open", "strands": "open", "antigravity": "open"},
    )
    assert decision is not None
    assert decision.engine == "hermes"  # all excluded -> fallback to hermes
    assert decision.confidence == 0.0  # all open -> 0.0 confidence


# ---------------------------------------------------------------------------
# Finding 9: ram_mb is passed through headroom_from_probes
# ---------------------------------------------------------------------------


def test_shadow_from_probes_passes_ram_mb(card_dict, tmp_flags, tmp_state):
    """Shadow from_probes passes ram_mb to headroom_from_probes."""
    decision = run_decider_shadow_from_probes(
        card_dict,
        engine="strands",
        flags_path=tmp_flags,
        state_dir=tmp_state,
        wired_mb=500,
        wired_limit_mb=0,  # 0 means ~75% RAM
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
        ram_mb=16384,  # 16 GB
    )
    assert decision is not None
    # With ram_mb=16384 and wired_limit_mb=0, effective limit = 0.75 * 16384 = 12288
    # wired_mb=500, headroom = 12288 - 500 = 11788 MB, which is > 512 MB threshold
    shadow_file = os.path.join(tmp_state, "shadow-decisions.jsonl")
    with open(shadow_file) as f:
        lines = [l.strip() for l in f if l.strip()]
    row = json.loads(lines[-1])
    assert row["headroom_ok"] is True


# ---------------------------------------------------------------------------
# Finding 10: TypeError from json.dumps is caught (not just OSError)
# ---------------------------------------------------------------------------


def test_log_failure_does_not_crash(card_dict, tmp_flags, tmp_path):
    """A log write failure (OSError or TypeError) does not crash the round."""
    # Use a state_dir that doesn't exist and can't be created
    bad_state = str(tmp_path / "no_such_dir_xyz" / "state")
    decision = run_decider_shadow_from_probes(
        card_dict,
        engine="strands",
        flags_path=tmp_flags,
        state_dir=bad_state,
        wired_mb=500,
        wired_limit_mb=2048,
        context_length=131072,
        prompt_tokens=100,
        port_8001_busy=False,
    )
    assert decision is not None
    assert decision.engine == "strands"


# ---------------------------------------------------------------------------
# factory-job.sh hook (the real shell line, probes stubbed via a python shim)
# ---------------------------------------------------------------------------

import subprocess
import sys

REPO = Path(__file__).resolve().parents[1]
JOB_SH = REPO / "ops" / "hermes" / "factory-job.sh"

_SHIM = """
import runpy, sys
from factory.runner import preflight_headroom as ph
OK = sys.argv.pop(1) == "1"
def fake_headroom(card="", engine="", prompt_text="", **kw):
    return ph.headroom_from_probes(wired_mb=500 if OK else 1900, wired_limit_mb=2048,
        context_length=131072, prompt_tokens=ph._estimate_prompt_tokens(prompt_text),
        port_8001_busy=False)
ph.headroom = fake_headroom
from factory.decider import model as dm
def _no_net(*a, **kw):
    raise ConnectionRefusedError("stub")
dm._http_json = _no_net
assert sys.argv[1] == "-m"
mod = sys.argv[2]
sys.argv = [mod] + sys.argv[3:]
runpy.run_module(mod, run_name="__main__", alter_sys=True)
"""


def _hook_line() -> str:
    lines = [l.strip() for l in JOB_SH.read_text().splitlines()
             if l.strip().startswith("$PY -m factory.runner.decider_shadow")]
    assert len(lines) == 1
    return lines[0]


def _run_job_hook(tmp_path: Path, wt: Path, flags_text: str, headroom_ok: bool = True):
    factory = tmp_path / "factory"  # the factory checkout ($R), separate from the card worktree ($WT)
    (factory / "config").mkdir(parents=True, exist_ok=True)
    (factory / "config" / "factory-flags.yaml").write_text(flags_text)
    tasks = tmp_path / "tasks"
    tasks.mkdir(exist_ok=True)
    (tasks / "card-o.md").write_text("# card-o\nData class: O (code-only).\n")
    shim = tmp_path / "shim.py"
    shim.write_text(_SHIM)
    prompt = tmp_path / "card-o.r1.prompt"
    prompt.write_text("do the thing " * 200)
    py = tmp_path / "py.sh"
    py.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I -c "import sys; sys.path.insert(0, \'{REPO}\'); '
                  f'exec(open(\'{shim}\').read())" {"1" if headroom_ok else "0"} "$@"\n')
    py.chmod(0o755)
    script = (f'PY="{py}"; card=card-o; engine=strands; R="{factory}"; WT="{wt}"; T="{tasks}"; P="{prompt}"\n'
              + _hook_line() + '\necho "ENGINE START engine=$engine"\n')
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                          env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)})


def _rows(wt: Path):
    p = wt / "state" / "shadow-decisions.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []


def test_job_hook_on_is_refused_and_logged(tmp_path):
    wt = tmp_path / "wt"
    res = _run_job_hook(tmp_path, wt, "decider: on\n")
    assert res.returncode == 0
    assert "DECIDER SHADOW REFUSED" in res.stdout and "DECIDER SHADOW rc=2" in res.stdout
    assert "ENGINE START engine=strands" in res.stdout
    assert _rows(wt) == []


def test_job_hook_placement():
    """Hook runs at routing time: after the S0 kill-switch reroute, before the 43e
    headroom preflight (which can abort the round) and before ENGINE START; it never
    assigns $engine and does not hide stderr."""
    sh = JOB_SH.read_text()
    i = sh.index(_hook_line())
    assert sh.index('engine="hermes"; fi') < i
    assert i < sh.index("$PY -m factory.runner.preflight_headroom") < sh.index("ENGINE START engine=$engine")
    assert "2>/dev/null" not in _hook_line() and "engine=" not in _hook_line().replace("--engine", "")
