"""Pytest configuration and test isolation fixtures."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest


LIVE_DREAMING_MARKER = "live_dreaming_probes"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        f"{LIVE_DREAMING_MARKER}: opt out of the autouse fixture that pins the dreaming "
        "clock outside 03:00-05:30 PT and stubs the live dreaming pgrep probe",
    )


@pytest.fixture(autouse=True)
def _no_live_dreaming_probes(request: pytest.FixtureRequest,
                             monkeypatch: pytest.MonkeyPatch) -> None:
    """factory-125: keep the LoRA idle gate independent of the host clock/processes.

    ``factory_busy_reason`` -> ``_is_dreaming_busy`` reads the wall clock
    (``in_dreaming_window(None)``), runs a real ``pgrep`` when no runner is
    given, and checks ``$HERMES_HOME/logs/dreaming-state/running.lock``.  Run
    between 03:00 and 05:30 PT, every ``serve_candidate`` test was refused.

    Only the *defaults* are pinned, so tests stay in control:
    - ``in_dreaming_window(None)`` uses 12:00 PT; an explicit ``now`` passes through.
    - ``_is_dreaming_running(None)`` (real pgrep) reports "not running"; a stub
      runner passed by the test is still consulted.
    - running.lock already lives under the tmp ``HERMES_HOME`` set by
      ``isolate_factory_state``, so it is absent unless a test creates it.
    Mark a test ``@pytest.mark.live_dreaming_probes`` to opt out.
    Production code is untouched.
    """
    if request.node.get_closest_marker(LIVE_DREAMING_MARKER):
        return
    import factory.tuning.job as jmod

    safe_now = datetime(2026, 11, 26, 12, 0, tzinfo=jmod.LA_TZ)
    real_in_window = jmod.in_dreaming_window
    real_running = jmod._is_dreaming_running

    def in_window(now=None):
        return real_in_window(safe_now if now is None else now)

    def running(runner=None):
        return False if runner is None else real_running(runner)

    monkeypatch.setattr(jmod, "in_dreaming_window", in_window)
    monkeypatch.setattr(jmod, "_is_dreaming_running", running)


@pytest.fixture(autouse=True)
def _no_live_lora_host_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The LoRA start gates never run real lsof/ps/vm_stat or sleep: :8000 reads as idle and
    memory as ample. Tests of those gates pass mem_probe/port_probe or call the functions
    they imported before this fixture ran."""
    import factory.tuning.job as jmod

    monkeypatch.setattr(jmod, "port_busy_reason", lambda *a, **k: None)
    monkeypatch.setattr(jmod, "available_mem_gb", lambda *a, **k: 64.0)

    # ...and never stop or start the real :8000: the default guarded stop refuses, and the
    # restore is never reached unless a test passes its own server_stop/server_start fakes.
    def _no_real_start(*a, **k):
        raise AssertionError("tests never start the real model server")

    monkeypatch.setattr(jmod, "free_model_server",
                        lambda *a, **k: SimpleNamespace(action="refused", reason="tests never stop the real model server"))
    monkeypatch.setattr(jmod, "restore_model_server", _no_real_start)


