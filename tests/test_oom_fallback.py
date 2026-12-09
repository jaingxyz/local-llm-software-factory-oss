"""factory-43c: an OOM'd local coder round queues r+1 on the next healthy engine.

No real engine/hermes runs: commands go through stub runners, the agy probe is
injected, engine_health.json lives in a temp dir (conftest isolates the rest).
"""
from pathlib import Path

import pytest

from factory.breaker.breaker import CircuitBreaker
from factory.breaker.store import EngineHealthStore
from factory.learn.decisions import DecisionStore
from factory.runner import coder_fallback
from factory.runner.agy_probe import ProbeResult

FIX = Path(__file__).resolve().parent / "fixtures" / "oom"
CARD = "factory-98-oom"
OK = lambda: ProbeResult(True)  # noqa: E731
OOM_LOG = (FIX / "mlx_ran_out_of_memory.log").read_text()
PLAIN_FAIL_LOG = "=== card=x engine=strands\nENGINE START engine=strands\nTraceback: KeyError 'x'\nENGINE EXIT 1\n"


@pytest.fixture(autouse=True)
def _legacy_oom_path(monkeypatch):
    """These tests cover the 43c path, which is the memory_degrade: off rollback since factory-91
    (with it on, an OOM never queues a cloud coder: tests/test_memory_degrade.py)."""
    from factory.runner import memory_degrade
    monkeypatch.setattr(memory_degrade, "enabled", lambda flags_path=None: False)


class P:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr = rc, out, ""


@pytest.fixture
def env(tmp_path):
    d = {k: tmp_path / k for k in ("tasks", "jobs", "scripts", "learn", "health")}
    for p in d.values():
        p.mkdir()
    return {k: str(v) for k, v in d.items()}


def _task(env, header="Data class: O. Engine allowlist: strands, hermes, claude, agy. Round cap: 3."):
    Path(env["tasks"], f"{CARD}.md").write_text(f"# {CARD}\n{header}\n\n## Goal\nx\n")


def _log(env, text, rnd=1):
    Path(env["jobs"], f"{CARD}.r{rnd}.log").write_text(text)


def _agy_flags(tmp_path, extra=""):
    f = tmp_path / "flags-agy.yaml"
    f.write_text("engine: strands\nescalation_engine: agy\n" + extra)
    return str(f)


def _decide(env, engine="strands", status="failed empty round engine=strands rc=1", probe=OK, crons=(), flags_path=None):
    return coder_fallback.decide(
        card=CARD, round=1, engine=engine, status=status,
        jobs_dir=env["jobs"], tasks_dir=env["tasks"], scripts_dir=env["scripts"],
        active_crons=set(crons), agent_running=lambda: False, probe=probe,
        state_dir=env["learn"], health_dir=env["health"], flags_path=flags_path,
    )


def _open(env, engine, reason="oom"):
    CircuitBreaker(store=EngineHealthStore(env["health"])).open_breaker(engine, reason=reason, card="x", backoff_minutes=30)


def _rows(env):
    return [r for r in DecisionStore(state_dir=env["learn"]).read_all() if r.get("row_type") == "engine_fallback"]


def test_strands_oom_queues_claude_round_with_claude_reviewer(env):
    _task(env)
    _log(env, OOM_LOG)
    d = _decide(env)
    assert (d.action, d.to_engine, d.next_round, d.oom) == ("queue", "claude", 2, True)
    assert d.failure == "empty round (oom)"
    calls = []
    applied = coder_fallback.apply(d, env["jobs"], env["scripts"], runner=lambda c: calls.append(c) or P(),
                                   state_dir=env["learn"], tasks_dir=env["tasks"])
    assert applied
    wrapper = Path(env["scripts"], f"fj-{CARD}-claude-r2.sh").read_text()
    assert "export FACTORY_REVIEWER=claude" in wrapper
    assert f"factory-run-round.sh\" {CARD} claude 2" in wrapper  # factory-63 detached wrapper
    crons = [c for c in calls if c[:3] == ["hermes", "cron", "create"]]
    assert len(crons) == 1 and crons[0][crons[0].index("--name") + 1] == f"fj-{CARD}-r2"
    assert "Engine: claude (fallback after strands r1" in Path(env["jobs"], f"{CARD}.r2.note").read_text()
    row = _rows(env)[-1]
    assert (row["from_engine"], row["to_engine"], row["outcome"], row["oom"]) == ("strands", "claude", "queued", True)
    rep = [c for c in calls if len(c) > 2 and c[2] == "queued"]
    assert rep and "fallback coder claude" in rep[0][3] and "reviewer stays claude" in rep[0][3]
    # de-dupe: a second call (fin after EMPTY ROUND, or an orchestrator tick) queues nothing
    assert _decide(env).action == "skip"


