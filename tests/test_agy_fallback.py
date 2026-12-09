"""factory-39: standing claude -> agy coder fallback, gated by a headless agy probe.

No real agy/claude/hermes is invoked: every command goes through stub runners
and the probe is injected (conftest also stubs agy_probe.probe to a failure).
"""
import os
import re
from pathlib import Path

import pytest
import yaml

from factory.learn.decisions import DecisionStore
from factory.runner import auto_recovery, coder_fallback
from factory.runner.agy_probe import MAX_PROBE_S, ProbeResult
from factory.runner.agy_probe import probe as real_probe  # bound before conftest stubs it

REPO_ROOT = Path(__file__).resolve().parent.parent
JOB_SH = REPO_ROOT / "ops" / "hermes" / "factory-job.sh"
CARD = "factory-99-demo"
OK = lambda: ProbeResult(True)  # noqa: E731


def _class_p_repos_defined() -> bool:
    cfg = yaml.safe_load((REPO_ROOT / "config" / "repos.yaml").read_text()) or {}
    return bool((cfg.get("class_p") or {}).get("repos"))


requires_class_p_repos = pytest.mark.skipif(
    not _class_p_repos_defined(),
    reason="the public export strips the maintainer's private class-P repo list from config/repos.yaml",
)


class P:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


@pytest.fixture
def env(tmp_path):
    d = {k: tmp_path / k for k in ("tasks", "jobs", "scripts", "learn")}
    for p in d.values():
        p.mkdir()
    flags = tmp_path / "flags.yaml"
    flags.write_text("escalation_engine: agy\n")
    out = {k: str(v) for k, v in d.items()}
    out["flags"] = str(flags)
    return out


def _task(env, header="Data class: O. Engine allowlist: strands, hermes, claude, agy. Round cap: 5."):
    Path(env["tasks"], f"{CARD}.md").write_text(f"# {CARD}\n{header}\n\n## Goal\nx\n")


def _status(env, rnd, text):
    Path(env["jobs"], f"{CARD}.r{rnd}.status").write_text(text + "\n")


def _decide(env, status="failed empty round engine=claude rc=1", rnd=1, engine="claude",
            crons=(), probe=OK, agent_running=lambda: False, flags_path=None):
    return coder_fallback.decide(
        card=CARD, round=rnd, engine=engine, status=status,
        jobs_dir=env["jobs"], tasks_dir=env["tasks"], scripts_dir=env["scripts"],
        active_crons=set(crons), agent_running=agent_running, probe=probe,
        state_dir=env["learn"], flags_path=flags_path or env.get("flags"),
    )


def _rows(env):
    return [r for r in DecisionStore(state_dir=env["learn"]).read_all() if r.get("row_type") == "engine_fallback"]


# --- chain order ---------------------------------------------------------------

def test_chain_order_default_has_no_agy_after_claude(tmp_path):
    flags = str(tmp_path / "flags.yaml")
    open(flags, "w").write("engine: strands\n")
    assert auto_recovery.next_fallback_coder("claude", flags) is None
    assert auto_recovery.next_fallback_coder("hermes", flags) == "strands"
    assert auto_recovery.next_fallback_coder("agy", flags) is None  # end of chain: no loops
    assert auto_recovery.next_fallback_coder("strands", flags) == "claude"  # factory-43a
    assert "claude" not in auto_recovery.CODER_FALLBACK_CHAIN


def test_chain_order_agy_after_claude_when_opted_in(tmp_path):
    flags = str(tmp_path / "flags.yaml")
    open(flags, "w").write("engine: strands\nescalation_engine: agy\n")
    assert auto_recovery.next_fallback_coder("claude", flags) == "agy"
    assert auto_recovery.next_fallback_coder("hermes", flags) == "strands"
    assert auto_recovery.next_fallback_coder("agy", flags) is None  # end of chain: no loops
    assert auto_recovery.next_fallback_coder("strands", flags) == "claude"  # factory-43a
    assert auto_recovery.active_fallback_chain(flags)["claude"] == "agy"


def test_default_claude_failure_does_not_queue_agy(env, tmp_path):
    default = tmp_path / "default-flags.yaml"
    default.write_text("escalation_engine: claude\n")
    _task(env)
    d = _decide(env, flags_path=str(default))
    assert d.action == "skip" and d.to_engine != "agy"