@pytest.fixture(autouse=True)
def isolate_factory_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure test runs never pollute the repository's real state/ directory."""
    test_state_dir = tmp_path / "factory_test_state"
    test_state_dir.mkdir(parents=True, exist_ok=True)
    test_learn_dir = test_state_dir / "learn"
    test_learn_dir.mkdir(parents=True, exist_ok=True)
    test_stall_dir = test_state_dir / "stall"
    test_stall_dir.mkdir(parents=True, exist_ok=True)
    test_spool_path = test_state_dir / "langfuse-spool.jsonl"
    engine_health_path = test_state_dir / "engine_health.json"
    engine_health_path.write_text("{}")
    breaker_events_path = test_state_dir / "breaker-events.jsonl"
    outbox_path = test_state_dir / "notify-outbox.jsonl"
    queue_path = test_state_dir / "rereview-queue.jsonl"
    kill_path = test_state_dir / "KILL"

    # Decisions / learning log
    import factory.learn.decisions
    monkeypatch.setattr(factory.learn.decisions, "_DEFAULT_STATE_DIR", str(test_learn_dir))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    # factory-93: the garvis activity journal defaults under HERMES_HOME; never a real override
    monkeypatch.delenv("GARVIS_ACTIVITY_LOG", raising=False)
    # factory-59 token ledger / metrics files
    monkeypatch.setenv("FACTORY_METRICS_STATE_DIR", str(test_state_dir))
    # factory-92: never read the host's ~/.claude transcripts from tests
    monkeypatch.setenv("FACTORY_METRICS_CLAUDE_PROJECTS", str(tmp_path / "no-claude-projects"))
    # factory-98: the metrics LoRA view never reads the host KB or probes the live :8000 from tests
    monkeypatch.setenv("FACTORY_METRICS_LORA_KB_ROOT", str(tmp_path / "no-lora-kb"))
    monkeypatch.setenv("FACTORY_METRICS_LORA_PROBE_URL", "off")
    monkeypatch.delenv("FACTORY_LORA_PROMOTION_MARGIN", raising=False)
    # LoRA settings: tests never read the repo's config/lora.yaml or the host's served model; the
    # base is a fixed test id (tests of the resolution itself clear/override these).
    from tests.lora_env import lora_test_env

    for _k, _v in lora_test_env(tmp_path).items():
        monkeypatch.setenv(_k, _v)
    # ...and never asks the live :8000 which model it serves (tests that need it patch it back in).
    from factory.tuning import job as _lora_job

    monkeypatch.setattr(_lora_job.LoRATrainingJob, "_live_served_ids", lambda self: [])
    # ...and never writes the host's real KB (e.g. lora-serving-state.json via main()).
    _lora_kb = Path(tmp_path).with_name(Path(tmp_path).name + "-lora") / "kb"
    _lora_kb.mkdir(parents=True, exist_ok=True)
    # (KB_MEMORY_ROOT only: python resolves it first, and the legacy name is read by shell scripts
    # that tests run as subprocesses, which must keep resolving their own tmp trees.)
    monkeypatch.setenv("KB_MEMORY_ROOT", str(_lora_kb))
    for _v in ("FACTORY_TOKEN_PROXY_URL", "FACTORY_CARD", "FACTORY_ROUND"):
        monkeypatch.delenv(_v, raising=False)

    # factory-193: a timeout split with no worktree argument resolves the card's worktree
    # from config/targets.yaml; tests resolve under tmp, never the host's worktree root.
    # Outside tmp_path itself: some tests use tmp_path as a git repo or scan it for leaks.
    _targets_dir = Path(tmp_path).with_name(Path(tmp_path).name + "-targets")
    _targets_dir.mkdir(parents=True, exist_ok=True)
    _targets_cfg = _targets_dir / "timeout-split-targets.yaml"
    _targets_cfg.write_text(
        "default: local-llm-software-factory\n"
        f"worktree_root: {tmp_path / 'no-factory-wt'}\n"
        "targets:\n"
        "  local-llm-software-factory:\n"
        "    path: /nonexistent/factory\n"
        "    gh: example/local-llm-software-factory\n"
        "    test_command: pytest -q tests\n"
    )
    import factory.runner.timeout_split
    monkeypatch.setattr(factory.runner.timeout_split, "TARGETS_CONFIG", str(_targets_cfg))

    # Langfuse spool & network stubs
    import factory.s0.langfuse_scores
    monkeypatch.setattr(factory.s0.langfuse_scores, "SPOOL", str(test_spool_path))
    monkeypatch.setattr(factory.s0.langfuse_scores, "_create_trace", lambda *a, **kw: True)
    monkeypatch.setattr(factory.s0.langfuse_scores, "_post", lambda *a, **kw: True)

    # Stall state
    import factory.runner.stall
    monkeypatch.setattr(factory.runner.stall, "_DEFAULT_STATE_DIR", str(test_stall_dir))
    # factory-60: the host exports FACTORY_STALL_MINUTES=50 into rounds; tests use the repo default.
    monkeypatch.delenv("FACTORY_STALL_MINUTES", raising=False)

    # Breaker store & paths
    import factory.breaker.store
    monkeypatch.setattr(factory.breaker.store, "_STATE_DIR", str(test_state_dir))
    monkeypatch.setattr(factory.breaker.store, "ENGINE_HEALTH_PATH", str(engine_health_path))
    monkeypatch.setattr(factory.breaker.store, "BREAKER_EVENTS_PATH", str(breaker_events_path))

    # Notifications & review queue
    import factory.breaker.notifications
    monkeypatch.setattr(factory.breaker.notifications, "_OUTBOX_PATH", str(outbox_path))
    import factory.breaker.review
    monkeypatch.setattr(factory.breaker.review, "_QUEUE_PATH", str(queue_path))

    # Killswitch
    import factory.s0.killswitch
    monkeypatch.setattr(factory.s0.killswitch, "KILL_FILE", str(kill_path))
    monkeypatch.setenv("FACTORY_KILL_FILE", str(kill_path))

    # agy headless probe: never run the real agy binary from tests
    import factory.runner.agy_probe
    monkeypatch.setattr(
        factory.runner.agy_probe, "probe",
        lambda *a, **kw: factory.runner.agy_probe.ProbeResult(False, "stubbed in tests"),
    )

    # factory-62 parallel slots: shadow rows to tmp; never run the host memgate (missing => refuse)
    import factory.kanban.parallel_slots
    monkeypatch.setattr(factory.kanban.parallel_slots, "SHADOW_PATH",
                        str(test_state_dir / "controller" / "shadow.jsonl"))
    monkeypatch.setattr(factory.kanban.parallel_slots, "MEMGATE", str(tmp_path / "no-memgate.sh"))

    # factory-52 decider model: never reach a real d3 endpoint (unreachable => heuristic);
    # tests that exercise the model pass their own transport.
    import factory.decider.model

    def _no_decider_network(*_a, **_kw):
        raise ConnectionRefusedError("decider model endpoint stubbed in tests")

    monkeypatch.setattr(factory.decider.model, "_http_json", _no_decider_network)
    monkeypatch.delenv("FACTORY_DECIDER_CONFIG", raising=False)

    # factory-119: the builder profile install never asks the live :8000 which model it serves
    # (unreachable => the 35B default); tests that exercise discovery pass their own fetch.
    for _v in ("FACTORY_MODEL_ID", "FACTORY_MODEL_CONTEXT", "STRANDS_MODEL"):
        monkeypatch.delenv(_v, raising=False)
    import factory.runner.hermes_builder
    monkeypatch.setattr(factory.runner.hermes_builder, "_fetch_served", lambda _url: [])
    import factory.engine.strands_session
    monkeypatch.setattr(factory.engine.strands_session, "_served_models", lambda _url: [])