def test_aborted_stall_after_oom_also_falls_back(env):
    _task(env)
    _log(env, (FIX / "factory25_r3_stall.log").read_text().replace(
        "ok\n", "ok\nENGINE START engine=strands\n", 1))
    d = _decide(env, status="aborted stalled")
    assert (d.action, d.to_engine, d.failure) == ("queue", "claude", "stalled (oom)")


def test_hermes_oom_skips_strands_on_shared_local_server(env, tmp_path):
    """Hermes OOM must not retry strands on the same local server; go to claude.

    With engine: hermes the live chain is hermes->claude (agy only if
    escalation_engine is agy). With engine: strands (rollback) the
    historical chain still visits strands and records the shared-server skip.
    """
    _task(env)
    _log(env, OOM_LOG.replace("strands", "hermes"))
    hermes_flags = tmp_path / "flags-hermes.yaml"
    hermes_flags.write_text("engine: hermes\n")
    d = _decide(env, engine="hermes", status="failed empty round engine=hermes rc=1",
                flags_path=str(hermes_flags))
    assert (d.action, d.to_engine) == ("queue", "claude")
    assert d.skipped == []

    strands_flags = tmp_path / "flags-strands.yaml"
    strands_flags.write_text("engine: strands\n")
    d = _decide(env, engine="hermes", status="failed empty round engine=hermes rc=1",
                flags_path=str(strands_flags))
    assert (d.action, d.to_engine) == ("queue", "claude")
    assert d.skipped and d.skipped[0].startswith("strands: shares qwen_local")


def test_unhealthy_engine_skipped(env, tmp_path):
    _task(env)
    _log(env, OOM_LOG)
    _open(env, "claude", reason="quota")
    d = _decide(env, flags_path=_agy_flags(tmp_path))
    assert (d.action, d.to_engine) == ("queue", "agy")
    assert d.skipped == ["claude: unhealthy (engine_health cooldown)"]
    assert "skipped claude: unhealthy" in d.reason


def test_unhealthy_agy_probe_not_run_when_claude_picked(env):
    _task(env)
    _log(env, OOM_LOG)
    probed = []
    d = _decide(env, probe=lambda: probed.append(1) or ProbeResult(False, "x"))
    assert (d.action, d.to_engine) == ("queue", "claude") and not probed


def test_all_engines_unhealthy_skips(env):
    _task(env)
    _log(env, OOM_LOG)
    _open(env, "claude", reason="quota")
    _open(env, "agy", reason="quota")
    d = _decide(env)
    assert d.action == "skip" and "no usable fallback engine" in d.reason


def test_class_p_refuses_claude_without_override(env):
    _task(env, "Data class: P. Round cap: 3.")
    _log(env, OOM_LOG)
    d = _decide(env)
    assert d.action == "refused" and "class P without Cloud coding override" in d.reason
    coder_fallback.apply(d, env["jobs"], env["scripts"], runner=lambda c: P(), state_dir=env["learn"])
    assert [r["outcome"] for r in _rows(env)] == ["refused"]


def test_class_p_with_override_goes_to_claude(env):
    _task(env, "Data class: P. Round cap: 3.\nCloud coding override: the maintainer 2026-11-03 (test)")
    _log(env, OOM_LOG)
    assert (_decide(env).action, _decide(env).to_engine) == ("queue", "claude")


def test_allowlist_antigravity_alias_applies_to_agy_only(env, tmp_path):
    _task(env, "Data class: O. Engine allowlist: strands, antigravity. Round cap: 3.")
    _log(env, OOM_LOG)
    d = _decide(env, flags_path=_agy_flags(tmp_path))
    assert (d.action, d.to_engine) == ("queue", "agy")
    assert d.skipped == ["claude: not in card engine allowlist"]


def test_kill_switch_blocks_cloud_targets(env):
    import os
    _task(env)
    _log(env, OOM_LOG)
    Path(os.environ["FACTORY_KILL_FILE"]).write_text("on\n")
    d = _decide(env)
    assert d.action == "skip" and "kill switch" in d.reason


def test_non_oom_local_failure_keeps_existing_behaviour(env):
    _task(env)
    _log(env, PLAIN_FAIL_LOG)
    # Non-empty, non-OOM local failure stays on the pre-escalation skip path.
    # Empty rounds now queue a one-shot Claude fallback (covered elsewhere).
    d = _decide(env, status="aborted rc=1 (engine=strands)")
    assert d.action == "skip" and not d.oom and "no agy fallback after engine strands" in d.reason