@pytest.mark.parametrize("engine", ["agy", "hermes", "strands"])
def test_non_claude_engines_do_not_fall_back_to_agy(env, engine):
    _task(env)
    d = _decide(env, engine=engine)
    # Default fixture status is an empty round. Hermes/Strands queue a one-shot cloud fallback on
    # agy (the escalation coder); a failed agy round hands the card to claude (final fallback).
    if engine == "agy":
        assert (d.action, d.to_engine) == ("queue", "claude")
    else:
        assert (d.action, d.to_engine) == ("queue", "agy")


@pytest.mark.parametrize("status,reason", [
    ("failed empty round engine=claude rc=1", "empty round"),
    ("aborted stalled", "stalled"),
    ("aborted watchdog-timeout", "timeout"),
    ("aborted rc=143 (killed by signal)", "failed rc=143"),
])
def test_claude_failures_queue_agy(env, status, reason):
    _task(env)
    Path(env["jobs"], f"{CARD}.r1.log").write_text("ENGINE START engine=claude\n")
    d = _decide(env, status=status)
    assert (d.action, d.to_engine, d.next_round, d.failure) == ("queue", "agy", 2, reason)


def test_quota_is_detected_from_log(env):
    _task(env)
    Path(env["jobs"], f"{CARD}.r1.log").write_text("Claude AI usage limit reached\nENGINE EXIT 1\n")
    assert _decide(env).failure == "empty round (quota)"


@pytest.mark.parametrize("status", ["done engine=claude tests=0 verdict=APPROVE", "running", "",
                                    "aborted preflight-refused"])
def test_non_failures_skip(env, status):
    _task(env)
    assert _decide(env, status=status).action == "skip"


def test_round_cap_respected(env):
    _task(env)  # Round cap: 5
    assert _decide(env, rnd=4).action == "queue"
    assert _decide(env, rnd=5).action == "skip"
    _task(env, "Data class: O")  # default cap 4
    assert _decide(env, rnd=4).action == "skip"


def test_allowlist_without_agy_skips(env):
    _task(env, "Data class: O. Engine allowlist: strands, hermes, claude.")
    assert _decide(env).action == "skip"


@pytest.mark.parametrize("log", [None, "=== card=x\nfatal: 'worktree add' failed\n"])
def test_infrastructure_abort_before_engine_does_not_fall_back(env, log):
    _task(env)
    if log is not None:
        Path(env["jobs"], f"{CARD}.r1.log").write_text(log)
    d = _decide(env, status="aborted rc=1 (exit)")
    assert d.action == "skip" and "infrastructure abort" in d.reason


# --- class P guard -------------------------------------------------------------

def test_class_p_task_file_refused_without_override(env):
    _task(env, "Data class: P. Engine allowlist: claude, agy.")
    probed = []
    d = _decide(env, probe=lambda: probed.append(1) or ProbeResult(True))
    assert d.action == "refused" and "class P" in d.reason
    assert not probed  # never even probes agy
    assert coder_fallback.apply(d, env["jobs"], env["scripts"], runner=lambda c: P(), state_dir=env["learn"]) is False
    assert os.listdir(env["scripts"]) == []
    assert _rows(env)[-1]["outcome"] == "refused" and _rows(env)[-1]["to_engine"] == ""


@requires_class_p_repos
def test_class_p_repo_refused_and_auto_recovery_guard_kept(env, tmp_path):
    flags = tmp_path / "flags.yaml"
    flags.write_text("auto_stall_recovery: on\nengine: strands\nescalation_engine: agy\n")
    # garvis-memory is class P in config/repos.yaml
    card = "factory-77-garvis-memory-x"
    assert auto_recovery.agy_allowed(card, env["tasks"])[0] is False
    plan = auto_recovery.decide(card=card, round=1, engine="hermes", status="aborted stalled",
                                jobs_dir=env["jobs"], tasks_dir=env["tasks"], flags_path=str(flags),
                                candidate_engine="agy")
    assert plan.engine == "strands"


