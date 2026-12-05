"""An empty hermes round (rc=0, no commits) queues a cloud fallback (agy first, claude last), capped."""
from pathlib import Path

from factory.runner import coder_fallback
from factory.runner.agy_probe import ProbeResult

AGY_OK = lambda: ProbeResult(True)  # noqa: E731
AGY_DOWN = lambda: ProbeResult(False, 'agy models rc=1: not signed in')  # noqa: E731


def _env(tmp_path, engine_line="Engine: hermes.", rounds=None):
    tasks, jobs, scripts, learn, flags = (tmp_path / n for n in
                                         ("tasks", "jobs", "scripts", "learn", "flags"))
    for p in (tasks, jobs, scripts, learn, flags):
        p.mkdir()
    (tasks / "factory-demo.md").write_text(
        "# factory-demo\nData class: O. Engine allowlist: hermes, claude, agy. "
        "Reviewer: claude. Base: main. Round cap: 4.\n"
        f"{engine_line}\nDepends: none.\n"
    )
    (flags / "factory-flags.yaml").write_text("hermes_timeout_split: on\nengine: hermes\n")
    rounds = rounds or {}
    for n, body in rounds.items():
        (jobs / f"factory-demo.r{n}.status").write_text(body)
        (jobs / f"factory-demo.r{n}.log").write_text(
            "ENGINE START engine=hermes\nENGINE EXIT 0\nEMPTY ROUND: no new commits\n"
        )
    return {
        "tasks": str(tasks), "jobs": str(jobs), "scripts": str(scripts),
        "learn": str(learn), "flags": str(flags / "factory-flags.yaml"),
    }


def _decide(env, engine="hermes", status="failed empty round engine=hermes rc=0", rnd=1, probe=AGY_OK):
    return coder_fallback.decide(
        card="factory-demo", round=rnd, engine=engine, status=status,
        jobs_dir=env["jobs"], tasks_dir=env["tasks"], scripts_dir=env["scripts"],
        active_crons=set(), agent_running=lambda: False, probe=probe,
        state_dir=env["learn"], flags_path=env["flags"],
    )


def test_empty_hermes_round_with_declared_claude_fallback_queues_claude(tmp_path):
    env = _env(tmp_path, engine_line="Engine: hermes (fallback: claude).")
    d = _decide(env)
    assert d.action == "queue"
    assert d.to_engine == "claude"  # an explicit declaration is honoured as written
    assert "fallback" in d.reason.lower() or "empty" in d.reason.lower()


def test_empty_hermes_round_with_declared_agy_fallback_queues_agy(tmp_path):
    env = _env(tmp_path, engine_line="Engine: hermes (fallback: agy).")
    d = _decide(env)
    assert (d.action, d.to_engine) == ("queue", "agy")


def test_empty_hermes_round_without_declared_fallback_queues_claude(tmp_path):
    env = _env(tmp_path, engine_line="Engine: hermes.")
    d = _decide(env)
    assert d.action == "queue"
    assert d.to_engine == "claude"
    assert "empty" in d.reason.lower()


def test_declared_agy_fallback_goes_to_claude_when_agy_is_not_signed_in(tmp_path):
    env = _env(tmp_path, engine_line="Engine: hermes (fallback: agy).")
    d = _decide(env, probe=AGY_DOWN)
    assert (d.action, d.to_engine) == ("queue", "claude")
    assert "agy unavailable" in d.reason and "not signed in" in d.reason


def test_automatic_empty_round_fallback_goes_to_claude_when_agy_is_unavailable(tmp_path):
    env = _env(tmp_path, engine_line="Engine: hermes.")
    Path(env["flags"]).write_text(Path(env["flags"]).read_text() + "escalation_engine: agy\n")
    d = _decide(env, probe=AGY_DOWN)
    assert (d.action, d.to_engine) == ("queue", "claude")


def test_agy_not_in_allowlist_goes_to_claude(tmp_path):
    env = _env(tmp_path, engine_line="Engine: hermes (fallback: agy).")
    task = tmp_path / "tasks" / "factory-demo.md"
    task.write_text(task.read_text().replace("hermes, claude, agy", "hermes, claude"))
    d = _decide(env)
    assert (d.action, d.to_engine) == ("queue", "claude")
    assert any("agy not in card engine allowlist" in x for x in d.skipped)


def test_agy_unavailable_and_claude_not_allowed_reports_needs_action(tmp_path):
    env = _env(tmp_path, engine_line="Engine: hermes (fallback: agy).")
    task = tmp_path / "tasks" / "factory-demo.md"
    task.write_text(task.read_text().replace("hermes, claude, agy", "hermes, agy"))
    d = _decide(env, probe=AGY_DOWN)
    assert d.action == "needs-action"
    assert "agy headless unavailable" in d.reason and "claude fallback unavailable" in d.reason