def test_oom_line_before_engine_start_is_not_oom(env):
    _task(env)
    _log(env, (FIX / "neg_oom_before_engine_start.log").read_text())
    assert not _decide(env).oom


def test_quoted_oom_far_from_end_is_not_oom(env):
    _task(env)
    noise = "".join(f"tool: step {i}\n" for i in range(60))
    _log(env, "ENGINE START engine=strands\n" + OOM_LOG.splitlines()[-2] + "\n" + noise + "ENGINE EXIT 1\n")
    assert not _decide(env).oom


def test_claude_round_with_oom_text_keeps_agy_path(env, tmp_path):
    _task(env)
    _log(env, OOM_LOG.replace("strands", "claude"))
    d = _decide(env, engine="claude", status="failed empty round engine=claude rc=1",
                flags_path=_agy_flags(tmp_path))
    assert (d.action, d.to_engine, d.oom) == ("queue", "agy", False)


def test_round_cap_applies(env):
    _task(env, "Data class: O. Round cap: 1.")
    _log(env, OOM_LOG)
    assert _decide(env).action == "skip"


def test_cli_queues_claude_after_strands_oom(env, monkeypatch):
    from factory.runner import auto_recovery
    _task(env)
    _log(env, OOM_LOG)
    monkeypatch.setattr(auto_recovery, "refuse_if_agent_running", lambda *a, **k: False)
    calls = []

    def run(cmd):
        calls.append(cmd)
        return P(out="abc [active]\n  Name: fj-other-r1\n" if cmd[:3] == ["hermes", "cron", "list"] else "")

    rc = coder_fallback.main([
        "--card", CARD, "--round", "1", "--engine", "strands",
        "--status", "failed empty round engine=strands rc=1",
        "--jobs-dir", env["jobs"], "--tasks-dir", env["tasks"], "--scripts-dir", env["scripts"],
        "--state-dir", env["learn"], "--health-dir", env["health"],
    ], runner=run)
    assert rc == 0 and Path(env["scripts"], f"fj-{CARD}-claude-r2.sh").exists()


def _board_runner(calls):
    def run(cmd):
        calls.append(cmd)
        if "boards" in cmd and "list" in cmd:
            return P(out="software-factory\n")
        if "pgrep" in cmd:
            return P(rc=1)
        if "cron" in cmd and "list" in cmd:
            return P(out="")
        if "create" in cmd and "cron" not in cmd:
            return P(out='{"id": "t_98"}')
        if "list" in cmd:
            return P(out="[]")
        return P(out="ok")
    return run


@pytest.mark.parametrize("auto_rec", ["off", "on"])
def test_orchestrator_tick_queues_oom_fallback(env, tmp_path, auto_rec):
    from factory.kanban.orchestrator import tick
    flags = tmp_path / "flags.yaml"
    flags.write_text(f"kanban_orchestrator: on\nauto_stall_recovery: {auto_rec}\nlearning_log: on\n")
    _task(env)
    _log(env, OOM_LOG)
    Path(env["jobs"], f"{CARD}.r1.status").write_text("failed empty round engine=strands rc=1\n")
    calls = []
    res = tick(tasks_dir=env["tasks"], jobs_dir=env["jobs"], scripts_dir=env["scripts"],
               flags_path=str(flags), state_dir=env["learn"], runner=_board_runner(calls),
               merged_cards_override=set(), agy_probe_fn=OK)
    assert res == {"status": "fallback", "card": CARD, "round": 2, "engine": "claude"}
    assert Path(env["scripts"], f"fj-{CARD}-claude-r2.sh").exists()


def test_orchestrator_tick_non_oom_strands_not_routed_by_fallback(env, tmp_path):
    from factory.kanban.orchestrator import tick
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_orchestrator: on\nauto_stall_recovery: off\nlearning_log: on\n")
    _task(env)
    _log(env, PLAIN_FAIL_LOG)
    Path(env["jobs"], f"{CARD}.r1.status").write_text("failed empty round engine=strands rc=1\n")
    calls = []
    res = tick(tasks_dir=env["tasks"], jobs_dir=env["jobs"], scripts_dir=env["scripts"],
               flags_path=str(flags), state_dir=env["learn"], runner=_board_runner(calls),
               merged_cards_override=set(), agy_probe_fn=OK)
    assert res.get("status") != "fallback"
    assert not list(Path(env["scripts"]).glob(f"fj-{CARD}-*-r2.sh"))
    assert not _rows(env)