def test_class_p_refusal_logged_once_until_task_file_changes(env):
    _task(env, "Data class: P. Engine allowlist: claude, agy.")
    for _ in range(3):
        d = _decide(env)
        coder_fallback.apply(d, env["jobs"], env["scripts"], runner=lambda c: P(),
                             state_dir=env["learn"], tasks_dir=env["tasks"])
    assert [r["outcome"] for r in _rows(env)] == ["refused"]
    # the maintainer adds an override later: the refusal no longer stands and agy is queued
    _task(env, "Data class: P. Engine allowlist: claude, agy.\nCloud coding override: the maintainer 2026-10-31")
    row_ts = _rows(env)[0]["ts"]
    os.utime(Path(env["tasks"], f"{CARD}.md"), (row_ts + 5, row_ts + 5))
    assert _decide(env).action == "queue"


def test_override_honoured(env, tmp_path):
    _task(env, "Data class: P. Engine allowlist: claude, agy.\n"
               "Cloud coding override: the maintainer 2026-10-31 (synthetic fixtures only)")
    assert auto_recovery.agy_allowed(CARD, env["tasks"]) == (True, "class P with the maintainer override")
    d = _decide(env)
    assert d.action == "queue" and "override" in d.reason
    # auto_recovery.decide honours the same override
    flags = tmp_path / "flags.yaml"
    flags.write_text("auto_stall_recovery: on\nengine: strands\nescalation_engine: agy\n")
    plan = auto_recovery.decide(card=CARD, round=1, engine="hermes", status="aborted stalled",
                                jobs_dir=env["jobs"], tasks_dir=env["tasks"], flags_path=str(flags),
                                candidate_engine="agy")
    assert plan.engine == "agy"


def test_override_must_name_gaurav(env):
    _task(env, "Data class: P\nCloud coding override: someone 2026-10-31")
    assert _decide(env).action == "refused"


# --- probe gating --------------------------------------------------------------

def test_probe_failure_no_agy_route_and_needs_action(env):
    _task(env)
    calls = []
    d = _decide(env, probe=lambda: ProbeResult(False, "permission auto-denied in headless mode"))
    assert d.action == "needs-action"
    assert d.reason == "agy headless unavailable: permission auto-denied in headless mode"
    applied = coder_fallback.apply(d, env["jobs"], env["scripts"], runner=lambda c: calls.append(c) or P(),
                                   state_dir=env["learn"])
    assert applied is False
    assert not any("cron" in c for c in calls)
    assert os.listdir(env["scripts"]) == []
    reports = [c for c in calls if c[2:3] == ["needs-action"]]
    assert len(reports) == 1 and "agy headless unavailable: permission auto-denied" in reports[0][3]
    assert _rows(env)[-1]["outcome"] == "needs-action"


def test_probe_failure_reported_once_until_failed_marker_cleared(env):
    _task(env)
    probes, reports = [], []
    bad = lambda: probes.append(1) or ProbeResult(False, "not signed in")  # noqa: E731
    for _ in range(3):
        d = _decide(env, probe=bad)
        coder_fallback.apply(d, env["jobs"], env["scripts"], runner=lambda c: reports.append(c) or P(),
                             state_dir=env["learn"], tasks_dir=env["tasks"])
    assert len(probes) == 1 and len(reports) == 1
    assert [r["outcome"] for r in _rows(env)] == ["needs-action"]
    assert Path(env["tasks"], f"{CARD}.failed").exists()
    assert _decide(env, probe=bad).action == "blocked"
    # operator clears the marker => deliberate re-probe, which now succeeds and clears nothing stale
    Path(env["tasks"], f"{CARD}.failed").unlink()
    assert _decide(env, probe=OK).action == "queue"


def test_queued_fallback_clears_stale_failed_marker(env):
    _task(env)
    Path(env["tasks"], f"{CARD}.failed").write_text("old escalation\n")
    Path(env["jobs"], f"{CARD}.r1.log").write_text("ENGINE EXIT 1\n")
    d = _decide(env, status="aborted rc=1 (exit)")
    assert d.action == "queue"
    assert coder_fallback.apply(d, env["jobs"], env["scripts"], runner=lambda c: P(),
                                state_dir=env["learn"], tasks_dir=env["tasks"])
    assert not Path(env["tasks"], f"{CARD}.failed").exists()