@pytest.fixture
def baseline_flags_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every flag reader at a temp copy of the repo flags with the
    opt-in flags (model_registry, circuit_breaker, qwen_lora) forced off.

    Tests that exercise flag-OFF behaviour use this so they stay valid
    whatever the committed production values are.
    """
    import yaml
    import factory.flags
    import factory.breaker.flags
    import factory.model.registry

    data = factory.flags.load_flags()
    data.update({"model_registry": "off", "circuit_breaker": "off", "qwen_lora": "off"})
    cfg = tmp_path / "factory-flags-baseline-off.yaml"
    cfg.write_text(yaml.safe_dump(data))
    monkeypatch.setattr(factory.flags, "FLAGS_PATH", str(cfg))
    monkeypatch.setattr(factory.breaker.flags, "_CONFIG_PATH", str(cfg))
    monkeypatch.setattr(factory.model.registry, "FLAGS_PATH", str(cfg))
    return cfg


@pytest.fixture(autouse=True)
def _stall_lock_dirs_isolated(tmp_path_factory, monkeypatch):
    """Stall checks read the orchestrator tick lock; keep tests off the host's real lock."""
    d = tmp_path_factory.mktemp("orch-lock") / "factory-kanban-orchestrator.lock.d"
    monkeypatch.setenv("FACTORY_ORCH_LOCK_DIRS", str(d))


@pytest.fixture(autouse=True)
def _stall_no_live_github(monkeypatch):
    """Stall checks may ask GitHub whether a card's PR merged; unit tests never call gh."""
    import factory.merge_aware as _ma
    real = _ma.pr_merged_on_github

    def guarded(card, repo_dir, jobs_dir, now=None, runner=None, use_cache=True):
        if runner is None:
            return None
        return real(card, repo_dir, jobs_dir, now=now, runner=runner, use_cache=use_cache)

    monkeypatch.setattr(_ma, "pr_merged_on_github", guarded)