def test_flag_escalation_engine_claude_restores_claude_first_empty_round_fallback(tmp_path):
    env = _env(tmp_path, engine_line="Engine: hermes.")
    (tmp_path / "flags" / "factory-flags.yaml").write_text("hermes_timeout_split: on\nengine: hermes\nescalation_engine: claude\n")
    d = _decide(env)
    assert (d.action, d.to_engine) == ("queue", "claude")


def test_failed_agy_round_hands_the_next_round_to_claude_once(tmp_path):
    env = _env(tmp_path, engine_line="Engine: hermes (fallback: agy).",
               rounds={1: "failed empty round engine=hermes rc=0\n"})
    d = _decide(env, engine="agy", status="failed empty round engine=agy rc=0", rnd=2, probe=AGY_DOWN)
    assert (d.action, d.to_engine, d.next_round) == ("queue", "claude", 3)
    assert "final fallback" in d.reason
    # once per card: after a claude coder round exists nothing more is queued from an agy failure
    (tmp_path / "jobs" / "factory-demo.r3.status").write_text("done engine=claude tests=0 verdict=CHANGES REQUESTED\n")
    d2 = _decide(env, engine="agy", status="failed empty round engine=agy rc=0", rnd=2)
    assert d2.action == "needs-action" and "already used" in d2.reason


def test_empty_round_claude_fallback_is_capped_to_one(tmp_path):
    # Any prior Claude coder round uses the once-per-card cap, even if that
    # Claude round was not itself empty. Class-O (N failed local rounds) is a
    # separate path; this card has only one failed Hermes round so it stays off.
    env = _env(
        tmp_path,
        engine_line="Engine: hermes.",
        rounds={
            1: "done engine=claude tests=0 guest=skip review_route=claude verdict=CHANGES REQUESTED\n",
        },
    )
    d = _decide(env, engine="hermes", status="failed empty round engine=hermes rc=0", rnd=2)
    assert d.action == "skip"
    assert "empty round automatic" not in d.reason.lower()


def test_timeout_still_splits_instead_of_empty_round_fallback(tmp_path):
    env = _env(tmp_path, engine_line="Engine: hermes (fallback: claude).")
    d = _decide(env, engine="hermes", status="aborted watchdog-timeout")
    assert d.action == "timeout-split"
    assert d.to_engine == ""


def test_stalled_claude_round_counts_as_a_claude_round_for_the_once_per_card_cap(tmp_path):
    # A stalled claude round leaves a bare `aborted stalled` status (no engine=); its log header still names it.
    env = _env(tmp_path, engine_line="Engine: hermes (fallback: agy).")
    jobs = tmp_path / "jobs"
    (jobs / "factory-demo.r2.status").write_text("aborted stalled\n")
    (jobs / "factory-demo.r2.log").write_text(
        "=== Thu Dec  3 01:00:00 PST 2026 card=factory-demo engine=claude round=2 mode=build\nENGINE START engine=claude\n")
    d = _decide(env, engine="agy", status="failed empty round engine=agy rc=0", rnd=3)
    assert d.action == "needs-action" and "already used" in d.reason
    assert coder_fallback.empty_claude_fallback_used("factory-demo", env["jobs"])


def test_queued_claude_wrapper_counts_as_a_claude_round(tmp_path):
    env = _env(tmp_path, engine_line="Engine: hermes (fallback: agy).")
    (tmp_path / "scripts" / "fj-factory-demo-claude-r3.sh").write_text("#!/bin/bash\n")
    assert coder_fallback.empty_claude_fallback_used("factory-demo", env["jobs"], env["scripts"])
    assert not coder_fallback.empty_claude_fallback_used("factory-demo", env["jobs"])


def test_failed_agy_round_after_claude_final_fallback_is_reported_not_dropped(tmp_path):
    env = _env(tmp_path, engine_line="Engine: hermes (fallback: agy).",
               rounds={2: "done engine=claude tests=0 verdict=CHANGES REQUESTED\n"})
    d = _decide(env, engine="agy", status="failed empty round engine=agy rc=0", rnd=3)
    assert d.action == "needs-action"
    assert "Claude final fallback was already used" in d.reason


def test_declared_agy_with_agy_and_claude_both_unusable_reports_both_reasons(tmp_path):
    env = _env(tmp_path, engine_line="Engine: hermes (fallback: agy).")
    task = tmp_path / "tasks" / "factory-demo.md"
    task.write_text(task.read_text().replace("hermes, claude, agy", "hermes"))
    d = _decide(env)
    assert d.action == "skip"
    assert "agy" in d.reason and "claude fallback unavailable: claude not in card engine allowlist" in d.reason
