"""Tests for the factory-74 idle-queue watchdog (factory/kanban/idle_watchdog.py)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import List

import pytest

from factory.autonomy_policy import classify
from factory.kanban import idle_watchdog as wd

REPO = Path(__file__).resolve().parent.parent
NOW = 2_000_000_000.0
MIN = 60.0


class Calls:
    def __init__(self, rc: int = 1, out: str = "") -> None:
        self.cmds: List[List[str]] = []
        self.rc, self.out = rc, out

    def __call__(self, cmd):
        self.cmds.append(list(cmd))
        return SimpleNamespace(returncode=self.rc, stdout=self.out)


@pytest.fixture
def env(tmp_path):
    h = tmp_path / "handoffs"
    d = SimpleNamespace(
        tasks=h / "tasks", jobs=h / "jobs", inbox=h / "inbox", scripts=tmp_path / "scripts",
        state=tmp_path / "state", reports=Calls(), checkins=Calls(), procs=Calls(rc=1), merged=set(),
    )
    for p in (d.tasks, d.jobs, d.inbox / "state", d.scripts):
        p.mkdir(parents=True)
    return d


def card(env, name: str, header: str = "") -> None:
    (env.tasks / f"{name}.md").write_text(f"# {name}\n{header}\n\nBuild the thing.\n")


def queue(env, *entries) -> None:
    cards = [e if isinstance(e, dict) else {"card": e} for e in entries]
    (env.inbox / "state" / "queue.json").write_text(json.dumps({"cards": cards}))


def touch(path: Path, mtime: float, text: str = "") -> None:
    path.write_text(text)
    os.utime(path, (mtime, mtime))


def run(env, now: float = NOW, merge_time: float = 1.0):
    return wd.check_idle_queue(
        tasks_dir=str(env.tasks), jobs_dir=str(env.jobs), scripts_dir=str(env.scripts),
        inbox_dir=str(env.inbox), state_dir=str(env.state), merged_cards=env.merged,
        merge_time=merge_time, proc_runner=env.procs, report_runner=env.reports,
        checkin_runner=lambda status, summary: env.checkins( ["checkin", wd.WATCHDOG_CARD, status, summary] ),
        now=now,
    )


def pings(env) -> List[str]:
    return [c[3] for c in env.checkins.cmds]


# --- threshold ----------------------------------------------------------------------------

def test_no_ping_at_or_below_15_minutes(env):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    touch(env.jobs / "factory-89-x.started", NOW - 15 * MIN)
    assert run(env)["status"] == "recent"
    assert run(env, now=NOW - 5 * MIN)["status"] == "recent"
    assert pings(env) == []


def test_ping_just_over_15_minutes(env):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    touch(env.jobs / "factory-89-x.started", NOW - 15 * MIN - 1)
    res = run(env)
    assert res["status"] == "pinged"
    [cmd] = env.checkins.cmds
    assert cmd[1:3] == [wd.WATCHDOG_CARD, "queue idle/blocked"]
    assert cmd[3].startswith("factory queue idle for 15 min (nothing running); queue head factory-90-a: ")


def test_recent_merge_counts_as_activity(env):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    touch(env.jobs / "factory-89-x.started", NOW - 3 * 3600)
    assert run(env, merge_time=NOW - 10 * MIN)["status"] == "recent"
    touch(env.jobs / "factory-89-x.merged", NOW - 5 * MIN)
    assert run(env)["status"] == "recent"
    assert pings(env) == []


def test_status_file_counts_as_activity(env):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    touch(env.jobs / "factory-89-x.started", NOW - 3 * 3600)
    touch(env.jobs / "factory-89-x.r2.status", NOW - 2 * MIN, "done verdict=APPROVE")
    assert run(env)["status"] == "recent"


def test_never_started_counts_as_idle(env):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    res = wd.check_idle_queue(
        tasks_dir=str(env.tasks), jobs_dir=str(env.jobs), scripts_dir=str(env.scripts),
        inbox_dir=str(env.inbox), state_dir=str(env.state), merged_cards=set(),
        merge_time=None, runner=Calls(rc=0, out=""), proc_runner=env.procs,
        report_runner=env.reports,
        checkin_runner=lambda status, summary: env.checkins(["checkin", wd.WATCHDOG_CARD, status, summary]),
        now=NOW)
    assert res["status"] == "pinged"
    assert "(no round has ever started)" in res["summary"]


# --- gates --------------------------------------------------------------------------------

def test_empty_queue_never_pings(env):
    card(env, "factory-90-a")
    assert run(env)["status"] == "empty"
    queue(env)
    assert run(env)["status"] == "empty"
    assert pings(env) == []


@pytest.mark.parametrize("rc,out", [(0, "4242\n"), (2, ""), (3, "")])
def test_running_process_or_pgrep_error_blocks_ping(env, rc, out):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    env.procs = Calls(rc=rc, out=out)
    assert run(env)["status"] == "running"
    assert pings(env) == []


def test_process_pattern_covers_every_factory_process():
    import re
    pat = re.compile(wd.PROCESS_PATTERN)
    for cmd in ("/bin/bash $HOME/.hermes/scripts/factory-job.sh factory-9 claude 1",
                "bash $HOME/.hermes/bin/factory-run-round.sh factory-9",
                "python strands_session.py --card factory-9",
                "hermes chat -q build", "/usr/local/bin/hermes-coder run",
                "/opt/homebrew/bin/agy build x", "agy -p hello"):
        assert pat.search(cmd), cmd
    for cmd in ("vim legacy.py", "python -m factory.kanban.idle_watchdog", "/usr/bin/agyle"):
        assert not pat.search(cmd), cmd


def test_merged_and_superseded_queue_entries_give_no_reason(env):
    card(env, "factory-90-a")
    (env.tasks / "factory-91-b.md").write_text("# SUPERSEDED by 92\n")
    queue(env, "factory-90-a", "factory-91-b")
    env.merged = {"factory-90-a"}
    assert run(env)["status"] == "no-reason"
    assert pings(env) == []


# --- dedupe -------------------------------------------------------------------------------

def _idle_setup(env):
    card(env, "factory-90-a")
    queue(env, "factory-90-a")
    touch(env.jobs / "factory-89-x.started", NOW - 3 * 3600)


def test_dedupe_one_ping_per_episode_by_default(env):
    _idle_setup(env)
    # default state_dir is jobs_dir: dedupe is on without any extra argument
    kw = dict(tasks_dir=str(env.tasks), jobs_dir=str(env.jobs), scripts_dir=str(env.scripts),
              inbox_dir=str(env.inbox), merged_cards=set(), merge_time=1.0,
              proc_runner=env.procs, report_runner=env.reports,
              checkin_runner=lambda status, summary: env.checkins(["checkin", wd.WATCHDOG_CARD, status, summary]))
    assert wd.check_idle_queue(now=NOW, **kw)["status"] == "pinged"
    for i in range(1, 6):
        assert wd.check_idle_queue(now=NOW + i * 5 * MIN, **kw)["status"] == "deduped"
    assert len(pings(env)) == 1
    assert (env.jobs / wd.DEDUPE_FILE).exists()


def test_new_round_of_same_card_rearms(env):
    _idle_setup(env)
    touch(env.jobs / "factory-90-a.started", NOW - 3 * 3600)
    touch(env.jobs / "factory-90-a.r1.status", NOW - 3 * 3600, "done verdict=REQUEST_CHANGES")
    assert run(env)["status"] == "pinged"
    assert run(env, now=NOW + 5 * MIN)["status"] == "deduped"
    # r2 of the same card runs (no new .started name), then the queue idles again
    touch(env.jobs / "factory-90-a.r2.status", NOW + 10 * MIN, "done verdict=REQUEST_CHANGES")
    assert run(env, now=NOW + 15 * MIN)["status"] == "recent"
    assert not (env.state / wd.DEDUPE_FILE).exists()  # re-armed on the first tick that sees it
    assert run(env, now=NOW + 31 * MIN)["status"] == "pinged"
    assert len(pings(env)) == 2


def test_running_process_rearms(env):
    _idle_setup(env)
    assert run(env)["status"] == "pinged"
    env.procs = Calls(rc=0, out="777\n")
    assert run(env, now=NOW + 5 * MIN)["status"] == "running"
    env.procs = Calls(rc=1)
    assert run(env, now=NOW + 10 * MIN)["status"] == "pinged"
    assert len(pings(env)) == 2


def test_empty_queue_rearms(env):
    _idle_setup(env)
    assert run(env)["status"] == "pinged"
    queue(env)
    assert run(env, now=NOW + 5 * MIN)["status"] == "empty"
    queue(env, "factory-90-a")
    assert run(env, now=NOW + 10 * MIN)["status"] == "pinged"


def test_merge_rearms(env):
    _idle_setup(env)
    assert run(env)["status"] == "pinged"
    assert run(env, now=NOW + 30 * MIN, merge_time=NOW + 5 * MIN)["status"] == "pinged"


def test_corrupt_marker_rearms_once_then_dedupes(env):
    _idle_setup(env)
    env.state.mkdir()
    (env.state / wd.DEDUPE_FILE).write_text("{not json")
    assert run(env)["status"] == "pinged"
    assert json.loads((env.state / wd.DEDUPE_FILE).read_text())["head"] == "factory-90-a"
    assert run(env, now=NOW + 5 * MIN)["status"] == "deduped"
    assert len(pings(env)) == 1


# --- reason text --------------------------------------------------------------------------

def _reason(env, name: str, after=None) -> str:
    return wd.card_idle_reason(name, str(env.tasks), str(env.jobs), str(env.scripts), env.merged, after)


def test_reason_eligible(env):
    card(env, "factory-90-a")
    assert _reason(env, "factory-90-a") == "eligible to start but not started"


def test_reason_hold_and_failed(env):
    card(env, "factory-90-a")
    (env.tasks / "factory-90-a.hold").write_text("")
    assert _reason(env, "factory-90-a") == "held (.hold marker)"
    card(env, "factory-91-b")
    (env.tasks / "factory-91-b.failed").write_text("x")
    assert _reason(env, "factory-91-b") == "blocked (.failed marker)"


def test_reason_phantom_dependency_token(env):
    """RCA 17 Nov: factory-67 depended on a 'card-64' token that matches no card."""
    card(env, "factory-67-x", "Depends: card-64")
    assert _reason(env, "factory-67-x") == "phantom dependency token card-64 (no tasks/card-64.md and not merged)"


def test_reason_held_dependency(env):
    """RCA 17 Nov: 55a waited on a held 53b."""
    card(env, "factory-53b-y")
    (env.tasks / "factory-53b-y.hold").write_text("")
    card(env, "factory-55a-z", "Depends: factory-53b")
    assert _reason(env, "factory-55a-z") == "held dependency factory-53b-y (.hold marker)"


def test_reason_unmet_dependency_and_merged_dependency(env):
    card(env, "factory-60-dep")
    card(env, "factory-61-x", "Depends: factory-60-dep")
    assert _reason(env, "factory-61-x") == "unmet dependency factory-60-dep (queued: queued (no rounds yet))"
    env.merged = {"factory-60-dep"}
    assert _reason(env, "factory-61-x") == "eligible to start but not started"


def test_reason_merged_dep_via_marker(env):
    card(env, "factory-60-dep")
    (env.jobs / "factory-60-dep.merged").write_text("")
    card(env, "factory-61-x", "Depends: factory-60-dep")
    # is_card_eligible needs a merge commit on main; the marker alone still blocks the card
    assert _reason(env, "factory-61-x") == "dependency factory-60-dep has a .merged marker but no merge commit on main"


def test_reason_superseded_dependency(env):
    (env.tasks / "factory-60-dep.md").write_text("# SUPERSEDED by factory-62\n")
    card(env, "factory-61-x", "Depends: factory-60-dep")
    assert _reason(env, "factory-61-x") == "dependency factory-60-dep is superseded, not merged (update Depends:)"


def test_reason_sequential_predecessor(env):
    card(env, "factory-60-a")
    card(env, "factory-61-b")
    assert _reason(env, "factory-61-b", after="factory-60-a") == "sequential: waiting on factory-60-a (queued)"


def test_reason_stale_wrapper_and_start_marker(env):
    card(env, "factory-90-a")
    (env.scripts / "fj-factory-90-a-claude-r1.sh").write_text("")
    assert _reason(env, "factory-90-a") == "stale fj- wrapper fj-factory-90-a-claude-r1.sh (no round status)"
    card(env, "factory-91-b")
    (env.jobs / "factory-91-b.started").write_text("")
    assert _reason(env, "factory-91-b") == "start marker jobs/factory-91-b.started present but no round status"


def test_reason_round_cap_reached(env):
    card(env, "factory-90-a", "Round cap: 3.")
    touch(env.jobs / "factory-90-a.r3.status", NOW, "done verdict=REQUEST_CHANGES tests=0")
    r = _reason(env, "factory-90-a")
    assert r.startswith("round cap reached (r3 of cap 3): ")


def test_reason_orphaned_active_round(env):
    card(env, "factory-90-a")
    touch(env.jobs / "factory-90-a.r1.status", NOW, "running engine=claude")
    assert _reason(env, "factory-90-a") == "round status says building (r1) but no factory process is running"


def test_summary_names_queue_head_reason_and_idle_duration(env):
    card(env, "factory-67-x", "Depends: card-64")
    card(env, "factory-68-y")
    queue(env, "factory-67-x", "factory-68-y")
    touch(env.jobs / "factory-64-z.merged", NOW - 45 * MIN)
    res = run(env)
    assert res["summary"] == (
        "factory queue idle for 45 min (nothing running); queue head factory-67-x: phantom dependency token "
        "card-64 (no tasks/card-64.md and not merged); factory-68-y: eligible to start but not started")


def test_summary_truncates_long_queue():
    reasons = [(f"factory-{i}", "eligible to start but not started") for i in range(7)]
    s = wd.build_summary(reasons, 30 * MIN)
    assert s.count("eligible") == wd.MAX_LISTED and s.endswith("+3 more queued")


# --- notify policy, defaults, entry point ---------------------------------------------------

def test_policy_pings_watchdog_summary_only():
    s = "factory queue idle for 31 min (nothing running); queue head factory-90-a: eligible to start but not started"
    assert classify(wd.WATCHDOG_CARD, "needs-action", s) == "queue_stalled"
    assert classify("factory-inbox", "inbox", "queue stalled: factory-55a waiting on factory-53b (held)") is None
    assert classify("factory-90-a", "started", s) is None


def test_defaults_read_git_for_merges(env, monkeypatch):
    _idle_setup(env)
    git = Calls(rc=0, out="")
    seen = []
    monkeypatch.setattr(wd, "get_merged_cards_from_git", lambda repo, runner=None, **kw: seen.append(runner) or set())
    wd.check_idle_queue(tasks_dir=str(env.tasks), jobs_dir=str(env.jobs), scripts_dir=str(env.scripts),
                        inbox_dir=str(env.inbox), runner=git, proc_runner=env.procs,
                        report_runner=env.reports,
                        checkin_runner=lambda status, summary: env.checkins(["checkin", wd.WATCHDOG_CARD, status, summary]),
                        now=NOW)
    assert seen == [git]
    assert ["git", "-C", wd.REPO_ROOT, "log", "--merges", "-1", "--format=%ct", "main"] in git.cmds


def test_never_starts_or_kills_anything(env):
    _idle_setup(env)
    run(env)
    for cmd in env.procs.cmds:
        assert cmd[0] == "pgrep"
    assert env.checkins.cmds and all(c[2] == "queue idle/blocked" for c in env.checkins.cmds)
    assert env.reports.cmds == []  # not routed through the gated factory-report.sh path


def test_main_is_silent_without_ping(monkeypatch, capsys):
    monkeypatch.setattr(wd, "check_idle_queue", lambda: {"status": "empty"})
    assert wd.main([]) == 0
    assert capsys.readouterr().out == ""
    monkeypatch.setattr(wd, "check_idle_queue", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert wd.main([]) == 0


def test_wrapper_script_runs_module(tmp_path):
    script = REPO / "scripts" / "factory-idle-watchdog.sh"
    assert os.access(script, os.X_OK)
    fake_py = tmp_path / "py"
    fake_py.write_text(f'#!/bin/bash\necho "$@" > "{tmp_path}/args"\n')
    fake_py.chmod(0o755)
    env = dict(os.environ, PY=str(fake_py), TMPDIR=str(tmp_path))
    r = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0
    assert (tmp_path / "args").read_text().strip() == "-m factory.kanban.idle_watchdog"


def test_install_creates_watchdog_cron(tmp_path):
    sys.path.insert(0, str(REPO / "tests"))
    from test_runner_wrappers import _install, _install_env
    home, env = _install_env(tmp_path)
    out = _install(env, "--dry-run")
    assert "Watchdog cron: would write" in out
    assert not (home / ".hermes" / "scripts" / "factory-idle-watchdog.sh").exists()
    out = _install(env)
    assert "Watchdog cron: created factory-idle-watchdog every 5m" in out
    wrapper = home / ".hermes" / "scripts" / "factory-idle-watchdog.sh"
    assert "scripts/factory-idle-watchdog.sh" in wrapper.read_text() and os.access(wrapper, os.X_OK)
    log = (tmp_path / "h.log").read_text()
    assert ("cron create 5m --name factory-idle-watchdog --no-agent --script factory-idle-watchdog.sh "
            "--deliver local") in log
    (tmp_path / "cron.txt").write_text("abc [active]\n  Name:      factory-idle-watchdog\n")
    assert "Watchdog cron: factory-idle-watchdog already exists" in _install(env)


def test_send_idle_checkin_posts_status_without_logging_secrets(tmp_path, monkeypatch):
    envf = tmp_path / "webhook.env"
    envf.write_text("GROKBOT_WEBHOOK_URL=https://example.invalid/hook\nGROKBOT_WEBHOOK_KEY=super-secret-key\n")
    seen = {}

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=20):
        seen["url"] = req.full_url
        seen["body"] = json.loads(req.data.decode())
        seen["auth"] = req.headers.get("Authorization") or req.get_header("Authorization")
        return Resp()

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert wd.send_idle_checkin("factory queue idle for 15 min", env_file=str(envf)) is True
    assert seen["url"] == "https://example.invalid/hook"
    assert seen["body"]["status"] == "queue idle/blocked"
    assert seen["body"]["board"] == "software-factory"
    assert seen["body"]["feature"] == wd.WATCHDOG_CARD
    assert "super-secret-key" not in str(seen["body"])
    # header carries the key but the function must not print it; body must not
    assert "super-secret-key" in (seen["auth"] or "")


def test_send_idle_checkin_skips_when_env_missing(tmp_path):
    assert wd.send_idle_checkin("x", env_file=str(tmp_path / "missing.env")) is False


def test_send_idle_checkin_never_posts_to_live_webhook_under_pytest(monkeypatch, tmp_path):
    """A forgotten mock must not hit ~/.hermes/secrets/grokbot-webhook.env."""
    called = []

    def fake_urlopen(*a, **k):
        called.append((a, k))
        raise AssertionError("live webhook must not be called from tests")

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert os.environ.get("PYTEST_CURRENT_TEST")
    assert wd.send_idle_checkin("factory queue idle for 180 min; queue head factory-90-a") is False
    assert wd.send_idle_checkin("x", env_file=wd.WEBHOOK_ENV) is False
    assert called == []


def test_send_idle_checkin_names_board_feature_and_timeout(tmp_path, monkeypatch):
    """Merge check-ins pass the card's board and id; the defaults stay the watchdog's."""
    envf = tmp_path / "webhook.env"
    envf.write_text("GROKBOT_WEBHOOK_URL=https://example.invalid/hook\nGROKBOT_WEBHOOK_KEY=k\n")
    seen = {}

    class Resp:
        status = 204
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=20):
        seen["body"] = json.loads(req.data.decode())
        seen["timeout"] = timeout
        return Resp()

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert wd.send_idle_checkin("s", status="merged", env_file=str(envf), board="plumerize",
                                feature="plumerize-3", timeout=5) is True
    assert seen["body"]["board"] == "plumerize"
    assert seen["body"]["feature"] == "plumerize-3"
    assert seen["timeout"] == 5