def test_default_probe_is_stubbed_in_tests(env):
    _task(env)
    d = _decide(env, probe=None)  # falls back to agy_probe.probe -> conftest stub
    assert d.action == "needs-action" and "stubbed in tests" in d.reason


def test_cron_create_failure_becomes_needs_action(env):
    _task(env)
    calls = []
    run = lambda c: calls.append(c) or P(rc=1 if "cron" in c else 0)  # noqa: E731
    d = _decide(env)
    assert coder_fallback.apply(d, env["jobs"], env["scripts"], runner=run, state_dir=env["learn"]) is False
    assert os.listdir(env["scripts"]) == []
    assert d.action == "needs-action"


# --- de-dupe & one agent -------------------------------------------------------

def test_queue_writes_wrapper_cron_and_decision_row(env):
    _task(env)
    calls = []
    d = _decide(env)
    applied = coder_fallback.apply(d, env["jobs"], env["scripts"], runner=lambda c: calls.append(c) or P(),
                                   state_dir=env["learn"])
    assert applied is True
    wrapper = Path(env["scripts"], f"fj-{CARD}-agy-r2.sh").read_text()
    assert "export FACTORY_REVIEWER=claude" in wrapper  # Claude stays the reviewer
    assert f"factory-run-round.sh\" {CARD} agy 2" in wrapper  # factory-63 detached wrapper
    crons = [c for c in calls if c[:3] == ["hermes", "cron", "create"]]
    assert len(crons) == 1 and crons[0][crons[0].index("--name") + 1] == f"fj-{CARD}-r2"
    row = _rows(env)[-1]
    assert (row["from_engine"], row["to_engine"], row["outcome"], row["next_round"]) == ("claude", "agy", "queued", 2)
    assert Path(env["jobs"], f"{CARD}.r2.note").exists()


def test_no_duplicate_cron(env):
    _task(env)
    assert _decide(env, crons={f"fj-{CARD}-r2"}).action == "skip"
    assert _decide(env, crons={f"fj-{CARD}-claude-r2.sh"}).action == "skip"
    assert _decide(env, crons={f"fj-{CARD}-r1", "fj-other-r2"}).action == "queue"
    # once queued, a second hook call (watchdog + fin, or orchestrator tick) is a no-op
    calls = []
    run = lambda c: calls.append(c) or P()  # noqa: E731
    assert coder_fallback.apply(_decide(env), env["jobs"], env["scripts"], runner=run, state_dir=env["learn"])
    d2 = _decide(env)
    assert d2.action == "skip" and "already queued" in d2.reason
    assert sum(1 for c in calls if c[:3] == ["hermes", "cron", "create"]) == 1


def test_cron_list_failure_fails_closed(env):
    _task(env)
    d = coder_fallback.decide(card=CARD, round=1, engine="claude", status="aborted stalled",
                              jobs_dir=env["jobs"], tasks_dir=env["tasks"], scripts_dir=env["scripts"],
                              active_crons=None, probe=OK, state_dir=env["learn"],
                              flags_path=env["flags"])
    assert d.action == "defer"


def test_one_local_agent_at_a_time(env):
    _task(env)
    probed = []
    d = _decide(env, agent_running=lambda: True, probe=lambda: probed.append(1) or ProbeResult(True))
    assert d.action == "defer" and not probed


def test_kill_switch_blocks_cloud_fallback(env, monkeypatch):
    _task(env)
    Path(os.environ["FACTORY_KILL_FILE"]).write_text("on\n")
    assert _decide(env).action == "skip"


# --- CLI (as called from factory-job.sh) --------------------------------------

