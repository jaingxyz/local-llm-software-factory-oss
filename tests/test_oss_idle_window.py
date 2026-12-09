"""Tests for the OSS sync idle window (hold queued cards, run, release)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import factory.oss_idle_window as win
import factory.oss_sync as oss


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / ".hermes/handoffs/inbox/state").mkdir(parents=True)
    (h / ".hermes/handoffs/inbox/rejected").mkdir()
    (h / ".hermes/handoffs/tasks").mkdir(parents=True)
    (h / ".hermes/handoffs/jobs").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    for k in ("OSS_SYNC_HOLD_AFTER_DEFERRALS", "OSS_SYNC_WINDOW_MAX_WAIT_MIN", "OSS_SYNC_NO_WINDOW"):
        monkeypatch.delenv(k, raising=False)
    return h


def _queue(home: Path, cards, order="sequential"):
    q = {"cards": [{"card": c, "order": order, "rebase_to": "main"} for c in cards]}
    (home / ".hermes/handoffs/inbox/state/queue.json").write_text(json.dumps(q))
    for c in cards:
        (home / ".hermes/handoffs/tasks" / f"{c}.md").write_text("spec\n")


def _consume(home: Path, name: str, hold_cards=None):
    """Simulate the inbox: move the YAML out of the inbox, write .hold markers."""
    inbox = home / ".hermes/handoffs/inbox"
    (inbox / "processed").mkdir(exist_ok=True)
    (inbox / name).rename(inbox / "processed" / name)
    for c in hold_cards or []:
        (home / ".hermes/handoffs/tasks" / f"{c}.hold").write_text(
            f"held by inbox decision {name} at 2026-12-08 19:46:23\n")


class _Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _inbox_tick(home: Path, hold_cards=None):
    """Simulate one inbox pass: take the hold YAML (writing markers) and release YAMLs."""
    inbox = win.inbox_dir()
    for f in sorted(inbox.glob("*-hold-queue-for-oss-sync.yaml")):
        _consume(home, f.name, hold_cards)
    for f in sorted(inbox.glob("*-queue-after-oss-sync.yaml")):
        (inbox / "processed").mkdir(exist_ok=True)
        f.rename(inbox / "processed" / f.name)


def _released(home: Path) -> str:
    """Text of every release YAML the window wrote (consumed ones are in processed/)."""
    inbox = win.inbox_dir()
    files = sorted(inbox.glob("*-queue-after-oss-sync.yaml")) + sorted(
        (inbox / "processed").glob("*-queue-after-oss-sync.yaml"))
    return "\n".join(f.read_text() for f in files)


def test_streak_threshold_and_opt_out(monkeypatch, home):
    assert not win.should_open_window(1)
    assert win.should_open_window(2)
    monkeypatch.setenv("OSS_SYNC_HOLD_AFTER_DEFERRALS", "3")
    assert not win.should_open_window(2) and win.should_open_window(3)
    monkeypatch.setenv("OSS_SYNC_NO_WINDOW", "1")
    assert not win.should_open_window(9)


def test_holdable_skips_running_held_and_started(home):
    jobs = home / ".hermes/handoffs/jobs"
    tasks = home / ".hermes/handoffs/tasks"
    _queue(home, ["a-run", "b-new", "c-held", "d-started", "e-new"])
    (jobs / "a-run.r1.status").write_text("running (Tue 18:36)\n")
    (tasks / "c-held.hold").write_text("held by inbox decision x.yaml at t\n")
    (jobs / "d-started.started").write_text("")  # .started lives in jobs/, not tasks/
    entries, stalled = win.holdable_entries(win.inbox_dir(), tasks, jobs)
    assert [e["card"] for e in entries] == ["b-new", "e-new"]
    assert entries[0]["order"] == "sequential" and entries[0]["rebase_to"] == "main"


def test_card_with_finished_round_is_holdable(home):
    jobs = home / ".hermes/handoffs/jobs"
    (jobs / "x.r1.status").write_text("approved\n")
    assert not win.card_is_running("x", jobs)


def test_inbox_yaml_is_atomic_and_inbox_keys_only(home):
    inbox = win.inbox_dir()
    p = win.write_inbox_yaml(inbox, "n-hold.yaml", "hold", ["a", "b"], 'say "hi": ok')
    assert p.name == "n-hold.yaml"
    assert not list(inbox.glob(".tmp-*"))
    import yaml
    data = yaml.safe_load(p.read_text())
    assert data["hold"] == ["a", "b"] and data["id"] == "n-hold"
    assert data["note"] == 'say "hi": ok'
    assert set(data) <= {"id", "from", "note", "hold", "release", "order", "rebase_to"}


def test_wait_consumed_results(home):
    inbox = win.inbox_dir()
    clk = _Clock()
    (inbox / "f.yaml").write_text("x")
    assert win.wait_consumed(inbox, "f.yaml", 20, sleep=clk.sleep, clock=clk.now) == "timeout"
    (inbox / "f.yaml").unlink()
    assert win.wait_consumed(inbox, "f.yaml", 20, sleep=clk.sleep, clock=clk.now) == "accepted"
    (inbox / "rejected" / "2026-f.yaml").write_text("x")
    assert win.wait_consumed(inbox, "f.yaml", 20, sleep=clk.sleep, clock=clk.now) == "rejected"


def test_release_groups_keep_queue_order_and_never_join_independent_chains():
    E = lambda c, after, order="sequential", rb="main": {  # noqa: E731
        "card": c, "after": after, "order": order, "rebase_to": rb}
    entries = [E("a", "run"), E("b", "a"), E("c", None, "listed"), E("d", "b", rb="dev"),
               E("e", "zzz"), E("f", "e")]
    assert win.release_groups(entries, ["a", "b", "c", "d", "e", "f"]) == [
        (["a", "b"], "sequential", "main"), (["c"], "listed", "main"),
        (["d"], "sequential", "dev"), (["e", "f"], "sequential", "main")]
    # b and e are independent chains even though both are sequential on main
    assert win.release_groups(entries, ["b", "e"]) == [
        (["b"], "sequential", "main"), (["e"], "sequential", "main")]


def test_holdable_skips_cards_stalled_behind_a_held_card(home):
    tasks = home / ".hermes/handoffs/tasks"
    q = {"cards": [
        {"card": "r", "order": "sequential", "rebase_to": "main"},
        {"card": "n1", "after": "r", "order": "sequential", "rebase_to": "main"},
        {"card": "n2", "after": "n1", "order": "sequential", "rebase_to": "main"},
        {"card": "free", "order": "listed", "rebase_to": "main"}]}
    (home / ".hermes/handoffs/inbox/state/queue.json").write_text(json.dumps(q))
    (tasks / "r.hold").write_text("held by factory\n")  # r was held by the factory
    for c in ("r", "n1", "n2", "free"):
        (tasks / f"{c}.md").write_text("spec\n")
    entries, stalled = win.holdable_entries(win.inbox_dir(), tasks, home / ".hermes/handoffs/jobs")
    assert [e["card"] for e in entries] == ["free"]  # n1 and n2 stay stalled as they were
    assert stalled == ["n1", "n2"]


def test_unmerged_predecessors_are_reported(home):
    jobs = home / ".hermes/handoffs/jobs"
    entries = [{"card": "n1", "after": "r", "order": "sequential", "rebase_to": "main"},
               {"card": "n2", "after": "n1", "order": "sequential", "rebase_to": "main"}]
    assert win.unmerged_predecessors(entries, ["n1", "n2"], jobs) == ["n1"]
    (jobs / "r.merged").write_text("")
    assert win.unmerged_predecessors(entries, ["n1", "n2"], jobs) == []


def test_release_leaves_out_cards_whose_spec_is_gone(home):
    tasks = home / ".hermes/handoffs/tasks"
    _queue(home, ["n1", "n2"])
    clk = _Clock()

    def sleep(s):
        clk.sleep(s)
        _inbox_tick(home, ["n1", "n2"])

    def run():
        (tasks / "n2.md").unlink()  # archived during the window: would reject the whole file
        return 0

    win.run_window(run, lambda: None, sleep=sleep, clock=clk.now)
    text = _released(home)
    assert "- n1" in text and "n2" not in text


def test_new_window_refuses_while_an_earlier_one_is_unresolved(home):
    inbox = win.inbox_dir()
    _queue(home, ["n1"])
    old = {"status": "held", "hold_file": "20261208-010000-hold-queue-for-oss-sync.yaml",
           "entries": [{"card": "n1", "order": "sequential", "rebase_to": "main"}]}
    win._save_window_state(old)
    clk = _Clock()
    ran = []
    info = win.run_window(lambda: ran.append(1) or 0, lambda: None, sleep=clk.sleep, clock=clk.now)
    assert info["outcome"] == "previous-window-unresolved" and not ran
    assert not list(inbox.glob("*.yaml"))
    assert json.loads(win.window_state_path().read_text()) == old  # record not overwritten


def test_window_holds_waits_runs_and_releases_only_our_holds(home):
    inbox = win.inbox_dir()
    tasks = home / ".hermes/handoffs/tasks"
    q = {"cards": [
        {"card": "run", "order": "sequential", "rebase_to": "main"},
        {"card": "n1", "order": "sequential", "rebase_to": "main", "after": "run"},
        {"card": "n2", "order": "listed", "rebase_to": "main"},
        {"card": "f-held", "order": "sequential", "rebase_to": "main"}]}
    (home / ".hermes/handoffs/inbox/state/queue.json").write_text(json.dumps(q))
    for c in ("run", "n1", "n2", "f-held"):
        (tasks / f"{c}.md").write_text("spec\n")
    (home / ".hermes/handoffs/jobs/run.r1.status").write_text("running\n")
    (home / ".hermes/handoffs/jobs/run.started").write_text("")
    (tasks / "f-held.hold").write_text("held by inbox decision factory-own.yaml at t\n")
    clk = _Clock()
    busy_answers = iter(["factory job running", "factory job running", None, None])
    seen = {}

    def sleep(s):
        clk.sleep(s)
        _inbox_tick(home, ["n1", "n2"])
        # the inbox drops held cards from the queue; the running card then finishes
        if (tasks / "n1.hold").exists():
            (home / ".hermes/handoffs/inbox/state/queue.json").write_text(json.dumps({"cards": []}))

    def run():
        seen["ran_after_hold"] = (tasks / "n1.hold").exists()
        return 0

    info = win.run_window(run, lambda: next(busy_answers), sleep=sleep, clock=clk.now)
    assert info["outcome"] == "ran" and info["rc"] == 0
    assert seen["ran_after_hold"]
    assert info["held"] == ["n1", "n2"]
    assert info["release_results"] == ["accepted", "accepted"]
    text = _released(home)
    # one release per order run, in the original order, only the cards we held
    assert text.count("release:") == 2
    assert win.unmerged_predecessors(
        [{"card": "n1", "after": "run", "order": "sequential", "rebase_to": "main"}], ["n1"],
        home / ".hermes/handoffs/jobs") == ["n1"]
    assert info["unmerged_predecessors"] == ["n1"]
    assert "f-held" not in text and "- run" not in text
    assert "order: sequential" in text and "order: listed" in text
    assert json.loads(win.window_state_path().read_text())["status"] == "released"


def test_window_waits_for_unheld_queued_work_to_clear(home):
    """A started card stays queued (not held); the sync must not run until it is gone."""
    inbox = win.inbox_dir()
    tasks = home / ".hermes/handoffs/tasks"
    _queue(home, ["mid", "n1"])
    (home / ".hermes/handoffs/jobs/mid.started").write_text("")
    clk = _Clock()
    ticks = {"n": 0}

    def sleep(s):
        clk.sleep(s)
        _inbox_tick(home, ["n1"])
        ticks["n"] += 1
        if ticks["n"] >= 6:  # the mid-flight card finally merges and leaves the queue
            (home / ".hermes/handoffs/inbox/state/queue.json").write_text(json.dumps({"cards": []}))

    ran = {}
    info = win.run_window(lambda: ran.setdefault("t", clk.t) and 0, lambda: None,
                          sleep=sleep, clock=clk.now)
    assert info["outcome"] == "ran"
    assert ticks["n"] >= 6


def test_release_skips_card_whose_hold_was_replaced_by_the_factory(home):
    tasks = home / ".hermes/handoffs/tasks"
    _queue(home, ["n1", "n2"])
    clk = _Clock()

    def sleep(s):
        clk.sleep(s)
        _inbox_tick(home, ["n1", "n2"])

    def run():
        # The factory re-held n2 for its own reason during the window.
        (tasks / "n2.hold").write_text("held by factory: failed empty round\n")
        return 0

    win.run_window(run, lambda: None, sleep=sleep, clock=clk.now)
    rel = _released(home)
    assert "- n1" in rel and "n2" not in rel


def test_window_gives_up_after_max_wait_but_still_releases(home, monkeypatch):
    monkeypatch.setenv("OSS_SYNC_WINDOW_MAX_WAIT_MIN", "5")
    _queue(home, ["n1"])
    clk = _Clock()

    def sleep(s):
        clk.sleep(s)
        _inbox_tick(home, ["n1"])

    ran = []
    info = win.run_window(lambda: ran.append(1) or 0, lambda: "job still running",
                          sleep=sleep, clock=clk.now)
    assert not ran
    assert info["outcome"].startswith("timeout")
    assert "- n1" in _released(home)


def test_rejected_or_partial_hold_releases_only_markers_we_wrote(home):
    inbox = win.inbox_dir()
    tasks = home / ".hermes/handoffs/tasks"
    _queue(home, ["n1", "n2"])
    clk = _Clock()

    def sleep(s):
        clk.sleep(s)
        for f in sorted(inbox.glob("*-hold-queue-for-oss-sync.yaml")):
            # partially applied: n1 got our marker, then the file was rejected
            (tasks / "n1.hold").write_text(f"held by inbox decision {f.name} at t\n")
            f.rename(inbox / "rejected" / f"2026-{f.name}")
        _inbox_tick(home)

    ran = []
    info = win.run_window(lambda: ran.append(1) or 0, lambda: "busy", sleep=sleep, clock=clk.now)
    assert not ran and info["outcome"] == "hold-rejected"
    rel = _released(home)
    assert "- n1" in rel and "n2" not in rel


def test_unconfirmed_hold_is_not_released_blind_and_recovery_finishes_it(home):
    inbox = win.inbox_dir()
    tasks = home / ".hermes/handoffs/tasks"
    _queue(home, ["n1", "n2"])
    clk = _Clock()
    info = win.run_window(lambda: 0, lambda: "busy", sleep=clk.sleep, clock=clk.now)
    assert info["hold_result"] == "timeout" and info["outcome"] == "hold-unconfirmed"
    assert not list(inbox.glob("*-queue-after-oss-sync.yaml"))
    assert json.loads(win.window_state_path().read_text())["status"] == "held"
    # Not processed yet: recovery waits.
    assert win.recover_stale_window(sleep=clk.sleep, clock=clk.now) is None
    # Later the inbox takes the hold, but the factory had already held n2 itself.
    hold = next(inbox.glob("*-hold-queue-for-oss-sync.yaml")).name
    _consume(home, hold, ["n1"])
    (tasks / "n2.hold").write_text("held by inbox decision factory-own.yaml at t\n")

    def sleep(s):
        clk.sleep(s)
        _inbox_tick(home)

    out = win.recover_stale_window(sleep=sleep, clock=clk.now)
    assert out["recovered"] == ["n1"]
    assert "- n1" in _released(home) and "n2" not in _released(home)
    assert json.loads(win.window_state_path().read_text())["status"] == "recovered"


def test_recovery_after_helper_died_releases_leftover_holds_once(home):
    tasks = home / ".hermes/handoffs/tasks"
    inbox = win.inbox_dir()
    entries = [{"card": "n1", "after": None, "order": "sequential", "rebase_to": "main"},
               {"card": "n2", "after": "n1", "order": "sequential", "rebase_to": "main"}]
    hold = "20261209-010000-hold-queue-for-oss-sync.yaml"
    win._save_window_state({"status": "held", "hold_file": hold, "entries": entries})
    for c in ("n1", "n2"):
        (tasks / f"{c}.hold").write_text(f"held by inbox decision {hold} at t\n")
        (tasks / f"{c}.md").write_text("spec\n")
    clk = _Clock()

    def sleep(s):
        clk.sleep(s)
        _inbox_tick(home)

    out = win.recover_stale_window(sleep=sleep, clock=clk.now)
    assert out["recovered"] == ["n1", "n2"]
    assert "n1\n  - n2" in _released(home)
    assert win.recover_stale_window(sleep=sleep, clock=clk.now) is None  # state now "recovered"


def test_recovery_does_nothing_while_a_live_window_holds_the_lock(home):
    hold = "20261209-010000-hold-queue-for-oss-sync.yaml"
    win._save_window_state({"status": "held", "hold_file": hold, "entries": [
        {"card": "n1", "order": "sequential", "rebase_to": "main"}]})
    (home / ".hermes/handoffs/tasks/n1.hold").write_text(f"held by inbox decision {hold} at t\n")
    (home / ".hermes/handoffs/tasks/n1.md").write_text("spec\n")
    with win.window_lock() as free:
        assert free
        assert win.recover_stale_window() is None
        with win.window_lock() as second:
            assert second is False
    assert not list(win.inbox_dir().glob("*-queue-after-oss-sync.yaml"))


def test_run_exception_still_releases(home):
    tasks = home / ".hermes/handoffs/tasks"
    _queue(home, ["n1"])
    clk = _Clock()

    def sleep(s):
        clk.sleep(s)
        _inbox_tick(home, ["n1"])

    def boom():
        raise RuntimeError("e2e crashed")

    with pytest.raises(RuntimeError):
        win.run_window(boom, lambda: None, sleep=sleep, clock=clk.now)
    assert "- n1" in _released(home)
    assert (tasks / "n1.hold").exists()  # we never remove markers ourselves


def test_nothing_queued_writes_no_yaml_but_still_runs(home):
    inbox = win.inbox_dir()
    _queue(home, [])
    clk = _Clock()
    info = win.run_window(lambda: 0, lambda: None, sleep=clk.sleep, clock=clk.now)
    assert info["outcome"] == "ran"
    assert not list(inbox.glob("*.yaml"))


# --- integration with cmd_sync: streak counting and spawning ---------------

def _args(home, extra=()):
    argv = [
        "--repo", str(home), "--local-oss", str(home / "oss"),
        "--export-root", str(home / "daily"), "--archive-root", str(home / "arch"),
        "--state", str(home / "state.json"), "--report", str(home / "report.md"),
        "--sign-off", str(home / "none"), "--seed", str(home / "seed"),
        "--jobs-dir", str(home / "jobs"), *extra,
    ]
    return argv


def _stub_pipeline(monkeypatch, defer):
    monkeypatch.setattr(oss, "fetch_private_main", lambda *a, **k: 0)
    monkeypatch.setattr(oss, "private_tip", lambda *a, **k: ("a" * 40, "b" * 40))
    monkeypatch.setattr(oss, "changelog", lambda *a, **k: "")

    def exp(repo, base, out, report=None):
        out.mkdir(parents=True, exist_ok=True)
        return 0

    monkeypatch.setattr(oss, "run_export", exp)
    monkeypatch.setattr(oss, "export_ok", lambda out: (True, {
        "export_commit": "c", "exported_tree": "t", "gitleaks": "ok",
        "trufflehog": "ok", "forbid_list_hits": 0}))
    monkeypatch.setattr(oss.fresh_install, "gate_status", lambda *a, **k: "unknown")
    monkeypatch.setattr(oss, "should_defer_e2e", lambda **k: (defer, "factory busy: x" if defer else ""))
    monkeypatch.setattr(oss, "seed_if_missing", lambda *a, **k: None)
    monkeypatch.setattr(oss, "prune_old_exports", lambda *a, **k: [])


def test_deferral_streak_counts_and_window_spawns_at_threshold(home, monkeypatch):
    _stub_pipeline(monkeypatch, defer=True)
    spawned = []
    monkeypatch.setattr(oss, "spawn_idle_window", lambda a: spawned.append(a))
    assert oss.main(_args(home)) == 0
    assert json.loads((home / "state.json").read_text())["deferred_streak"] == 1
    assert not spawned
    assert oss.main(_args(home)) == 0
    assert json.loads((home / "state.json").read_text())["deferred_streak"] == 2
    assert len(spawned) == 1
    assert "--idle-window" not in spawned[0]._argv


def test_non_factory_deferrals_do_not_count_or_spawn(home, monkeypatch):
    _stub_pipeline(monkeypatch, defer=True)
    monkeypatch.setattr(oss, "should_defer_e2e", lambda **k: (True, "the weekly LoRA job is running"))
    spawned = []
    monkeypatch.setattr(oss, "spawn_idle_window", lambda a: spawned.append(a))
    for _ in range(3):
        oss.main(_args(home))
    assert json.loads((home / "state.json").read_text())["deferred_streak"] == 0
    assert not spawned


def test_no_window_env_never_spawns(home, monkeypatch):
    _stub_pipeline(monkeypatch, defer=True)
    monkeypatch.setenv("OSS_SYNC_NO_WINDOW", "1")
    spawned = []
    monkeypatch.setattr(oss, "spawn_idle_window", lambda a: spawned.append(a))
    for _ in range(3):
        oss.main(_args(home))
    assert not spawned


def test_skip_e2e_does_not_count_as_deferral(home, monkeypatch):
    _stub_pipeline(monkeypatch, defer=True)
    oss.main(_args(home, ["--skip-e2e", "--no-push"]))
    assert json.loads((home / "state.json").read_text())["deferred_streak"] == 0


def test_window_run_does_not_recount_or_respawn(home, monkeypatch):
    _stub_pipeline(monkeypatch, defer=True)
    (home / "state.json").write_text(json.dumps({"deferred_streak": 5}))
    spawned = []
    monkeypatch.setattr(oss, "spawn_idle_window", lambda a: spawned.append(a))
    args = oss.build_parser().parse_args(_args(home))
    args.idle_window = True
    assert oss.cmd_sync(args) == 0
    assert json.loads((home / "state.json").read_text())["deferred_streak"] == 5
    assert not spawned


def test_idle_window_command_records_outcome_in_state(home, monkeypatch):
    _stub_pipeline(monkeypatch, defer=False)
    (home / "state.json").write_text(json.dumps({"deferred_streak": 4}))
    monkeypatch.setattr(oss, "factory_busy_detail", lambda **k: None)
    def fake_sync(a):
        (home / "state.json").write_text(json.dumps({"updated": "t", "deferred_streak": 4}))
        return 0

    monkeypatch.setattr(oss, "cmd_sync", fake_sync)
    _queue(home, [])
    assert oss.main(_args(home, ["--idle-window"])) == 0
    state = json.loads((home / "state.json").read_text())
    assert state["idle_window"]["outcome"].startswith("ran")
    assert "## Idle window" in (home / "report.md").read_text()


def test_spawn_idle_window_detaches_with_the_runs_own_args(home, monkeypatch):
    calls = {}

    class _P:
        pass

    def fake_popen(cmd, **kw):
        calls["cmd"], calls["kw"] = cmd, kw
        return _P()

    monkeypatch.setattr(oss.subprocess, "Popen", fake_popen)
    args = oss.build_parser().parse_args(_args(home))
    args._argv = _args(home)
    oss.spawn_idle_window(args)
    assert calls["cmd"][-1] == "--idle-window" and calls["cmd"][1:3] == ["-m", "factory.oss_sync"]
    assert "--state" in calls["cmd"]
    assert calls["kw"]["start_new_session"] is True
    assert calls["kw"]["stdin"] == oss.subprocess.DEVNULL


def test_idle_window_command_exits_when_another_window_is_live(home, monkeypatch, capsys):
    monkeypatch.setattr(oss.oss_idle_window, "run_window",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not run")))
    with win.window_lock() as free:
        assert free
        assert oss.main(_args(home, ["--idle-window"])) == 0
    assert "already running" in capsys.readouterr().out


def test_window_does_not_wait_on_cards_stalled_behind_a_held_card(home):
    tasks = home / ".hermes/handoffs/tasks"
    q = {"cards": [
        {"card": "r", "order": "sequential", "rebase_to": "main"},
        {"card": "n1", "after": "r", "order": "sequential", "rebase_to": "main"},
        {"card": "free", "order": "listed", "rebase_to": "main"}]}
    qpath = home / ".hermes/handoffs/inbox/state/queue.json"
    qpath.write_text(json.dumps(q))
    for c in ("r", "n1", "free"):
        (tasks / f"{c}.md").write_text("spec\n")
    (tasks / "r.hold").write_text("held by factory\n")
    clk = _Clock()

    def sleep(s):
        clk.sleep(s)
        _inbox_tick(home, ["free"])
        if (tasks / "free.hold").exists():  # the inbox drops only the held card; n1 stays queued
            qpath.write_text(json.dumps({"cards": q["cards"][:2]}))

    info = win.run_window(lambda: 0, lambda: None, sleep=sleep, clock=clk.now)
    assert info["outcome"] == "ran"  # did not sit out the 2h timeout on n1
    assert clk.t < 600


def test_card_without_a_spec_is_not_put_in_the_hold(home):
    tasks = home / ".hermes/handoffs/tasks"
    _queue(home, ["n1", "gone"])
    (tasks / "gone.md").unlink()
    entries, _ = win.holdable_entries(win.inbox_dir(), tasks, home / ".hermes/handoffs/jobs")
    assert [e["card"] for e in entries] == ["n1"]


def test_recovery_waits_for_a_release_still_pending_in_the_inbox(home):
    tasks = home / ".hermes/handoffs/tasks"
    hold = "20261209-010000-hold-queue-for-oss-sync.yaml"
    win._save_window_state({"status": "held", "hold_file": hold, "entries": [
        {"card": "n1", "after": None, "order": "sequential", "rebase_to": "main"}]})
    (tasks / "n1.hold").write_text(f"held by inbox decision {hold} at t\n")
    (tasks / "n1.md").write_text("spec\n")
    (win.inbox_dir() / "20261209-010500-release1-queue-after-oss-sync.yaml").write_text("x")
    assert win.recover_stale_window() is None
    assert len(list(win.inbox_dir().glob("*-queue-after-oss-sync.yaml"))) == 1  # no duplicate


def test_hold_state_is_saved_before_the_yaml_is_written(home, monkeypatch):
    _queue(home, ["n1"])
    seen = {}
    real = win.write_inbox_yaml

    def spy(inbox, name, key, *a, **k):
        if key == "hold":
            seen["state"] = json.loads(win.window_state_path().read_text())
        return real(inbox, name, key, *a, **k)

    monkeypatch.setattr(win, "write_inbox_yaml", spy)
    clk = _Clock()
    win.run_window(lambda: 0, lambda: "busy", sleep=clk.sleep, clock=clk.now)
    assert seen["state"]["status"] == "held" and seen["state"]["hold_file"].endswith("-hold-queue-for-oss-sync.yaml")


def test_leftover_tmp_release_file_does_not_block_recovery(home):
    tasks = home / ".hermes/handoffs/tasks"
    hold = "20261209-010000-hold-queue-for-oss-sync.yaml"
    win._save_window_state({"status": "held", "hold_file": hold, "entries": [
        {"card": "n1", "after": None, "order": "sequential", "rebase_to": "main"}]})
    (tasks / "n1.hold").write_text(f"held by inbox decision {hold} at t\\n")
    (tasks / "n1.md").write_text("spec\\n")
    (win.inbox_dir() / ".tmp-20261209-010500-release1-queue-after-oss-sync.yaml").write_text("x")
    clk = _Clock()

    def sleep(s):
        clk.sleep(s)
        _inbox_tick(home)

    out = win.recover_stale_window(sleep=sleep, clock=clk.now)
    assert out and out["recovered"] == ["n1"]


def test_card_without_a_spec_is_not_waited_on(home):
    tasks = home / ".hermes/handoffs/tasks"
    q = {"cards": [{"card": "n1", "order": "sequential", "rebase_to": "main"},
                   {"card": "gone", "order": "sequential", "rebase_to": "main"},
                   {"card": "after-gone", "after": "gone", "order": "sequential", "rebase_to": "main"}]}
    (home / ".hermes/handoffs/inbox/state/queue.json").write_text(json.dumps(q))
    (tasks / "n1.md").write_text("spec\n")
    (tasks / "after-gone.md").write_text("spec\n")
    entries, stalled = win.holdable_entries(win.inbox_dir(), tasks, home / ".hermes/handoffs/jobs")
    assert [e["card"] for e in entries] == ["n1"]
    assert stalled == ["after-gone", "gone"]
    assert win.other_queued(win.inbox_dir(), tasks, ["n1"], stalled) == []