def test_cli_end_to_end_with_stubs(env, monkeypatch):
    _task(env)
    import factory.runner.agy_probe as ap
    monkeypatch.setattr(ap, "probe", lambda *a, **k: ProbeResult(True))
    monkeypatch.setattr(auto_recovery, "refuse_if_agent_running", lambda *a, **k: False)
    calls = []

    def run(cmd):
        calls.append(cmd)
        return P(out="abc123 [active]\n  Name: fj-other-r1\n" if cmd[:3] == ["hermes", "cron", "list"] else "")

    rc = coder_fallback.main([
        "--card", CARD, "--round", "1", "--engine", "claude",
        "--status", "failed empty round engine=claude rc=1",
        "--jobs-dir", env["jobs"], "--tasks-dir", env["tasks"],
        "--scripts-dir", env["scripts"], "--state-dir", env["learn"],
        "--flags-path", env["flags"],
    ], runner=run)
    assert rc == 0
    assert any(c[:3] == ["hermes", "cron", "create"] for c in calls)
    assert Path(env["scripts"], f"fj-{CARD}-agy-r2.sh").exists()
    # a second invocation must not queue again
    assert coder_fallback.main([
        "--card", CARD, "--round", "1", "--engine", "claude", "--status", "aborted stalled",
        "--jobs-dir", env["jobs"], "--tasks-dir", env["tasks"],
        "--scripts-dir", env["scripts"], "--state-dir", env["learn"],
        "--flags-path", env["flags"],
    ], runner=run) == 1
    assert sum(1 for c in calls if c[:3] == ["hermes", "cron", "create"]) == 1


# --- orchestrator tick ---------------------------------------------------------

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
            return P(out='{"id": "t_99"}')
        if "list" in cmd:
            return P(out="[]")
        return P(out="ok")
    return run


def test_orchestrator_tick_falls_back_for_claude_round(env, tmp_path):
    from factory.kanban.orchestrator import tick
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_orchestrator: on\nauto_stall_recovery: off\nlearning_log: on\nescalation_engine: agy\n")
    _task(env)
    _status(env, 1, "failed empty round engine=claude rc=1")
    calls = []
    res = tick(tasks_dir=env["tasks"], jobs_dir=env["jobs"], scripts_dir=env["scripts"],
               flags_path=str(flags), state_dir=env["learn"], runner=_board_runner(calls),
               merged_cards_override=set(), agy_probe_fn=OK)
    assert res == {"status": "fallback", "card": CARD, "round": 2, "engine": "agy"}
    assert Path(env["scripts"], f"fj-{CARD}-agy-r2.sh").exists()
    # next tick sees r2 queued and neither re-queues nor blocks the card
    n_cron = sum(1 for c in calls if c[:3] == ["hermes", "cron", "create"])
    tick(tasks_dir=env["tasks"], jobs_dir=env["jobs"], scripts_dir=env["scripts"],
         flags_path=str(flags), state_dir=env["learn"], runner=_board_runner(calls),
         merged_cards_override=set(), agy_probe_fn=OK)
    assert sum(1 for c in calls if c[:3] == ["hermes", "cron", "create"]) == n_cron
    assert not Path(env["tasks"], f"{CARD}.failed").exists()


@pytest.mark.parametrize("auto_rec", ["off", "on"])
def test_orchestrator_tick_probe_failure_blocks_with_needs_action(env, tmp_path, auto_rec):
    from factory.kanban.orchestrator import tick
    flags = tmp_path / "flags.yaml"
    flags.write_text(f"kanban_orchestrator: on\nauto_stall_recovery: {auto_rec}\nlearning_log: on\nescalation_engine: agy\n")
    _task(env)
    _status(env, 1, "aborted stalled engine=claude")
    calls, reports, probes = [], [], []
    for _ in range(3):  # repeated ticks: one probe, one needs-action, one row
        tick(tasks_dir=env["tasks"], jobs_dir=env["jobs"], scripts_dir=env["scripts"],
             flags_path=str(flags), state_dir=env["learn"], runner=_board_runner(calls),
             report_runner=lambda c: reports.append(c), merged_cards_override=set(),
             agy_probe_fn=lambda: probes.append(1) or ProbeResult(False, "not signed in"))
    assert not any(c[:3] == ["hermes", "cron", "create"] for c in calls)
    na = [c for c in reports if len(c) > 2 and c[2] == "needs-action"]
    assert len(na) == 1 and "agy headless unavailable: not signed in" in na[0][3]
    assert len(probes) == 1
    assert [r["outcome"] for r in _rows(env)] == ["needs-action"]
    assert Path(env["tasks"], f"{CARD}.failed").exists()


def test_orchestrator_does_not_repeat_factory_job_report(env, tmp_path):
    """factory-job.sh's coder_fallback already reported r2; the tick must stay quiet."""
    from factory.kanban.orchestrator import tick
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_orchestrator: on\nauto_stall_recovery: on\nlearning_log: on\nengine: strands\nescalation_engine: agy\n")
    _task(env)
    _status(env, 1, "failed empty round engine=claude rc=0")
    d = _decide(env, status="failed empty round engine=claude rc=0",
                probe=lambda: ProbeResult(False, "needs a TTY"))
    coder_fallback.apply(d, env["jobs"], env["scripts"], runner=lambda c: P(),
                         state_dir=env["learn"], tasks_dir=env["tasks"])
    calls, reports, probes = [], [], []
    tick(tasks_dir=env["tasks"], jobs_dir=env["jobs"], scripts_dir=env["scripts"],
         flags_path=str(flags), state_dir=env["learn"], runner=_board_runner(calls),
         report_runner=lambda c: reports.append(c), merged_cards_override=set(),
         agy_probe_fn=lambda: probes.append(1) or OK())
    assert not probes and not [c for c in reports if len(c) > 2 and c[2] == "needs-action"]
    assert len(_rows(env)) == 1


# --- probe ---------------------------------------------------------------------

HELP = ("Usage of agy:\n  --mode  Set the agent execution mode\n  --print  Run a single prompt\n"
        "  --print-timeout  limit\n  --sandbox  Run in a sandbox\n  --settings  Settings for this session only\n")


def _probe_runner(help_out=HELP, models=(0, "gemini-4\tGemini 4\n"), seen=None):
    def run(cmd, timeout):
        if seen is not None:
            seen.append((cmd, timeout))
        if cmd[1] == "--help":
            return P(out=help_out)
        return P(rc=models[0], out=models[1])
    return run


def test_probe_ok_uses_no_prompt_and_bounded_timeout():
    seen = []
    assert real_probe(agy_bin="/fake/agy", runner=_probe_runner(seen=seen), timeout_s=300).ok
    assert [c[1:] for c, _ in seen] == [["--help"], ["models"]]  # never -p / --print
    assert all(t <= MAX_PROBE_S for _, t in seen)


@pytest.mark.parametrize("kw,expect", [
    ({"help_out": "Usage of agy:\n --print\n --mode\n --sandbox\n"}, "--settings"),
    ({"help_out": "Usage of agy:\n --print-timeout\n --mode\n --sandbox\n --settings\n"}, "--print"),
    ({"models": (1, 'jetski: a tool required the "command" permission that headless mode cannot prompt for, '
                    "so it was auto-denied.")}, "permission auto-denied"),
    ({"models": (0, "Please log in with /login")}, "not signed in"),
    ({"models": (0, "")}, "no output"),
    ({"models": (124, "")}, "timed out"),
])
def test_probe_failures_name_the_cause(kw, expect):
    res = real_probe(agy_bin="/fake/agy", runner=_probe_runner(**kw))
    assert not res.ok and expect in res.reason


def test_probe_ignores_bare_permission_word_in_model_list():
    res = real_probe(agy_bin="/fake/agy", runner=_probe_runner(models=(0, "gemini-4  (permissions: tools)\n")))
    assert res.ok


def test_probe_missing_binary(tmp_path):
    res = real_probe(agy_bin=str(tmp_path / "no-agy"))
    assert not res.ok and "not found" in res.reason


# --- factory-job.sh wiring (static) -------------------------------------------

def test_factory_job_wires_fallback_and_headless_agy():
    sh = JOB_SH.read_text()
    assert "-m factory.runner.coder_fallback" in sh
    assert re.search(r"coder_fallback \|\| rep needs-action .*EMPTY ROUND", sh)
    assert re.search(r"aborted\*\|failed\*\) (?:oom_check[^;]*; )?coder_fallback;;", sh)  # fin/watchdog path (43b: oom_check first)
    assert 'case "$engine" in claude|agy|hermes|strands) ;; *) return 1;; esac; [ "$mode" = build ] && [ -z "$FB_DONE" ]' in sh
    agy_line = next(line for line in sh.splitlines() if line.strip().startswith('agy -p "$(cat "$P")"'))
    assert "--dangerously-skip-permissions" not in agy_line and "</dev/null" in agy_line  # factory-62 safe mode
    assert "--mode accept-edits --sandbox --settings" in agy_line
    assert 'echo "ENGINE START' in sh  # lets coder_fallback tell infra aborts from coder failures
